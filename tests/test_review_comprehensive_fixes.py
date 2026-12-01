# -*- coding: utf-8 -*-
"""《项目全面评审报告》修复项的回归测试（P0/P1/P2）。"""
from __future__ import annotations

import json
import threading
from pathlib import Path

import pandas as pd
import pytest

from ops.conditions import condition_mask
from ops.errors import RecoverableStepError, RuleValidationError


# --------------------------------------------------------------------
# P0-2：between 的非法日期边界必须回退字符串比较，不得静默筛出 0 行
# --------------------------------------------------------------------
def test_between_invalid_date_boundary_falls_back_to_string_compare() -> None:
    frame = pd.DataFrame({"日期": ["2020-01-01", "2021-01-01"]})
    mask = condition_mask(frame, {
        "column": "日期", "operator": "between",
        "value": ["2020-01-01", "不是日期"],
    })
    assert mask.tolist() == [True, True], (
        "下界合法、上界非法时应回退字符串比较，而不是 NaT 比较得到全 False"
    )
    mask2 = condition_mask(frame, {
        "column": "日期", "operator": "between",
        "value": ["也不是日期", "更不是日期"],
    })
    assert mask2.tolist() == [False, False]


# --------------------------------------------------------------------
# P0-4：异常判定按类型，不再按中文文本；分析算子缺列硬失败
# --------------------------------------------------------------------
def test_recoverable_error_requires_explicit_type() -> None:
    import rule_executor as rex

    plain = RuleValidationError(["列不存在：金额"])
    assert not rex._is_recoverable_step_error(plain)
    assert rex._is_recoverable_step_error(RecoverableStepError(["列不存在：金额"]))
    assert not rex._is_recoverable_step_error(RuntimeError("空输入"))


def test_analysis_step_missing_column_hard_fails(tmp_path: Path, monkeypatch) -> None:
    import rule_executor as rex

    src = tmp_path / "data.csv"
    src.write_text("id,value\n1,10\n2,20\n", encoding="utf-8")
    rule = {
        "version": "2.0",
        "intent": "分析算子缺列",
        "source": {"path": str(src), "format": "csv"},
        "options": {"fill_missing": "none", "outlier_method": "none"},
        "steps": [{"op": "rate", "column": "value"}],
        "output": {"formats": ["csv"], "report": False},
    }

    def missing_column(df, step, frames=None, context=None):
        raise RecoverableStepError(["rate 判空列不存在：'value'"])

    monkeypatch.setattr(rex, "apply_step", missing_column)
    with pytest.raises(RecoverableStepError):
        rex.execute_rule(rule, base_output=str(tmp_path / "out"))


# --------------------------------------------------------------------
# P0-3：Schema 主路径单一事实源 / 语义回灌 / 编译失败不静默降级
# --------------------------------------------------------------------
def test_schema_ops_are_derived_from_registry() -> None:
    from ops.intent_schema import OP_SPEC
    from ops.registry import SCHEMA_KIND_TO_OP, get_op

    assert set(OP_SPEC) == set(SCHEMA_KIND_TO_OP)
    for kind, op_name in SCHEMA_KIND_TO_OP.items():
        assert OP_SPEC[kind]["op"] == op_name
        assert get_op(op_name) is not None, (kind, op_name)


def test_sync_schema_from_steps_records_all_changed_fields() -> None:
    import rules

    schema = {"operations": [{
        "kind": "date_filter", "column": "结束时间", "year": 2025,
        "parts": ["year"],
    }]}
    steps = [
        {"op": "date_filter", "column": "结束时间", "year": 2026, "month": 3},
        {"op": "count_rows", "by": [], "alias": "条数"},
    ]
    diffs = rules._sync_schema_from_steps(schema, steps)
    assert schema["operations"][0]["year"] == 2026
    assert schema["operations"][0]["month"] == 3
    assert {(d["field"], d["after"]) for d in diffs} == {("year", 2026), ("month", 3)}


