"""Source-only regression cases. No case-specific rules or paid calls."""

from decimal import Decimal
from io import BytesIO

import pytest
from openpyxl import load_workbook
from bonus_agent.mcp.python_book import reconcile
from bonus_agent.mcp.python_review import _challenges


def sample():
    return dict(
        projects=[
            dict(key=k, qty=v, rate="0.5", month=m, base=v * 2, amount=v)
            for k, v, m in [("x", 10, "A"), ("y", 0, "A"), ("z", -2, "B")]
        ],
        shares=[
            dict(key=k, name=name, role="worker", amount=v * f, fraction=f)
            for k, v in [("x", 10), ("y", 0), ("z", -2)]
            for name, f in [("one", 0.25), ("two", 0.75)]
        ],
        total=8,
        rounding="after_sum",
        excel=dict(
            formulas=dict(base="qty*2", amount="ROUND(base*rate,2)"),
            share="project*fraction",
            period="month",
            totals=["base"],
            drivers=["qty"],
        ),
    )


def test_missing_zero_is_not_balance():
    data = sample()
    data.pop("excel")
    data["shares"] = [s for s in data["shares"] if s["key"] != "y"]
    with pytest.raises(ValueError, match="零金额"):
        reconcile(data, True)


def test_missing_zero_challenge():
    mutations = dict(_challenges("allocation", sample()))
    assert len(mutations["zero_row"]["shares"]) == 5


def test_valid_dynamic_plan():
    assert reconcile(sample(), True)["total"] == Decimal("8")


@pytest.mark.parametrize(
    "bad",
    [
        "99",
        "base",
        "amount",
        "qty*0",
        "abs(qty)",
        "rate*20",
        "HYPERLINK(qty)",
        "__import__('os')",
        "qty.__class__",
        "qty[0]",
        "qty**9",
        "qty/0",
    ],
)
def test_unsafe_stale_and_wrong_formulas_rejected(bad):
    d = sample()
    d["excel"]["formulas"]["amount"] = bad
    with pytest.raises(ValueError):
        reconcile(d, True)


def render(d):
    import xlsxwriter
    from bonus_agent.mcp.python_projection import Projection

    proj = Projection(d, reconcile(d, bool(d.get("shares"))))
    buf = BytesIO()
    with xlsxwriter.Workbook(
        buf, {"in_memory": True, "strings_to_formulas": False, "strings_to_urls": False}
    ) as book:

        def tab(title, labels, widths):
            sh = book.add_worksheet(title)
            sh.write_row(0, 0, labels)
            return sh

        proj.render(book, tab, None, None, "abcd")
    proj.verify(buf.getvalue())
    return buf, proj


def test_dynamic_reference_and_periods_and_inert_names():
    d = sample()
    d["shares"][0]["name"] = "=unsafe()"
    buf, plan = render(d)
    wb = load_workbook(buf, data_only=False)
    assert wb.sheetnames[:2] == ["项目明细", "核算汇总"]
    assert wb["项目明细"]["B2"].value == "=ROUND((F2*D2),2)"
    assert wb["分配明细"]["F4"].value == "=('项目明细'!B3*H4)"
    assert wb["分配明细"]["D2"].data_type == "s"
    assert wb["分期汇总"]["B2"].value.startswith("=ROUND(SUMIF(")
    assert wb["项目明细"]["H2"].value == "='分配明细'!F2"
    assert wb["项目明细"]["J2"].value == "='分配明细'!F3"
    assert sum(c.data_type == "f" for c in wb["分配明细"]["F"]) == 6
    assert len(wb["分期汇总"]["A"]) == 4
    wb.close()
    # Same cached results cannot mask a substituted row formula.
    from zipfile import ZipFile

    tampered = BytesIO()
    with ZipFile(buf) as old, ZipFile(tampered, "w") as new:
        for it in old.infolist():
            block = old.read(it)
            if it.filename == "xl/worksheets/sheet1.xml":
                assert b"F2*D2" in block
                block = block.replace(b"F2*D2", b"F3*D3")
            new.writestr(it, block)
    with pytest.raises(ValueError, match="公式"):
        plan.verify(tampered.getvalue())


