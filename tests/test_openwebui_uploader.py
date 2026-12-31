"""Binary upload exercises the actual login, CSRF, file store and MCP manifest."""
import asyncio
import base64
from contextlib import nullcontext
import hashlib
import json
from types import SimpleNamespace

import pytest

from integrations import openwebui_bonus_uploader as uploader


@pytest.mark.parametrize("mode", ["ok","direct","wrong_client","not_mcp","rejected","bad_receipt","no_tool","bad_password","lost_reply","large"])
def test_bound_mcp_on_connection_failure_only(upload, monkeypatch, mode):
    original, args, rec, f = upload
    plugin = uploader.Tools()
    plugin.valves = original.valves
    plugin.valves.prefer_mcp = mode in {"direct", "large"}
    calls = []
    if mode == "large":
        f.write_bytes(b"0" * (5 * 1024**2))

    def post(url, **kwargs):
        if mode == "direct":
            pytest.fail("MCP-first mode must not submit any login request")
        if mode == "bad_password":
            return SimpleNamespace(status_code=403)
        if mode == "lost_reply":
            raise uploader.httpx.ReadTimeout("sensitive details")
        raise uploader.httpx.ConnectError("sensitive details")

    async def send(name, content_base64):
        calls.append((name, base64.b64decode(content_base64)))
        info = dict(name=name, source_id="a"*64, sha256=hashlib.sha256(f.read_bytes()).hexdigest(), sheets={"CSV":3})
        if mode == "bad_receipt":
            info.update(sha256="1"*64)
        if mode == "rejected":
            info = {"status":"invalid","error":"sensitive details"}
        return [dict(type="text", text=json.dumps(info))]

    monkeypatch.setattr(uploader, "_client", lambda _:nullcontext(SimpleNamespace(post=post)))
    live = object()
    tool = dict(type="direct" if mode=="not_mcp" else "mcp", callable=send,
                client=object() if mode=="wrong_client" else live)
    args["__metadata__"] = {"tools": {} if mode=="no_tool" else {"bonus_agent_bonus_import":tool},
                             "mcp_clients":{"bonus_agent":live}}
    reply = asyncio.run(plugin.import_bonus_tables([rec.filename], **args))
    assert "sensitive details" not in reply and plugin.valves.password not in reply
    data = json.loads(reply)
    assert data["ok"] == (mode in ("ok","direct"))
    if mode == "direct":
        assert data["transport"] == "bonus_agent_bonus_import" and "notice" not in data
    if mode == "ok":
        assert data["transport"] == "bonus_agent_bonus_import" and "ConnectError" in data["notice"]
        assert data["tables"][0]["bytes"] == 6
    assert calls == ([(rec.filename,b"sample")] if mode in ("ok","direct","bad_receipt","rejected") else [])


@pytest.fixture
def upload(tmp_path, monkeypatch):
    plugin = uploader.LegacyTools()
    cfg = plugin.valves
    cfg.openwebui_user_id = "bound"
    cfg.username, cfg.password = "ops", "never-display-this"
    cfg.base_url = "http://127.0.0.1:8080"
    f = tmp_path / "stored.bin"
    f.write_bytes(b"sample")
    rec = SimpleNamespace(id="f1", user_id="bound", filename="原件.csv", path=str(f))
    files = SimpleNamespace(get_file_by_id=lambda fid: rec)
    monkeypatch.setattr(uploader, "_storage", lambda: (files, None))
    args = dict(__files__=[{"id": "f1", "path": "/not-used"}], __user__={"id": "bound"})
    return plugin, args, rec, f


@pytest.mark.parametrize("failure", ["user", "owner", "missing", "path", "history", "remote", "reference"])
def test_uploader_does_not_send_other_materials(upload, monkeypatch, failure):
    plugin, args, rec, f = upload
    monkeypatch.setattr(uploader, "_client", lambda *_: pytest.fail("unapproved network call"))
    if failure == "user":
        args["__user__"]["id"] = "other"
    if failure == "owner":
        rec.user_id = "other"
    if failure == "missing":
        args["filenames"] = [rec.filename, "unknown.xlsx"]
    if failure == "path":
        args["__files__"] = [{"path": str(f)}]
    if failure == "history":
        args["include_history"] = True
    if failure == "remote":
        args["__files__"][0]["type"] = "filesystem"
    if failure == "reference":
        args["area"] = "expected"
    raw = asyncio.run(plugin.upload_chat_files_to_bonus_case("a" * 12, **args))
    assert not json.loads(raw)["ok"]
    assert not any(s in raw for s in (str(f), "command", plugin.valves.password))


def test_uploader_does_not_return_exception_secrets(upload, monkeypatch):
    plugin, args, rec, f = upload
    def broken(timeout):
        raise RuntimeError(plugin.valves.password)
    monkeypatch.setattr(uploader, "_client", broken)
    names = asyncio.run(plugin.list_chat_files(**args))
    assert json.loads(names)["files"] == [{"name": rec.filename, "bytes": 6}]
    assert str(f) not in names
    raw = asyncio.run(plugin.upload_chat_files_to_bonus_case("a"*12, **args))
    assert not json.loads(raw)["ok"] and plugin.valves.password not in raw


