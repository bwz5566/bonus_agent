"""Both project-only and employee cases, without a provider or real business data."""

import asyncio
from hashlib import sha256
from io import BytesIO
import json
import os
from types import SimpleNamespace

from openpyxl import load_workbook
import pytest

from bonus_agent.mcp.python_book import reconcile
from bonus_agent.mcp.python_client import request
from bonus_agent.mcp.python_runtime import evaluate
from bonus_agent.mcp.plan_store import match_answers
from tools import bonus_gpt as host

wasi = pytest.mark.skipif(not os.getenv("BONUS_PYTHON_WASI"), reason="requires pinned WASI Python")


def data():
    return dict(
        projects=[dict(key="u", amount="5.01"), dict(key="v", amount="-0.01")],
        total="5",
        shares=[
            dict(key=k, name=name, amount=z, pending=pend, role="tech")
            for k, z in [("u", "2.505"), ("v", "-0.005")]
            for name, pend in [("Alex", False), ("reserve", True)]
        ],
        rounding="after_sum",
    )


@pytest.mark.parametrize(
    "error",
    [
        "name",
        "incomplete",
        "duplicate",
        "balance",
        "pending",
        "total",
        "nonfinite",
        "empty",
        "key",
        "implicit",
    ],
)
def test_invalid_money_or_identity_never_released(error):
    value = data()
    row = value["shares"][0]
    if error == "incomplete":
        value["shares"] = value["shares"][:2]
    if error == "duplicate":
        value["projects"][1]["key"] = "u"
    if error == "balance":
        row["amount"] = "2.509"
    if error == "name":
        row["name"] = " "
    if error == "nonfinite":
        row["amount"] = "NaN"
    if error == "total":
        value["total"] = 4
    if error == "empty":
        value["shares"] = []
    if error == "pending":
        row["pending"] = "False"
    if error == "key":
        row["key"] = "miss"
    if error == "implicit":
        del value["rounding"]
    with pytest.raises(ValueError):
        reconcile(value, True)


def test_rounding_modes_and_no_person_goal():
    assert reconcile(dict(projects=[dict(key="item", amount=0)], total=0), False)["total"] == 0
    obj = data()
    for sh in obj["shares"][2:]:
        sh["amount"] = "0.005"
    obj["projects"][1]["amount"] = "0.01"
    obj["total"] = "5.02"
    assert str(reconcile(obj, True)["named"]) == "2.51"
    assert str(reconcile(dict(obj, rounding="line"), True)["residual"]) == "-0.02"


def test_scoped_recall():
    bank = dict(goal="m", hashes={"f": "old"}, items=[dict(topic="currency", locator="p3", answer="EUR")])
    with pytest.raises(ValueError):
        match_answers({"f": "new"}, "m", bank)
    with pytest.raises(ValueError):
        match_answers(bank["hashes"], "z", bank)
    s = dict(
        bank=match_answers(bank["hashes"], "m", bank),
        known={},
        cells={},
        steps=[],
        inputs=dict(files={}),
        notes={},
        history=[host.message("user", "m")],
    )
    msg = host.dump(request(host, s, "fake", 10000))
    assert "EUR" not in msg and "currency" in msg


@wasi
def test_isolated_total_only_replay_and_revision_binding(tmp_path):
    from bonus_agent.mcp.calculator import Snapshots
    from bonus_agent.mcp.workpaper import workpaper
    from bonus_agent.mcp.python_book import notebook

    store = Snapshots(tmp_path, "test")

    def start(value):
        sid = store.import_bytes("orders.csv", b"order,fee\nA," + value)["source_id"]
        return workpaper(store, None, {"S1": sid}, {}, False, None)["revision"]

    revision = start(b"12")
    cell = "a=D(table('S1')[1][1]); report=dict(projects=[dict(key='A',amount=a)],total=a)"
    got = notebook(store, revision, None, {"run": cell}, "", "", False)
    nid = got["notebook_id"]
    audit = "a=D(table('S1')[1][1]); assert a==D(report['total']); print(a)"
    with pytest.raises(ValueError):
        notebook(store, start(b"120"), nid, None, "", audit, False)
    assert notebook(store, revision, nid, None, "", audit, True)["status"] == "invalid"
    assert notebook(store, revision, nid, None, "", audit, False)["status"] == "invalid"
    restored = notebook(store, revision, nid, None, "", "", False, restore=True)
    assert restored["preview_id"] == got["preview_id"] and restored["next_section"] == "coverage"
    shallow = notebook(
        store, revision, nid, None, "", "assert len(table('S1'))-1==len(report['projects']);print(1)", False
    )
    assert shallow["status"] == "invalid" and "key" in shallow["error"]
    partial = notebook(
        store,
        revision,
        nid,
        None,
        "",
        "assert table('S1')[1][0]==report['projects'][0]['key'];print(1)",
        False,
    )
    assert partial["status"] == "reviewed" and "result_id" not in partial
    for changed in ({"decision_id": "a" * 64}, {"section": "allocation"}):
        with pytest.raises(ValueError):
            notebook(
                store,
                revision,
                nid,
                None,
                "",
                audit,
                False,
                partial["preview_id"],
                partial["review_id"],
                **changed,
            )
    copied = notebook(
        store, revision, nid, None, "", audit, False, partial["preview_id"], partial["review_id"], "rules"
    )
    assert copied["status"] == "invalid" and "expect" in copied["error"]
    with pytest.raises(ValueError):
        store.export(partial["preview_id"], None)
    audit = "k,a=table('S1')[1];expect(k,a)"
    ok = notebook(
        store, revision, nid, None, "", audit, False, partial["preview_id"], partial["review_id"], "rules"
    )
    assert ok["status"] == "verified"
    assert ok["validation"]["rules"]["compared"] == 1
    assert store.export(ok["result_id"], None)["sha256"]
    assert store.export(ok["result_id"], None)["sha256"] == store.workbook(ok["result_id"])[0]


