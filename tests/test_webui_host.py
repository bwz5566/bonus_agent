import asyncio
from hashlib import sha256
import io
import json
from types import SimpleNamespace, ModuleType
from pathlib import Path
import os
from zipfile import ZipFile
import sys

import pytest

from bonus_agent.calculation_session import Meter, SessionStop
from bonus_agent.calculation_run import NeedEvidence
from bonus_agent.webui_host import Models, ToolsClient, attachment_origin, deliver, unpack
from bonus_agent.mcp.server import capabilities
from bonus_agent.mcp.calculator import Snapshots, encode
from bonus_agent.mcp.claims import verify
from integrations import openwebui_bonus_pipe as ui
from tools.build_openwebui_pipe import build


async def quiet(*args):
    pass


@pytest.fixture(scope="module")
def bundled():
    module = ModuleType("bonus_webui_test")
    code = build()
    assert "import bonus_agent" not in code and "import bonus_core" not in code
    exec(compile(code, "<function>", "exec", dont_inherit=True), module.__dict__)
    for key, value in list(vars(module).items()):
        if key.startswith("_package_"):
            value()
    assert code.startswith('"""\ntitle: ')
    assert 'requirements: openpyxl~=3.1.5,python-docx~=1.1,python-pptx~=1.0' in code.split('"""')[1]
    assert '仅已授权管理员' in asyncio.run(module.Pipe().pipe({}, {"role":"user"}, None))
    return module._agent_service()


def test_diagnose_cached_formulas_is_read_only(tmp_path,bundled):
    root=tmp_path/"chat"
    api=bundled
    ops=api.Journal(root/"run")
    state=api.Journal(root)
    state.put("state",dict(running=False,message="stopped"))
    (root/"timeline.jsonl").write_text('{"node":"line_aggregates"}\n',encoding="utf8")
    original=ops.put("originals",dict(sha256={"source":"x"}))
    def put(k,context,value):
        async def prepared():
            return value
        return asyncio.run(ops.step(k,context,prepared))
    put("inventory",original,dict(sheets={},documents={},scope={}))
    put("mission",original,dict(route="rows"))
    put("line_sources",{},dict(inputs=dict(metrics={"item":["商品","q('$project','unique',F.class)","来源"]}),
                               binding=dict(tables={},primary="T")))
    def hashes():
        return {p.name:sha256(p.read_bytes()).hexdigest() for p in tmp_path.rglob("*") if p.is_file()}
    before=hashes()
    def call():
        return asyncio.run(api.handle("诊断公式",root,tmp_path,None,[],None,None,None,None))
    out=call()
    assert "F.class" in out and "异常指标 item" in out and "line_aggregates" in out
    assert before==hashes()
    ops.put("line_sources",{})
    with pytest.raises(api.NeedEvidence,match="版本已变化"):
        call()


def test_bundle_uses_real_checks_and_keeps_answers_separate(tmp_path, bundled):
    store = Snapshots(tmp_path, "fictional")
    async def simulate(name, **kw):
        if name == "bonus_capabilities":
            result = capabilities()
        elif name == "bonus_calculate":
            result = store.calculate(**kw)
        elif name == "bonus_export":
            result = store.export(**kw)
        elif name == "bonus_check_claims":
            result = verify(store, plan=None, **kw)
        else:
            raise AssertionError(name)
        return [{"type": "text", "text": encode(result).decode()}]

    tools = {ui.CONNECTOR + "_" + n: {"type": "mcp", "callable": lambda n=n, **k: simulate(n, **k)}
             for n in ToolsClient.names}
    mcp = bundled.ToolsClient(tools, ui.CONNECTOR)
    async def send(raw, sha, filename):
        assert sha256(raw).hexdigest() == sha
        assert ZipFile(io.BytesIO(raw)).testzip() is None
        return "https://chat.example.org/api/v1/files/report/content?attachment=true"
    def call(case, text):
        folder = bundled.journal_path(tmp_path / case)
        return asyncio.run(bundled.handle(text, folder, tmp_path, mcp, [], None, send, None, quiet))
    first = call("chat1", "检查连接")
    assert "27.99" in first and "28.00" in first
    reply = first.split("回复 " + chr(96))[1].split(chr(96))[0]
    call("chat2", "检查连接")
    with pytest.raises(bundled.NeedEvidence):
        call("chat2", reply)
    assert "已验证" in call("chat1", reply)
    with pytest.raises(bundled.NeedEvidence):
        call("chat1", reply)
    deep = Path("u"*64) / ("c"*64) / "run" / "versions" / ("f"*64)
    issued = call(deep, "检查连接")
    original = issued.split("回复 " + chr(96))[1].split(chr(96))[0]
    assert len(str(tmp_path / deep / "probe" / ("reply-" + original.split()[1] + ".json"))) > 260
    assert "已验证" in call(deep, original)
    with pytest.raises(bundled.NeedEvidence):
        call(deep, original)


