"""Exercise both the MCP wire boundary and authenticated spreadsheet delivery."""
import base64
import hashlib
from io import BytesIO
import os
from pathlib import Path
import secrets
import tomllib

import pytest

pytest.importorskip("mcp.server")
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from bonus_agent.mcp.calculator import Snapshots
from bonus_agent.mcp.workpaper import workpaper
from bonus_agent.web import Store, create_app
from tests.test_mcp_service import PW, Peer

ORIGIN = "http://127.0.0.1:8123"
DATA = b"job,qty\nL1,8\nL2,0\nL3,-2\n"


def test_chunked_host_to_mcp_over_request_limit(python_peer, monkeypatch, tmp_path):
    import asyncio
    import json
    from types import SimpleNamespace
    from integrations import openwebui_bonus_uploader as uploader
    peer, store = python_peer
    raw = b"id,description\n" + b"".join(str(i).encode() + b"," + b"a"*7400 + b"\n" for i in range(780))
    assert len(base64.b64encode(raw)) > 6 * 1024**2
    path = tmp_path / "large.csv"
    path.write_bytes(raw)
    plugin = uploader.Tools()
    plugin.valves.prefer_mcp = True
    plugin.valves.openwebui_user_id = "bound"
    rec = SimpleNamespace(id="f", filename=path.name, path=str(path), user_id="bound")
    monkeypatch.setattr(uploader, "_storage", lambda: (SimpleNamespace(get_file_by_id=lambda k: rec),None))
    monkeypatch.setattr(uploader, "_client", lambda *_: pytest.fail("no web password, no other connection"))
    client = object()
    calls = []

    async def send(**kw):
        assert len(kw["content_base64"]) <= 4 * 1024**2
        result = peer.call("bonus_import", **kw)
        calls.append(result)
        return [dict(type="text",text=json.dumps(result))]

    tool = dict(type="mcp", callable=send, client=client,
                spec={"parameters":{"properties":{"part":{}}}})
    reply = json.loads(asyncio.run(plugin.import_bonus_tables(
        [path.name], __files__=[{"id":"f"}], __user__={"id":"bound"},
        __metadata__={"tools":{"bonus_agent_bonus_import":tool}, "mcp_clients":{"bonus_agent":client}})))
    assert reply["ok"] and len(calls) == 2 and "source_id" not in calls[0]
    assert reply["tables"][0]["parts"] == len(calls)
    assert store.source(calls[-1]["source_id"])["sheets"]["CSV"][-1][0] == "779"
    assert calls[-1]["sha256"] == hashlib.sha256(raw).hexdigest()
    assert not list((store.root / "incoming").glob("*.part"))


def test_part_order_replay_and_integrity(tmp_path):
    from bonus_agent.mcp import incoming
    from bonus_core.engine.adaptive import ProgramError
    store, other = Snapshots(tmp_path,"one"), Snapshots(tmp_path,"two")
    chunk = b"x"*incoming.PART_BYTES
    digest = hashlib.sha256(chunk+b"!").hexdigest()
    def put(owner, offset, data, **kw):
        meta = dict(sha256=digest, offset=offset, size=len(chunk)+1)
        return owner.upload("data.txt",base64.b64encode(data).decode(),{**meta,**kw})
    for kw in [dict(size=True),dict(size=51*1024**2),dict(sha256="../file"),dict(size=1)]:
        with pytest.raises(ProgramError):
            put(store,0,chunk,**kw)
    first = put(store,0,chunk)
    assert first["next_offset"] == len(chunk) and first == put(store,0,chunk)
    for owner,off,body in [(other,len(chunk),b"!"),(store,0,b"z"*len(chunk)),(store,2,b"!"),(store,len(chunk),b"?")]:
        with pytest.raises(ProgramError):
            put(owner,off,body)
    assert not list(store.root.glob("tables/*"))
    assert not list(store.root.glob("incoming/*.part"))


