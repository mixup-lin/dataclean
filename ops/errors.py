# -*- coding: utf-8 -*-
"""算子层公共异常。

``RuleValidationError`` 是规则校验/执行失败的统一异常，携带**全部**错误项，
便于 Web 端一次性行内展示，而不是逐个报错。
"""
from __future__ import annotations

from typing import List


class RuleValidationError(ValueError):
    """规则校验失败，携带全部错误项供 Web 行内提示。"""

    def __init__(self, errors: List[str]) -> None:
        super().__init__("；".join(errors))
        self.errors = errors


class RecoverableStepError(RuleValidationError):
    """算子执行期的可恢复错误（如缺列 / 空输入）。

    只有显式抛出此异常的步骤才会被降级为 ``skipped``；普通
    ``RuleValidationError`` 与其它异常一律硬失败，避免核心分析算子
    被静默跳过却照常产出"成功"结果。``role="analysis"`` 的步骤即使
    抛出本异常也不得降级（由执行器按注册表角色判定）。
    """


# ------------------------------------------------------------
# 结构化错误码（单一事实源）
#
# 校验器、评测器、生成回灌链路统一引用这些常量，避免同一字符串在多处
# 硬编码后漂移。新增拒绝原因时只需在此登记，再在产生方/消费方引用。
# ------------------------------------------------------------
UNKNOWN_COLUMN = "unknown_column"
UNRESOLVED_COLUMNS = "unresolved_columns"
INVALID_DATE_FILTER = "invalid_date_filter"
INVALID_FORMULA = "invalid_formula"
TRUNCATED_JSON_REPAIRED = "truncated_json_repaired"
COMPILE_STEPS_INVALID = "compile_steps_invalid"

# Schema 校验明确拒绝的输入（评测器据此判定「异常输入被正确拒绝」）。
SCHEMA_REJECT_CODES = frozenset({
    UNKNOWN_COLUMN, UNRESOLVED_COLUMNS, INVALID_DATE_FILTER, INVALID_FORMULA,
})
