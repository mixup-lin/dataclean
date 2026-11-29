# -*- coding: utf-8 -*-
"""纯 DataFrame 级多表合并算子（无 I/O、无 Web/管道依赖）。

从 ``sources.py`` 下沉，切断 ``ops.builtin → sources → etl_pipeline`` 的
反向依赖环。合并的行数 / 键重复度 / 结果膨胀三重保护的实现只在本模块。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from ops.errors import RuleValidationError

MAX_JOIN_ROWS = 200_000
MAX_KEY_DUP = 10.0       # 右表单个关联键允许的最大重复次数
MAX_EXPANSION = 10.0     # 关联结果相对主表的最大膨胀倍数

_INT_FLOAT_RE = re.compile(r"^([+-]?\d+)\.0+$")


def _normalize_join_key(series: pd.Series) -> pd.Series:
    """关联键归一：去首尾空格，并把整数值 float 还原为整数字符串。"""
    text = series.astype("string").str.strip()
    return text.str.replace(_INT_FLOAT_RE, r"\1", regex=True)


def _check_keys(frame: pd.DataFrame, cols: List[str], label: str) -> None:
    missing = [c for c in cols if c not in frame.columns]
    if missing:
        raise RuleValidationError([f"{label} 关联键不存在：{missing}"])


def join_frames(
    left: pd.DataFrame,
    right: pd.DataFrame,
    *,
    how: str = "left",
    left_on: Optional[List[str]] = None,
    right_on: Optional[List[str]] = None,
    suffixes: Tuple[str, str] = ("", "_右表"),
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """执行 join 并返回统计（匹配数 / 未匹配数 / 膨胀保护）。"""
    left_keys = [str(c) for c in (left_on or [])]
    right_keys = [str(c) for c in (right_on or left_keys)]
    if not left_keys:
        raise RuleValidationError(["join 缺少 left_on"])
    if len(left_keys) != len(right_keys):
        raise RuleValidationError(["join 的 left_on 与 right_on 数量必须一致"])
    _check_keys(left, left_keys, "主表")
    _check_keys(right, right_keys, "右表")
    if len(right) > MAX_JOIN_ROWS:
        raise RuleValidationError(
            [f"右表 {len(right)} 行超过上限 {MAX_JOIN_ROWS}，请先聚合或筛选"]
        )

    left = left.copy()
    right = right.copy()
    for lk, rk in zip(left_keys, right_keys):
        left[lk] = _normalize_join_key(left[lk])
        right[rk] = _normalize_join_key(right[rk])

    try:
        dup_max = int(right.groupby(right_keys, dropna=False).size().max() or 1)
    except (ValueError, KeyError):
        dup_max = 1
    if dup_max > MAX_KEY_DUP:
        raise RuleValidationError([
            f"右表关联键最多重复 {dup_max} 次（上限 {int(MAX_KEY_DUP)}），"
            "疑似键不唯一，已中止；请先按关联键去重或聚合"
        ])

    merged = left.merge(
        right, how=how, left_on=left_keys, right_on=right_keys,
        suffixes=suffixes, indicator="_merge",
    )
    stats = {
        "how": how,
        "matched": int((merged["_merge"] == "both").sum()),
        "unmatched_left": int((merged["_merge"] == "left_only").sum()),
        "unmatched_right": int((merged["_merge"] == "right_only").sum()),
    }
    merged = merged.drop(columns=["_merge"])
    stats["rows"] = len(merged)
    stats["match_rate"] = round(
        stats["matched"] / max(len(left), 1) * 100, 2
    )
    inflated = stats["matched"] if how in ("outer", "right") else len(merged)
    if inflated > max(len(left), 1) * MAX_EXPANSION:
        raise RuleValidationError([
            f"关联匹配行膨胀到 {inflated} 行（主表 {len(left)} 行），"
            "疑似关联键不唯一，已中止"
        ])
    return merged, stats


def union_frames(
    left: pd.DataFrame, right: pd.DataFrame
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """按同名列纵向合并，避免列顺序差异导致错位。"""
    common = [c for c in left.columns if c in right.columns]
    if not common:
        raise RuleValidationError(["union 的两个表没有同名列"])
    out = pd.concat([left[common], right[common]], ignore_index=True)
    stats = {"rows": len(out), "columns": common, "dropped_columns": [
        c for c in right.columns if c not in common
    ]}
    return out, stats


__all__ = [
    "MAX_JOIN_ROWS", "MAX_KEY_DUP", "MAX_EXPANSION",
    "join_frames", "union_frames",
]
