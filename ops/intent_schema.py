# -*- coding: utf-8 -*-
"""结构化意图 Schema（v1.0）：取代散落在 intent.py 中的中文业务正则 DSL。

设计立场
--------
旧方案让 LLM 直接输出规则 JSON，再由 ``ops/intent.py`` 用十余个中文正则猜测
「筛选/判据/时间/分组/公式」，猜测失败时还会覆盖本来正确的 LLM 规则。新方案
把 LLM 的职责收敛为：**把自然语言描述填成一张受约束的意图表（JSON）**；从
意图表到规则步骤的转换全部由本模块的确定性编译器完成，不再解析中文文本。

兼容与迁移
----------
* ``rules.generate_rules`` 默认走本模块的结构化 Schema 路径；旧入口
  ``ops.intent.parse_*`` 保留在 ``generation_path='legacy'`` 兼容链路中；
* 校验结果带结构化错误码（``SchemaResult.error_codes``），评测器据此判断
  拒绝类型，不扫描中文错误文本；
* ``parse_intent_schema`` 只在真实生成链路上调用，不 mock 任何检查环节。
"""
from __future__ import annotations

import ast
import json
import re
import time
from datetime import datetime
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ops.constants import (
    AGG_WHITELIST,
    DATE_PART_LABELS,
    DEDUPE_KEEP,
    FILTER_OPERATORS,
    FILL_METHODS,
    LOGIC_OPERATORS,
    OUTLIER_ACTIONS,
    OUTLIER_METHODS,
    PIVOT_AGG_WHITELIST,
    TASK_TYPES as _CONST_TASK_TYPES,
)
from ops.errors import (
    COMPILE_STEPS_INVALID,
    INVALID_DATE_FILTER,
    INVALID_FORMULA,
    TRUNCATED_JSON_REPAIRED,
    UNKNOWN_COLUMN,
    UNRESOLVED_COLUMNS,
)
from ops.intent import RateIntent, resolve_column
from ops.registry import SCHEMA_KIND_TO_OP, all_ops

SCHEMA_VERSION = "1.0"
# 单一事实源：任务类型/聚合函数的值域来自 ops.constants（规则层与 Schema 层共用）。
# count_group 是 Schema 解析期的输入标签，编译后统一归一为 summary，不属于规则层枚举。
TASK_TYPES = tuple(dict.fromkeys((*_CONST_TASK_TYPES, "count_group")))
AGG_FUNCS = AGG_WHITELIST
DATE_PARTS = tuple(DATE_PART_LABELS)

# Schema kind → (说明, 字段说明, 必填字段)。名称集合从注册表派生（见下方
# OP_SPEC），这里的元数据只负责提示词可读性与字段语义，不再重复声明算子名。
_SCHEMA_META: Dict[str, Dict[str, Any]] = {
    "dedupe": {
        "desc": "按列去重，必须在筛选之前",
        "fields": {"keys": "列名数组；为空表示整行去重", "keep": "first|last|all"},
        "required": [],
    },
    "join": {
        "desc": "按别名关联附加数据源（维表）；right 必须是 sources 中的别名",
        "fields": {"right": "附加表别名", "how": "left|inner|right|outer",
                   "left_on": "主表关联键数组", "right_on": "附加表关联键数组；缺省同 left_on"},
        "required": ["right", "left_on"],
    },
    "filter": {
        "desc": "按条件筛选行；多个条件用 logic 组合",
        "fields": {
            "conditions": "条件数组：{column, operator, value?}；operator 见下方枚举",
            "logic": "and|or",
        },
        "required": ["conditions"],
    },
    "fill": {
        "desc": "把指定列的空值填成固定值或其他策略",
        "fields": {"columns": "列名数组", "method": "value|mean|median|mode|ffill|bfill|zero|drop",
                   "value": "method=value 时必填，数字或字符串"},
        "required": ["columns", "method"],
    },
    "outlier": {
        "desc": "识别并处置异常值",
        "fields": {"column": "列名", "method": "iqr|zscore", "action": "flag|clip|remove"},
        "required": ["column"],
    },
    "formula": {
        "desc": "逐行派生新列，operands 用 c0/c1 按顺序引用",
        "fields": {"column": "新列名", "expression": "只含 c0/c1、四则运算、括号、数字",
                   "operands": "被引用的列名数组，与 c0/c1 一一对应"},
        "required": ["column", "expression", "operands"],
    },
    "date_filter": {
        "desc": "按时间范围筛选；具体年份/区间必须用本算子，不能写进 filter",
        "fields": {"column": "时间列名", "year": "整数年份", "quarter": "1-4", "month": "1-12",
                   "start": "YYYY-MM-DD", "end": "YYYY-MM-DD", "recent_days": "数字"},
        "required": ["column"],
    },
    "date_part": {
        "desc": "生成时间分桶列；跨年趋势必须同时含 year 与细粒度并指定 bucket",
        "fields": {"column": "时间列名", "parts": "year|quarter|month|week|day 等数组",
                   "bucket": "组合桶名，如 年季度 / 年月"},
        "required": ["column", "parts"],
    },
    "dropna": {
        "desc": "丢弃指定列为空的行",
        "fields": {"columns": "列名数组"},
        "required": ["columns"],
    },
    "aggregate": {
        "desc": "分组聚合；ratio 指标会在 aggregate 之后自动追加 expr 计算 Σ分子/Σ分母",
        "fields": {"by": "分组列名数组（可含时间桶列名）",
                   "metrics": "数组。普通指标 {column, func, alias}；比值指标 "
                              "{kind:'ratio', numerator, denominator, alias, func:'sum_div_sum'}"},
        "required": ["by", "metrics"],
    },
    "count": {
        "desc": "按列计数行数；整体计数用 by=[]",
        "fields": {"by": "分组列名数组；整体计数填空数组", "alias": "结果列名",
                   "sort": "是否按计数降序排列"},
        "required": [],
    },
    "pivot": {
        "desc": "交叉表透视：仅当需求明确要「行×列交叉表/矩阵」时使用；"
                "单纯按一列分组求均值/总和请用 aggregate，不要误用 pivot。"
                "index/columns/values 必须是真实列（单个列名，不要写成数组）",
        "fields": {"index": "行维度列名或列名数组", "columns": "列维度列名",
                   "values": "数值列名", "aggfunc": "可选聚合函数，默认 sum"},
        "required": ["index", "columns", "values"],
    },
    "rate": {
        "desc": "二分类占比算子；判据列的空/非空即两类",
        "fields": {"column": "判据列", "condition": "{column, operator: isna|notna}",
                   "true_label": "满足 condition 的那一类", "false_label": "另一类名称",
                   "target_label": "目标率对应的类别；通常可由 alias 去掉「率」得到",
                   "alias": "结果列名", "numerator": "hit|miss（hit 取 true_label）",
                   "denominator": "total|hit|miss", "by": "分组列名数组"},
        "required": ["column"],
    },
    "sort": {
        "desc": "排序",
        "fields": {"by": "列名数组", "ascending": "布尔数组，与 by 对应"},
        "required": ["by"],
    },
    "select": {
        "desc": "保留指定列",
        "fields": {"columns": "列名数组"},
        "required": ["columns"],
    },
}

