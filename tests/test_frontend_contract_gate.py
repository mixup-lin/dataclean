# -*- coding: utf-8 -*-
"""前端契约门禁：描述 → /plan → /execute → /result（Schema 主路径）。

与纯后端 generate_execute_chain 测试不同，本文件只通过 webapp.handle_request
提交表单，从页面 textarea 解析规则，禁止直接向后端注入规则 JSON。
"""
from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

import webapp
from ops.intent_schema import SCHEMA_VERSION
from tests.harness_common import extract_rule_json, provider_context


class SchemaProvider:
    name = "fixture-schema"
    mode = "offline"
    model = "fixture-schema-v1"
    reason = "pytest 显式 Schema"

    def __init__(self, payload: dict):
        self.payload = payload

    def complete(self, system: str, user: str) -> str:
        return json.dumps(self.payload, ensure_ascii=False)


def _schema_payload() -> dict:
    return {
        "version": SCHEMA_VERSION,
        "task_type": "proportion",
        "operations": [{
            "kind": "rate", "column": "成交价(元)",
            "condition": {"column": "成交价(元)", "operator": "notna"},
            "true_label": "成交", "false_label": "未成交",
            "alias": "成交率", "numerator": "hit", "denominator": "total",
        }],
        "assumptions": [],
    }


def test_schema_plan_execute_result_contract(tmp_path: Path) -> None:
    src = tmp_path / "in.csv"
    pd.DataFrame({
        "标的号": ["A", "B", "C", "D"],
        "成交价(元)": [100.0, None, 300.0, None],
    }).to_csv(src, index=False, encoding="utf-8-sig")
    state = webapp.AppState(str(tmp_path / "out"))
    form = {
        "intent": ["统计成交率：成交价不为空算成交，为空算未成交"],
        "source_path": [str(src)],
        "source_format": ["csv"],
        "columns": ["标的号,成交价(元)"],
        "formats": ["csv"],
        "report": ["1"],
    }
    with provider_context(SchemaProvider(_schema_payload())):
        plan = webapp.handle_request("POST", "/plan", {}, form, state)
    assert plan.status == 200, plan.body[:800]
    rule = extract_rule_json(plan.body)
    assert rule.get("generation_path", "intent_schema") != "legacy"
    assert [s.get("op") for s in rule["steps"]] == ["rate"]
    assert "schema-panel" in plan.body

    execute = webapp.handle_request("POST", "/execute", {}, {
        "rule_json": [json.dumps(rule, ensure_ascii=False)],
    }, state)
    assert execute.status == 302, execute.body[:800]
    run_id = execute.headers["Location"].split("/")[-1]
    result = pd.read_csv(
        Path(state.base_output) / run_id / "result.csv", encoding="utf-8-sig"
    )
    assert not result.empty
    assert "成交率" in result.columns
    assert float(result["成交率"].iloc[0]) == 50.0

    page = webapp.handle_request("GET", f"/result/{run_id}", {}, {}, state)
    assert page.status == 200
    assert "成交率" in page.body
