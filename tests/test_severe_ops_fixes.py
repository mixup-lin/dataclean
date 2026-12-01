# -*- coding: utf-8 -*-
"""P1-2/3/4/11/12/13/14 数据语义与结构安全回归。"""
import numpy as np
import pandas as pd
import pytest

from formatting import fmt_num
import rule_executor as rule_eval
from ops.builtin.analysis_ops import _set_join
from ops.constants import PCT_DEN_COL
from ops.errors import RuleValidationError
from ops.frame_ops import join_frames, union_frames


def run(df, step):
    return rule_eval.apply_step(df, step)


@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_p1_4_fmt_num_nonfinite(value):
    assert fmt_num(value) == "—"


def test_p1_4_fmt_num_preserves_normal_formats():
    assert fmt_num(1234567) == "1,234,567"
    assert fmt_num(1.25) == "1.25"
    assert fmt_num(1e-5) == "0.00001"


def test_p1_2_pct_zero_denominators_are_undefined():
    empty, note = run(pd.DataFrame({"x": []}), {
        "op": "pct", "scope": "condition", "condition": {"column": "x", "operator": "gt", "value": 0},
    })
    assert empty["占比"].isna().all()
    assert "未定义" in note

    df = pd.DataFrame({"g": ["a", "a", "b", "b"], "x": [0, 0, 2, 3]})
    overall, _ = run(df, {"op": "pct", "scope": "overall", "column": "x", "by": ["g"], "alias": "p"})
    assert overall["p"].tolist() == pytest.approx([0, 0, 40, 60])
    assert (overall[PCT_DEN_COL] == 5).all()

    zero, _ = run(pd.DataFrame({"g": ["a", "a"], "x": [0, 0]}), {
        "op": "pct", "scope": "overall", "by": ["g"], "column": "x", "alias": "p",
    })
    assert zero["p"].isna().all()
    assert (zero[PCT_DEN_COL] == 0).all()
    cumulative, _ = run(pd.DataFrame({"g": ["a", "b"], "x": [1, -1]}), {
        "op": "pct", "scope": "overall", "by": ["g"], "column": "x", "alias": "p", "cumulative": True,
    })
    assert cumulative["p"].isna().all()


def test_p1_2_pct_group_preserves_denominator_and_valid_sum():
    df = pd.DataFrame({"g": ["a", "a", "b", "b"], "v": ["x", "x", "y", "z"],
                       "n": [1, 1, 2, 0]})
    out, note = run(df, {"op": "pct", "scope": "group", "by": ["g", "v"], "within": ["v"],
                         "column": "n", "alias": "p"})
    assert out.loc[out.v == "z", "p"].isna().all()
    assert out.loc[out.v == "z", PCT_DEN_COL].iloc[0] == 0
    assert out.loc[out.v == "x", "p"].tolist() == pytest.approx([50, 50])
    assert out.loc[out.g == "b", "p"].sum() == pytest.approx(100)
    assert "未定义" in note


@pytest.mark.parametrize("method", ["minmax", "zscore", "rank_pct"])
@pytest.mark.parametrize("values", [[5, 5, 5], [np.nan, np.nan, np.nan]])
def test_p1_3_normalize_degenerate_is_nan(method, values):
    df = pd.DataFrame({"x": values, "keep": [1, 2, 3]})
    out, note = run(df, {"op": "normalize", "column": "x", "method": method, "into": "z"})
    if method == "rank_pct" and pd.notna(values[0]):
        assert out["z"].tolist() == pytest.approx([2 / 3, 2 / 3, 2 / 3])
    else:
        assert out["z"].isna().all()
        assert "无方差" in note
    assert out["keep"].tolist() == [1, 2, 3]


def test_p1_3_normalize_matches_formula_and_overwrites():
    df = pd.DataFrame({"x": [1.0, 2.0, np.nan, 6.0], "x_minmax": [9.0] * 4})
    out, _ = run(df, {"op": "normalize", "column": "x", "method": "minmax", "into": "x_minmax"})
    assert out["x_minmax"].iloc[:2].tolist() == pytest.approx([0, 0.2])
    assert pd.isna(out["x_minmax"].iloc[2]) and out["x_minmax"].iloc[3] == pytest.approx(1.0)
    out, _ = run(df, {"op": "normalize", "column": "x", "method": "zscore", "into": "z"})
    expected = (df.x - df.x.mean()) / df.x.std(ddof=0)
    pd.testing.assert_series_equal(out["z"], expected, check_names=False)


@pytest.mark.parametrize("action", ["strip", "lower", "upper", "title", "pad", "slice", "replace", "regex_extract"])
def test_p1_11_string_actions_preserve_na(action):
    step = {"op": "string", "column": "s", "action": action, "into": "out"}
    if action == "replace":
        step["pattern"] = "a"
    elif action == "regex_extract":
        step["pattern"] = "(a)"
    if action == "slice":
        step["start"] = 0
    out, _ = run(pd.DataFrame({"s": [" a ", None]}), step)
    assert out["out"].isna().tolist() == [False, True]


def test_p1_11_string_cat_fill_na_is_opt_in():
    df = pd.DataFrame({"s": ["a", None]})
    out, _ = run(df, {"op": "string", "column": "s", "action": "cat", "suffix": "x", "into": "out"})
    assert out["out"].iloc[0] == "ax" and pd.isna(out["out"].iloc[1])
    all_na = run(pd.DataFrame({"s": [None]}), {
        "op": "string", "column": "s", "action": "cat", "suffix": "x", "into": "out",
    })[0]
    assert all_na["out"].isna().all()
    legacy, _ = run(df, {"op": "string", "column": "s", "action": "cat", "suffix": "x",
                         "into": "out", "fill_na": True})
    assert legacy["out"].tolist() == ["ax", "x"]


