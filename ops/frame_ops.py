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


def _temporary_name(stem: str, columns) -> str:
    """生成不与任一输入列冲突的临时列名。"""
    taken = set(columns)
    name = stem
    while name in taken:
        name = "_" + name
    return name


def _join_keys(frame: pd.DataFrame, columns: List[str], stems: List[str]) -> Tuple[pd.DataFrame, List[str]]:
    out = frame.copy()
    names = []
    for column, stem in zip(columns, stems):
        name = _temporary_name(stem, set(out.columns) | set(names))
        out[name] = _normalize_join_key(out[column])
        names.append(name)
    return out, names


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

    all_columns = set(left.columns) | set(right.columns)
    left, temp_left = _join_keys(left, left_keys, [f"__dc_key_{i}_left" for i in range(len(left_keys))])
    right, temp_right = _join_keys(right, right_keys, [f"__dc_key_{i}_right" for i in range(len(right_keys))])
    indicator = _temporary_name("__dc_merge_indicator", all_columns | set(temp_left) | set(temp_right))
    row_id = _temporary_name("__dc_left_row_id", all_columns | set(temp_left) | set(temp_right) | {indicator})
    # 空键不是可匹配的业务值；右侧空键也不能参与重复度保护。
    right = right.dropna(subset=temp_right)
    left[row_id] = range(len(left))
    valid_left = left[temp_left].notna().all(axis=1)

    try:
        dup_max = int(right.groupby(temp_right, dropna=False).size().max() or 1)
    except (ValueError, KeyError):
        dup_max = 1
    if dup_max > MAX_KEY_DUP:
        raise RuleValidationError([
            f"右表关联键最多重复 {dup_max} 次（上限 {int(MAX_KEY_DUP)}），"
            "疑似键不唯一，已中止；请先按关联键去重或聚合"
        ])

    merged = left.merge(
        right, how=how, left_on=temp_left, right_on=temp_right,
        suffixes=suffixes, indicator=indicator,
    )
    both = merged[indicator] == "both"
    matched_left = merged.loc[both, row_id].nunique()
    nonempty_left = int(valid_left.sum())
    stats = {
        "how": how,
        "matched": int(both.sum()),
        "matched_left": int(matched_left),
        "unmatched_left": nonempty_left - int(matched_left),
        "unmatched_right": int((merged[indicator] == "right_only").sum()),
    }
    merged = merged.drop(columns=[indicator, row_id, *temp_left, *temp_right])
    stats["rows"] = len(merged)
    stats["match_rate"] = round(
        min(1.0, matched_left / nonempty_left) * 100 if nonempty_left else 0.0, 2
    )
    inflated = stats["matched"] if how in ("outer", "right") else len(merged)
    if inflated > max(len(left), 1) * MAX_EXPANSION:
        raise RuleValidationError([
            f"关联匹配行膨胀到 {inflated} 行（主表 {len(left)} 行），"
            "疑似关联键不唯一，已中止"
        ])
    return merged, stats


def union_frames(
    left: pd.DataFrame, right: pd.DataFrame, *, keep: str = "strict"
) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    """纵向合并；strict 拒绝丢列，all 保留全部列并以 NA 补齐。"""
    if keep not in ("strict", "all"):
        raise RuleValidationError(["union.keep 必须是 strict / all"])
    left_only = [c for c in left.columns if c not in right.columns]
    right_only = [c for c in right.columns if c not in left.columns]
    if keep == "strict" and (left_only or right_only):
        raise RuleValidationError([
            f"union 列集合不一致：左表独有 {left_only}；右表独有 {right_only}。"
            "如确需保留全部列，请设置 keep=all"
        ])
    columns = list(left.columns) + right_only if keep == "all" else list(left.columns)
    if not columns:
        raise RuleValidationError(["union 的两个表没有同名列"])
    out = pd.concat([left.reindex(columns=columns), right.reindex(columns=columns)], ignore_index=True)
    stats = {
        "rows": len(out), "columns": columns, "keep": keep,
        "left_only_columns": left_only, "right_only_columns": right_only,
        "dropped_columns": [], "filled_columns": right_only if keep == "all" else [],
    }
    return out, stats


__all__ = [
    "MAX_JOIN_ROWS", "MAX_KEY_DUP", "MAX_EXPANSION",
    "join_frames", "union_frames",
]