@wasi
def test_excel_units_and_formula_are_distinct():
    source = {"S": {"sheets": {"T": [[{"excel_ratio": "0.125"}, {"formula": "=B2*10"}]]}}}
    result = evaluate(
        sources=source,
        files={},
        changed=[],
        cells={},
        probe="print(D(table('S')[0][0])*D('1,000'),table('S')[0][1]['formula'])",
        audit="",
    )
    assert result["output"].strip() == "125.000 =B2*10"
    assert (
        "Invalid numeric"
        in evaluate(sources=source, files={}, changed=[], cells={}, probe="D('1,2')", audit="")["error"]
    )


@wasi
def test_isolated_guest_no_host_access(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_PRIVATE", "do not read")
    probe = tmp_path / "private"
    probe.write_text("private")

    def run(code):
        return evaluate(sources={}, files={}, changed=[], cells={}, probe=code, audit="")

    assert (
        run("import os;assert not os.getenv('TEST_PRIVATE'); print(os.listdir('/opt/lib'))")["output"].strip()
        == "['python315.zip']"
    )
    for code in [
        f"open({str(probe)!r}).read()",
        "open('/opt/lib/unsafe','w')",
        "import socket; socket.socket()",
        "import subprocess; subprocess.run(['pwd'])",
    ]:
        assert run(code)["failed"] == "probe"
    assert run("x=42")["output"] == ""
    assert "NameError" in run("print(x)")["error"]
    assert "项目" in run("print('项目',money('5.555'))")["output"]


@wasi
def test_earlier_edit_output_and_real_binding_shapes_survive_replay():
    got = evaluate(
        sources={},
        files={},
        cells={"first": "units=[1,2,3];print(sum(units))", "second": "print(99)"},
        changed=["first"],
        probe="",
        audit="",
    )
    assert got["output"].strip() == "6"
    assert got["bindings"] == {"units": ["list", 3]}


@wasi
def test_actual_http_recovery_and_export(tmp_path, monkeypatch):
    file = tmp_path / "repairs.csv"
    file.write_text("zone,item,qty\nE,a,3\nE,b,7\nW,c,1\n", encoding="utf8")
    bank = tmp_path / "bank.json"
    bank.write_text(
        json.dumps(
            dict(
                goal="repairs",
                hashes={file.name: sha256(file.read_bytes()).hexdigest()},
                items=[dict(topic="fees", locator="work order", answer="fixed amount")],
            )
        ),
        encoding="utf8",
    )
    args = SimpleNamespace(
        work=tmp_path / "one",
        files=[file],
        request="repairs",
        limit=1000000,
        secrets=None,
        model="fake",
        review_model="independent",
        allocation=True,
        auto_export=True,
        consult=False,
        focus=False,
        report=False,
        reply=None,
        download=None,
        prepare_only=False,
        answer_bank=bank,
        python=True,
    )

    def saved():
        return json.loads((args.work / "chat.json").read_bytes())

    first = "rows=table('S1')[1:]\nweights={r[1]:D(r[2])for r in rows}\nprint(weights)"
    report = """projects=[dict(key=k,amount=n*2,qty=n)for k,n in weights.items()]
shares=[dict(key=p["key"],name="=1+2",role="service",amount=p["amount"]) for p in projects]
report=dict(projects=projects,total=22,shares=shares,rounding="after_sum",excel=dict(formulas=dict(amount="qty*2"),drivers=["qty"],share="project"))"""
    steps = [
        ("recall_answer", dict(topics=["fees"])),
        ("bonus_python", dict(cell="inputs", code=first)),
        ("bonus_python", dict(cell="inputs", code="1/0")),
        ("bonus_python", dict(cell="probe", code="print(len(weights))")),
        (
            "ask_user",
            dict(questions=[dict(source="protocol", question="Which price?", impact="affects all jobs")]),
        ),
        ("bonus_python", dict(cell="program", code=report)),
        ("bonus_python", dict(cell="audit", code="assert False")),
        ("bonus_python", dict(cell="audit", code="if False: assert False\nprint('ok')")),
        (
            "bonus_python",
            dict(
                cell="audit",
                code="report['total']=2\nassert len(report['projects'])==len(table('S1'))-1\nprint('ok')",
            ),
        ),
        (
            "bonus_python",
            dict(
                cell="audit",
                code="assert {r[1] for r in table('S1')[1:]}=={p['key'] for p in report['projects']};print('coverage ok')",
            ),
        ),
        (
            "bonus_python",
            dict(
                cell="audit",
                code="for r in table('S1')[1:]: expect(r[1],D(r[2])*2)",
            ),
        ),
        (
            "bonus_python",
            dict(
                cell="audit",
                code="assert {(r[1],'=1+2','service'):D(r[2])*2 for r in table('S1')[1:]}=={(s['key'],s['name'],s['role']):D(s['amount'])for s in report['shares']}; print('shares ok')",
            ),
        ),
    ]
    stopped = []

    async def fake(api, meter, req, key):
        st = saved()
        i = len(st["events"])
        assert "qty" in str(req) and "item" in str(req)
        assert req["model"] == ("independent" if i>=6 else "fake")
        if i == 2:
            assert st["steps"][1]["advance"] and st["outcomes"]["inputs"]["variables"]["weights"] == [
                "dict",
                3,
            ]
        if i:
            assert "fixed amount" in str(req)
        if i >= 5:
            assert "use 2" in str(req)
        if i == 3:
            assert st["cells"]["inputs"] == first and "ZeroDivisionError" in str(req)
        if i == 4:
            assert st["steps"][-1]["feedback"]["output"].strip() == "3"
            assert "ZeroDivisionError" in str(req)
        if 6 < i <= 9:
            assert st["steps"][-1]["feedback"]["status"] == "invalid"
        if i == 9:
            assert "changed the report" in st["steps"][-1]["feedback"]["error"]
        if i in (10, 11):
            assert st["steps"][-1]["feedback"]["status"] == "reviewed"
            assert st["preview"]["next_section"] == ("rules" if i == 10 else "allocation")
            assert st["steps"][-1]["advance"]
            assert "saved_python" not in str(req)
            if i == 10 and not stopped:
                stopped.append(st["preview"]["review_id"])
                raise host.SessionStop("offline test interruption")
            if i == 10:
                assert st["preview"]["review_id"] == stopped[0]
        name, vals = steps[i]
        return dict(
            id=str(i),
            model=req["model"],
            usage={},
            output=[dict(name=name, type="function_call", call_id=str(i), arguments=json.dumps(vals))],
        )

    monkeypatch.setattr(host, "credential", lambda *_: "fake")
    monkeypatch.setattr(host, "complete", fake)
    asyncio.run(host.resilient_run(args))
    assert saved()["pending"] and not list(args.work.glob("*.xlsx"))
    args.request = args.files = args.answer_bank = None
    args.reply = "use 2"
    with pytest.raises(host.SessionStop, match="offline test interruption"):
        asyncio.run(host.resilient_run(args))
    assert saved()["status"] == "review_interrupted" and saved()["preview"]["passed"] == ["coverage"]
    assert saved()["preview"]["next_section"] == "rules" and not list(args.work.glob("*.xlsx"))
    args.reply = None
    asyncio.run(host.resilient_run(args))
    meta = saved()["artifact"]
    payload = (args.work / meta["saved_attachment"]).read_bytes()
    assert sha256(payload).hexdigest() == meta["sha256"]
    wb = load_workbook(BytesIO(payload), data_only=False)
    assert wb["人员汇总"]["B2"].data_type == "s"
    assert wb["人员汇总"]["D2"].value == "=SUMIF('分配明细'!$A$2:$A$4,A2,'分配明细'!$F$2:$F$4)"
    assert wb["人员汇总"]["E2"].data_type == "f"
    wb.close()
    wb = load_workbook(BytesIO(payload), data_only=True)
    assert wb["人员汇总"]["E2"].value == 22 and wb["核算汇总"]["B5"].value == 0
    wb.close()
    assert saved()["status"] == "exported"
    assert saved()["verified"]["passed"] == ["coverage", "rules", "allocation"]
