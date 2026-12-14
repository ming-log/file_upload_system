"""登录图形验证码服务（共享数据库 TTL、摘要存储、一次性消费）。

图形验证码文本只用于即时渲染 SVG，数据库仅保存服务端密钥 HMAC 摘要。验证码、
过期时间、尝试次数与发放限流均写入共享认证扩展表，因此两个独立进程/实例可签发
后交叉校验；服务不依赖进程内字典。
"""

from __future__ import annotations

import base64
import random
import secrets
from datetime import datetime
from typing import Optional, Tuple

from app.services.shared_auth_state import (
    AUTH_CODE_KIND_CAPTCHA,
    RateLimitExceeded,
    SharedAuthState,
    to_epoch_seconds,
)

__all__ = [
    "CAPTCHA_TTL_SECONDS",
    "CAPTCHA_LENGTH",
    "CAPTCHA_ISSUE_LIMIT",
    "CAPTCHA_ISSUE_WINDOW_SECONDS",
    "CaptchaService",
]

CAPTCHA_TTL_SECONDS: int = 300
CAPTCHA_LENGTH: int = 4
CAPTCHA_ISSUE_LIMIT: int = 30
CAPTCHA_ISSUE_WINDOW_SECONDS: int = 300
_CAPTCHA_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _random_text(length: int, rng: random.Random) -> str:
    return "".join(rng.choice(_CAPTCHA_ALPHABET) for _ in range(length))


def _build_svg(text: str, rng: random.Random) -> str:
    width, height = 120, 44
    colors = ["#2563eb", "#7c3aed", "#dc2626", "#059669", "#d97706", "#0891b2"]
    parts: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}">',
        f'<rect width="{width}" height="{height}" fill="#f3f4f6"/>',
    ]
    for _ in range(4):
        x1, y1 = rng.randint(0, width), rng.randint(0, height)
        x2, y2 = rng.randint(0, width), rng.randint(0, height)
        color = rng.choice(colors)
        parts.append(
            f'<line x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" '
            f'stroke="{color}" stroke-width="1" opacity="0.5"/>'
        )
    for _ in range(20):
        cx, cy = rng.randint(0, width), rng.randint(0, height)
        parts.append(
            f'<circle cx="{cx}" cy="{cy}" r="1" fill="{rng.choice(colors)}" opacity="0.6"/>'
        )
    step = width // (len(text) + 1)
    for i, ch in enumerate(text):
        x = step * (i + 1)
        y = rng.randint(28, 34)
        angle = rng.randint(-25, 25)
        color = rng.choice(colors)
        parts.append(
            f'<text x="{x}" y="{y}" font-size="26" font-family="Arial,Helvetica,sans-serif" '
            f'font-weight="bold" fill="{color}" text-anchor="middle" '
            f'transform="rotate({angle} {x} {y})">{ch}</text>'
        )
    parts.append("</svg>")
    return "".join(parts)


class CaptchaService:
    """共享存储上的图形验证码服务。"""

    def __init__(
        self,
        state: SharedAuthState,
        *,
        ttl_seconds: int = CAPTCHA_TTL_SECONDS,
        length: int = CAPTCHA_LENGTH,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.state = state
        self.ttl_seconds = ttl_seconds
        self.length = length
        self._rng = rng or random.SystemRandom()

    def generate(
        self,
        now: Optional[float] = None,
        *,
        identity: str = "anonymous",
        enforce_limits: bool = True,
    ) -> Tuple[str, str]:
        current = to_epoch_seconds(datetime.now().astimezone()) if now is None else now
        captcha_id = secrets.token_urlsafe(18)
        text = _random_text(self.length, self._rng)
        image = _build_svg(text, self._rng)
        encoded = base64.b64encode(image.encode("utf-8")).decode("ascii")

        denial: Optional[RateLimitExceeded] = None
        with self.state.write_transaction():
            if enforce_limits:
                decision = self.state.consume_rate_limit(
                    scope="captcha_issue",
                    subject=identity,
                    now=current,
                    limit=CAPTCHA_ISSUE_LIMIT,
                    window_seconds=CAPTCHA_ISSUE_WINDOW_SECONDS,
                    cooldown_seconds=1,
                )
                if not decision.allowed:
                    denial = RateLimitExceeded(
                        decision.retry_after_seconds,
                        "验证码请求过于频繁，请稍后刷新",
                    )
            if denial is None:
                self.state.put_code(
                    kind=AUTH_CODE_KIND_CAPTCHA,
                    owner_key=captcha_id,
                    secret=text.upper(),
                    now=current,
                    ttl_seconds=self.ttl_seconds,
                )
        if denial is not None:
            raise denial
        return captcha_id, f"data:image/svg+xml;base64,{encoded}"

    def verify(
        self,
        captcha_id: Optional[str],
        text: Optional[str],
        now: Optional[float] = None,
    ) -> bool:
        if not captcha_id or not text:
            return False
        current = to_epoch_seconds(datetime.now().astimezone()) if now is None else now
        with self.state.write_transaction():
            result = self.state.consume_code(
                kind=AUTH_CODE_KIND_CAPTCHA,
                owner_key=captcha_id,
                secret=text.strip().upper(),
                now=current,
                max_attempts=1,
            )
        return result.ok