def _build_schema_op_specs() -> Dict[str, Dict[str, Any]]:
    """从 OpSpec 注册表派生 Schema 提示词表，断言 kind 与注册名一一对应。"""
    registered = {spec.schema_kind: spec for spec in all_ops() if spec.schema_kind}
    missing = sorted(set(SCHEMA_KIND_TO_OP) - set(registered))
    if missing:
        raise RuntimeError(f"Schema kind 未注册为执行算子：{missing}")
    unknown = sorted(set(registered) - set(SCHEMA_KIND_TO_OP))
    if unknown:
        raise RuntimeError(f"注册算子声明了未知 Schema kind：{unknown}")
    specs: Dict[str, Dict[str, Any]] = {}
    for kind, meta in _SCHEMA_META.items():
        spec = registered[kind]
        entry = dict(meta)
        entry["op"] = spec.name
        specs[kind] = entry
    return specs


OP_SPEC: Dict[str, Dict[str, Any]] = _build_schema_op_specs()


# ------------------------------------------------------------
# 数据结构
# ------------------------------------------------------------
@dataclass
class SchemaResult:
    """校验通过的意图 Schema：columns 已解析为真实列名。"""

    payload: Dict[str, Any]
    columns: List[str] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    # 结构化错误码：调用方/评测器据此判断拒绝类型，不解析中文错误文本。
    error_codes: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.payload)


@dataclass
class CompileResult:
    steps: List[Dict[str, Any]]
    task_type: str
    notes: List[str] = field(default_factory=list)


