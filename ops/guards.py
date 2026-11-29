# -*- coding: utf-8 -*-
"""数据源路径安全校验（与算子无关的安全边界）。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Union

from ops.errors import RuleValidationError

RootSpec = Union[Path, str, Sequence[Union[Path, str]]]

# URL / UNC / 控制字符统一在路径守卫层拦截，避免规则校验与执行期口径漂移。
_UNSAFE_PATH_RE = re.compile(r"://|^\\\\|^//|[\x00-\x1f\x7f]")


def is_safe_local_path(raw: str) -> bool:
    """仅允许普通本地路径：拒绝 URL、UNC 网络路径与控制字符。"""
    text = str(raw or "")
    return bool(text.strip()) and not _UNSAFE_PATH_RE.search(text)


def validate_source_path(
    source: Dict[str, Any], allowed_root: Optional[RootSpec] = None
) -> Path:
    """路径安全校验：必须存在、必须是普通文件、可选限制在允许目录内。

    ``allowed_root`` 可为单个目录，也可为多个目录/文件的白名单序列；
    序列形式用于 Web 服务：只允许 uploads/samples/data 等数据目录与默认
    lots.csv，项目根下的 .env、rules/、output/ 等敏感文件不再可读。
    """
    raw = str(source.get("path", ""))
    if not is_safe_local_path(raw):
        raise RuleValidationError([f"数据源路径非法（URL/UNC/控制字符）：{raw[:120]!r}"])
    path = Path(raw)
    if not path.is_absolute():
        path = (Path.cwd() / path).resolve()
    else:
        path = path.resolve()
    if not path.exists():
        raise RuleValidationError([f"数据源不存在：{path}"])
    if not path.is_file():
        raise RuleValidationError([f"数据源不是文件：{path}"])
    if allowed_root is not None:
        roots: Sequence[Union[Path, str]]
        if isinstance(allowed_root, (str, Path)):
            roots = (allowed_root,)
        else:
            roots = tuple(allowed_root)
        allowed = any(
            path == candidate or candidate in path.parents
            for candidate in (Path(r).resolve() for r in roots)
        )
        if not allowed:
            raise RuleValidationError([f"数据源超出允许目录：{path}"])
    return path


__all__ = ["validate_source_path", "is_safe_local_path"]
