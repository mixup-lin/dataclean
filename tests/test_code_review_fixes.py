# -*- coding: utf-8 -*-
"""代码评审 P0/P1 修复项的回归测试。

覆盖：数据源路径白名单、文档路径白名单、POST 同源校验、SQLite 只读约束、
Schema 比率方向复评、SQLite 错误断言强度。
"""
from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import webapp
from etl_pipeline import (
    sqlite_readonly_connection,
    validate_sqlite_query,
)
from ops.intent_schema import SCHEMA_VERSION
from ops.rule_eval import evaluate_rule
from tests.test_schema_evaluator import COLS, _rule


# --------------------------------------------------------------------
# S1：Web 执行链路径白名单
# --------------------------------------------------------------------
def test_web_execute_rejects_source_outside_allowed_root(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "secret.csv"
    outside.write_text("id,value\n1,2\n", encoding="utf-8")
    state = webapp.AppState(str(tmp_path / "out"), allowed_root=allowed)

    rule = {
        "version": "2.0",
        "intent": "离界数据源",
        "source": {"path": str(outside), "format": "csv"},
        "options": {"fill_missing": "none"},
        "steps": [],
        "output": {"formats": ["csv"], "report": False},
    }
    reply = webapp.handle_request("POST", "/execute", {}, {
        "rule_json": [json.dumps(rule, ensure_ascii=False)],
    }, state)
    assert reply.status == 200
    assert "数据源超出允许目录" in reply.body
    assert not list((tmp_path / "out").glob("*/result.csv"))


def test_run_server_uses_narrow_data_roots(monkeypatch) -> None:
    """真实服务只开放数据目录白名单；直接库调用仍保持无限制。"""
    captured = {}

    class DummyApp:
        def run(self, host, port, debug=False, threaded=False):
            captured["host"] = host
            captured["port"] = port

    monkeypatch.setattr(webapp, "_ensure_samples", lambda: None)
    def make_flask(state):
        captured["state"] = state
        return DummyApp()

    monkeypatch.setattr(webapp, "_make_flask", make_flask)
    monkeypatch.setattr(webapp, "Flask", object())
    assert webapp.run_server(host="127.0.0.1", port=8899, base_output="out") == 0
    roots = captured["state"].allowed_root
    assert roots == [Path(r).resolve() for r in webapp.WEB_ALLOWED_ROOTS]
    assert webapp.ROOT not in roots
    assert webapp.AppState("out").allowed_root is None


def test_run_server_rejects_non_local_host() -> None:
    with pytest.raises(ValueError, match="仅允许绑定本地地址"):
        webapp.run_server(host="0.0.0.0")


def test_cli_web_rejects_non_local_host() -> None:
    from etl_pipeline import _local_host

    with pytest.raises(Exception, match="仅允许"):
        _local_host("0.0.0.0")
    assert _local_host("localhost") == "localhost"


def test_post_without_same_origin_header_is_rejected(tmp_path: Path) -> None:
    state = webapp.AppState(str(tmp_path))
    for headers in (
        {"Host": "127.0.0.1:8765"},
        {"Origin": "http://127.0.0.1:8765"},
        {"Origin": "http://evil.example", "Host": "127.0.0.1:8765",
         "Referer": "http://127.0.0.1:8765/"},
    ):
        reply = webapp.handle_request("POST", "/", {}, {}, state, headers=headers)
        assert reply.status == 403, headers


def test_real_server_roots_do_not_expose_project_secrets() -> None:
    from ops.guards import validate_source_path

    secret = webapp.ROOT / "pytest.ini"
    assert secret.is_file()
    assert not any(secret == r or r in secret.parents for r in webapp.WEB_ALLOWED_ROOTS)
    with pytest.raises(Exception, match="超出允许目录"):
        validate_source_path({"path": str(secret)}, webapp.WEB_ALLOWED_ROOTS)


# --------------------------------------------------------------------
# S2：文档抽取路径白名单
# --------------------------------------------------------------------
def test_extract_rejects_doc_path_outside_allowed_root(tmp_path: Path) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("合同编号：X\n", encoding="utf-8")
    state = webapp.AppState(str(tmp_path / "out"), allowed_root=allowed)

    reply = webapp.handle_request("POST", "/extract", {}, {
        "schema_text": ["*合同编号:string"],
        "doc_path": [str(outside)],
        "mode": ["sync"],
    }, state)
    assert reply.status == 200
    assert "文档路径不可用" in reply.body
    assert "超出允许目录" in reply.body


# --------------------------------------------------------------------
# S3：POST 同源校验
# --------------------------------------------------------------------
def test_post_rejects_cross_origin_header(tmp_path: Path) -> None:
    state = webapp.AppState(str(tmp_path))
    reply = webapp.handle_request(
        "POST", "/", {}, {}, state,
        headers={"Origin": "http://evil.example", "Host": "127.0.0.1:8765"},
    )
    assert reply.status == 403
    assert "跨站请求被拒绝" in reply.body

    same = webapp.handle_request(
        "GET", "/", {}, {}, state,
        headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"},
    )
    assert same.status == 200


# --------------------------------------------------------------------
# S4：SQLite 只读约束
# --------------------------------------------------------------------
def test_sqlite_query_whitelist() -> None:
    assert validate_sqlite_query("SELECT * FROM data") == "SELECT * FROM data"
    assert validate_sqlite_query("WITH x AS (SELECT 1) SELECT * FROM x")
    for bad in (
        "PRAGMA query_only=OFF",
        "DELETE FROM data",
        "SELECT 1; DROP TABLE data",
        "ATTACH DATABASE 'x.db' AS x",
    ):
        with pytest.raises(ValueError):
            validate_sqlite_query(bad)


def test_sqlite_connection_is_readonly(tmp_path: Path) -> None:
    db = tmp_path / "data.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE data (id INTEGER)")
        conn.execute("INSERT INTO data VALUES (1)")

    with sqlite_readonly_connection(str(db)) as conn:
        # PRAGMA 是连接级开关，允许切换；真正阻止写入的是 mode=ro 文件模式。
        conn.execute("PRAGMA query_only=OFF")
        with pytest.raises(sqlite3.OperationalError):
            conn.execute("INSERT INTO data VALUES (2)")

    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM data").fetchone()[0] == 1