def test_raw_turn_beats_injected_text_and_stale_attachments(bundled):
    body = dict(messages=[dict(role="user",content="确认总额 "+"a"*64)])
    raw = dict(id="n",role="user",content=[dict(type="text",text="开始核算")],files=[dict(id="right")])
    meta = dict(user_message=raw,user_message_id="n",chat_id="x",user_id="y")
    def read(**kw):
        return bundled.current_turn(body, dict(meta,**kw), [dict(id="wrong")],"y","x")
    assert read() == ("开始核算",[dict(id="right")])
    assert read(user_message=dict(raw,files=[],content="继续")) == ("继续",[])
    for override in [dict(user_message_id="old"),dict(chat_id="z"),dict(user_id="z"),
                     dict(user_message=dict(raw,role="assistant")),dict(user_message=dict(raw,content="确认总额 "+"a"*64))]:
        with pytest.raises(bundled.NeedEvidence):
            read(**override)
    with pytest.raises(bundled.NeedEvidence):
        bundled.action("附件说明\n开始核算")


def test_reply_short_atomic_name_and_failed_commit(tmp_path, monkeypatch):
    journal = ui.Journal(tmp_path)
    dialog = ui.Dialogue(journal, {"revision": 1})
    with pytest.raises(ui.WaitingForUser) as pending:
        dialog.ask("核对", "测试", subject={"x": 1}, suggestion="采纳")
    ident = pending.value.card["issue_id"]
    original = os.replace
    def fail_once(source, target):
        assert Path(source).parent == Path(target).parent
        assert len(Path(source).name) <= 16 and ident not in Path(source).name
        assert Path(target).name == "reply-" + ident + ".json"
        raise FileNotFoundError(2, "模拟提交失败", str(source))
    monkeypatch.setattr(os, "replace", fail_once)
    with pytest.raises(FileNotFoundError) as error:
        dialog.answer(ident, "accept")
    assert "对本题的答复" in ui.missing_file(error.value)
    assert not list(tmp_path.glob(".b-*"))
    with pytest.raises(ui.WaitingForUser):
        dialog.pending()
    monkeypatch.setattr(os, "replace", original)
    dialog.answer(ident, "accept")
    assert ui.Dialogue(ui.Journal(tmp_path), {"revision":1}).pending() is None


def test_lost_reply_is_not_accepted(tmp_path, monkeypatch):
    journal = ui.Journal(tmp_path)
    dialog = ui.Dialogue(journal, {})
    with pytest.raises(ui.WaitingForUser) as pending:
        dialog.ask("核对", "测试", subject="x", suggestion="采纳")
    monkeypatch.setattr(journal, "put", lambda k,v:v)
    with pytest.raises(NeedEvidence, match="读回"):
        dialog.answer(pending.value.card["issue_id"], "accept")


