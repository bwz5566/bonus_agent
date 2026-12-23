"""Release checks must not depend on workbook ordering or a browser's last refresh."""

from types import SimpleNamespace
import pytest
from hypothesis import given, strategies as st
from unittest.mock import patch

from bonus_agent import case, compare
from bonus_agent.web import create_app
from fastapi.testclient import TestClient


def table(sheet, amount):
    return SimpleNamespace(
        sheet=sheet,
        headers=["编号", "期望奖金"],
        rows=[(2, ["E1", amount]), (3, ["E2", 100]), (4, ["E3", 100])],
        totals=[],
    )


def check(tables):
    result = SimpleNamespace(
        nodes={i: SimpleNamespace(key=i, final=100, level=1) for i in ["E1", "E2", "E3"]},
        people=[],
        rollups={},
        payouts={},
    )
    with patch.object(compare, "detect", return_value=tables):
        return compare.compare_expected({"S": {"R0": result}}, "fixture.xlsx")[0]


@given(st.integers(101, 1000000))
def test_conflict_never_passes_in_either_order(other):
    a, b = table("A", 100), table("B", other)
    for tables in [[a, b], [b, a]]:
        m = check(tables)
        assert not m.ok
        assert (m.matched, m.total) == (2, 3)
        text = " ".join(compare.report([m]))
        assert all(x in text for x in ["E1", "A", "B", "冲突"])


def test_duplicate_agreement_not_counted_twice():
    m = check([table("A", 100), table("B", 100)])
    assert m.ok and m.total == 3


def test_undelivered_round_cannot_be_confirmed_even_with_matching_version(tmp_path):
    r = {"n": 4, "status": "OK", "outputs": {}, "financial_digest": {"A": "800", "B": "200"}}
    case.save_case(tmp_path, {"rounds": [r]})
    with pytest.raises(case.DeliveryError, match="校验记录不完整"):
        case.confirm(tmp_path, "user", save_template=False, expected_version=case.confirmation_version(r))
    assert not case.load_case(tmp_path).get("confirmed")


def test_round_guard_binds_same_total_different_people_and_rejects_double_click(tmp_path):
    # Keep the same actual summary file and total so only the recipients change.
    report = tmp_path / "summary.json"
    report.write_text('{"total": "1000"}', encoding="utf8")
    r = {"n": 4, "status": "OK", "outputs": case.output_manifest({"summary": report}, {}),
         "financial_digest": {"A": "800", "B": "200"}}
    case.save_case(tmp_path, {"rounds": [r]})
    old = case.confirmation_version(r)
    r["financial_digest"] = {"A": "200", "B": "800"}
    case.save_case(tmp_path, {"rounds": [r]})
    for version in (old, ""):
        with pytest.raises(case.ConfirmError, match="结果已变化或缺少版本"):
            case.confirm(tmp_path, "user", save_template=False, expected_version=version)
    assert not case.load_case(tmp_path).get("confirmed")
    new = case.confirmation_version(r)
    case.confirm(tmp_path, "user", save_template=False, expected_version=new)
    with pytest.raises(case.ConfirmError, match="本版结果已确认"):
        case.confirm(tmp_path, "user", save_template=False, expected_version=new)
    assert len(case.load_case(tmp_path)["confirmations"]) == 1


def test_other_award_cannot_turn_on_cross_case_memory(tmp_path):
    app = create_app(tmp_path, lambda: None)
    store = app.state.store
    store.users.add("operator", "A1234567890!", ["editor"])
    cid = store.create(
        "test",
        "operator",
        "other_bonus",
        memory=False,
        period="2026-09",
        award_target="季度奖",
        execution="adaptive",
    )
    with TestClient(app) as c:
        c.post(
            "/login", data={"username": "operator", "password": "A1234567890!"}, follow_redirects=False
        )
        url = f"/cases/{cid}"
        assert "name='edit_memory'" not in c.get(url).text
        r = c.post(
            url + "/period",
            data={
                "csrf": store.csrf(c.cookies["bonus_session"]),
                "period": "2026-09",
                "edit_memory": "1",
                "memory": "1",
            },
            follow_redirects=False,
        )
        assert r.status_code == 303 and not store.meta(cid)["memory"]
        (store.dir(cid) / "materials" / "period.md").write_text("核算期间：2026-08", encoding="utf8")
        assert (
            app.state.runner.period_report(cid, {**store.meta(cid), "memory": True})["memory"] is False
        )