def test_schema_repair_instruction_is_fed_back_to_provider() -> None:
    import json

    from ops.intent_schema import SCHEMA_VERSION, parse_intent_schema

    good = {
        "version": SCHEMA_VERSION, "task_type": "proportion",
        "operations": [{"kind": "rate", "column": "成交价(元)",
                        "condition": {"column": "成交价(元)", "operator": "notna"},
                        "alias": "成交率", "numerator": "hit", "denominator": "total"}],
        "assumptions": [],
    }

    class Provider:
        name = "scripted"
        mode = "offline"
        model = "scripted-v1"
        reason = "pytest"

        def __init__(self):
            self.seen = []

        def complete(self, system, user):
            self.seen.append(user)
            return json.dumps(good, ensure_ascii=False)

    provider = Provider()
    result, meta = parse_intent_schema(
        "统计成交率", provider, ["成交价(元)"],
        repair_instruction="wrong_rate_direction: 目标率方向错误",
    )
    assert result is not None and result.ok, meta
    assert "wrong_rate_direction" in provider.seen[0]


def test_exec_compile_failure_is_refed_not_silently_kept(monkeypatch) -> None:
    import json

    import rules
    from llm_provider import LLMError
    from ops.errors import RuleValidationError

    payload = {
        "version": "1.0", "task_type": "proportion",
        "operations": [{"kind": "rate", "column": "成交价(元)",
                        "condition": {"column": "成交价(元)", "operator": "notna"},
                        "alias": "成交率", "numerator": "hit", "denominator": "total"}],
        "assumptions": [],
    }

    class Provider:
        name = "scripted"
        mode = "offline"
        model = "scripted-v1"
        reason = "pytest"

        def complete(self, system, user):
            return json.dumps(payload, ensure_ascii=False)

    def always_fail(rule, columns):
        raise RuleValidationError(["执行层编译模拟失败"])

    monkeypatch.setattr(rules, "_compile_rule_exec", always_fail)
    with pytest.raises(LLMError):
        rules.generate_rules_from_schema(
            "统计成交率", {"path": "x.csv", "format": "csv"},
            ["成交价(元)"], provider=Provider(), max_attempts=2,
        )


# --------------------------------------------------------------------
# P1：口径一致性、资源上限与下载路径
# --------------------------------------------------------------------
def test_not_in_excludes_missing_values() -> None:
    frame = pd.DataFrame({"v": [1.0, 2.0, float("nan"), 3.0]})
    mask = condition_mask(frame, {"column": "v", "operator": "not_in", "value": [1]})
    assert mask.tolist() == [False, True, False, True]


def test_profile_shows_undefined_when_rate_denominator_is_zero() -> None:
    from task_profile import build_profile

    frame = pd.DataFrame({
        "成交数": [0], "未成交数": [0], "总数": [0],
        "成交率": [float("nan")],
    })
    rule = {"task_type": "proportion", "intent": "统计成交率", "steps": [
        {"op": "rate", "column": "成交价(元)", "alias": "成交率",
         "true_label": "成交", "false_label": "未成交",
         "numerator": "hit", "denominator": "total"},
    ]}
    kpis = build_profile(
        frame, rule, step_logs=[{"op": "rate", "status": "ok"}]
    ).kpis
    assert kpis[0]["value"] == "未定义", kpis[0]


def test_cleaning_strategy_override_is_explicit(tmp_path: Path) -> None:
    import rule_executor as rex
    from tests.provider_fixture import make_rule

    src = tmp_path / "data.csv"
    src.write_text("id,value\n" + "\n".join(
        f"{i},{'' if i < 19 else i}" for i in range(20)
    ), encoding="utf-8")
    base = {
        "options": {"fill_missing": "drop", "outlier_method": "none"},
        "output": {"formats": ["csv"], "report": False},
    }
    rule = make_rule(source_path=str(src), steps=[], **base)
    summary = rex.execute_rule(rule, base_output=str(tmp_path / "out1"))
    assert summary["cleaning_overridden"] is False
    assert summary["override_reason"]

    rule2 = make_rule(source_path=str(src), steps=[], **{
        **base, "options": {**base["options"], "allow_cleaning_fallback": True},
    })
    summary2 = rex.execute_rule(rule2, base_output=str(tmp_path / "out2"))
    assert summary2["cleaning_overridden"] is True


def test_job_manager_limits_active_jobs(monkeypatch) -> None:
    import jobs

    manager = jobs.JobManager(max_active=1)
    gate = threading.Event()

    def blocked(_progress):
        gate.wait(timeout=2)

    first = manager.submit("unit", "占用唯一槽位", blocked)
    with pytest.raises(jobs.TooManyActiveJobs):
        manager.submit("unit", "超限任务", lambda p: None)
    gate.set()
    manager.wait(first, timeout=3)
    assert manager.snapshot(first)["status"] == jobs.DONE
    second = manager.submit("unit", "释放后可提交", lambda p: None)
    manager.wait(second, timeout=3)