def test_derived_sumby_and_conditional_without_allocation():
    d = sample()
    for k in ("shares", "rounding"):
        d.pop(k)
    d["excel"]["formulas"].update(
        grouped="SUMBY(qty,month)",
        bucket="IF(qty==0,'skip','keep')",
        ratio="IF(qty==0,0,base/qty)",
    )
    d["excel"].pop("share")
    for r in d["projects"]:
        r.update(
            grouped=10 if r["month"] == "A" else -2,
            bucket="skip" if not r["qty"] else "keep",
            ratio=2 if r["qty"] else 0,
        )
    buf, plan = render(d)
    wb = load_workbook(buf, data_only=True)
    assert wb["项目明细"]["G3"].value == 10
    assert wb["项目明细"]["H3"].value == "skip"
    assert wb["项目明细"]["I3"].value == 0
    assert "分配明细" not in wb.sheetnames
    wb.close()


def test_reject_missing_requested_column_and_unlinked_shares():
    d = sample()
    d["excel"]["required"] = ["qty"]
    with pytest.raises(ValueError, match="required"):
        reconcile(d, True)
    d["excel"]["required"] = ["base"]
    d["excel"]["share"] = "fraction"
    with pytest.raises(ValueError, match="project"):
        reconcile(d, True)
    d["excel"]["share"] = "project * fraction"
    d["shares"][0]["fraction"] = 0.3
    with pytest.raises(ValueError, match="联动"):
        reconcile(d, True)


def test_formula_stage_is_sticky_and_resumable(monkeypatch):
    from bonus_agent.mcp import python_book as api
    from types import SimpleNamespace

    saved = {}
    store = SimpleNamespace(
        _save=lambda t, value: saved.setdefault((t, api.digest(value)), value) and api.digest(value),
        _load=lambda t, k: saved[t, k],
    )
    monkeypatch.setattr(api, "load", lambda *a: {"sources": {}, "files": {}})

    def replay(**kw):
        d = sample()
        if "layout" not in kw["cells"]:
            d.pop("excel")
        return {"report": d}

    monkeypatch.setattr(api, "evaluate", replay)
    first = api.notebook(store, "a", None, {"raw": "1"}, "", "", True, formula_required=True)
    assert first["status"] == "saved" and first["needs_excel"] and "preview_id" not in first
    key = first["notebook_id"]
    with pytest.raises(ValueError, match="预览"):
        api.notebook(store, "a", key, {}, "", "assert True", True)
    again = api.notebook(store, "a", key, {"other": "1"}, "", "", True)
    assert again["needs_excel"] and "preview_id" not in again
    ready = api.notebook(store, "a", key, {"layout": "1"}, "", "", True)
    assert ready["status"] == "preview" and ready["zero_challenge"]
    assert ready["next_section"] == "coverage" and ready["preview_id"]


def test_missing_numeric_cache_cannot_pass():
    import re
    from zipfile import ZipFile

    buf, plan = render(sample())
    tampered = BytesIO()
    with ZipFile(buf) as old, ZipFile(tampered, "w") as new:
        for it in old.infolist():
            block = old.read(it)
            if it.filename == "xl/worksheets/sheet1.xml":
                block, count = re.subn(rb"</f><v>[^<]+</v>", b"</f><v/>", block, count=1)
                assert count
            new.writestr(it, block)
    with pytest.raises(ValueError, match="缓存值"):
        plan.verify(tampered.getvalue())


def test_snapshot_amounts_are_not_published_as_live_results():
    d = sample()
    for p in d["projects"]:
        p.update(
            {"worker 金额": str(p["amount"]), "旧合计": str(p["amount"]), "delta": "0.00", "分类": "P"}
        )
    for r in d["shares"]:
        r.update({"重复结算": r["amount"], "raw_fraction": 100 * r["fraction"]})
    buf, proj = render(d)
    b = load_workbook(buf)
    headers = {c.value for c in b["项目明细"][1]}
    assert not headers & {"worker 金额", "旧合计", "delta"}
    assert "分类" in headers
    assert not {c.value for c in b["分配明细"][1]} & {"重复结算", "raw_fraction"}
    assert set(proj.plan["excluded"]["projects"]) == {"worker 金额", "旧合计", "delta"}