def test_p1_11_concat_preserves_na_unless_requested():
    df = pd.DataFrame({"a": ["x", None], "b": ["y", None]})
    out, _ = run(df, {"op": "concat", "columns": ["a", "b"], "sep": "-", "into": "out"})
    assert out["out"].iloc[0] == "x-y" and pd.isna(out["out"].iloc[1])
    legacy, _ = run(df, {"op": "concat", "columns": ["a", "b"], "sep": "-", "into": "out", "fill_na": True})
    assert legacy["out"].tolist() == ["x-y", ""]


def test_p1_12_union_strict_rejects_and_all_preserves():
    left = pd.DataFrame({"a": [1], "left": [2]})
    right = pd.DataFrame({"a": [3], "right": [4]})
    with pytest.raises(RuleValidationError) as exc:
        union_frames(left, right)
    assert "left" in str(exc.value) and "right" in str(exc.value)
    out, stats = union_frames(left, right, keep="all")
    assert list(out.columns) == ["a", "left", "right"]
    assert pd.isna(out.loc[0, "right"]) and pd.isna(out.loc[1, "left"])
    assert stats["left_only_columns"] == ["left"]
    assert stats["right_only_columns"] == ["right"]
    with pytest.raises(RuleValidationError):
        union_frames(left, right, keep="invalid")


def test_p1_12_join_keeps_keys_and_excludes_null_keys():
    left = pd.DataFrame({"k": [1.0, np.nan, 2.0], "v": ["a", "b", "c"]})
    right = pd.DataFrame({"rk": ["1.0", None], "label": ["hit", "null"]})
    original_left, original_right = left.copy(deep=True), right.copy(deep=True)
    out, stats = join_frames(left, right, left_on=["k"], right_on=["rk"])
    pd.testing.assert_frame_equal(left, original_left)
    pd.testing.assert_frame_equal(right, original_right)
    assert out["k"].tolist()[0] == 1.0 and pd.isna(out["k"].tolist()[1])
    assert out["label"].tolist()[:2] == ["hit", np.nan]
    assert out["rk"].tolist()[:2] == ["1.0", np.nan]
    assert stats["matched_left"] == 1
    assert stats["match_rate"] == pytest.approx(50.0)
    assert stats["unmatched_left"] == 1


def test_p1_12_join_match_rate_does_not_exceed_100():
    left = pd.DataFrame({"k": ["a", "b"]})
    right = pd.DataFrame({"k": ["a", "a"], "v": [1, 2]})
    out, stats = join_frames(left, right, left_on=["k"])
    assert len(out) == 3
    assert stats["match_rate"] == pytest.approx(50.0)
    assert stats["matched_left"] == 1


@pytest.mark.parametrize("kind", ["semi", "anti"])
def test_p1_12_set_joins_exclude_null_keys(kind):
    left = pd.DataFrame({"k": [np.nan, 1.0], "v": ["missing", "one"]})
    right = pd.DataFrame({"rk": [np.nan, "1.0"]})
    out, _ = _set_join(left, {"right": "r", "left_on": ["k"], "right_on": ["rk"]}, {"r": right}, kind)
    assert out["v"].tolist() == (["one"] if kind == "semi" else ["missing"])


def test_p1_13_dedupe_fuzzy_preserves_user_temp_column():
    df = pd.DataFrame({"name": ["XX有限公司", "XX公司", "YY集团"],
                       "_dedupe_key": ["keep", "keep", "keep"]})
    out, _ = run(df, {"op": "dedupe_fuzzy", "columns": ["name"]})
    assert out["_dedupe_key"].tolist() == ["keep", "keep"]
    assert len(out) == 2


def test_p1_13_dedupe_fuzzy_keeps_empty_keys():
    df = pd.DataFrame({"name": [None, None, "", "A", "A"]})
    out, _ = run(df, {"op": "dedupe_fuzzy", "columns": ["name"]})
    assert len(out) == 4
    assert out["name"].isna().sum() == 2


def test_p1_13_dedupe_fuzzy_multi_column_with_nulls():
    df = pd.DataFrame({
        "a": [None, None, "A", "A"],
        "b": [None, None, "B", "B"],
    })
    out, note = run(df, {"op": "dedupe_fuzzy", "columns": ["a", "b"]})
    assert len(out) == 3
    assert out.iloc[0].isna().all() and out.iloc[1].isna().all()
    assert out.iloc[2].tolist() == ["A", "B"]
    assert "空键保留" in note


@pytest.mark.parametrize("action", ["clip", "remove", "flag"])
def test_p1_14_constant_zscore_is_unchanged(action):
    df = pd.DataFrame({"x": [7, 7, 7], "row": [1, 2, 3]})
    out, note = run(df, {"op": "outlier", "column": "x", "method": "zscore", "action": action})
    assert out["x"].tolist() == [7, 7, 7]
    assert len(out) == 3
    assert "无方差" in note and "跳过" in note
    if action == "flag":
        assert list(out.columns) == list(df.columns)


def test_p1_14_constant_iqr_and_normal_clip():
    df = pd.DataFrame({"x": [1, 1, 1, 1, 100]})
    constant, _ = run(df.iloc[:4], {"op": "outlier", "column": "x", "method": "iqr", "action": "clip"})
    assert constant["x"].tolist() == [1, 1, 1, 1]
    clipped, _ = run(df, {"op": "outlier", "column": "x", "method": "zscore", "action": "clip", "threshold": 1})
    mean, std = df.x.mean(), df.x.std(ddof=0)
    expected = np.clip([1, 1, 1, 1, 100], mean - std, mean + std)
    assert clipped["x"].tolist() == pytest.approx(expected)