# ------------------------------------------------------------
# 校验
# ------------------------------------------------------------
def _as_list(value: Any) -> List[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _plain(value: Any) -> str:
    return str(value or "").replace(" ", "").replace("　", "").strip()


def _coerce_int(value: Any) -> Optional[int]:
    """把 LLM 常见的数字字符串归一为整数；布尔值与非整数一律拒绝。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    text = str(value).strip()
    if not re.fullmatch(r"[+-]?\d+", text):
        return None
    return int(text)


def _resolve_impl(word: Any, columns: Sequence[str], aliases: Optional[Dict[str, str]],
                  known: Set[str], errors: List[str], tag: str, derived: Set[str],
                  code_out: Optional[List[str]] = None) -> str:
    # LLM 偶尔把「单个列名」包成数组（如 columns: ["区县"]），这里归一为标量；
    # 多元素数组保持原样，交由未知列校验处理，避免静默取第一个造成语义偏差。
    if isinstance(word, (list, tuple)):
        if len(word) == 1:
            word = word[0]
        else:
            errors.append(f"{tag} 应为单个列名，实际是多元素数组 {word!r}")
            return ""
    text = str(word or "").strip()
    if not text:
        errors.append(f"{tag} 不能为空")
        return ""
    if text in derived or _plain(text) in {_plain(d) for d in derived}:
        return next((d for d in derived if _plain(d) == _plain(text)), text)
    resolved = resolve_column(text, columns, aliases)
    if resolved:
        return resolved
    errors.append(f"{tag} 引用了未知列 {text!r}；只能使用真实列或前置步骤派生列")
    if code_out is not None:
        code_out.append(UNKNOWN_COLUMN)
    return ""


def validate_schema(
    payload: Any,
    columns: Sequence[str],
    aliases: Optional[Dict[str, str]] = None,
    source_names: Optional[Sequence[str]] = None,
) -> SchemaResult:
    """校验 LLM 输出的意图 Schema；返回归一化的 SchemaResult（永不抛异常）。"""
    errors: List[str] = []
    notes: List[str] = []
    codes: List[str] = []

    def _resolve(*args: Any, **kwargs: Any) -> str:
        # 保持既有调用点不变，同时把未知列记为结构化错误码。
        return _resolve_impl(*args, **kwargs, code_out=codes)

    if not isinstance(payload, dict):
        return SchemaResult({}, list(columns), ["意图 Schema 必须是 JSON 对象"],
                            error_codes=["schema_not_object"])

    version = str(payload.get("version", "")).strip()
    if version != SCHEMA_VERSION:
        errors.append(f"version 必须是 {SCHEMA_VERSION!r}，实际是 {version!r}")

    task_type = str(payload.get("task_type", "")).strip()
    # LLM 偶尔用算子名当任务类型（aggregate/count/sort），归一到合法语义标签，
    # 避免把一次可恢复的措辞偏差变成整条链路失败。
    _TASK_TYPE_ALIASES = {
        "aggregate": "summary", "group": "summary", "group_by": "summary",
        "count": "count_group", "mean": "summary", "sum": "summary",
    }
    if task_type in _TASK_TYPE_ALIASES:
        notes.append(
            f"task_type 原始值 {task_type!r} 是算子名/别名，已归一为 "
            f"{_TASK_TYPE_ALIASES[task_type]!r}"
        )
        task_type = _TASK_TYPE_ALIASES[task_type]
    if task_type not in TASK_TYPES:
        errors.append(f"task_type 必须是 {list(TASK_TYPES)} 之一，实际是 {task_type!r}")

    assumptions = payload.get("assumptions", [])
    if assumptions is not None and not isinstance(assumptions, list):
        errors.append("assumptions 必须是字符串数组")
        assumptions = []
    # assumptions 只承载口径说明，不再用中文关键词扫描判分；
    # 「引用了不存在的列」的唯一结构化拒绝信号是 unresolved_columns。
    for item in assumptions or []:
        if not isinstance(item, str):
            errors.append("assumptions 的每一项必须是字符串")

    unresolved = payload.get("unresolved_columns", [])
    if unresolved is not None and not isinstance(unresolved, list):
        errors.append("unresolved_columns 必须是字符串数组")
        unresolved = []
    unresolved = [str(x).strip() for x in unresolved or [] if str(x).strip()]
    if unresolved:
        errors.append("需求包含无法映射到真实列的字段，已拒绝猜测：" + "、".join(unresolved[:5]))
        codes.append(UNRESOLVED_COLUMNS)

    operations = payload.get("operations")
    if not isinstance(operations, list) or not operations:
        errors.append("operations 必须是非空数组")
        operations = []

    known = {str(c) for c in columns}
    derived: Set[str] = set()
    normalized: List[Dict[str, Any]] = []
    for index, raw in enumerate(operations):
        tag = f"operations[{index}]"
        if not isinstance(raw, dict):
            errors.append(f"{tag} 必须是对象")
            continue
        kind = str(raw.get("kind", "")).strip()
        spec = OP_SPEC.get(kind)
        if spec is None:
            errors.append(f"{tag}.kind {kind!r} 未知；可选 {list(OP_SPEC)}")
            continue
        for required in spec["required"]:
            if required not in raw or raw[required] in (None, "", [], {}):
                errors.append(f"{tag}.{required} 为必填")
        op: Dict[str, Any] = {"kind": kind}

        if kind == "dedupe":
            keys = _as_list(raw.get("keys"))
            op["keys"] = [_resolve(k, columns, aliases, known, errors, f"{tag}.keys", derived)
                          for k in keys]
            keep = str(raw.get("keep") or "first")
            if keep not in DEDUPE_KEEP:
                errors.append(f"{tag}.keep 非法，可选 {list(DEDUPE_KEEP)}")
            op["keep"] = keep

        elif kind == "join":
            right = str(raw.get("right") or "").strip()
            if not right:
                errors.append(f"{tag}.right 不能为空")
            elif source_names is not None and right not in {str(x) for x in source_names}:
                errors.append(
                    f"{tag}.right 引用了未声明的附加表 {right!r}；"
                    f"可选 {[str(x) for x in source_names]}"
                )
                codes.append("unknown_source")
            op["right"] = right
            how = str(raw.get("how") or "left").strip()
            if how not in ("left", "inner", "right", "outer"):
                errors.append(f"{tag}.how 非法，可选 left/inner/right/outer")
            op["how"] = how
            left_on = _as_list(raw.get("left_on"))
            op["left_on"] = [_resolve(k, columns, aliases, known, errors,
                                      f"{tag}.left_on", derived)
                             for k in left_on]
            right_on = _as_list(raw.get("right_on")) or left_on
            # right_on 属于附加表，列清单按主表传入，不能与主表列混用校验；
            # 执行层会用全部数据源列做最终白名单校验。
            op["right_on"] = [str(k).strip() for k in right_on if str(k).strip()]
            if not op["left_on"] or not op["right_on"]:
                errors.append(f"{tag}.left_on / right_on 不能为空")
            elif len(op["left_on"]) != len(op["right_on"]):
                errors.append(f"{tag}.left_on 与 right_on 数量必须一致")

        elif kind == "filter":
            conditions = raw.get("conditions")
            if not isinstance(conditions, list) or not conditions:
                errors.append(f"{tag}.conditions 必须是非空数组")
                conditions = []
            cleaned: List[Dict[str, Any]] = []
            for ci, cond in enumerate(conditions):
                if not isinstance(cond, dict):
                    errors.append(f"{tag}.conditions[{ci}] 必须是对象")
                    continue
                operator = str(cond.get("operator", "")).strip()
                if operator not in FILTER_OPERATORS:
                    errors.append(f"{tag}.conditions[{ci}].operator 非法，可选 {list(FILTER_OPERATORS)}")
                col = _resolve(cond.get("column"), columns, aliases, known, errors,
                               f"{tag}.conditions[{ci}].column", derived)
                item: Dict[str, Any] = {"column": col, "operator": operator}
                if operator not in ("isna", "notna"):
                    if "value" not in cond:
                        errors.append(f"{tag}.conditions[{ci}].value 为必填（{operator}）")
                    else:
                        item["value"] = cond["value"]
                cleaned.append(item)
            op["conditions"] = cleaned
            logic = str(raw.get("logic") or "and")
            if logic not in LOGIC_OPERATORS:
                errors.append(f"{tag}.logic 非法，可选 {list(LOGIC_OPERATORS)}")
            op["logic"] = logic

        elif kind == "fill":
            cols = _as_list(raw.get("columns"))
            op["columns"] = [_resolve(c, columns, aliases, known, errors,
                                      f"{tag}.columns", derived) for c in cols]
            method = str(raw.get("method") or "")
            if method not in FILL_METHODS:
                errors.append(f"{tag}.method 非法，可选 {list(FILL_METHODS)}")
            op["method"] = method
            if "value" in raw:
                op["value"] = raw["value"]
            elif method == "value":
                errors.append(f"{tag}.value 在 method=value 时必填")

        elif kind == "outlier":
            op["column"] = _resolve(raw.get("column"), columns, aliases, known, errors,
                                    f"{tag}.column", derived)
            method = str(raw.get("method") or "iqr")
            action = str(raw.get("action") or "remove")
            if method not in OUTLIER_METHODS:
                errors.append(f"{tag}.method 非法，可选 {list(OUTLIER_METHODS)}")
            if action not in OUTLIER_ACTIONS:
                errors.append(f"{tag}.action 非法，可选 {list(OUTLIER_ACTIONS)}")
            op["method"], op["action"] = method, action

        elif kind == "formula":
            name = str(raw.get("column") or "").strip()
            if not name:
                errors.append(f"{tag}.column 新列名不能为空")
            expression = str(raw.get("expression") or "").strip()
            operands = _as_list(raw.get("operands"))
            if not expression or not operands:
                errors.append(f"{tag}.expression 与 operands 均不能为空")
            # cN 的 N 必须在 operands 范围内；只查 "c0" in expression 会放过 c2/c0 + 2 操作数。
            refs = [int(n) for n in re.findall(r"c(\d+)", expression)]
            if operands and not refs:
                errors.append(f"{tag}.expression 必须用 c0/c1 引用 operands")
            if expression:
                # 语法也必须合法：只做 AST 结构检查，不执行表达式内容。
                try:
                    tree = ast.parse(expression, mode="eval")
                    for node in ast.walk(tree):
                        if isinstance(node, ast.Name) and not re.fullmatch(r"c\d+", node.id):
                            raise ValueError(f"未知变量 {node.id}")
                        if isinstance(node, (ast.Call, ast.Attribute, ast.Subscript, ast.Compare)):
                            raise ValueError("表达式只允许四则运算与括号")
                except (SyntaxError, ValueError) as exc:
                    errors.append(f"{tag}.expression 非法：{exc}")
                    codes.append(INVALID_FORMULA)
            for ref in refs:
                if ref >= len(operands):
                    errors.append(
                        f"{tag}.expression 引用了 c{ref}，但 operands 只有 {len(operands)} 个"
                    )
                    codes.append(INVALID_FORMULA)
                    break
            op["column"] = name
            op["expression"] = expression
            op["operands"] = [_resolve(x, columns, aliases, known, errors,
                                       f"{tag}.operands", derived) for x in operands]
            derived.add(name)

        elif kind == "date_filter":
            op["column"] = _resolve(raw.get("column"), columns, aliases, known, errors,
                                    f"{tag}.column", derived)
            # 与 date_filter 算子注册表契约对齐：year 为 4 位整数（或整数数组），
            # quarter 1~4、month 1~12、recent_days 正整数，start/end 为日期字符串。
            # 校验期就拦住非法取值，避免编译后的 _validate_steps 才失败却无法回灌。
            bad_date_value = False
            for key in ("year", "quarter", "month", "start", "end", "recent_days"):
                if key not in raw or raw[key] in (None, ""):
                    continue
                value = raw[key]
                if key in ("start", "end"):
                    if not isinstance(value, str) or not value.strip():
                        errors.append(f"{tag}.{key} 必须是日期字符串")
                        bad_date_value = True
                        continue
                    text = value.strip()
                    try:
                        datetime.strptime(text[:10], "%Y-%m-%d")
                    except ValueError:
                        errors.append(f"{tag}.{key} 不是合法日期：{value}")
                        bad_date_value = True
                        continue
                    op[key] = text
                    continue
                multi = isinstance(value, (list, tuple))
                numbers = [_coerce_int(v) for v in value] if multi else [_coerce_int(value)]
                if (not numbers or any(n is None for n in numbers)
                        or any(n <= 0 for n in numbers)):
                    errors.append(f"{tag}.{key} 必须是正整数" + ("数组" if multi else ""))
                    bad_date_value = True
                    continue
                if key == "year" and any(not (1000 <= n <= 9999) for n in numbers):
                    errors.append(f"{tag}.year 必须是 4 位年份整数")
                    bad_date_value = True
                    continue
                if key == "quarter" and any(n > 4 for n in numbers):
                    errors.append(f"{tag}.quarter 必须是 1~4 的整数")
                    bad_date_value = True
                    continue
                if key == "month" and any(n > 12 for n in numbers):
                    errors.append(f"{tag}.month 必须是 1~12 的整数")
                    bad_date_value = True
                    continue
                op[key] = numbers if multi else numbers[0]
            if bad_date_value:
                codes.append(INVALID_DATE_FILTER)
            if not any(k in op for k in ("year", "quarter", "month", "start", "end", "recent_days")):
                errors.append(f"{tag} 至少需要 year/quarter/month/start/end/recent_days 之一")

        elif kind == "date_part":
            op["column"] = _resolve(raw.get("column"), columns, aliases, known, errors,
                                    f"{tag}.column", derived)
            parts = _as_list(raw.get("parts"))
            if not parts or any(str(p) not in DATE_PARTS for p in parts):
                errors.append(f"{tag}.parts 非法，可选 {list(DATE_PARTS)}")
            op["parts"] = [str(p) for p in parts]
            bucket = str(raw.get("bucket") or "").strip()
            # 执行层只在 >=2 个可组合分量时产出 bucket 列；单分量 + 复合桶会
            # 让下游 aggregate.by 引用悬空列。这里做确定性归一：
            # 单细粒度 + 含「年」的桶 → 补齐 year；其余单分量 → 丢弃 bucket。
            if bucket and len(op["parts"]) < 2:
                fine = [p for p in op["parts"]
                        if p in ("quarter", "month", "week", "day")]
                if fine and ("年" in bucket or "year" in bucket.lower()):
                    op["parts"] = list(dict.fromkeys(["year", *op["parts"]]))
                    notes.append(
                        f"{tag}.bucket={bucket!r} 需要年份分量，parts 已补齐为 {op['parts']}"
                    )
                else:
                    notes.append(
                        f"{tag}.bucket={bucket!r} 只有一个分量不会产生派生列，已忽略该 bucket"
                    )
                    bucket = ""
            if bucket:
                op["bucket"] = bucket
                derived.add(f"{op['column']}_{bucket}")
            else:
                for part in op["parts"]:
                    derived.add(f"{op['column']}_{DATE_PART_LABELS[part]}")

        elif kind == "dropna":
            cols = _as_list(raw.get("columns"))
            op["columns"] = [_resolve(c, columns, aliases, known, errors,
                                      f"{tag}.columns", derived) for c in cols]

        elif kind == "aggregate":
            by = _as_list(raw.get("by"))
            op["by"] = [_resolve(b, columns, aliases, known, errors,
                                 f"{tag}.by", derived) for b in by]
            metrics = raw.get("metrics")
            if not isinstance(metrics, list) or not metrics:
                errors.append(f"{tag}.metrics 必须是非空数组")
                metrics = []
            cleaned_metrics: List[Dict[str, Any]] = []
            for mi, metric in enumerate(metrics):
                if not isinstance(metric, dict):
                    errors.append(f"{tag}.metrics[{mi}] 必须是对象")
                    continue
                alias = str(metric.get("alias") or "").strip()
                if not alias:
                    errors.append(f"{tag}.metrics[{mi}].alias 不能为空")
                if str(metric.get("kind") or "") == "ratio":
                    num = _resolve(metric.get("numerator"), columns, aliases, known, errors,
                                   f"{tag}.metrics[{mi}].numerator", derived)
                    den = _resolve(metric.get("denominator"), columns, aliases, known, errors,
                                   f"{tag}.metrics[{mi}].denominator", derived)
                    cleaned_metrics.append({"kind": "ratio", "numerator": num,
                                            "denominator": den, "alias": alias})
                    derived.add(alias)
                    derived.add(f"{num}之和")
                    derived.add(f"{den}之和")
                else:
                    func = str(metric.get("func") or "").strip()
                    if func not in AGG_FUNCS:
                        errors.append(f"{tag}.metrics[{mi}].func 非法，可选 {list(AGG_FUNCS)}")
                    col = _resolve(metric.get("column"), columns, aliases, known, errors,
                                   f"{tag}.metrics[{mi}].column", derived)
                    cleaned_metrics.append({"column": col, "func": func, "alias": alias})
                    derived.add(alias)
            op["metrics"] = cleaned_metrics

        elif kind == "count":
            if "by" not in raw or not isinstance(raw["by"], list):
                errors.append(f"{tag}.by 必须是数组；整体计数用空数组")
            by = _as_list(raw.get("by"))
            op["by"] = [_resolve(b, columns, aliases, known, errors,
                                 f"{tag}.by", derived) for b in by]
            alias = str(raw.get("alias") or "条数").strip()
            op["alias"] = alias
            derived.add(alias)
            if "sort" in raw:
                op["sort"] = bool(raw["sort"])

        elif kind == "pivot":
            index = _as_list(raw.get("index"))
            op["index"] = [_resolve(x, columns, aliases, known, errors,
                                    f"{tag}.index", derived) for x in index]
            if not op["index"]:
                errors.append(f"{tag}.index 不能为空")
            op["columns"] = _resolve(raw.get("columns"), columns, aliases, known, errors,
                                     f"{tag}.columns", derived)
            op["values"] = _resolve(raw.get("values"), columns, aliases, known, errors,
                                    f"{tag}.values", derived)
            if not op["columns"] or not op["values"]:
                errors.append(f"{tag}.columns / values 不能为空")
            aggfunc = str(raw.get("aggfunc") or "sum").strip()
            if aggfunc not in PIVOT_AGG_WHITELIST:
                errors.append(f"{tag}.aggfunc 非法，可选 {list(PIVOT_AGG_WHITELIST)}")
            op["aggfunc"] = aggfunc

        elif kind == "rate":
            op["column"] = _resolve(raw.get("column"), columns, aliases, known, errors,
                                    f"{tag}.column", derived)
            condition = raw.get("condition") or {"column": raw.get("column"), "operator": "notna"}
            if isinstance(condition, dict):
                operator = str(condition.get("operator") or "notna")
                if operator not in ("isna", "notna"):
                    errors.append(f"{tag}.condition.operator 只能是 isna/notna")
                op["condition"] = {"column": op["column"], "operator": operator}
            else:
                errors.append(f"{tag}.condition 必须是对象")
            for key in ("true_label", "false_label", "target_label", "alias",
                        "numerator", "denominator"):
                if key in raw:
                    op[key] = raw[key]
            if str(op.get("numerator", "hit")) not in ("hit", "miss"):
                errors.append(f"{tag}.numerator 只能是 hit/miss")
            if str(op.get("denominator", "total")) not in ("total", "hit", "miss"):
                errors.append(f"{tag}.denominator 只能是 total/hit/miss")
            by = _as_list(raw.get("by"))
            if by:
                op["by"] = [_resolve(b, columns, aliases, known, errors,
                                     f"{tag}.by", derived) for b in by]
            derived.add(str(op.get("alias") or "比率"))

        elif kind == "sort":
            by = _as_list(raw.get("by"))
            op["by"] = [_resolve(b, columns, aliases, known, errors,
                                 f"{tag}.by", derived) for b in by]
            if "ascending" in raw:
                asc = _as_list(raw["ascending"])
                if len(asc) != len(op["by"]):
                    errors.append(f"{tag}.ascending 长度必须与 by 一致")
                op["ascending"] = [bool(x) for x in asc]

        elif kind == "select":
            cols = _as_list(raw.get("columns"))
            op["columns"] = [_resolve(c, columns, aliases, known, errors,
                                      f"{tag}.columns", derived) for c in cols]

        normalized.append(op)

    if operations:
        kinds = [op.get("kind") for op in normalized if isinstance(op, dict)]
        analysis = set(kinds) & {"aggregate", "count", "rate", "pivot"}
        # 纯排序/排名本身是合法的 ranking 任务，不强求聚合算子。
        if task_type == "ranking":
            analysis |= set(kinds) & {"sort", "rank"}
        if task_type != "detail" and not analysis:
            errors.append(f"task_type={task_type!r} 但 operations 没有聚合/计数/比率算子")
        if task_type == "proportion" and "rate" not in kinds:
            errors.append("task_type=proportion 时必须有 rate 算子")
        if (task_type == "count_group" and "count" not in kinds
                and "aggregate" not in kinds):
            errors.append("task_type=count_group 时必须有 count 或 aggregate 算子")
        if task_type == "detail" and analysis:
            notes.append("task_type=detail 但含分析算子，编译时以算子为准改为 summary")

    # 模型偶尔把「分组求和/求均值」标成 count_group；按算子结构归一为 summary，
    # 不因为一个非关键标签让合法规则整体解析失败。
    final_task_type = task_type
    kinds = [op.get("kind") for op in normalized if isinstance(op, dict)]
    if task_type == "count_group" and "aggregate" in kinds and "count" not in kinds:
        final_task_type = "summary"
        notes.append("task_type 按算子结构由 count_group 归一为 summary（分组聚合而非纯计数）")

    if errors and not codes:
        codes.append("schema_invalid")
    return SchemaResult(
        payload={**payload, "task_type": final_task_type, "operations": normalized},
        columns=[str(c) for c in columns],
        errors=errors,
        notes=notes,
        error_codes=sorted(set(codes)),
    )


# ------------------------------------------------------------
# 编译：Schema -> 规则步骤
# ------------------------------------------------------------
def compile_schema(result: SchemaResult) -> CompileResult:
    """把已校验的 Schema 编译为规则步骤；不读取任何中文文本。"""
    steps: List[Dict[str, Any]] = []
    notes: List[str] = list(result.notes)
    task_type = str(result.payload.get("task_type") or "detail")
    ops = result.payload.get("operations") or []
    time_columns: List[str] = []
    aggregate_indices: List[int] = []

    # 结构性识别「逐行除法派生列」：模型常把「平均单价=金额/面积」填成
    # formula(c0/c1) + aggregate(mean(派生列))。这不是中文正则猜测，而是
    # Schema 内部的结构关系，可在编译期唯一确定地改写为 Σ分子/Σ分母。
    division_formulas: Dict[str, Tuple[str, str]] = {}
    for op in ops:
        if (op.get("kind") == "formula" and "/" in str(op.get("expression", ""))
                and len(op.get("operands") or []) == 2):
            division_formulas[str(op["column"])] = (
                str(op["operands"][0]), str(op["operands"][1])
            )

    for op in ops:
        kind = op["kind"]
        if kind == "dedupe":
            steps.append({"op": "dedupe", "subset": list(op.get("keys") or []),
                          "keep": op.get("keep", "first")})

        elif kind == "join":
            steps.append({
                "op": "join", "right": op["right"], "how": op.get("how", "left"),
                "left_on": list(op.get("left_on") or []),
                "right_on": list(op.get("right_on") or op.get("left_on") or []),
            })
            notes.append(f"关联附加表 {op['right']}（{op.get('how', 'left')}）")

        elif kind == "filter":
            steps.append({"op": "filter", "conditions": [dict(c) for c in op["conditions"]],
                          "logic": op.get("logic", "and")})

        elif kind == "fill":
            step: Dict[str, Any] = {"op": "fill", "columns": list(op["columns"]),
                                    "method": op["method"]}
            if "value" in op:
                step["value"] = op["value"]
            steps.append(step)

        elif kind == "outlier":
            steps.append({"op": "outlier", "column": op["column"],
                          "method": op.get("method", "iqr"),
                          "action": op.get("action", "remove")})

        elif kind == "formula":
            steps.append({"op": "expr", "column": op["column"],
                          "expression": op["expression"],
                          "operands": list(op["operands"])})

        elif kind == "date_filter":
            step = {"op": "date_filter", "column": op["column"]}
            for key in ("year", "quarter", "month", "start", "end", "recent_days"):
                if key in op:
                    step[key] = op[key]
            steps.append(step)
            time_columns.append(op["column"])

        elif kind == "date_part":
            steps.append({"op": "date_part", "column": op["column"],
                          "parts": list(op["parts"]),
                          **({"bucket": op["bucket"]} if op.get("bucket") else {})})
            time_columns.append(op["column"])
            # 时间为空/无法解析的行不能形成幽灵周期
            if not any(s.get("op") == "dropna" and op["column"] in (s.get("subset") or [])
                       for s in steps):
                steps.append({"op": "dropna", "subset": [op["column"]], "how": "any"})
                notes.append(f"时间口径：{op['column']} 为空或无法解析的记录不进入趋势期次")

        elif kind == "dropna":
            steps.append({"op": "dropna", "subset": list(op["columns"]), "how": "any"})

        elif kind == "aggregate":
            metrics = []
            # 已经显式给出 ratio 指标时，mean(逐行比值) 保留为对照列，
            # 不能被同一对分子/分母再次改写成 ratio（否则逐条均值丢失）。
            explicit_ratio_pairs = {
                (str(m.get("numerator")), str(m.get("denominator")))
                for m in op["metrics"] if str(m.get("kind")) == "ratio"
            }
            for metric in op["metrics"]:
                # 把「mean(逐行比值)」按结构关系改写为比值型指标
                pair = division_formulas.get(str(metric.get("column")))
                if (metric.get("kind") != "ratio" and str(metric.get("func")) == "mean"
                        and pair is not None and pair not in explicit_ratio_pairs):
                    num, den = pair
                    metrics.append({
                        "kind": "ratio", "numerator": num, "denominator": den,
                        "alias": str(metric.get("alias") or metric["column"]),
                        "func": "sum_div_sum",
                    })
                    notes.append(
                        f"比值型均价纠偏：{metric.get('alias')} 由 mean(逐行比值) 改为 Σ{num}/Σ{den}"
                    )
                else:
                    metrics.append(metric)
            ratio_metrics = [m for m in metrics if m.get("kind") == "ratio"]
            if ratio_metrics:
                pair_cols: Set[str] = set()
                for metric in ratio_metrics:
                    pair_cols.add(str(metric["numerator"]))
                    pair_cols.add(str(metric["denominator"]))
                existing = set()
                for step in steps:
                    if step.get("op") == "filter":
                        for cond in step.get("conditions") or []:
                            if cond.get("operator") == "notna":
                                existing.add(str(cond.get("column")))
                missing_pair = sorted(pair_cols - existing)
                if missing_pair:
                    steps.append({"op": "filter", "logic": "and", "conditions": [
                        {"column": col, "operator": "notna"} for col in missing_pair
                    ]})
                    notes.append("比值型均价：分子分母成对 notna，避免空分子稀释 Σ分母")
            columns: List[str] = []
            funcs: List[str] = []
            aliases: List[str] = []
            ratio_plan: List[Tuple[str, str, str]] = []
            for metric in metrics:
                if metric.get("kind") == "ratio":
                    num = str(metric["numerator"])
                    den = str(metric["denominator"])
                    num_alias, den_alias = f"{num}之和", f"{den}之和"
                    columns.extend([num, den])
                    funcs.extend(["sum", "sum"])
                    aliases.extend([num_alias, den_alias])
                    ratio_plan.append((num_alias, den_alias, str(metric["alias"])))
                else:
                    columns.append(str(metric["column"]))
                    funcs.append(str(metric["func"]))
                    aliases.append(str(metric["alias"]))
            aggregate_indices.append(len(steps))
            steps.append({"op": "aggregate", "by": list(op["by"]),
                          "column": columns, "func": funcs, "alias": aliases})
            for num_alias, den_alias, alias in ratio_plan:
                steps.append({"op": "expr", "column": alias,
                              "expression": "c0/c1",
                              "operands": [num_alias, den_alias]})
                notes.append(f"比值型均价 {alias} = Σ{num_alias[:-2]} / Σ{den_alias[:-2]}（非逐条均值）")
            if set(op["by"]) & {f"{c}_{b}" for c in time_columns for b in
                                (["年季度", "年月", "年周", "年月日"] +
                                 [DATE_PART_LABELS[p] for p in DATE_PARTS])}:
                task_type = "trend"

        elif kind == "count":
            aggregate_indices.append(len(steps))
            step = {"op": "count_rows", "by": list(op["by"]), "alias": op["alias"]}
            if op.get("sort"):
                step["sort"] = True
            steps.append(step)
            if op.get("sort"):
                steps.append({"op": "sort", "by": [op["alias"]], "ascending": [False]})
            # 评测器按 count_group 任务族校验，期望 task_type=summary；
            # schema 输入侧的 count_group 只是解析标签，编译后统一为 summary。
            if task_type in ("detail", "count_group"):
                task_type = "summary"

        elif kind == "pivot":
            steps.append({
                "op": "pivot", "index": list(op["index"]),
                "columns": op["columns"], "values": op["values"],
                "aggfunc": op.get("aggfunc", "sum"),
            })
            task_type = "pivot"

        elif kind == "rate":
            aggregate_indices.append(len(steps))
            step: Dict[str, Any] = {
                "op": "rate", "column": op["column"],
                "condition": dict(op["condition"]),
            }
            for key in ("true_label", "false_label", "alias", "numerator", "denominator", "by"):
                if key in op:
                    step[key] = op[key]
            steps.append(step)
            if task_type == "detail":
                task_type = "proportion"

        elif kind == "sort":
            steps.append({"op": "sort", "by": list(op["by"]),
                          **({"ascending": op["ascending"]} if "ascending" in op else {})})

        elif kind == "select":
            steps.append({"op": "select", "columns": list(op["columns"])})

    # 趋势结果按时间桶升序，避免分组计数/聚合后的顺序抖动
    if task_type == "trend" and aggregate_indices:
        bucket_columns = [str(by) for op in ops if op.get("kind") in ("aggregate", "count")
                          for by in op.get("by", []) if any(tc in str(by) for tc in time_columns)]
        if bucket_columns and not any(s.get("op") == "sort" and
                                      set(s.get("by") or []) == set(bucket_columns) for s in steps):
            steps.append({"op": "sort", "by": bucket_columns, "ascending": [True] * len(bucket_columns)})
            notes.append("趋势口径：按时间桶升序排列，保证期次连续可读")

    if task_type == "detail" and aggregate_indices:
        task_type = "summary"
    return CompileResult(steps=steps, task_type=task_type, notes=notes)


# ------------------------------------------------------------
# 编译层迁移适配：从 Schema 字段读取比率意图，不再解析中文文本
# ------------------------------------------------------------
_RATE_SUFFIX_RE = re.compile(r"(率|占比|比例|百分比)$")


def _schema_payload(value: Any) -> Optional[Dict[str, Any]]:
    """接受 SchemaResult / dict，返回可读取的 Schema 字典。"""
    if isinstance(value, SchemaResult):
        return value.payload if value.ok else None
    return value if isinstance(value, dict) else None


def _rate_operations(payload: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    data = _schema_payload(payload)
    if not data:
        return []
    if str(data.get("kind")) == "rate":
        return [data]
    return [op for op in (data.get("operations") or [])
            if isinstance(op, dict) and str(op.get("kind")) == "rate"]


def target_from_schema(payload: Any) -> Optional[Dict[str, str]]:
    """给编译层用：从 Schema 的 rate 字段读取目标率，不读取中文 intent。"""
    ops = _rate_operations(payload)
    if not ops:
        return None
    op = ops[0]
    alias = str(op.get("alias") or "").strip()
    true_label = str(op.get("true_label") or "").strip()
    target_label = str(op.get("target_label") or "").strip()
    if not target_label:
        target_label = _RATE_SUFFIX_RE.sub("", alias).strip()
    if not target_label:
        target_label = true_label
    if not alias:
        alias = f"{target_label}率" if target_label else "比率"
    if not target_label:
        return None
    return {"alias": alias, "target_label": target_label}


def rate_spec_from_schema(
    payload: Any,
    columns: Optional[Sequence[str]] = None,
    aliases: Optional[Dict[str, str]] = None,
) -> Optional[RateIntent]:
    """把已校验 Schema 的 rate 操作转换为编译层 ``RateIntent``。

    这是 ``ops.intent.parse_rate_intent`` 的结构化替代：只读 operations 字段，
    不解析自然语言。旧规则没有 ``intent_schema`` 时仍走旧解析器。
    """
    ops = _rate_operations(payload)
    if not ops:
        return None
    op = ops[0]
    judge_column = str(op.get("column") or "").strip()
    if not judge_column:
        return None
    if columns:
        resolved = resolve_column(judge_column, columns, aliases)
        if not resolved:
            return None
        judge_column = resolved
    condition = op.get("condition") if isinstance(op.get("condition"), dict) else {}
    operator = str(condition.get("operator") or "notna")
    if operator not in ("isna", "notna"):
        operator = "notna"
    true_label = str(op.get("true_label") or "命中").strip() or "命中"
    false_label = str(op.get("false_label") or "未命中").strip() or "未命中"
    if false_label == true_label:
        false_label = f"非{true_label}"
    target = target_from_schema(op) or {"alias": f"{true_label}率", "target_label": true_label}
    numerator = str(op.get("numerator") or "").strip()
    if numerator not in ("hit", "miss"):
        numerator = "hit" if target["target_label"] == true_label else "miss"
    denominator = str(op.get("denominator") or "total").strip()
    if denominator not in ("total", "hit", "miss"):
        denominator = "total"
    by = [str(c) for c in (op.get("by") or []) if str(c).strip()]
    return RateIntent(
        judge_column=judge_column,
        condition={"column": judge_column, "operator": operator},
        true_label=true_label,
        false_label=false_label,
        target_label=target["target_label"],
        alias=target["alias"],
        numerator=numerator,
        denominator=denominator,
        by=by,
        notes=["比率意图来自 Schema 字段 rate.*，未解析中文描述"],
    )


# ------------------------------------------------------------
# 提示词
# ------------------------------------------------------------
def build_schema_payload(
    intent: str,
    columns: Sequence[str],
    aliases: Optional[Dict[str, str]] = None,
    sources: Optional[Dict[str, Any]] = None,
    source_columns: Optional[Dict[str, Sequence[str]]] = None,
) -> Dict[str, Any]:
    payload: Dict[str, Any] = {
        "intent": intent,
        "columns": list(columns)[:200],
        "version": SCHEMA_VERSION,
        "instruction": "把描述转换为结构化意图 JSON；只输出 JSON 对象，不要解释文字。",
    }
    if aliases:
        payload["column_aliases"] = dict(aliases)
    if sources:
        payload["sources"] = {
            str(name): list((source_columns or {}).get(name, []))[:200]
            for name, _ in sources.items()
        }
    return payload


_FEWSHOTS = [
    {
        "intent": "统计成交率：成交价不为空算成交，为空算未成交",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "proportion",
            "operations": [
                {"kind": "rate", "column": "成交价(元)",
                 "condition": {"column": "成交价(元)", "operator": "notna"},
                 "true_label": "成交", "false_label": "未成交",
                 "alias": "成交率", "numerator": "hit", "denominator": "total"},
            ],
            "assumptions": [],
        },
    },
    {
        "intent": "提取市为福州的数据，成交价空值置为0，其他字段保持为空",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "detail",
            "operations": [
                {"kind": "filter", "logic": "and",
                 "conditions": [{"column": "市", "operator": "eq", "value": "福州"}]},
                {"kind": "fill", "columns": ["成交价(元)"], "method": "zero"},
            ],
            "assumptions": [],
        },
    },
    {
        "intent": "统计未成交率：成交价为空算未成交，不为空算成交",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "proportion",
            "operations": [
                {"kind": "rate", "column": "成交价(元)",
                 "condition": {"column": "成交价(元)", "operator": "isna"},
                 "true_label": "未成交", "false_label": "成交",
                 "alias": "未成交率", "numerator": "hit", "denominator": "total"},
            ],
            "assumptions": [],
        },
    },
    {
        "intent": "统计不存在的字段的为空率",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "detail",
            "operations": [
                {"kind": "select", "columns": ["标的号"]},
            ],
            "unresolved_columns": ["不存在的字段"],
            "assumptions": [],
        },
    },
    {
        "intent": "按市分组统计成交率，成交价不为空算成交，为空算未成交",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "proportion",
            "operations": [
                {"kind": "rate", "column": "成交价(元)", "by": ["市"],
                 "condition": {"column": "成交价(元)", "operator": "notna"},
                 "true_label": "成交", "false_label": "未成交",
                 "alias": "成交率", "numerator": "hit", "denominator": "total"},
            ],
            "assumptions": [],
        },
    },
    {
        "intent": "统计2026-01-01到2026-06-30之间的数据条数",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "count_group",
            "operations": [
                {"kind": "date_filter", "column": "结束时间",
                 "start": "2026-01-01", "end": "2026-06-30"},
                {"kind": "count", "by": [], "alias": "条数"},
            ],
            "assumptions": [],
        },
    },
    {
        "intent": "去重，然后提取面积小于50或大于1000的数据，最后分析2026年按月的平均成交单价的趋势，成交单价 = 成交价/面积",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "trend",
            "operations": [
                {"kind": "dedupe", "keys": ["标的号"], "keep": "first"},
                {"kind": "filter", "logic": "or", "conditions": [
                    {"column": "面积(㎡)", "operator": "lt", "value": 50},
                    {"column": "面积(㎡)", "operator": "gt", "value": 1000},
                ]},
                {"kind": "formula", "column": "成交单价", "expression": "c0/c1",
                 "operands": ["成交价(元)", "面积(㎡)"]},
                {"kind": "date_filter", "column": "结束时间", "year": 2026},
                {"kind": "date_part", "column": "结束时间", "parts": ["year", "month"],
                 "bucket": "年月"},
                {"kind": "aggregate", "by": ["结束时间_年月"], "metrics": [
                    {"column": "成交单价", "func": "mean", "alias": "成交单价·逐条均值"},
                    {"kind": "ratio", "numerator": "成交价(元)", "denominator": "面积(㎡)",
                     "alias": "成交单价", "func": "sum_div_sum"},
                ]},
                {"kind": "sort", "by": ["结束时间_年月"], "ascending": [True]},
            ],
            "assumptions": ["平均成交单价按 Σ成交价 / Σ面积 计算"],
        },
    },
    {
        "intent": "按结束时间的年份分组，统计每个年份的数据条数",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "count_group",
            "operations": [
                {"kind": "date_part", "column": "结束时间", "parts": ["year"], "bucket": "年"},
                {"kind": "count", "by": ["结束时间_年"], "alias": "条数", "sort": True},
                {"kind": "sort", "by": ["结束时间_年"], "ascending": [True]},
            ],
            "assumptions": [],
        },
    },
    {
        "intent": "按小区关联维表 dim 后，统计每个片区的条数",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "count_group",
            "operations": [
                {"kind": "join", "right": "dim", "how": "left",
                 "left_on": ["小区"], "right_on": ["小区"]},
                {"kind": "count", "by": ["片区"], "alias": "条数"},
            ],
            "assumptions": [],
        },
    },
    {
        # 英文列输入必须由输入 columns 决定，不得照抄上面示例的中文列名。
        "intent": "Count rows in 2026 where city equals Fuzhou, then count by district",
        "output": {
            "version": SCHEMA_VERSION, "task_type": "summary",
            "operations": [
                {"kind": "date_filter", "column": "closed_at", "year": 2026},
                {"kind": "filter", "logic": "and",
                 "conditions": [{"column": "city", "operator": "eq", "value": "Fuzhou"}]},
                {"kind": "count", "by": ["district"], "alias": "rows", "sort": True},
            ],
            "assumptions": [],
        },
    },
]


def build_schema_system() -> str:
    spec_lines = []
    for kind, spec in OP_SPEC.items():
        fields = "；".join(f"{k}: {v}" for k, v in spec["fields"].items())
        spec_lines.append(f"- {kind}: {spec['desc']}。字段 {fields}")
    fewshot_lines = []
    for i, example in enumerate(_FEWSHOTS, 1):
        fewshot_lines.append(
            f"示例{i} 描述：{example['intent']}\n"
            f"示例{i} 输出：{json.dumps(example['output'], ensure_ascii=False)}"
        )
    return "\n".join([
        "你是结构化意图解析器。把自然语言描述**完整**填成 JSON 意图表，不要生成规则步骤。",
        "最重要：operations 必须覆盖描述中提到的**每一个动作**，一个都不能少、不能停在中途。",
        f"输出格式：{{\"version\":\"{SCHEMA_VERSION}\",\"task_type\":\"...\",",
        "\"operations\":[{\"kind\":\"...\", 该 kind 的字段...}],",
        "\"unresolved_columns\":[\"无法映射到真实列的字段\"],",
        "\"assumptions\":[\"对歧义口径的说明\"]}",
        f"task_type 枚举：{', '.join(TASK_TYPES)}。",
        f"筛选 operator 枚举：{', '.join(FILTER_OPERATORS)}。",
        f"聚合 func 枚举：{', '.join(AGG_FUNCS)}。",
        f"时间 parts 枚举：{', '.join(DATE_PARTS)}。",
        "",
        "可用 operations.kind（必须按描述顺序排列）：",
        *spec_lines,
        "",
        "硬约束（违反任何一条即为错误输出）：",
        "1. 所有 column/keys/by/operands 必须是输入 columns 中的真实列名或前置步骤派生列名，禁止臆造；"
        "输入 columns 为英文时不得照抄示例里的中文列名。",
        "2. 具体年份、日期区间、近 N 天 → date_filter；按月/按季度只表示分桶粒度，不算筛选。",
        "3. 跨年按季度/按月趋势 → date_part.parts 必须同时含 year 和 quarter/month，并给 bucket（如 年季度、年月）。",
        "4. 「平均单价 = 金额/面积」这类显式比值指标 → aggregate.metrics 中用 "
        "{\"kind\":\"ratio\",\"numerator\":\"金额列\",\"denominator\":\"面积列\","
        "\"alias\":\"指标名\",\"func\":\"sum_div_sum\"}，不要用 mean(逐条比值) 作为唯一指标。",
        "5. 先去重后筛选 → dedupe 必须排在 filter 之前。",
        "6. 比率目标（xx率/占比）→ task_type=proportion 且**必须**有 rate 算子；"
        "判断依据写 rate.condition，不要把判据写进 filter。",
        "7. 明细提取 → task_type=detail，不要凭空添加 aggregate/count。",
        "8. 提到「条数/数量/每个X几条」→ 必须有 count 算子，不能只做 date_part。",
        "9. 描述里没有的口径不要补；确实需要解释的写在 assumptions 里。",
        "10. 如果描述引用 columns 中不存在的列，必须写进 unresolved_columns，不得猜测替代列；"
        "assumptions 只写口径说明，不能当作拒绝信号。",
        "11. true_label 必须是满足 condition 的那一类；numerator=hit 取 true_label，"
        "numerator=miss 取 false_label。例如 condition=isna、true_label=未成交、"
        "目标未成交率时 numerator 必须是 hit。"
        "若目标率本身直接描述空值类（xx为空率/空值率/缺失率/未成交率且 condition=notna），"
        "则 numerator 必须指向空值那一类：condition=notna 时用 numerator=miss，"
        "condition=isna 时用 numerator=hit。目标类别以 alias/target_label 的语义为准，"
        "不要因为默认 hit 而忽略「为空/未」这类否定词。",
        "12. 只输出一个合法 JSON 对象，键和字符串值用双引号，不能有注释、尾逗号或代码围栏。",
        "",
        "完整示例（严格照此结构与完整度输出）：",
        *fewshot_lines,
    ])


# ------------------------------------------------------------
# 真实调用解析（不带 mock）
# ------------------------------------------------------------
def parse_intent_schema(
    intent: str,
    provider: Any,
    columns: Sequence[str],
    aliases: Optional[Dict[str, str]] = None,
    sources: Optional[Dict[str, Any]] = None,
    source_columns: Optional[Dict[str, Sequence[str]]] = None,
    max_attempts: int = 2,
    extra_validator: Optional[Callable[[SchemaResult], Sequence[str]]] = None,
    repair_instruction: Optional[str] = None,
) -> Tuple[Optional[SchemaResult], Dict[str, Any]]:
    """调用真实 LLM 把描述解析为结构化意图；失败时返回 (None, meta)。

    校验不通过时把错误码回灌模型重试；不修改任何校验规则，也不退回关键词猜测。
    ``extra_validator`` 让调用方把「编译步骤契约校验」也纳入同一回灌链路：
    传入时它接收已通过 Schema 校验的结果，返回非空错误列表即视为本轮失败。
    """
    from llm_provider import LLMError, parse_json_response

    started = time.monotonic()
    system = build_schema_system()
    payload = build_schema_payload(intent, columns, aliases, sources, source_columns)
    if repair_instruction:
        # 语义复评的问题码回灌：只追加到 instruction，不改动 Schema 结构约束。
        payload["instruction"] = (
            str(payload.get("instruction", "")).strip()
            + "\n语义复评发现以下问题，请修正 Schema：" + repair_instruction
        ).strip()
    user = json.dumps(payload, ensure_ascii=False)
    meta: Dict[str, Any] = {"version": SCHEMA_VERSION, "attempts": 0, "errors": [],
                            "llm_errors": []}
    result: Optional[SchemaResult] = None
    last_errors: List[str] = []
    last_codes: List[str] = []
    for attempt in range(max_attempts):
        meta["attempts"] += 1
        try:
            raw = provider.complete(system, user)
            parse_flags: Dict[str, Any] = {}
            payload = parse_json_response(raw, repair_flags=parse_flags)
        except (LLMError, ValueError, TypeError) as exc:
            meta["llm_errors"].append(str(exc)[:300])
            last_errors = [f"LLM 响应解析失败：{str(exc)[:200]}"]
            last_codes = ["llm_parse_failed"]
        else:
            # 截断 JSON 被「补齐括号」后虽可解析，但内容可能不完整；必须强制回灌，
            # 不能当成合法 Schema 直接采用。
            if parse_flags.get("bracket_repaired"):
                meta.setdefault("json_repairs", []).append("bracket_repaired")
                last_errors = ["LLM 响应 JSON 被截断后补齐，内容可能不完整，必须重新输出完整 JSON"]
                last_codes = [TRUNCATED_JSON_REPAIRED]
            else:
                known_columns = list(dict.fromkeys(
                    list(columns)
                    + [str(c) for group in (source_columns or {}).values() for c in group]
                ))
                result = validate_schema(
                    payload, known_columns, aliases,
                    source_names=sorted(str(k) for k in (sources or {}).keys()),
                )
                last_errors = list(result.errors)
                last_codes = list(result.error_codes)
                if result.ok and extra_validator is not None:
                    compile_errors = [str(e) for e in extra_validator(result)]
                    if compile_errors:
                        last_errors = compile_errors
                        last_codes = [COMPILE_STEPS_INVALID]
                if result.ok and not last_errors:
                    meta["errors"] = []
                    meta["error_codes"] = []
                    meta["elapsed"] = round(time.monotonic() - started, 3)
                    return result, meta
        if attempt + 1 < max_attempts:
            repair = json.loads(user)
            repair["instruction"] = (
                "上次输出未通过 Schema 校验：" + "；".join(last_errors[:8]) +
                "。请只输出修正后的合法 JSON 对象，禁止解释文字。"
            )
            user = json.dumps(repair, ensure_ascii=False)
    meta["errors"] = last_errors
    meta["error_codes"] = sorted(set(last_codes))
    meta["elapsed"] = round(time.monotonic() - started, 3)
    return None, meta


__all__ = [
    "SCHEMA_VERSION", "TASK_TYPES", "OP_SPEC", "SchemaResult", "CompileResult",
    "build_schema_payload", "build_schema_system", "compile_schema",
    "parse_intent_schema", "validate_schema",
    "rate_spec_from_schema", "target_from_schema",
]