def test_role_labels_stay_with_notebook_and_replay(python_peer,monkeypatch):
    from bonus_agent.mcp import python_book
    peer, store = python_peer
    sid = store.import_bytes("jobs.csv",DATA)["source_id"]
    rev = peer.call("bonus_draft",sources={"S1":sid})["revision"]
    label = {"inspector":"质检员", "owner":"责任人"}
    def mock(**kwargs):
        return {"report":dict(projects=[dict(key="x",amount=9)],total=9,rounding="line",
               shares=[dict(key="x",role=role,name="Same",amount=val)
                       for role,val in (("inspector",9),("责任人",0))])}
    monkeypatch.setattr(python_book,"evaluate",mock)
    args=dict(revision=rev,cells={"demo":"pass"},people_required=True)
    out=peer.call("bonus_python",**args,role_labels=label)
    assert out["status"]=="preview" and out["example_share"]["role"]=="质检员"
    stored=__import__("json").loads(store._load("python_previews",out["preview_id"]))
    assert [s["role"] for s in stored["report"]["shares"]]==["质检员","责任人"]
    args["notebook_id"]=out["notebook_id"]
    assert peer.call("bonus_python",**args)["preview_id"]==out["preview_id"]
    for bad in ({"inspector":"审核人"},{"inspector":"owner","owner":"other"},{"a":"same","b":"same"},{}):
        assert peer.call("bonus_python",**args,role_labels=bad)["status"]=="invalid"
    del args["notebook_id"]
    assert peer.call("bonus_python",**args,role_labels={"owner":"责任人"})["status"]=="invalid"


