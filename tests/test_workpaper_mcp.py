import base64
import io
from decimal import Decimal

import docx
import pytest
from tests.test_calculator_protocol import calc as calculator_fixture

calc = calculator_fixture


def send(peer, name, content):
    return peer.call("bonus_import", name=name, content_base64=base64.b64encode(content).decode())


def test_native_agent_revision_and_counterexample(calc):
    doc = docx.Document()
    doc.add_paragraph("季度维修工时奖")
    table = doc.add_table(rows=1, cols=2)
    table.cell(0, 0).text = "每件"
    table.cell(0, 1).text = "2.005"
    buf = io.BytesIO()
    doc.save(buf)
    rule = send(calc, "价目.docx", buf.getvalue())
    jobs = send(calc, "jobs.csv", b"day,qty\n2030-11-10,1\n2030-12-01,1\n2030-03-01,90\n")
    start = calc.call("bonus_draft", sources={"R": rule["source_id"], "S1": jobs["source_id"]})
    rev = start["revision"]
    evidence = calc.call("bonus_source", revision=rev, source="R", terms=["每件"])
    assert evidence["items"][0][-1] == ["每件", "2.005"]
    assert calc.call("bonus_source", revision=rev, source="S1", view="rows", columns=[2], offset=1, limit=1)[
        "items"
    ][0]["values"] == ["1"]
    patch = calc.call("bonus_capabilities")["workpaper"]["example"]
    patch["metrics"]["raw"] = ["原值", "M.qty*2.005", "价目"]
    patch["metrics"]["pay"] = ["奖金", "round(M.bad,2)", "制度"]
    bad = calc.call("bonus_draft", revision=rev, patch=patch, execute=True)
    assert bad["status"] == "invalid" and bad["revision"] != rev and "result_id" not in bad
    fix = dict(metrics={"pay": ["奖金", "round(M.raw,2)", "用户答复"]}, notes={"round": "每笔到分"})
    final = calc.call("bonus_draft", revision=bad["revision"], patch=fix, execute=True)
    assert final["status"] == "calculated" and final["total"] == "4.02" and not final["reviewed"]
    latest = calc.call("bonus_draft", revision=final["revision"], show=["sources", "files", "notes"])
    assert latest["metric_labels"]["pay"] == "奖金"
    assert latest["draft"]["sources"]["S1"] == jobs["source_id"]
    assert latest["draft"]["notes"] == {"round": "每笔到分"}
    assert (
        calc.call("bonus_draft", revision=bad["revision"], show=["metrics"])["draft"]["metrics"]["pay"][1]
        == "round(M.bad,2)"
    )
    report = calc.call("bonus_rollup", result_id=final["result_id"], group_by=[], measures=["原值", "奖金"])
    assert report["rows"] == 2
    row = report["items"][0]
    assert Decimal(row["each"]["原值"]) == Decimal("4.02") and Decimal(row["after_sum"]["原值"]) == Decimal(
        "4.01"
    )
    assert calc.call("bonus_export", result_id=final["result_id"])["sha256"]
    assert calc.call("bonus_draft", revision=rev, sources={"R": jobs["source_id"]})["status"] == "invalid"
    assert calc.call("bonus_source", revision=rev, source="other")["status"] == "invalid"


def test_multiple_diagnostics_and_read_only_recovery(calc):
    src = send(calc, "work.csv", b"day,qty\n2030-10-03,3\n")
    patch = calc.call("bonus_capabilities")["workpaper"]["example"]
    patch["metrics"]["pay"][1] = "round(M.qty,2"
    patch["metrics"]["tax"] = ["扣项", "M.qty *", "试算"]
    draft = calc.call("bonus_draft", sources={"S1": src["source_id"]}, patch=patch, execute=True)
    assert set(draft["syntax_errors"]) == {"pay", "tax"}
    assert "result_id" not in draft
    fixed = calc.call(
        "bonus_draft",
        revision=draft["revision"],
        execute=True,
        patch={"metrics": {"pay": ["金额", "round(M.qty,2)", "试算"], "tax": None}},
    )
    assert fixed["total"] == "3.00"
    # A persisted alias now resolves exactly like the label of this revision only.
    by_code = calc.call("bonus_rollup", result_id=fixed["result_id"], group_by=[], measures=["pay"])
    by_name = calc.call("bonus_rollup", result_id=fixed["result_id"], group_by=[], measures=["金额"])
    assert by_code == by_name and Decimal(by_code["items"][0]["sums"]["金额"]) == 3
    for unknown in ("tax", "unknown"):
        assert (
            calc.call("bonus_rollup", result_id=fixed["result_id"], group_by=[], measures=[unknown])["status"]
            == "invalid"
        )


def test_plain_instructions_and_slides(calc):
    import pptx

    pres = pptx.Presentation()
    slide = pres.slides.add_slide(pres.slide_layouts[0])
    slide.shapes.title.text = "一次验收"
    buf = io.BytesIO()
    pres.save(buf)
    a = send(calc, "规则.pptx", buf.getvalue())
    b = send(calc, "说明.md", "先按区域分组\n只算本季".encode())
    rev = calc.call("bonus_draft", sources={"a": a["source_id"], "b": b["source_id"]})["revision"]
    assert "一次验收" in str(calc.call("bonus_source", revision=rev, source="a")["items"])
    assert calc.call("bonus_source", revision=rev, source="b", terms=["本季"])["items"] == [
        ["2", "text", "只算本季"]
    ]


@pytest.mark.parametrize("formula", ["__import__('os')", "F.key.upper()", "[1,2][0]"])
def test_no_python_or_raw_paths(calc, formula):
    source = send(calc, "data.csv", b"day,qty\n2030-11-01,1\n")
    patch = calc.call("bonus_capabilities")["workpaper"]["example"]
    patch["metrics"]["pay"][1] = formula
    refusal = calc.call("bonus_draft", sources={"S1": source["source_id"]}, patch=patch, execute=True)
    assert refusal["status"] == "invalid" and "result_id" not in refusal
    assert calc.call("bonus_draft", revision="../other", show=["notes"])["status"] == "invalid"