def test_large_attachment_and_real_mcp_finalization(upload, tmp_path, monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    import secrets
    from fastapi.testclient import TestClient
    from bonus_agent.web import Store, create_app
    from tests.test_mcp_service import Peer, new, seal
    plugin, args, rec, f = upload
    data = b"unit,amount\n" + b"A,10\n" * 900000
    f.write_bytes(data)
    store = Store(tmp_path)
    store.users.add("ops", plugin.valves.password, ["editor", "approver"])
    key = secrets.token_urlsafe(40)
    app = create_app(tmp_path, lambda: pytest.fail("model call"), mcp_user="ops", mcp_token=key+"-calc", legacy_case_token=key)
    with TestClient(app, base_url=plugin.valves.base_url) as client:
        monkeypatch.setattr(uploader, "_client", lambda timeout: nullcontext(client))
        peer = Peer(client, key)
        cid = new(peer)["case_id"]
        raw = asyncio.run(plugin.upload_chat_files_to_bonus_case(cid, **args))
        result = json.loads(raw)
        assert result["ok"] and not result["verified"], result
        assert result["expected_files"] == [{"name": rec.filename, "bytes": len(data),
                                             "sha256": hashlib.sha256(data).hexdigest()}]
        current = peer.call("bonus_status", case_id=cid)
        assert seal(peer, current, result["expected_files"])["status"] == "READY"
        assert (store.dir(cid) / "materials" / rec.filename).read_bytes() == data

        f.write_bytes(b'changed')
        duplicate = asyncio.run(plugin.upload_chat_files_to_bonus_case(cid, **args))
        assert not json.loads(duplicate)["ok"]
        assert (store.dir(cid) / "materials" / rec.filename).read_bytes() == data


def test_openwebui_import_to_public_calculator_and_no_case(upload,tmp_path,monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    from fastapi.testclient import TestClient
    from bonus_agent.web import Store, create_app
    from tests.test_mcp_service import Peer
    from tests.test_calculator_protocol import query
    old,args,rec,f=upload
    plugin=uploader.Tools()
    plugin.valves=old.valves
    assert not hasattr(plugin,"upload_chat_files_to_bonus_case")
    data="区域,件数\n房间一,6\n房间二,18\n".encode()
    f.write_bytes(data)
    store=Store(tmp_path)
    store.users.add("ops",plugin.valves.password,["editor"])
    store.users.add("other","other-user-pw",["editor"])
    key="c"*48
    monkeypatch.setenv("BONUS_PUBLIC_WEB_URL", plugin.valves.base_url.rstrip("/") + "/")
    app=create_app(tmp_path,lambda:pytest.fail("model call"),mcp_user="ops",mcp_token=key)
    with TestClient(app,base_url=plugin.valves.base_url) as client:
        monkeypatch.setattr(uploader,"_client",lambda _:nullcontext(client))
        receipt=json.loads(asyncio.run(plugin.import_bonus_tables([rec.filename],**args)))
        assert receipt["ok"],receipt
        original=receipt["tables"][0]
        assert original["sha256"]==hashlib.sha256(data).hexdigest()
        peer=Peer(client,key)
        peer.route="/mcp"
        fields={"room":{"kind":"text","column":"区域"},"n":{"kind":"number","column":"件数"}}
        t={"sheet":"CSV","fields":fields,"source_id":original["source_id"]}
        plan={"period":"2030","tables":{"t":t},"population":{"dataset":"t","keys":[],"where":True},
              "metrics":{"n":query("$project","sum","n")},"digits":2,"amount":"n"}
        result=peer.call("bonus_calculate",plan=plan)
        assert result["total"]=="24.00" and result["checks"]["projects"]==1
        plan["population"]["keys"]=["$row"]
        assert peer.call("bonus_calculate",plan=plan)["checks"]["projects"]==2
        assert not list((tmp_path/"cases").iterdir())
        report=peer.call("bonus_export",result_id=result["result_id"])
        assert report["download_url"] == report["download_link"] == (
            plugin.valves.base_url.rstrip("/") + f"/calculations/{result['result_id']}/{report['sha256']}.xlsx")
        assert report["download_path"].startswith("/calculations/")
        assert client.post("/calculations/import",data={"csrf":"bad"}).status_code==403
        client.post("/login",data={"username":"other","password":"other-user-pw"})
        assert client.get(report["download_url"]).status_code==403
        assert client.get("/calculations/import").status_code==403
        assert plugin.valves.password not in str(receipt)
        assert not json.loads(asyncio.run(plugin.import_bonus_tables([rec.filename],__files__=args["__files__"],
                                                              __user__={"id":"other"})))["ok"]