@pytest.fixture
def python_peer(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_PUBLIC_WEB_URL", ORIGIN + "/")
    monkeypatch.setenv("BONUS_PYTHON_WASI", os.environ.get("BONUS_PYTHON_WASI") or "unused.zip")
    store = Store(tmp_path)
    store.users.add("ops", PW, ["editor"])
    token = secrets.token_urlsafe(40)
    app = create_app(tmp_path, lambda: pytest.fail("Unexpected model call"), mcp_user="ops", mcp_token=token)
    with TestClient(app, base_url=ORIGIN) as client:
        peer = Peer(client, token)
        peer.route = "/mcp"
        yield peer, Snapshots(tmp_path, "ops")


def test_tool_selection_follows_live_mount(python_peer, monkeypatch):
    peer, _ = python_peer
    monkeypatch.delenv("BONUS_PYTHON_WASI")
    cap = peer.call("bonus_capabilities")
    assert cap["preferred_tool"] == "bonus_python"
    assert cap["download_origin"] == ORIGIN
    assert cap["python"]["binding"]["execute"] is False
    assert cap["python"]["formula_required"] is True
    manifest = Path(__file__).resolve().parents[1] / "pyproject.toml"
    assert cap["version"] == tomllib.loads(manifest.read_text("utf-8"))["project"]["version"]
    source_id = peer.call("bonus_import",name="lines.csv",content_base64=base64.b64encode(DATA).decode())["source_id"]
    binding = peer.call("bonus_draft",sources={"S1":source_id})
    assert binding["python_binding"]["ready"] and binding["python_binding"]["next_tool"] == "bonus_python"


def test_persisted_report_pagination_and_identity(python_peer):
    peer, store = python_peer
    data = dict(
        total="1.01",
        projects=[dict(key="X", amount="1.005", units=9), dict(key="Y", amount=0, units=0)],
        shares=[dict(key=k, name="A", role=r, amount=a, pending=p) for k, r, a, p in
                [("X","seller","0.505",False),("X","other","0.5",True),("Y","seller",0,False)]],
        rounding="after_sum",
    )
    rid = store._record(dict(python_report=data, summary=dict(stage="python", reviewed=False, total="1.01")))["result_id"]

    def read(view, **kw):
        return peer.call("bonus_read", result_id=rid, view=view, **kw)

    rows = read("objects", limit=1)
    assert rows["items"] == data["projects"][:1] and rows["next_offset"] == 1 and rows["count"] == 2
    assert read("objects", offset=1)["items"] == data["projects"][1:]
    assert read("records")["items"] == data["shares"]
    who = read("people")["items"]
    assert [(r["name"],r["pending"],r["amount"]) for r in who] == [("A",False,"0.51"),("A",True,"0.50")]
    assert read("summary")["total"] == "1.01" and read("summary")["reviewed"] is False
    assert read("formulas")["count"] == 0
    for view in ("excluded", "rates", "bindings", "plan"):
        msg = read(view)
        assert msg["status"] == "invalid" and view in msg["error"]["message"]
    for tool, params in (("bonus_check_claims", dict(claims=[], view="population")),
                         ("bonus_trace",dict(key="X",metric="amount"))):
        assert "bonus_read" in peer.call(tool, result_id=rid, **params)["error"]["message"]
    assert read("objects")["count"] == 2
    (store.root / "results" / rid).write_text("{}",encoding="utf8")
    assert read("objects")["status"] == "invalid"


@pytest.mark.parametrize("where", [True, False, {"typo":"all"}])
def test_filter_does_not_blame_the_metric(tmp_path, where):
    store = Snapshots(tmp_path, "a")
    sid = store.import_bytes("jobs.csv", DATA)["source_id"]
    patch = dict(period="2030", primary="jobs", keys=["$row"], where=where,
                 tables={"jobs":{"source":"S1","fields":{"qty":[2,"number"]}}},
                 metrics={"qty":["units","q('$project','unique',F.qty)","jobs column 2"]},
                 amount="qty",digits=2)
    out = workpaper(store, None, {"S1":sid}, patch, True, None)
    if where is True:
        assert out["status"] == "calculated" and out["total"] == "6.00", out
    elif where is False:
        assert "5000" not in out.get("error", {}).get("message","") and out.get("total") != "6.00"
    else:
        assert out["status"] == "invalid" and "where" in out["error"]["message"]


@pytest.mark.skipif(not os.environ.get("BONUS_PYTHON_WASI"), reason="Requires pinned interpreter")
def test_end_to_end_review_read_export_login(python_peer):
    peer, _ = python_peer
    sid = peer.call("bonus_import", name="jobs.csv", content_base64=base64.b64encode(DATA).decode())["source_id"]
    draft = peer.call("bonus_draft", sources={"S1":sid})
    args = dict(revision=draft["revision"],formula_required=True)
    code = """rows=table('S1')[1:]
items=[dict(key=k,units=D(n),price=2,amount=D(n)*2) for k,n in rows]
report=dict(projects=items,total=sum(i['amount'] for i in items))"""
    got = peer.call("bonus_python", **args, cells={"base":code})
    assert got["needs_excel"] and "drivers" in got["excel_guide"]
    args["notebook_id"] = got["notebook_id"]
    cfg = "report['excel']=dict(formulas={'amount':'units*price'},drivers=['units','price'])"
    got = peer.call("bonus_python", **args, cells={"formula":cfg})
    assert got["status"] == "preview", got
    args.update(notebook_id=got["notebook_id"], preview_id=got["preview_id"])
    assert peer.call("bonus_read", result_id=got["preview_id"])["status"] == "invalid"
    a = "assert {r[0] for r in table('S1')[1:]}=={p['key'] for p in report['projects']}"
    coverage = peer.call("bonus_python", **args, section="coverage", audit=a)
    assert coverage["status"] == "reviewed", coverage
    final = peer.call("bonus_python", **args, section="rules", review_id=coverage["review_id"],
                      audit="for k,n in table('S1')[1:]: expect(k,D(n)*2)")
    assert final["status"] == "verified", final
    rid = final["result_id"]
    records = peer.call("bonus_read",result_id=rid,view="objects")
    assert [(p["key"],str(p["amount"])) for p in records["items"]] == [("L1","16"),("L2","0"),("L3","-4")]
    assert peer.call("bonus_read",result_id=rid,view="people")["count"] == 0
    assert peer.call("bonus_read",result_id=rid,view="formulas")["items"][0]["expression"] == "units*price"
    assert peer.call("bonus_read",result_id=rid)["total"] == "12.00"
    link = peer.call("bonus_export",result_id=rid)
    assert link["download_link"] == ORIGIN + link["download_path"]
    web = peer.http
    first = web.get(link["download_link"],follow_redirects=False)
    assert first.status_code == 303 and first.headers["location"].startswith("/login?next=")
    book = web.post("/login",data=dict(username="ops",password=PW,next=link["download_path"]),follow_redirects=True)
    assert book.status_code == 200 and hashlib.sha256(book.content).hexdigest()==link["sha256"]
    assert load_workbook(BytesIO(book.content))["项目明细"]["B2"].data_type == "f"
    assert load_workbook(BytesIO(book.content),data_only=True)["核算汇总"]["B2"].value == 12