def test_editable_references_period_types_and_lineage():
    d = sample()
    for p in d["projects"]:
        p["month"] = "202501" if p["month"] == "A" else "202502"
    d["excel"]["formulas"]["group"] = "SUMBY(base,month)"
    for p in d["projects"]:
        p["group"] = 20 if p["month"] == "202501" else -4
    d["excel"].update(references=["rate"], required=["rate", "base"])
    buf, proj = render(d)
    b = load_workbook(buf)
    assert b["项目明细"]["D2"].value == "='输入参数'!B2"
    assert b["输入参数"]["B2"].value == 0.5
    assert b["项目明细"]["E2"].value == "202501"
    assert proj.plan["dependencies"]["amount"] == ["base", "rate"]
    assert set(proj.plan["affected"]["qty"]) == {"base", "amount", "group"}
    assert "参数与公式" in b.sheetnames


def test_no_ambiguous_dynamic_labels():
    d = sample()
    d["projects"][0]["worker 1 金额"] = "text"
    with pytest.raises(ValueError, match="重名"):
        reconcile(d, True)


def test_reject_share_that_is_constant_despite_referencing_project():
    d = sample()
    for s in d["shares"]:
        s["copy"] = s["amount"]
    d["excel"]["share"] = "project * 0 + copy"
    with pytest.raises(ValueError, match="联动"):
        reconcile(d, True)


def test_rehearse_recalculates_groups_and_destinations_without_mutation():
    import copy
    from bonus_agent.mcp.python_formulas import simulate

    d = sample()
    d["excel"]["formulas"].update(grouped="SUMBY(qty,month)")
    for r in d["projects"]:
        r.update(grouped=10 if r["month"] == "A" else -2)
    original = copy.deepcopy(d)
    trial = simulate(d, "x", "qty", "20")
    assert trial["report"]["projects"][1]["grouped"] == 20
    assert trial["totals"]["total"] == 18
    assert trial["totals"]["people"][0]["amount"] == Decimal("4.50")
    assert set(trial["changes"]) == {"amount", "base", "grouped"}
    for k in ["missing", "amount", "base", "month"]:
        with pytest.raises(ValueError):
            simulate(d, "x", k, "20")
    assert original == d


def test_bad_reference_and_labels_rejected():
    d = sample()
    d["excel"]["references"] = ["amount"]
    with pytest.raises(ValueError):
        reconcile(d, True)
    d["excel"].pop("references")
    d["excel"]["evidence"] = {"amount": "manual, page 2"}
    d["excel"]["dimensions"] = ["no_such_column"]
    with pytest.raises(ValueError):
        reconcile(d, True)


def test_literal_groups_are_not_excel_wildcards_or_numbers():
    d = sample()
    d["excel"]["formulas"]["billed"] = "SUMBY(qty,month)"
    for row, tag in zip(d["projects"], ["001", "1", "*"], strict=True):
        row.update(month=tag, billed=row["qty"])
    buf, proj = render(d)
    book = load_workbook(buf)
    assert "SUMPRODUCT(" in book["项目明细"][proj.plan["loc"]["billed"] + "2"].value
    assert "EXACT(" in book["分期汇总"]["B2"].value
    assert "EXACT(" in book["分期汇总"]["D2"].value
    assert book["项目明细"]["E2"].value == "001"
    book.close()


def test_reference_blank_cannot_act_as_numeric_zero():
    d = sample()
    d["projects"][1]["rate"] = None
    d["excel"]["references"] = ["rate"]
    with pytest.raises(ValueError, match="引用列 rate"):
        render(d)


def test_impact_tool_cannot_overwrite_the_verified_result(tmp_path):
    from bonus_agent.mcp.calculator import Snapshots, encode
    from bonus_agent.mcp.python_formulas import impact

    store = Snapshots(tmp_path, "private")
    data = sample()
    raw = encode(dict(python_report=data))
    rid = store._save("results", raw)
    result = impact(store, rid, "x", "qty", "20")
    assert result["status"] == "simulated" and result["approved"] is False
    assert Decimal(result["total"]) == 18 and result["changed_rows"]["amount"] == 1
    assert list((store.root / "results").iterdir()) == [store.root / "results" / rid]
    assert store._load("results", rid) == raw