@pytest.mark.parametrize("kind", ["ok", "unknown", "wrong_model", "untrusted"])
def test_models(tmp_path, kind):
    requests = []
    async def complete(form):
        requests.append(form)
        return dict(model="other" if kind == "wrong_model" else form["model"],
                    usage={} if kind == "unknown" else dict(prompt_tokens=12, completion_tokens=4),
                    choices=[dict(message=dict(role="assistant", content='{"ok":true}'), finish_reason="stop")])
    meter = Meter(tmp_path / "billing", 100000)
    m = Models(meter, "case", complete, quiet, lambda **kw: None, ui.WRITER, ui.REVIEWER)
    def invoke():
        return asyncio.run(m.request_once("independent_basis","instructions",{},review=kind != "untrusted"))
    if kind == "ok":
        assert invoke() == {"ok": True}
        assert requests[0]["model"] == ui.REVIEWER
        assert len(requests[0]["messages"]) == 2 and meter.summary()["used"] == 16
    else:
        with pytest.raises(SessionStop):
            invoke()
        if kind == "unknown":
            assert meter.summary()["reserved"] > 0
            with pytest.raises(SessionStop):
                invoke()
            assert len(requests) == 1
        if kind == "untrusted":
            assert not requests


def _large_review():
    return dict(version="test",documents={"A":"答复 🗒️ 不得省略。"},
                examples=[dict(key=str(i),source=f"页!{i}",
                               metrics={"指标说明" * 6 + str(k): [None,0,False,"0.050",i,k] for k in range(24)})
                          for i in range(6)],
                value_samples={"X":{str(i):dict(complete=False,distinct_count=5,nonempty=7,
                                                sample=[str(i),"尾行"]) for i in range(32)}})


@pytest.mark.parametrize("wrap",[False,True])
def test_record_layout_preserves_review_bytes_and_identity(wrap):
    from bonus_agent.webui_host import compact_review
    body=_large_review()
    packet=dict(original_task=body,source_evidence={"code":"原始结果"}) if wrap else body
    original=json.dumps(packet,ensure_ascii=False)
    reformatted=compact_review(packet)
    assert original==json.dumps(packet,ensure_ascii=False)
    assert len(json.dumps(reformatted,ensure_ascii=False))<len(original)
    view=reformatted["original_task"] if wrap else reformatted
    if wrap:
        assert reformatted["source_evidence"]==packet["source_evidence"]
    assert view["documents"]==body["documents"]
    examples=view["examples"]
    expanded=[dict(key=key,source=examples["source"][i],
                   metrics={name:values[i] for name,values in examples["metrics"].items()})
              for i,key in enumerate(examples["key"])]
    assert json.dumps(expanded)==json.dumps(body["examples"])
    samples=view["value_samples"]
    assert json.dumps({k:dict(zip(samples["fields"],v,strict=True))
                       for k,v in samples["tables"]["X"].items()})==json.dumps(body["value_samples"]["X"])


