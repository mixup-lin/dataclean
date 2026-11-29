# -*- coding: utf-8 -*-
"""新测试的共享基建（仅提供工具函数/fixture，不改动任何现有测试）。

本文件位于 tests/ 目录，pytest 会自动加载。这里集中放置「描述 → /plan 生成
规则 → 语义自检」链路测试里反复出现的两个动作：

1. 从 /plan 返回的 HTML 中抽出 textarea[name=rule_json] 并解析成规则字典；
2. 用 monkeypatch 注入测试专用 Provider（FixtureProvider / ScriptedProvider），
   由 pytest 在用例结束时自动恢复，避免污染其他用例。

辅助函数保持「薄」：不做断言、不做重试，方便被多个测试文件组合使用。
规则 textarea 正则与 Provider 注入统一收敛到 ``tests.harness_common``，避免
多份拷贝（含 ``__import__("re")`` 写法）各自漂移。
"""
from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any, Dict

import pytest

import rules
from tests.harness_common import extract_rule_json

_ROOT = Path(__file__).resolve().parents[1]
_LOTS = _ROOT / "lots.csv"
_LOTS_TEMPLATE = Path(__file__).resolve().parent / "fixtures" / "lots_template.csv"


@pytest.fixture(scope="session", autouse=True)
def ensure_lots_sample():
    """干净环境（含 CI）无 lots.csv 时，用去敏小样本临时补齐。

    大量历史测试以相对路径 ``lots.csv`` 为默认数据源；真实业务数据属于
    本地敏感文件且被 gitignore，不能提交。这里仅在文件缺失时复制模板，
    会话结束后删除；若用户本地已有真实数据则不触碰。
    """
    created = False
    if not _LOTS.exists():
        shutil.copyfile(_LOTS_TEMPLATE, _LOTS)
        created = True
    try:
        yield
    finally:
        if created and _LOTS.exists():
            _LOTS.unlink()


def extract_rule_from_plan_body(body: str) -> Dict[str, Any]:
    """从 webapp ``POST /plan`` 的 HTML 响应体中提取并解析规则 JSON。

    页面把生成结果写入 ``<textarea name="rule_json">``，内容经 HTML 转义，
    因此需要先 ``html.unescape`` 再 ``json.loads``。

    Args:
        body: ``webapp.handle_request("POST", "/plan", ...)`` 返回的 ``Reply.body``。

    Returns:
        解析后的规则字典（version 2.0 契约）。

    Raises:
        AssertionError: 页面未包含规则 textarea，或内容不是合法 JSON。
    """
    return extract_rule_json(body)


def patch_provider(monkeypatch: Any, provider: Any) -> Any:
    """把 ``rules.get_provider`` 替换为给定 Provider，并在用例结束时恢复。

    使用 pytest 的 ``monkeypatch`` fixture，因此会在测试 teardown 时自动还原，
    不影响同一进程或 xdist 下的其他用例（流水线通过数见最近一次验证报告）。

    ``provider`` 只需实现 ``llm_provider.LLMProvider`` 协议：``complete``
    方法；可选 ``complete_vision`` / ``name`` / ``mode`` / ``model`` /
    ``reason`` 属性。``tests.provider_fixture.FixtureProvider`` 与
    ``tests.industry_harness.ScriptedProvider`` 均可直接传入。

    Args:
        monkeypatch: pytest 内置的 ``monkeypatch`` fixture。
        provider: 测试注入的 Provider 实例。

    Returns:
        原样返回 ``provider``，便于调用方继续断言其调用记录（如 ``provider.calls``）。
    """
    monkeypatch.setattr(rules, "get_provider", lambda: provider)
    return provider


__all__ = ["extract_rule_from_plan_body", "patch_provider"]
