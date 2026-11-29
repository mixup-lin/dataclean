# -*- coding: utf-8 -*-
"""测试与 verify 脚本的公共基建（仅 tests/ 域内使用）。

集中收敛三类重复逻辑：

1. ``/plan`` 页面规则 textarea 的提取与解析（原先 4+ 处重复正则，含 ``__import__("re")``）；
2. ``rules.get_provider`` 的临时替换——用上下文管理器保证 try/finally 恢复，避免
   pytest-xdist 下模块全局赋值互相覆盖；
3. Markdown 单元格转义、数值解析与自身产物清理，供报告断言复用。
"""
from __future__ import annotations

import html
import json
import re
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, Iterator, List, Optional, Union

import rules

# /plan 把生成结果写进 <textarea class="code" name="rule_json" rows="16">。
RULE_AREA_RE = re.compile(
    r'<textarea class="code" name="rule_json" rows="16"[^>]*>(.*?)</textarea>',
    re.S,
)
# 科学计数法检测（与既有测试口径一致）。
SCI_RE = re.compile(r'(?<![\w"-])-?\d+(?:\.\d+)?e[+-]\d+', re.I)
_NUMBER_RE = re.compile(r"-?\d+(?:\.\d+)?")


def extract_rule_json(body: str) -> Dict[str, Any]:
    """从 ``POST /plan`` 的 HTML 响应体中提取并解析规则 JSON。"""
    match = RULE_AREA_RE.search(body or "")
    if not match:
        raise AssertionError("/plan 页面未返回规则 JSON textarea")
    raw = html.unescape(match.group(1))
    try:
        rule = json.loads(raw)
    except (TypeError, ValueError) as exc:  # pragma: no cover - 防御性分支
        raise AssertionError(f"/plan 规则 JSON 解析失败：{exc}") from exc
    if not isinstance(rule, dict):
        raise AssertionError("/plan 规则 JSON 必须是对象")
    return rule


@contextmanager
def provider_context(provider: Any) -> Iterator[Any]:
    """局部注入 Provider；退出（含异常）时一定恢复原函数，可重入。"""
    original = rules.get_provider
    rules.get_provider = lambda: provider
    try:
        yield provider
    finally:
        rules.get_provider = original


def md_cell(value: Any, limit: Optional[int] = None) -> str:
    """转义 Markdown 表格单元格：竖线、换行、回车都不能破坏表格结构。"""
    if value is None:
        return "NULL"
    text = str(value).replace("|", "\\|").replace("\r", " ").replace("\n", " ")
    return text if limit is None else text[:limit]


def numeric_parts(value: Any) -> List[float]:
    """从单元格文本中解析出所有数值 token（去掉千分位，保留百分号前的数）。"""
    return [float(token) for token in _NUMBER_RE.findall(str(value).replace(",", ""))]


def has_number(value: Any, expected: float, tol: float = 1e-6) -> bool:
    """判断单元格是否精确包含期望数值（容差 1e-6），避免 "17"/"1700" 误过。"""
    return any(abs(item - expected) <= tol for item in numeric_parts(value))


def remove_own_artifacts(paths: Iterable[Union[str, Path]]) -> None:
    """只删除调用方明确列出的自身产物文件，不递归删除目录或用户文件。"""
    for raw in paths:
        path = Path(raw)
        if path.is_file():
            path.unlink()


__all__ = [
    "RULE_AREA_RE", "SCI_RE", "extract_rule_json", "provider_context",
    "md_cell", "numeric_parts", "has_number", "remove_own_artifacts",
]
