"""Web 上传限额的单一事实源（均可用环境变量覆盖）。"""
from __future__ import annotations

import os


def _positive_int(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, str(default))))
    except ValueError:
        return default


MAX_UPLOAD_BYTES = _positive_int("DC_MAX_UPLOAD_MB", 20) * 1024 * 1024
MAX_FILES = _positive_int("DC_MAX_FILES", 10)
MAX_REQUEST_BYTES = _positive_int("DC_MAX_REQUEST_MB", 210) * 1024 * 1024
UPLOAD_RETENTION_DAYS = _positive_int("DC_UPLOAD_RETENTION_DAYS", 7)
MAX_UPLOAD_MB = MAX_UPLOAD_BYTES // (1024 * 1024)