@pytest.mark.parametrize("mode",["normal","small","too_small","unknown","other"])
def test_transport_never_reduces_review_or_budget(tmp_path,mode):
    import hashlib,sqlite3
    requests=[]
    async def complete(form):
        requests.append(form)
        return dict(model=form["model"],usage=dict(prompt_tokens=12,completion_tokens=4),
                    choices=[dict(message=dict(role="assistant",content='{"ok":true}'),finish_reason="stop")])
    limit={"normal":100000,"too_small":50}.get(mode,15000)
    meter=Meter(tmp_path/"budget",limit)
    m=Models(meter,"case",complete,quiet,lambda **kw:None,ui.WRITER,ui.REVIEWER)
    packet=_large_review()
    if mode=="unknown":
        seq=meter.reserve("earlier","bind","other",b'{"max_tokens":32}')
        with pytest.raises(SessionStop):
            meter.finish(seq,None,"",0)
    def invoke():
        node="bind" if mode=="other" else "independent_basis"
        return asyncio.run(m.request_once(node,"review",packet,review=True,maximum=2048))
    if mode in {"too_small","unknown","other"}:
        with pytest.raises(SessionStop) as stopped:
            invoke()
        assert not requests and meter.summary("case")["calls"]==0
        if mode=="unknown":
            assert "未回执" in str(stopped.value)
        return
    assert invoke()=={"ok":True} and len(requests)==1
    form=requests[0]
    assert form["max_tokens"]==2048 and form["model"]==ui.REVIEWER
    body=json.loads(form["messages"][1]["content"].split("\n",1)[1])
    if mode=="normal":
        assert body==packet
    else:
        assert body["examples"]["key"]==[x["key"] for x in packet["examples"]]
        assert "value_samples" in form["messages"][0]["content"]
    sent=json.dumps(form,ensure_ascii=False,allow_nan=False,separators=(",",":")).encode()
    with sqlite3.connect(meter.path) as db:
        assert db.execute("SELECT reserved,request_sha,consumed FROM calls").fetchall()==[
            (len(sent)+2048+2048,hashlib.sha256(sent).hexdigest(),16)]
    assert meter.summary()==dict(calls=1,used=16,reserved=0)


@pytest.mark.parametrize("packet,keyword",[
    (dict(original_task={},source_evidence={"hidden":"private"}),"查证结果"),
    (dict(source_observations={"source":"private"}),"原表字段"),
    (dict(forms=["private"],unresolved={}),"填写记录"),
    (dict(correction={"secret":"private"}),"修订"),
])
def test_review_progress_explains_next_call_without_raw_evidence(tmp_path,packet,keyword):
    events=[]
    async def never(*args):
        pytest.fail("budget check must precede provider")
    meter=Meter(tmp_path/"budget",1)
    m=Models(meter,"case",never,quiet,lambda **kw:events.append(kw),ui.WRITER,ui.REVIEWER)
    with pytest.raises(SessionStop):
        asyncio.run(m.request_once("independent_basis","review",packet,review=True))
    assert len(events)==1 and events[0]["event"]=="review_context"
    assert keyword in events[0]["problem"] and "private" not in repr(events)
    assert meter.summary()["calls"]==0


def test_no_conversion_for_mixed_headers():
    from bonus_agent.webui_host import compact_review
    item=_large_review()
    item["examples"][-1]["metrics"].popitem()
    item["value_samples"]["X"]["0"]["note"]="完整保留异常"
    assert compact_review(item)==item


def test_archive_identity_and_no_paths(tmp_path):
    def make(name, digest):
        buf = io.BytesIO()
        with ZipFile(buf, "w") as z:
            z.writestr("input.json", json.dumps(dict(files=[name],scope={"period":"2030Q4"},sha256={name:digest})))
            z.writestr(name, b"example")
        return buf.getvalue()
    h = sha256(b"example").hexdigest()
    raw = make("rule.md", h)
    assert unpack(raw, tmp_path/"ok") == sha256(raw).hexdigest()
    for name, digest in [("../bad.md", h), ("rule.md", h[::-1]), ("bad.py",h)]:
        with pytest.raises((NeedEvidence, ValueError)):
            unpack(make(name, digest), tmp_path/name.replace("/", "_"))


def test_native_download_is_user_and_file_bound(tmp_path, monkeypatch):
    raw = b"synthetic"
    expected = sha256(raw).hexdigest()
    user = SimpleNamespace(id="u1")
    saved = SimpleNamespace(user_id=user.id, id="file-123", path=str(tmp_path / "book"))
    async def save(**kw):
        assert kw["process"] is False and kw["user"].id == user.id
        (tmp_path/"book").write_bytes(await kw["file"].read())
        return saved
    async def find(key):
        return saved
    for key, module in {
        "open_webui.routers.files": SimpleNamespace(upload_file_handler=save),
        "open_webui.models.files": SimpleNamespace(Files=SimpleNamespace(get_file_by_id=find)),
        "open_webui.storage.provider": SimpleNamespace(Storage=SimpleNamespace(get_file=lambda name:name)),
    }.items():
        monkeypatch.setitem(sys.modules, key, module)
    def get():
        return asyncio.run(deliver(None, user, raw, expected, "example.xlsx",
                                   webui_url="http://chat.example.org:8080/"))
    assert get() == "[下载 example.xlsx](http://chat.example.org:8080/api/v1/files/file-123/content?attachment=true)"
    saved.user_id = "u2"
    with pytest.raises(NeedEvidence):
        get()


