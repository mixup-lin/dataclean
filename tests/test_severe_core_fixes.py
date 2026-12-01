"""P0-2、P1-1、P1-5、P1-6 的输出契约与全量统计回归。"""
from __future__ import annotations

import copy
import html
import json
import re
from pathlib import Path

import pandas as pd
import pytest

from exporters import read_page
from ops.columns import normalize_columns
from report_task import render_task_report
from rule_executor import execute_rule
from rules import probe_column_map, probe_columns
from task_profile import build_profile
from tests.provider_fixture import make_rule


def _rule(path: Path, formats: list[str], steps=None) -> dict:
    return make_rule(
        source_path=str(path), steps=steps or [],
        options={"fill_missing": "none", "outlier_method": "none"},
        output={"formats": formats, "report": False},
    )


@pytest.mark.parametrize("formats", [["csv"], ["xlsx"], ["json"], [], ["xlsx", "json"]])
def test_internal_result_is_independent_of_export_formats(tmp_path, formats):
    source = tmp_path / "source.csv"
    pd.DataFrame({"名称": ["甲", "乙", "丙"], "金额": [1, 2, 3]}).to_csv(
        source, index=False, encoding="utf-8-sig"
    )
    summary = execute_rule(_rule(source, formats), base_output=str(tmp_path / "out"))
    run_dir = tmp_path / "out" / summary["run_id"]
    assert summary["rows"] == 3
    assert summary["result_table_file"] == "result.csv"
    assert summary["result_csv"] == str(run_dir / "result.csv")
    assert (run_dir / "result.csv").is_file()
    page = read_page(str(run_dir / summary["result_table_file"]))
    assert not page.get("missing")
    assert page["total"] == summary["rows"]
    assert summary["task"]["tables"][0]["file"] == "result.csv"
    if not formats:
        assert summary["safety_warnings"]
        assert summary["formats"] == ["csv"]
    elif "csv" not in formats:
        assert "result.csv" not in {a["name"] for a in summary["artifacts"]}


def test_read_page_reports_missing_file_instead_of_empty_success(tmp_path):
    page = read_page(str(tmp_path / "missing.csv"))
    assert page["missing"] is True
    assert "结果文件缺失" in page["error"]


def test_unknown_export_format_is_rejected(tmp_path):
    source = tmp_path / "source.csv"
    pd.DataFrame({"x": [1]}).to_csv(source, index=False)
    with pytest.raises(Exception, match="output.formats"):
        execute_rule(_rule(source, ["exe"]), base_output=str(tmp_path / "out"))


