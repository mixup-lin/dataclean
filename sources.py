#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""多数据源读取与多表算子支持。

约束
----
- 每个数据源独立做路径安全校验，附加源数量上限 5（main 不计入）。
- join 前把关联键统一为字符串并做数值语义归一，避免 int / str / float 混用导致关联为空。
- 右表行数上限 20 万；右表键重复上限与关联结果膨胀倍数分别限制，避免笛卡尔积打爆内存。
"""
from __future__ import annotations

import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO, Dict, List, Optional, Tuple, Union

import pandas as pd

from ops.errors import RuleValidationError
from ops.frame_ops import (  # noqa: F401 - 兼容历史 from sources import join_frames
    MAX_EXPANSION, MAX_JOIN_ROWS, MAX_KEY_DUP, join_frames, union_frames,
)
from ops.guards import validate_source_path

LOGGER = logging.getLogger("etl")

MAX_SOURCES = 5          # 附加源上限（main 不计入）
# join 保护常量与实现已下沉到 ops.frame_ops，此处保留再导出兼容旧调用。

# ------------------------------------------------------------
# 上传落盘（Web 多数据源）
# ------------------------------------------------------------
try:
    from config import MAX_FILES, MAX_REQUEST_BYTES, MAX_UPLOAD_BYTES, UPLOAD_RETENTION_DAYS
except ImportError:  # 独立脚本导入时的兼容兜底
    MAX_FILES = 10
    MAX_REQUEST_BYTES = 210 * 1024 * 1024
    MAX_UPLOAD_BYTES = 20 * 1024 * 1024
    UPLOAD_RETENTION_DAYS = 7

class UploadLimitError(RuleValidationError):
    """上传数量或大小超限。"""


UPLOAD_DIR = Path(__file__).resolve().parent / "uploads"


def cleanup_expired_uploads(root: Optional[Path] = None, *, retention_days: int = UPLOAD_RETENTION_DAYS,
                            now: Optional[float] = None) -> int:
    """仅删除上传目录内超过留存期的普通文件，不跟随符号链接。"""
    base = Path(root) if root else UPLOAD_DIR
    if not base.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - max(0, retention_days) * 86400
    removed = 0
    for folder, dirs, names in os.walk(base, followlinks=False):
        dirs[:] = [d for d in dirs if not Path(folder, d).is_symlink()]
        for name in names:
            target = Path(folder, name)
            try:
                if target.is_symlink() or not target.is_file() or target.stat().st_mtime >= cutoff:
                    continue
                target.unlink()
                removed += 1
            except OSError as exc:
                LOGGER.warning("清理过期上传失败 %s: %s", target.name, exc)
    if removed:
        LOGGER.info("已清理 %d 个过期上传文件（保留 %d 天）", removed, retention_days)
    return removed


def save_stream_upload(filename: str, stream: BinaryIO, *, root: Optional[Path] = None,
                       allowed_formats: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """有界流式落盘；任一校验失败都会删除半成品。"""
    formats = allowed_formats or UPLOAD_FORMATS
    fmt = formats.get(Path(filename).suffix.lower(), "")
    if not fmt:
        raise RuleValidationError([f"不支持的上传类型：{filename!r}，可选 {sorted(set(formats))}"])
    base = Path(root) if root else UPLOAD_DIR
    base.mkdir(parents=True, exist_ok=True)
    name = safe_filename(filename)
    target = (base / f"{uuid.uuid4().hex[:8]}_{name}").resolve()
    if base.resolve() not in target.parents:
        raise RuleValidationError([f"非法上传路径：{filename}"])
    size = 0
    try:
        with target.open("wb") as dest:
            while True:
                chunk = stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_UPLOAD_BYTES:
                    raise UploadLimitError([
                        f"文件 {filename} 超过 {MAX_UPLOAD_BYTES // (1024 * 1024)} MB 上限"
                    ])
                dest.write(chunk)
        if not size:
            raise RuleValidationError(["上传内容为空"])
    except Exception:
        target.unlink(missing_ok=True)
        raise
    LOGGER.info("上传文件已保存: %s (%d 字节, 格式=%s)", target.name, size, fmt)
    return {"path": str(target), "format": fmt, "name": name, "size": size}
UPLOAD_FORMATS = {
    ".csv": "csv", ".tsv": "csv", ".txt": "csv",
    ".json": "json",
    ".xlsx": "excel", ".xls": "excel",
    ".db": "sqlite", ".sqlite": "sqlite", ".sqlite3": "sqlite",
}
_SAFE_NAME = re.compile(r"[^0-9A-Za-z\u4e00-\u9fa5._-]+")


def guess_format(filename: str) -> str:
    """按扩展名推断格式；未知扩展名返回空串。"""
    return UPLOAD_FORMATS.get(Path(filename).suffix.lower(), "")


def safe_filename(filename: str, default: str = "upload.csv") -> str:
    """清洗上传文件名：去掉路径分隔符与危险字符，保留中文与扩展名。"""
    name = Path(str(filename or "")).name
    name = _SAFE_NAME.sub("_", name).strip("._") or default
    if not Path(name).suffix:
        name += ".csv"
    return name[-80:]


def save_upload(
    filename: str,
    data: Union[bytes, bytearray, BinaryIO],
    *,
    root: Optional[Path] = None,
) -> Dict[str, Any]:
    """兼容字节输入；Web 适配器使用 save_stream_upload 避免全量入内存。"""
    from io import BytesIO

    if isinstance(data, (bytes, bytearray)):
        return save_stream_upload(filename, BytesIO(bytes(data)), root=root)
    return save_stream_upload(filename, data, root=root)


def build_config(source: Dict[str, Any], output_dir: str = "./output") -> Any:
    """把单个 source 描述映射为 PipelineConfig（仅读取相关字段）。"""
    from etl_pipeline import PipelineConfig

    return PipelineConfig(
        input_path=str(source.get("path", "")),
        input_format=str(source.get("format", "csv")),
        output_dir=output_dir,
        sqlite_table=str(source.get("sqlite_table", "data") or "data"),
        sqlite_query=source.get("sqlite_query"),
        excel_sheet=source.get("excel_sheet"),
        encoding=str(source.get("encoding", "utf-8") or "utf-8"),
    )


def read_source(
    source: Dict[str, Any], allowed_root: Optional[Path] = None
) -> pd.DataFrame:
    """读取单个数据源；附加表不做缺失填充，避免破坏关联键。"""
    from etl_pipeline import read_data

    from ops.columns import normalize_columns

    validate_source_path(source, allowed_root)
    frame = read_data(build_config(source))
    frame.columns = normalize_columns(list(frame.columns))
    return frame


def read_sources(
    sources: Dict[str, Any], allowed_root: Optional[Path] = None
) -> Dict[str, pd.DataFrame]:
    """读取除 main 外的全部附加数据源，返回 {别名: DataFrame}。"""
    if not isinstance(sources, dict) or not sources:
        return {}
    # main 是主源，不计入「附加数据源」上限
    additional = [alias for alias in sources if alias != "main"]
    if len(additional) > MAX_SOURCES:
        raise RuleValidationError([
            f"附加数据源数量 {len(additional)} 超过上限 {MAX_SOURCES}"
        ])
    frames: Dict[str, pd.DataFrame] = {}
    for alias, src in sources.items():
        if alias == "main":
            continue
        if not isinstance(src, dict):
            raise RuleValidationError([f"sources.{alias} 必须是对象"])
        frames[str(alias)] = read_source(src, allowed_root)
        LOGGER.info("附加数据源 %s 读取完成: %d 行", alias, len(frames[str(alias)]))
    return frames