def test_llm_params_are_clamped(monkeypatch) -> None:
    import llm_provider

    monkeypatch.setenv("LLM_API_KEY", "test-key")
    monkeypatch.setenv("LLM_TIMEOUT", "99999")
    monkeypatch.setenv("LLM_MAX_RETRIES", "999")
    provider = llm_provider.get_provider()
    assert 1.0 <= provider.timeout <= 300.0
    assert 0 <= provider.max_retries <= 5


def test_artifact_download_rejects_symlink_escape(tmp_path: Path) -> None:
    from exporters import resolve_artifact

    out = tmp_path / "output"
    run = out / "run_20260101_000000_abcdef"
    run.mkdir(parents=True)
    (run / "result.csv").write_text("a,b\n1,2\n", encoding="utf-8")
    outside = tmp_path / "secret.csv"
    outside.write_text("secret", encoding="utf-8")
    report_name = "quality_report_20260101_000000.html"
    try:
        (run / report_name).symlink_to(outside)
    except OSError as exc:  # Windows 无 SeCreateSymbolicLink 权限
        pytest.skip(f"当前环境无法创建符号链接：{exc}")
    assert resolve_artifact("run_20260101_000000_abcdef", "result.csv", str(out))
    # 名字在白名单内但链接指向外部时，resolve 后仍必须拒绝。
    assert resolve_artifact("run_20260101_000000_abcdef", report_name,
                            str(out)) is None


# --------------------------------------------------------------------
# P1-9：LLM 重试分类与 Schema 拒绝码矩阵
# --------------------------------------------------------------------
def test_llm_retries_only_5xx_and_classifies_4xx(monkeypatch) -> None:
    import json as _json
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    import llm_provider

    class Handler(BaseHTTPRequestHandler):
        calls = 0

        def do_POST(self) -> None:
            Handler.calls += 1
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            if Handler.calls == 1:
                self.send_response(500)
                payload = b"{}"
            else:
                payload = _json.dumps({
                    "choices": [{"message": {"content": "OK"}}]
                }).encode("utf-8")
                self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        provider = llm_provider.get_provider(
            api_key="test-key", base_url=f"http://127.0.0.1:{server.server_port}",
            max_retries=1, timeout=2,
        )
        assert provider.complete("s", "u") == "OK"
        assert Handler.calls == 2, Handler.calls
    finally:
        server.shutdown()
        server.server_close()

    class Unauthorized(BaseHTTPRequestHandler):
        calls = 0

        def do_POST(self) -> None:
            Unauthorized.calls += 1
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server2 = ThreadingHTTPServer(("127.0.0.1", 0), Unauthorized)
    thread2 = threading.Thread(target=server2.serve_forever, daemon=True)
    thread2.start()
    try:
        provider2 = llm_provider.get_provider(
            api_key="bad-key", base_url=f"http://127.0.0.1:{server2.server_port}",
            max_retries=2, timeout=2,
        )
        with pytest.raises(llm_provider.LLMError) as exc:
            provider2.complete("s", "u")
        assert exc.value.kind == "http"
        assert Unauthorized.calls == 1, "4xx 不应重试"
    finally:
        server2.shutdown()
        server2.server_close()


@pytest.mark.parametrize("operation,code", [
    ({"kind": "aggregate", "by": ["不存在的列"],
      "metrics": [{"column": "成交价(元)", "func": "mean", "alias": "均价"}]},
     "unknown_column"),
    ({"kind": "count", "by": []}, "unresolved_columns"),
    ({"kind": "date_filter", "column": "结束时间", "start": "不是日期"},
     "invalid_date_filter"),
    ({"kind": "formula", "column": "新列", "expression": "c0 +", "operands": ["成交价(元)"]},
     "invalid_formula"),
])
def test_schema_reject_codes_matrix(operation: dict, code: str) -> None:
    from ops.intent_schema import SCHEMA_VERSION, validate_schema

    payload = {
        "version": SCHEMA_VERSION, "task_type": "summary",
        # 补一个合法结果算子，避免先被 task_type 一致性检查挡下而看不到目标拒绝码
        "operations": [operation, {"kind": "count", "by": []}],
        "assumptions": [],
    }
    if code == "unresolved_columns":
        payload["unresolved_columns"] = ["不存在的字段"]
    result = validate_schema(payload, ["成交价(元)", "结束时间"])
    assert not result.ok
    assert code in result.error_codes, (code, result.error_codes)