@pytest.mark.parametrize("rows", [16, 5000])
def test_report_statistics_use_full_result(rows, tmp_path):
    frame = pd.DataFrame({"分组": ["A", "B"] * (rows // 2), "值": range(rows)})
    frame.loc[frame.index[rows // 2:], "值"] = pd.NA
    frame["值"] = frame["值"].astype("float64")
    profile = build_profile(frame, {"steps": []})
    assert profile.total_rows == rows
    assert profile.quality_full["missing_cells"] == rows // 2
    assert profile.quality_full["missing_rate"] == pytest.approx(25.0)
    assert len(profile.tables[0]["frame"]) == min(200, rows)
    assert profile.tables[0]["truncated"] is (rows > 200)
    path = render_task_report(profile, tmp_path)
    html = Path(path).read_text(encoding="utf-8")
    assert f"{rows:,} 行 × 2 列" in html
    assert "25.00%" in html
    assert ("已截断" in html) is (rows > 200)
    if rows == 5000:
        assert "此处展示前" in html and "行（已截断）" in html


def test_group_rate_headline_is_weighted_overall():
    frame = pd.DataFrame({
        "分组": ["A"] * 10 + ["B"] * 6,
        "成交数": [1] * 7 + [0] * 3 + [1] * 4 + [0] * 2,
        "未成交数": [0] * 7 + [1] * 3 + [0] * 4 + [1] * 2,
        "成交率": [70.0] * 10 + [66.6667] * 6,
    })
    rule = {"steps": [{"op": "rate", "column": "成交数", "by": ["分组"],
                       "true_label": "成交", "false_label": "未成交"}]}
    profile = build_profile(frame, rule)
    kpis = {item["label"]: item["value"] for item in profile.kpis}
    assert kpis["成交率"] == pytest.approx(68.75)
    assert kpis["成交数"] == 11
    assert kpis["未成交数"] == 5
    assert kpis["样本总量"] == 16


def test_csrf_token_is_bound_to_cookie_session():
    from webapp import _csrf_context, _csrf_violation

    token, session = _csrf_context()
    headers = {
        "Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765",
        "Cookie": f"dc_csrf={session}",
    }
    assert not _csrf_violation("POST", headers, {"csrf_token": [token]})
    assert _csrf_violation("POST", headers, {"csrf_token": [_csrf_context()[0]]})
    no_cookie = {k: v for k, v in headers.items() if k.lower() != "cookie"}
    assert _csrf_violation("POST", no_cookie, {"csrf_token": [token]})
    assert _csrf_violation("POST", {**headers, "Cookie": "dc_csrf=invalid"},
                           {"csrf_token": [token]})


def test_column_normalization_shared_by_probe_clean_and_execution(tmp_path):
    assert normalize_columns([" 成交价(元) ", "成交价(元)", "", "x", "x_1"]) == [
        "成交价(元)", "成交价(元)_1", "列_3", "x", "x_1"
    ]
    source = tmp_path / "messy.csv"
    source.write_text(" 成交价(元) ,成交价(元),,值\n1,2,3,4\n,5,6,7\n", encoding="utf-8")
    mapping = probe_column_map({"path": str(source)})
    assert mapping["columns"] == probe_columns({"path": str(source)}, strict=True)
    assert mapping["columns"] == ["成交价(元)", "成交价(元)_1", "列_3", "值"]
    assert mapping["column_map"][" 成交价(元) "] == "成交价(元)"
    summary = execute_rule(_rule(
        source, ["json"],
        [{"op": "filter", "column": " 成交价(元) ", "operator": "gt", "value": 0}],
    ), base_output=str(tmp_path / "out"))
    assert summary["rows"] == 1
    assert summary["reconcile_warnings"]
    assert summary["rule"]["columns_raw"] == [" 成交价(元) ", "成交价(元)", "", "值"]
    payload = json.loads((tmp_path / "out" / summary["run_id"] / "result.json").read_text(encoding="utf-8"))
    assert payload[0]["成交价(元)_1"] == 2


def test_legacy_columns_probed_is_remapped_without_mutating_caller(tmp_path):
    source = tmp_path / "messy.csv"
    source.write_text(" 成交价(元) , 值 \n-1,甲\n2,乙\n", encoding="utf-8")
    steps = [
        {"op": "filter", "column": " 成交价(元) ", "operator": "gt", "value": 0},
        {"op": "fill", "columns": [" 值 "], "method": "value", "value": " 值 "},
    ]
    rule = _rule(source, ["csv"], steps)
    rule["columns_probed"] = [" 成交价(元) ", " 值 "]
    original = copy.deepcopy(rule)

    summary = execute_rule(rule, base_output=str(tmp_path / "out"))

    assert summary["rows"] == 1
    assert [step["op"] for step in summary["rule"]["steps"]] == ["filter", "fill"]
    assert summary["rule"]["columns_probed"] == ["成交价(元)", "值"]
    # 字面量即使恰好等于旧表头，也不得参与列映射。
    assert summary["rule"]["steps"][1]["value"] == " 值 "
    assert rule == original


def test_zero_total_profiles_keep_undefined_share():
    frame = pd.DataFrame({"分组": ["A", "B"], "金额": [0, 0]})
    cases = [
        ({"steps": [{"op": "rank", "by": ["分组"], "column": "金额"}]},
         "ranking", "前 3 占比"),
        ({"steps": [{"op": "bin", "column": "金额"}]},
         "distribution", "众数区间占比"),
    ]
    for rule, task_type, label in cases:
        profile = build_profile(frame, rule)
        assert profile.task_type == task_type
        assert profile.note and "画像构建失败" not in profile.note
        kpis = {item["label"]: item["value"] for item in profile.kpis}
        assert kpis[label] == "未定义"
        assert "未定义" in profile.conclusion


def test_proportion_profile_accepts_undefined_string_share():
    frame = pd.DataFrame({
        "条件": ["命中"], "分子": [0], "分母": [0], "占比": ["未定义"],
    })
    rule = {"steps": [{"op": "pct", "scope": "condition", "column": "分子"}]}
    profile = build_profile(frame, rule)
    kpis = {item["label"]: item["value"] for item in profile.kpis}
    assert kpis["总体占比"] == "未定义"
    assert "未定义" in profile.conclusion


def test_auxiliary_table_uses_own_row_count(tmp_path):
    frame = pd.DataFrame({"x": range(500)})
    profile = build_profile(frame, {"steps": []})
    profile.tables.append({"name": "附表", "frame": pd.DataFrame({"y": range(3)})})
    from task_profile import _attach_full_statistics

    _attach_full_statistics(profile, frame)
    assert profile.tables[0]["total_rows"] == 500
    assert profile.tables[1]["total_rows"] == 3
    assert profile.tables[1]["truncated"] is False


def test_extract_form_injects_csrf_token_and_accepts_post(tmp_path):
    import webapp

    state = webapp.AppState(str(tmp_path))
    headers = {"Host": "127.0.0.1:8765"}
    page = webapp.handle_request("GET", "/extract", {}, {}, state, headers=headers)
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.body)
    assert page.status == 200 and match, page.body[:500]
    token = html.unescape(match.group(1))
    session = token.rsplit(".", 1)[0]

    post = webapp.handle_request(
        "POST", "/extract", {},
        {"schema_text": ["*合同编号:string"], "mode": ["sync"],
         "csrf_token": [token]},
        state,
        headers={**headers, "Origin": "http://127.0.0.1:8765",
                 "Cookie": f"dc_csrf={session}"},
    )
    assert post.status == 200
    assert "请上传文档" in post.body


def test_handle_request_rejects_too_many_files(tmp_path):
    import webapp

    state = webapp.AppState(str(tmp_path))
    files = {"doc_files": [("a.txt", b"a")] * (webapp.MAX_FILES + 1)}
    reply = webapp.handle_request(
        "POST", "/extract", {}, {}, state, files=files,
        headers={"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"},
    )
    assert reply.status == 413
    assert "最多上传" in reply.body


def test_flask_rejects_oversized_file_before_save(tmp_path, monkeypatch):
    import io
    import webapp
    from werkzeug.datastructures import FileStorage

    state = webapp.AppState(str(tmp_path))
    client = webapp._make_flask(state).test_client()
    page = client.get("/extract")
    match = re.search(r'name="csrf_token" value="([^"]+)"', page.get_data(as_text=True))
    assert match
    token = html.unescape(match.group(1))

    saved = []
    monkeypatch.setattr(FileStorage, "content_length",
                        property(lambda _self: webapp.MAX_UPLOAD_BYTES + 1))
    monkeypatch.setattr(FileStorage, "save",
                        lambda self, dest, *a, **kw: saved.append(dest))
    response = client.post(
        "/extract",
        data={"doc_files": (io.BytesIO(b"x"), "a.txt"),
              "schema_text": "*合同编号:string", "csrf_token": token},
        content_type="multipart/form-data",
        headers={"Origin": "http://localhost", "Host": "localhost"},
    )
    assert response.status_code == 413
    assert "上限" in response.get_data(as_text=True)
    assert saved == []