# --------------------------------------------------------------------
# L1：Schema 比率方向复评
# --------------------------------------------------------------------
def _rate_payload(numerator: str) -> dict:
    return {
        "version": SCHEMA_VERSION,
        "task_type": "proportion",
        "operations": [{
            "kind": "rate", "column": "成交价(元)",
            "condition": {"column": "成交价(元)", "operator": "notna"},
            "true_label": "成交", "false_label": "未成交",
            "alias": "未成交率", "numerator": numerator, "denominator": "total",
        }],
        "assumptions": [],
    }


def test_schema_eval_detects_wrong_rate_direction() -> None:
    wrong = _rule(_rate_payload("hit"))
    issues = evaluate_rule(wrong, "任意描述", COLS)
    assert any(i.code == "wrong_rate_direction" for i in issues), issues

    correct = _rule(_rate_payload("miss"))
    assert not [i for i in evaluate_rule(correct, "任意描述", COLS)
                if i.code == "wrong_rate_direction"]


# --------------------------------------------------------------------
# T1：SQLite 错误断言强度
# --------------------------------------------------------------------
def test_bad_sql_case_uses_specific_error_marker() -> None:
    from tests.sqlite_harness import build_cases

    case = next(c for c in build_cases() if c.id == "error_bad_sql")
    assert case.plan_error == "syntax error"
    assert case.plan_error.lower() not in ("sql", "sqlite")


# --------------------------------------------------------------------
# T9：报告模板占位符必须全部替换（report_task / display_showcase 属别的域，
# 这里只加契约断言；若失败请对应域补残留检查）
# --------------------------------------------------------------------
def test_report_task_template_has_no_residual_placeholders() -> None:
    from report_task import _render_template

    rendered = _render_template(
        TITLE="T", KICKER="K", SUBTITLE="S", BADGE="B", META="M",
        SECTIONS="C", STYLE="body{}", FOOTER="F",
    )
    assert "{{" not in rendered and "}}" not in rendered


def test_showcase_templates_have_no_residual_placeholders() -> None:
    from display_showcase import _sample_cases, render_case_html, render_index_html

    cases = _sample_cases()
    assert "{{" not in render_index_html(cases)
    for case in cases[:3]:
        for goal in ("demo", "report", "guide"):
            rendered = render_case_html(case, goal)
            assert "{{" not in rendered and "}}" not in rendered


# --------------------------------------------------------------------
# T20：报告截断不得切断 HTML 实体
# --------------------------------------------------------------------
def test_report_truncation_keeps_html_entities_complete() -> None:
    from report_task import render_sections
    from task_profile import build_profile

    frame = pd.DataFrame({"区县": ["A"], "条数": [1]})
    rule = {"task_type": "summary", "intent": "A" * 178 + "&&&&&&&&&&", "steps": []}
    html = render_sections(build_profile(frame, rule), rule)
    match = re.search(
        r'<div class="t">① 输入</div><div class="d">(.*?)</div>', html, re.S
    )
    assert match, html[:500]
    text = match.group(1)
    assert not re.search(r"&(?!amp;|lt;|gt;|quot;|#\d+;)", text), text[-120:]