def test_site_address_from_deployment_never_host_header(bundled):
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        config=SimpleNamespace(WEBUI_URL="https://chat.example.org/"))),
        headers={"host":"bad.example.org","x-forwarded-host":"bad.example.org"})
    assert attachment_origin(req) == "https://chat.example.org"
    assert attachment_origin(req, "http://192.0.2.4:8100") == "http://192.0.2.4:8100"
    for value in ["", "/mcp", "https://user@bad.example.org", "https://example.org/path", "http://a/?token=1"]:
        with pytest.raises(NeedEvidence):
            attachment_origin(None, value)
    module = ModuleType("site_built")
    exec(compile(build("https://chat.example.org:9443/"), "<function>", "exec", dont_inherit=True), module.__dict__)
    assert module._agent_service().WEBUI_ORIGIN == "https://chat.example.org:9443"
    with pytest.raises(ValueError):
        build("http://example.org/mcp")


def test_failure_does_not_keep_running_or_disclose_paths(tmp_path, monkeypatch):
    root = tmp_path / "case"
    def broken(*a, **kw):
        raise RuntimeError("private-system-value")
    monkeypatch.setattr(ui, "conversation", broken)
    def call(text):
        return asyncio.run(ui.handle(text, root, tmp_path, object(), [], quiet, quiet, quiet, quiet))
    with pytest.raises(RuntimeError):
        call("虚构试算")
    message = call("进度")
    assert "已暂停" in message and "RuntimeError" in message and "private-system-value" not in message
    state = ui.Journal(root)
    state.put("state", {"message":"active", "running":True})
    with ui.campaign_lock(tmp_path):
        assert "active" in call("进度")
        with pytest.raises(NeedEvidence):
            call("继续")
        assert state.read("state")["message"] == "active"
    assert "已中断" in call("进度")


@pytest.mark.parametrize("fault", [
    {"result_id":"wrong"}, {"bytes":4}, {"next_offset":False}, {"content_base64":"!?"},
    {"sha256":"abc"}, {"content_base64":""}, {"bytes":True}
])
def test_partial_or_mixed_download_cannot_replace_report(tmp_path, fault):
    import base64
    from bonus_agent.calculation_run import TechnicalStop
    from bonus_agent.calculation_workflow import export
    target = tmp_path / "saved.xlsx"
    target.write_bytes(b"valid")
    class Client:
        async def call(self, tool, *, result_id, offset):
            page = dict(result_id=result_id, bytes=3, sha256=sha256(b"abc").hexdigest(),
                        content_base64=base64.b64encode(b"a" if not offset else b"bc").decode(),
                        next_offset=None if offset else 1)
            if offset:
                page.update(fault)
            return page
    with pytest.raises(TechnicalStop):
        asyncio.run(export(Client(), "version", target))
    assert target.read_bytes() == b"valid"
    fault.clear()
    asyncio.run(export(Client(), "version", target))
    assert target.read_bytes() == b"abc"


def test_actions_are_distinct():
    assert ui.action("采纳 " + "a"*64)[1] is None
    assert ui.action("确认总额 " + "b"*64) == ({}, "b"*64)
    for txt in ("确定", "确认总额 123", "补充 " + "c"*64, "开始\n确认总额 " + "d"*64):
        with pytest.raises(NeedEvidence):
            ui.action(txt)
