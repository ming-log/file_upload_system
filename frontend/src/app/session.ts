import {
  ApiError,
  api,
  setToken,
  type ApiRequestOptions,
} from './api';
import type { AuthUser } from './types';

export interface SessionInfo {
  id: string;
  current: boolean;
  createdAt: string;
  expiresAt: string;
  userAgent: string;
}

export interface SessionListResponse {
  currentSessionId: string | null;
  items: SessionInfo[];
}

export interface SessionRevokeResponse {
  status: string;
  revoked?: boolean;
  current?: boolean;
  revokedCount?: number;
}

export interface EmailVerificationRotation {
  status: string;
  user: AuthUser;
  access_token?: string;
  token_type?: string;
}

export type LogoutOutcome = 'revoked' | 'unauthenticated' | 'offline' | 'unconfirmed';

export const sessionApi = {
  list: (options?: ApiRequestOptions) =>
    api.get<SessionListResponse>('/me/sessions', options),
  revoke: (sessionId: string) =>
    api.del<SessionRevokeResponse>(`/me/sessions/${encodeURIComponent(sessionId)}`),
  revokeOthers: () =>
    api.del<SessionRevokeResponse>('/me/sessions'),
  logout: () =>
    api.post<SessionRevokeResponse>('/auth/logout'),
  verifyEmailAndRotate: (code: string, newPassword: string) =>
    api.post<EmailVerificationRotation>('/auth/email/verify', { code, newPassword }),
};

/** 验证码/密码变更后原子轮换令牌；旧令牌已在服务端撤销。 */
export function acceptSessionRotation(result: EmailVerificationRotation): AuthUser {
  const token = result.access_token?.trim();
  if (!token) {
    throw new ApiError(
      502,
      '服务器已更新账号，但没有返回新会话令牌，请重新登录确认状态',
      'SESSION_ROTATION_FAILED',
    );
  }
  setToken(token);
  return result.user;
}

/** 从统一错误体读取服务端 Retry-After 秒数，缺失时使用安全下限。 */
export function retryAfterSeconds(error: unknown, fallback = 5): number {
  if (!(error instanceof ApiError)) return Math.max(1, fallback);
  const detail = error.details as any;
  const raw = detail?.details?.retry_after_seconds
    ?? detail?.retry_after_seconds
    ?? detail?.retryAfterSeconds;
  const parsed = Number(raw);
  if (!Number.isFinite(parsed) || parsed <= 0) return Math.max(1, fallback);
  return Math.max(1, Math.ceil(parsed));
}

export function cooldownText(seconds: number, action = '重试'): string {
  return seconds > 0 ? `${seconds} 秒后可${action}` : `现在可以${action}`;
}

export function rateLimitMessage(error: unknown, action = '操作'): string {
  const seconds = retryAfterSeconds(error);
  return `${action}过于频繁，请 ${seconds} 秒后重试`;
}

/** 将验证码校验失败转换为可操作提示，明确剩余次数或需重新发送。 */
export function verificationFailureMessage(error: unknown, fallback = '验证码错误或已过期'): string {
  if (!(error instanceof ApiError)) return fallback;
  const detail = error.details as any;
  const remaining = Number(detail?.details?.attempts_remaining ?? detail?.attempts_remaining);
  const base = error.message || fallback;
  if (Number.isFinite(remaining)) {
    if (remaining > 0) return `${base}；还可尝试 ${remaining} 次`;
    return `${base}；请重新发送验证码`;
  }
  return base;
}

export function logoutNotice(outcome: LogoutOutcome): string {
  switch (outcome) {
    case 'revoked':
      return '已安全退出当前设备，服务器会话已撤销。';
    case 'unauthenticated':
      return '登录已失效，已清除本机登录信息。';
    case 'offline':
      return '无法连接服务器，已退出本机；服务器会话可能保留到到期或被撤销。';
    default:
      return '未能确认服务器会话已撤销，已退出本机；会话可能保留到到期或被撤销。';
  }
}

/** 尽力撤销服务端会话；无论结果如何，调用方都必须清除本地令牌。 */
export async function revokeCurrentSession(): Promise<LogoutOutcome> {
  try {
    await sessionApi.logout();
    return 'revoked';
  } catch (error) {
    if (error instanceof ApiError && error.status === 401) return 'unauthenticated';
    if (error instanceof ApiError && error.status === 0) return 'offline';
    return 'unconfirmed';
  }
}

/** 将常见 User-Agent 缩短为可读设备名，不把完整 UA 放到按钮文本。 */
export function sessionDeviceLabel(userAgent: string): string {
  const ua = userAgent.toLowerCase();
  const browser = ua.includes('edg/') ? 'Edge'
    : ua.includes('chrome/') ? 'Chrome'
      : ua.includes('firefox/') ? 'Firefox'
        : ua.includes('safari/') ? 'Safari'
          : '未知浏览器';
  const system = ua.includes('windows') ? 'Windows'
    : ua.includes('android') ? 'Android'
      : ua.includes('iphone') || ua.includes('ipad') ? 'iOS'
        : ua.includes('mac os') ? 'macOS'
          : ua.includes('linux') ? 'Linux'
            : '未知系统';
  return `${browser} · ${system}`;
}
