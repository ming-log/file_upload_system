"""显式清理超时的断点上传暂存。

该命令只使用显式环境变量/参数构造临时目录，不读取 ``.env``，不连接现有业务
数据库，也不会修改已完成提交。可由运维定时执行；正常的断点 API 请求也会机会式
触发同一清理逻辑。
"""

from __future__ import annotations

import argparse
import json
from dataclasses import replace

from app.services.resumable_upload_service import ResumableUploadService
from app.services.transfer_service import TransferLimits


def main() -> None:
    parser = argparse.ArgumentParser(description="清理超时断点上传分片和过期回执元数据")
    parser.add_argument(
        "--upload-temp-dir",
        default=None,
        help="覆盖 UPLOAD_TEMP_DIR；仅操作该目录下的 resumable 子目录",
    )
    args = parser.parse_args()
    limits = TransferLimits.from_env()
    if args.upload_temp_dir:
        limits = replace(limits, upload_temp_dir=args.upload_temp_dir)
    service = ResumableUploadService(limits)
    expired = service.cleanup_expired()
    print(
        json.dumps(
            {
                "expiredCount": len(expired),
                "expiredUploadIds": expired,
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    main()
