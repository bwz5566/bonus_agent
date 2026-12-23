"""In-process HTTP contract tests. No paid model calls or business files."""

import base64
import json
import secrets
import threading
from pathlib import Path

import pytest

pytest.importorskip("mcp.server")
from fastapi.testclient import TestClient
from bonus_agent.web import create_app, Store
from bonus_agent import case as cs

PW = "local-demo-only"


class Peer:
    route = "/internal/cases/mcp"

    def __init__(self, http, token):
        self.http = http
        self.headers = {
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + token,
        }

    def rpc(self, method, params=None):
        r = self.http.post(
            self.route,
            headers=self.headers,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        )
        assert r.status_code == 200, r.text[:800]
        response = r.json()
        assert "error" not in response, response
        return response["result"]

    def call(self, tool, *, error=False, **kw):
        result = self.rpc("tools/call", {"name": tool, "arguments": kw})
        assert bool(result.get("isError")) == error, str(result)[:500]
        if error:
            return str(result["content"])
        return result.get("structuredContent") or json.loads(result["content"][0]["text"])


@pytest.fixture
def pair(tmp_path):
    store = Store(tmp_path)
    store.users.add("ops", PW, ["editor", "approver"])
    key = secrets.token_urlsafe(40)

    def forbidden():
        raise AssertionError("unexpected model request")

    app = create_app(tmp_path, forbidden, mcp_user="ops", mcp_token=key+"-calc", legacy_case_token=key)
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        client.post("/login", data=dict(username="ops", password=PW), follow_redirects=False)
        csrf = store.csrf(client.cookies["bonus_session"])

        def post(url, files=None, **kw):
            return client.post(url, data=dict(csrf=csrf, **kw), files=files, follow_redirects=False)

        yield Peer(client, key), post, app.state


def new(peer, request="demo"):
    return peer.call(
        "bonus_create_case",
        request_id=request,
        name="示例",
        scenario="other_bonus",
        award_target="测试奖",
        period="2026-09",
    )


def attach(peer, st):
    return peer.call(
        "bonus_attach_materials",
        case_id=st["case_id"],
        version=st["version"],
        name="rules.md",
        content_base64=base64.b64encode(b"test").decode(),
    )


def seal(peer, st, files=None):
    cid = st["case_id"]
    if files is None:
        files = peer.call("bonus_inspect_materials", case_id=cid)["files"]
    return peer.call(
        "bonus_finalize_materials", case_id=cid, version=st["version"], expected_files=files
    )


def test_preserve_user_labels_without_leaking_private_fields(pair):
    from decimal import Decimal
    from hypothesis import example, given, settings, strategies as st

    peer, _, _ = pair
    names = st.sampled_from(
        [
            "path",
            "prompt",
            "rule_store",
            "api_key",
            "raw_response",
            "original_path",
            "reference_archive",
            "业务 / 方案",
            "A",
            "B",
        ]
    )

    @settings(max_examples=25, deadline=None)
    @given(st.dictionaries(names, st.integers(-90000, 90000), min_size=1))
    @example({"A": 1000, "path": 1200, "B": 2500})
    def roundtrip(points):
        rates = {name: f"{Decimal(bp) / 100}%" for name, bp in points.items()}
        res = peer.call("bonus_simulate", amount="100", rates=rates, digits=2)
        assert set(res["scenarios"]) == set(points)
        for name, bp in points.items():
            item = res["scenarios"][name]
            assert item["rate"] == rates[name] and Decimal(item["amount"]) == Decimal(bp) / 100

    roundtrip()

    from bonus_agent.agent_cases import _clean, NamedValues

    assert _clean(
        {
            "api_key": "secret",
            "path": "C:/data",
            "values": NamedValues(
                {"path": {"api_key": "secret", "amount": "12"}, "prompt": {"raw_response": "secret"}}
            ),
        }
    ) == {"values": {"path": {"amount": "12"}, "prompt": {}}}


def test_partial_or_wrong_rate_result_rejected(pair, monkeypatch):
    from bonus_core.engine import scenarios

    peer, _, _ = pair
    for rows in ({}, {"A": {"rate": "12%", "amount": "12"}}):
        monkeypatch.setattr(scenarios, "simulate", lambda *args: {"scenarios": rows})
        err = peer.call("bonus_simulate", amount="100", rates={"A": "10%"}, digits=2, error=True)
        assert "不一致" in err


def test_precision_rejected_before_conversion(pair):
    peer, _, _ = pair
    trial = dict(amount="12.345", rates={"A": "100%"}, digits=2)
    check = dict(values=["12.345"], expected="12.35", digits=2)
    for v in (True, False, "2", 2.0, 2.5, -1, 13):
        for tool, data, field in [
            ("bonus_simulate", trial, "digits"),
            ("amount_reconcile", check, "digits"),
            ("amount_reconcile", check, "line_digits"),
        ]:
            error = peer.call(tool, error=True, **{**data, field: v})
            assert field in error and "整数" in error
    for digits in (0, 1, 2, 12):
        row = peer.call("amount_reconcile", **dict(check, digits=digits, line_digits=None))
        assert row["digits"] == digits and row["line_digits"] is None
    assert peer.call("bonus_simulate", **trial)["scenarios"]["A"]["amount"] == "12.35"


def test_agent_upload_requires_exact_manifest_before_start(pair):
    import hashlib

    peer, post, state = pair
    st = attach(peer, new(peer))
    assert st["status"] == "NEEDS_MATERIAL_CONFIRMATION"
    cid = st["case_id"]
    args = dict(case_id=cid, version=st["version"])
    assert "清单" in peer.call("bonus_start", **args, error=True)
    peer.call("bonus_resume", **args, error=True)
    assert post(st["web_url"] + "/run", run_version=st["version"]).status_code == 409
    assert post(st["web_url"] + "/chat", text="开始核算").status_code == 409
    assert not state.service.task(cid)
    files = peer.call("bonus_inspect_materials", case_id=cid)["files"]
    row = files[0]
    detail = dict(name="orders.csv", sha256=hashlib.sha256(b"order").hexdigest())
    for wrong in [[], files * 2, [dict(row, sha256="0" * 64)], [dict(row, bytes=2)], files + [detail]]:
        peer.call("bonus_finalize_materials", expected_files=wrong, **args, error=True)
    assert peer.call("bonus_status", case_id=cid)["version"] == st["version"]
    single = seal(peer, st, files)
    assert single["status"] == "READY" and single["version"] != st["version"]
    peer.call("bonus_start", error=True, **args)
    st2 = peer.call(
        "bonus_attach_materials",
        case_id=cid,
        version=single["version"],
        name=detail["name"],
        content_base64=base64.b64encode(b"order").decode(),
    )
    assert st2["status"] == "NEEDS_MATERIAL_CONFIRMATION"
    v2 = dict(case_id=cid, version=st2["version"])
    assert "orders.csv" in peer.call("bonus_finalize_materials", expected_files=files, error=True, **v2)
    ready = seal(peer, st2, [detail, row])
    assert ready["status"] == "READY"
    assert not state.service.task(cid)
    # Keep the receipt through a service restart. A change at the same filename invalidates it.
    again = create_app(
        state.store.root, lambda: None, mcp_user="ops", mcp_token=secrets.token_urlsafe(40), legacy_case_token=secrets.token_urlsafe(40)
    )
    assert again.state.agent_cases.status(cid)["status"] == "READY"
    (state.store.dir(cid) / "materials" / "rules.md").write_bytes(b"other")
    changed = peer.call("bonus_status", case_id=cid)
    assert changed["status"] == "NEEDS_MATERIAL_CONFIRMATION"
    peer.call("bonus_start", case_id=cid, version=changed["version"], error=True)
    assert not state.service.task(cid)


def test_web_confirmation_and_mcp_rebind_when_same_size_inputs_change(pair):
    import os
    import re

    peer, post, state = pair
    initial = new(peer, "material-change")
    cid = initial["case_id"]
    url = initial["web_url"]
    data = "本批核算期间为2026-08。".encode()
    added = peer.call("bonus_attach_materials", case_id=cid, version=initial["version"],
                      name="rules.md", content_base64=base64.b64encode(data).decode())
    first = seal(peer, added)
    assert first["status"] == "NEEDS_SETTINGS" and first["declared"] == ["2026-08"]

    def rendered_confirmation():
        return re.search(r"name='confirm_period' value='([^']+)'", peer.http.get(url).text)[1]

    old = rendered_confirmation()
    path = state.store.dir(cid) / "materials" / "rules.md"
    before = path.stat()

    def replace(month):
        path.write_bytes(data.replace(b"08", month))
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert path.stat().st_size == before.st_size and path.stat().st_mtime_ns == before.st_mtime_ns
        waiting = peer.call("bonus_status", case_id=cid)
        assert waiting["status"] == "NEEDS_MATERIAL_CONFIRMATION"
        return seal(peer, waiting)

    changed = replace(b"07")
    assert changed["status"] == "NEEDS_SETTINGS" and changed["declared"] == ["2026-07"]
    assert rendered_confirmation() != old
    assert post(url + "/run", confirm_period=old).status_code == 303
    assert not state.store.meta(cid).get("period_confirmation") and not state.service.task(cid)
    assert replace(b"09")["status"] == "READY"
    assert not state.service.task(cid) and "确认按当前期间核算" not in peer.http.get(url).text


def test_web_and_agent_share_the_same_material_gate(pair):
    import re
    from bonus_agent.recovery import fingerprint

    peer, post, state = pair
    st = attach(peer, new(peer))
    url = st["web_url"]
    cid = st["case_id"]
    params = dict(case_id=cid)
    page = peer.http.get(url).text
    assert "确认本批材料已传齐" in page and "rules.md" in page
    assert f"action='{url}/run'" not in page
    visible = re.search(rf"action='{url}/confirm-materials'[^>]*>(.*?)</form>", page, re.S)[1]
    version = re.search(r"name='version' value='([^']+)'", visible)[1]
    digest = re.search(r"name='digest' value='([^']+)'", visible)[1]
    files = peer.call("bonus_inspect_materials", **params)["files"]
    assert version == st["version"] and digest == fingerprint(files)
    assert post(url + "/confirm-materials", version=version, digest="outdated").status_code == 303
    assert peer.call("bonus_status", **params)["status"] == "NEEDS_MATERIAL_CONFIRMATION"
    assert post(url + "/confirm-materials", version=version, digest=digest).status_code == 303
    ready = peer.call("bonus_status", **params)
    assert ready["status"] == "READY" and not state.service.task(cid)
    assert f"action='{url}/run'" in peer.http.get(url).text
    changed = post(url + "/materials", files={"files": ("rules.md", b"replacement")})
    assert changed.status_code == 303
    assert post(url + "/confirm-materials", version=version, digest=digest).status_code == 303
    assert peer.call("bonus_status", **params)["status"] == "NEEDS_MATERIAL_CONFIRMATION"
    assert not state.service.task(cid)


def test_opt_in_and_auth(tmp_path, pair):
    peer, post, state = pair
    assert TestClient(create_app(tmp_path, lambda: None)).post("/mcp").status_code == 404
    for headers, expected in (
        ({}, 401),
        ({"Authorization": "Bearer invalid"}, 401),
        ({**peer.headers, "Origin": "https://example.com"}, 403),
    ):
        assert peer.http.post(peer.route, headers=headers, json={}).status_code == expected
    hello = peer.rpc(
        "initialize",
        {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    )
    assert hello["serverInfo"]["name"] == "bonus"
    tools = {x["name"] for x in peer.rpc("tools/list")["tools"]}
    assert {"bonus_result", "bonus_start", "bonus_export", "bonus_trace_amount"} <= tools
    assert all("confirm" not in tool and "approve" not in tool for tool in tools)
    row = peer.call("amount_reconcile", values=["1.005", "-0.004"], digits=2, expected="1.00")
    assert row["matches"] and row["amount"] == "1.00" and row["trial"]
    assert (
        peer.call("bonus_simulate", amount="1000", rates={"A": "25%"}, digits=2)["scenarios"]["A"][
            "amount"
        ]
        == "250.00"
    )
    peer.call("bonus_simulate", error=True, amount="1000", rates={"A": "25"}, digits=2)


def _deny_reads(monkeypatch, target, code, *, once=False):
    original=Path.read_text
    hits=[]
    def read(path,*args,**kwargs):
        if path==target and (not once or not hits):
            hits.append(path)
            error=PermissionError(13,'private-server-detail',str(path))
            error.winerror=code
            raise error
        return original(path,*args,**kwargs)
    monkeypatch.setattr(Path,'read_text',read)
    return hits


@pytest.mark.parametrize('filename',['meta.json','task.json','usage.json','users'])
def test_mcp_temporary_storage_conflict_reads_current_state_once_available(pair,monkeypatch,filename):
    peer,_,state=pair
    cid=new(peer)['case_id']
    case=state.store.dir(cid)
    usage=case/'.model_budget'/'usage.json'
    usage.parent.mkdir(exist_ok=True)
    usage.write_text(json.dumps(dict(version=1,actual_used_tokens=250,unconfirmed_reserved_tokens=55,
                                     inflight_reserved_tokens=0)),encoding='utf8')
    (case/'task.json').write_text('{}',encoding='utf8')
    path={'usage.json':usage,'users':state.store.users.path}.get(filename,case/filename)
    hits=_deny_reads(monkeypatch,path,32,once=True)
    info=peer.call('bonus_status',case_id=cid)
    assert hits==[path] and info['status']=='NEEDS_MATERIALS'
    assert info['budget']['actual_used_tokens']==250 and info['budget']['unconfirmed_reserved_tokens']==55
    assert cid not in state.runner.jobs


@pytest.mark.parametrize('code,count,reason',[(5,1,'拒绝'),(33,5,'占用')])
def test_mcp_node_distinguishes_storage_from_a_revoked_grant(pair,monkeypatch,code,count,reason):
    peer,post,state=pair
    cid=new(peer)['case_id']
    path=state.store.dir(cid)/'meta.json'
    with monkeypatch.context() as patch:
        hits=_deny_reads(patch,path,code)
        msg=peer.call('bonus_next_node',case_id=cid,run_id='inactive',error=True)
        assert reason in msg and '案卷设置' in msg and 'bonus_status' in msg
        assert '未获本案访问权限' not in msg and 'private-server-detail' not in msg and str(path.parent) not in msg
        assert len(hits)==count
    assert post('/cases/'+cid+'/agent-access',grant=0).status_code==303
    with monkeypatch.context() as patch:
        hits=_deny_reads(patch,path,32,once=True)
        message=peer.call('bonus_next_node',case_id=cid,run_id='inactive',error=True)
        assert '未获本案访问权限' in message and '案卷设置' not in message and hits==[path]
    assert cid not in state.runner.jobs


def test_mcp_unreadable_user_store_does_not_look_like_an_invalid_token(pair,monkeypatch):
    peer,_,state=pair
    cid=new(peer)['case_id']
    hits=_deny_reads(monkeypatch,state.store.users.path,5)
    resp=peer.http.post(peer.route,headers=peer.headers,json={'jsonrpc':'2.0','id':1,'method':'tools/list'})
    assert resp.status_code==503 and 'private-server-detail' not in resp.text and len(hits)==1
    assert cid not in state.runner.jobs


def test_web_grant_and_revoke_and_idempotent_create(pair):
    peer, post, state = pair
    r = post("/cases", name="示例", scenario="other_bonus", award_target="测试奖", period="2026-09")
    url = r.headers["location"]
    cid = url.split("/")[-1]
    peer.call("bonus_status", case_id=cid, error=True)
    assert post(url + "/agent-access", grant=1).status_code == 303
    assert peer.call("bonus_status", case_id=cid)["status"] == "NEEDS_MATERIALS"
    assert post(url + "/agent-access", grant=0).status_code == 303
    peer.call("bonus_status", case_id=cid, error=True)
    obj = new(peer)
    assert obj["case_id"] == new(peer)["case_id"]
    assert "撤回 Agent 访问" in peer.http.get(obj["web_url"]).text
    assert len(list((state.store.root / "cases").iterdir())) == 2
    peer.call(
        "bonus_create_case",
        request_id="demo",
        name="另一份",
        scenario="sales_commission",
        period="2026-08",
        error=True,
    )


def test_shared_web_agent_job_and_restart(pair, monkeypatch):
    peer, post, state = pair
    empty = new(peer)
    cid = empty["case_id"]
    url = empty["web_url"]
    peer.call(
        "bonus_attach_materials",
        case_id=cid,
        version=empty["version"],
        name="../fake.md",
        content_base64="SGVsbG8=",
        error=True,
    )
    st = seal(peer, attach(peer, empty))
    assert st["status"] == "READY", st
    assert "rules.md" in peer.http.get(url).text
    peer.call("bonus_start", error=True, case_id=cid, version=empty["version"])
    entered = threading.Event()
    done = threading.Event()
    calls = []

    def run(job, *args):
        calls.append(job.run_id)
        entered.set()
        done.wait(10)
        job.status = "done"

    monkeypatch.setattr(state.runner, "_run", run)
    try:
        job = peer.call("bonus_start", case_id=cid, version=st["version"])
        assert entered.wait(3)
        assert peer.http.get(url + "/progress").json()["running"]
        assert post(url + "/run").status_code == 409
        assert peer.call("bonus_status", case_id=cid)["status"] == "RUNNING"
        assert post(url + "/stop", run_id=job["run_id"]).status_code == 303
        assert state.runner.jobs[cid].cancel
    finally:
        done.set()
        state.runner.jobs[cid].thread.join(5)
    assert len(calls) == 1
    peer.call("bonus_start", error=True, case_id=cid, version=st["version"])
    assert post(url + "/run", run_version=st["version"]).status_code == 409
    other = create_app(state.store.root, lambda: None).state
    assert other.service.task(cid)["run_id"] == job["run_id"]
    assert other.service.version(cid) != st["version"]
    path = state.store.dir(cid) / "task.json"
    path.write_text(json.dumps(dict(status="running", run_id="lost")), encoding="utf8")
    assert other.service.task(cid)["status"] == "interrupted"


@pytest.mark.parametrize("approval", [False, True])
def test_failed_launch_has_a_durable_receipt(pair, approval):
    from unittest.mock import patch
    from bonus_agent.case_service import read_job

    peer, _, state = pair
    cid = seal(peer, attach(peer, new(peer)))["case_id"]
    with patch.object(threading.Thread, "start", side_effect=RuntimeError("thread unavailable")):
        with pytest.raises(RuntimeError, match="thread unavailable"):
            if approval:
                state.runner.start_confirmation(cid, "ops", "award", "digest")
            else:
                state.runner.start(cid, "ops")
    assert not state.runner.running(cid)
    assert read_job(state.store, cid)["status"] == "failed"


def test_version_bound_requests_reject_an_empty_version(pair):
    peer, _, state = pair
    case = attach(peer, new(peer))
    cid = case["case_id"]
    for tool, params in [
        ("bonus_export", {}),
        ("bonus_trace_amount", {"project": "demo"}),
        ("bonus_validate_revision", {"revision_id": "demo"}),
        ("bonus_result", {"view": "projects", "offset": 1}),
    ]:
        assert "版本" in peer.call(tool, case_id=cid, version="", error=True, **params)
    assert "版本" in peer.call(
        "bonus_compare",
        before_id=cid,
        before_version="",
        after_id=cid,
        after_version=case["version"],
        error=True,
    )


def test_suggestion_is_not_financial_answer(pair):
    peer, post, state = pair
    obj = attach(peer, new(peer))
    cid = obj["case_id"]
    out = state.store.dir(cid) / "out"
    cs.save_case(out, {"rounds": [{"status": "NEEDS_CONFIRMATION", "n": 1}]})
    q = out / "questions.yaml"
    q.write_text('[{"id":"q1","text":"请确认口径","options":["按月","按年"]}]', encoding="utf8")
    st = peer.call("bonus_questions", case_id=cid)
    assert st["questions"][0]["id"] == "q1"
    before = q.read_bytes()
    peer.call(
        "bonus_answer", case_id=cid, version=st["version"], question_id="q1", suggestion="按月 <tag>"
    )
    assert q.read_bytes() == before
    assert "按月 &lt;tag&gt;" in peer.http.get(obj["web_url"]).text
    peer.call("bonus_result", case_id=cid, error=True)
    peer.call("bonus_resume", case_id=cid, version=st["version"], error=True)
    q.write_text("[]", encoding="utf8")
    peer.call(
        "bonus_answer",
        case_id=cid,
        version=st["version"],
        question_id="q1",
        suggestion="按年",
        error=True,
    )


@pytest.mark.parametrize("mode", ["summary", "direct"])
def test_new_agent_case_web_approval_mcp_delivery(pair, tmp_path, mode, monkeypatch):
    """Actual compiler, automatic formula correction, approval and Excel. Only model IO is scripted."""
    from tests.test_goal_award import Script, sources
    from bonus_agent.llm import FakeLLM
    from bonus_agent.web import pending_basis_confirmations
    from decimal import Decimal
    import hashlib

    peer, post, state = pair
    script = Script(mode)

    def llm():
        primary = FakeLLM(script.chat, name="example-flash")
        primary.checker_llm = FakeLLM(script.chat, name="example-checker")
        return primary

    state.runner.llm_factory = llm
    order = peer.call(
        "bonus_create_case",
        name="trial",
        scenario="other_bonus",
        period="2027-01",
        award_target="试制奖",
        request_id="test",
    )
    cid = order["case_id"]
    for p in sources(tmp_path):
        order = peer.call(
            "bonus_attach_materials",
            case_id=cid,
            version=order["version"],
            name=p.name,
            content_base64=base64.b64encode(p.read_bytes()).decode(),
        )
    order = seal(peer, order)
    peer.call("bonus_start", case_id=cid, version=order["version"])

    def finish(status):
        job = state.runner.jobs[cid]
        job.thread.join(90)
        assert job.result == status, job.message
        return peer.call("bonus_status", case_id=cid)

    current = finish("AWAITING_TOTAL_CONFIRMATION")
    assert current["status"] == "AWAITING_TOTAL_CONFIRMATION", current
    assert script.calls.count("award/formula") == 2
    peer.call("bonus_resume", error=True, case_id=cid, version=current["version"])
    out = state.store.dir(cid) / "out"
    scheme, basis, digest = next(pending_basis_confirmations(cs.load_case(out), out))
    assert Decimal(basis["pool"]) == 9
    assert post(order["web_url"] + "/confirm-totals", scheme=scheme, digest=digest).status_code == 303
    final = finish("OK")
    assert final["status"] == "OK", final
    kw = dict(case_id=cid, version=final["version"])
    # Version and output digests precede this call. A later open must not
    # supply different amounts to the MCP result formatter.
    import io
    from pathlib import Path
    original_open = Path.open
    detail = out / "commission_details.json"
    # A damaged detail file can keep the same length, first byte and mtime.
    # Catch it at status time, while retaining the actual approval and version.
    import os
    before_details = detail.read_bytes()
    before_stamp = detail.stat()
    try:
        detail.write_bytes(before_details[:-1] + bytes([before_details[-1] ^ 1]))
        os.utime(detail, ns=(before_stamp.st_atime_ns, before_stamp.st_mtime_ns))
        broken = peer.call("bonus_status", case_id=cid)
        assert broken["status"] == "OK" and broken["version"] == final["version"]
        assert broken["delivery"]["status"] == "UNVERIFIED"
        assert broken["delivery"]["reason"] == "changed"
        assert broken["delivery"]["file"] == detail.name and "archive" not in broken["delivery"]
        html = peer.http.get(order["web_url"]).text
        assert detail.name in html and "无需重新核算" in html and "下载正式结果（Excel）" not in html
        assert "不一致" in peer.call("bonus_result", error=True, **kw)
        assert "不一致" in peer.call("bonus_export", error=True, **kw)
    finally:
        detail.write_bytes(before_details)
        os.utime(detail, ns=(before_stamp.st_atime_ns, before_stamp.st_mtime_ns))
    healthy = peer.call("bonus_status", case_id=cid)
    assert healthy["delivery"]["status"] == "READABLE" and healthy["version"] == final["version"]
    changed = json.loads(detail.read_bytes())
    changed["basis"]["pool"] = "-1234.00"
    opens = []
    def changing_file(path, mode="r", *args, **kwargs):
        if path == detail:
            opens.append(mode)
            if len(opens)>1:
                text = json.dumps(changed)
                return io.BytesIO(text.encode()) if "b" in mode else io.StringIO(text)
        return original_open(path, mode, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", changing_file)
        summary = peer.call("bonus_result", **kw)
    assert Decimal(summary["pool"]) == 9
    # Analysis uses the basis digest rendered in its own form. The approval
    # token also binds the contract and may be different even at equal totals.
    import re
    form_html = peer.http.get(order["web_url"]).text.split('<section id="analysis">', 1)[1].split("</form>", 1)[0]
    view_version = re.search(r'name="version" value="([a-f0-9]{64})"', form_html)
    assert view_version
    report_query = dict(version=view_version[1], query="总额是多少")
    report_reply = post(order["web_url"] + "/analysis", **report_query)
    assert report_reply.status_code == 200 and "9.00" in report_reply.json()["answer"]
    assert opens == ["rb"]  # only the verified bytes, no additional open for a preview
    rows = peer.call("bonus_result", view="people", **kw)["items"]
    if mode == "direct":
        assert {p["name"]: Decimal(p["amount"]) for p in rows} == {"甲": 12, "乙": -3}
    else:
        assert rows == [] and summary["summary_only"]
    same = peer.call(
        "bonus_compare",
        before_id=cid,
        after_id=cid,
        before_version=final["version"],
        after_version=final["version"],
    )
    assert all(Decimal(row["change"]) == 0 for row in same["differences"].values())
    peer.call("bonus_validate_revision", error=True, revision_id="bogus", **kw)
    assert peer.call("bonus_list_rules", case_id=cid)["sections"]
    assert peer.call("bonus_explain_formula", case_id=cid, section="formula")["json_fragment"]
    checked, reads = cs.read_checked_details, []

    def observe_read(*args, **kwargs):
        reads.append((kwargs.get("amounts_only", False), kwargs.get("recipients_only", False)))
        return checked(*args, **kwargs)

    with monkeypatch.context() as change:
        change.setattr(cs, "read_checked_details", observe_read)
        items = peer.call("bonus_result", view="projects", offset=0, limit=1, **kw)
        assert items["next_offset"] == 1
        peer.call("bonus_trace_amount", project=items["items"][0]["key"], **kw)
        for view in ("rows", "individuals", "pending", "people"):
            assert peer.call("bonus_result", view=view, offset=0, limit=1, **kw)["view"] == view
        assert peer.call("bonus_result", view="summary", **kw)["projects"] == 3
    assert reads == [(True, False), (False, False)] + [(True, True)] * 4 + [(True, False)]
    assert summary["budget"]["limit"] == state.runner.max_tokens
    output = peer.call("bonus_export", **kw)
    link = output["download_url"]
    old = peer.http.get(link)
    assert old.status_code == 200 and hashlib.sha256(old.content).hexdigest() == output["sha256"]
    assert "no-store" in old.headers["cache-control"]
    assert link == f"/cases/{cid}/exports/{kw['version']}/{output['sha256']}/result.xlsx"
    assert output["requires_web_login"]
    from tools.verify_archived_bonus import rehearse_delivery
    scratch = tmp_path / "isolated-drill"
    scratch.mkdir()
    before = cs.sha256(out / cs.CASE_FILE)
    drill = rehearse_delivery(out, scratch=scratch)
    assert drill["status"] == drill["web"] == drill["mcp"] == "MATCH"
    assert drill["mcp_amounts"] == "MATCH" and drill["mcp_people"] == len(rows)
    assert drill["mcp_projects"] == summary["projects"]
    assert drill["tokens"] == 0 and drill["files"] > 1 and not list(scratch.iterdir())
    assert drill["archive_review"] == "MATCH" and drill["unavailable_export"] == drill["restored_review"] == "BLOCKED"
    assert cs.sha256(out / cs.CASE_FILE) == before
    direct = f"/cases/{cid}/dl/out/result.xlsx"
    # A server-side permission failure is not an Agent grant failure or a
    # calculation failure. The approved version must survive restoration.
    from pathlib import Path
    original_open = Path.open

    def fail_output(path, *args, **kwargs):
        if path == out / "result.xlsx":
            raise PermissionError(13, "private storage detail", str(path))
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as change:
        change.setattr(Path, "open", fail_output)
        paused = peer.call("bonus_status", case_id=cid)
        assert paused["status"] == "OK" and paused["version"] == final["version"]
        assert paused["delivery"]["status"] == "UNVERIFIED"
        assert paused["delivery"]["reason"] == "access_denied"
        assert paused["delivery"]["issues"][0]["file"] == "result.xlsx"
        assert paused["delivery"]["issues"][0]["description"] == "拒绝访问"
        report_reply = post(order["web_url"] + "/analysis", **report_query)
        assert report_reply.status_code == 409 and "无法读取" in report_reply.text
        assert "无需重新核算" in report_reply.text and "private storage" not in report_reply.text
        assert "无需重新核算" in peer.call("bonus_result", error=True, **kw)
        assert "无法读取" in paused["next_action"] and "无需重新核算" in paused["next_action"]
        message = peer.call("bonus_export", error=True, **kw)
        assert "无法读取" in message and "private storage" not in message
        page = peer.http.get(order["web_url"])
        assert page.status_code == 200 and "无法读取" in page.text
        assert "查看受影响的 1 个文件" in page.text and "正式报表《result.xlsx》 · 拒绝访问" in page.text
        assert "下载正式结果（Excel）" not in page.text and "按当前已核验结果重新导出" not in page.text
        evidence = paused["delivery"]["archive"]
        assert evidence["round"] == paused["round"] and evidence["sha256"] == output["sha256"]
        check_link = evidence["review_url"]
        assert check_link == f"/cases/{cid}/archives/{final['version']}/{paused['round']}/{output['sha256']}/result.xlsx"
        assert "仅供核对" in paused["next_action"] and "download_url" not in paused
        assert check_link in page.text and "仅供核对" in page.text
        proof = peer.http.get(check_link)
        assert proof.status_code == 200 and proof.content == old.content
        from urllib.parse import unquote
        assert "留档" in unquote(proof.headers["content-disposition"])
        assert "no-store" in proof.headers["cache-control"]
        old_cookies = dict(peer.http.cookies)
        peer.http.cookies.clear()
        try:
            from urllib.parse import parse_qs, urlparse
            redirect = peer.http.get(check_link, follow_redirects=False)
            assert redirect.status_code == 303
            assert parse_qs(urlparse(redirect.headers["location"]).query)["next"] == [check_link]
        finally:
            peer.http.cookies.update(old_cookies)
        assert peer.http.get(check_link.replace(final["version"],"f"*64)).status_code == 409
        assert peer.http.get(check_link.replace(output["sha256"],"f"*64)).status_code == 409
        assert peer.http.get(check_link.replace(f"/{paused['round']}/", "/998/")).status_code == 409
        with cs.case_lock(out):
            assert peer.http.get(check_link).status_code == 409
        before = cs.sha256(out / cs.CASE_FILE)
        recorded = cs.load_case(out)["rounds"][-1]
        saved = out / "history" / f"第{recorded['n']}轮"
        extra = next(saved/name for name, _ in recorded["outputs"].values() if not name.endswith(".xlsx"))
        saved_bytes = extra.read_bytes()
        try:
            extra.write_bytes(b"changed")
            assert "archive" not in peer.call("bonus_status", case_id=cid)["delivery"]
            assert check_link not in peer.http.get(order["web_url"]).text
            assert peer.http.get(check_link).status_code == 409
        finally:
            extra.write_bytes(saved_bytes)
        assert cs.sha256(out / cs.CASE_FILE) == before
        assert peer.call("bonus_status", case_id=cid)["version"] == final["version"]
        peer.call("bonus_resume", error=True, **kw)
        for url in (link, direct):
            blocked = peer.http.get(url)
            assert blocked.status_code == 409 and "无法读取" in blocked.text
            assert "private storage" not in blocked.text and str(out) not in blocked.text
    restored = peer.call("bonus_status", case_id=cid)
    assert restored["version"] == final["version"] and restored["delivery"]["status"] == "READABLE"
    assert "archive" not in restored["delivery"] and peer.http.get(check_link).status_code == 409
    assert "下载正式结果（Excel）" in peer.http.get(order["web_url"]).text
    assert peer.http.get(direct).content == old.content
    # The login page preserves the pinned path, even for a fresh session.
    peer.http.cookies.clear()
    redirect = peer.http.get(link, follow_redirects=False)
    assert redirect.status_code == 303
    from urllib.parse import parse_qs, urlparse
    assert parse_qs(urlparse(redirect.headers["location"]).query)["next"] == [link]
    back = peer.http.post("/login", data=dict(username="ops", password=PW, next=link), follow_redirects=False)
    assert back.status_code == 303 and back.headers["location"] == link
    assert peer.http.get(link).content == old.content
    # Even identical bytes must not make an old link current after a new run.
    job = state.runner.jobs[cid]
    with monkeypatch.context() as change:
        change.setattr(job, "status", "running")
        assert peer.http.get(link).status_code == 409
    with cs.case_lock(out):
        assert peer.http.get(link).status_code == 409
    with monkeypatch.context() as change:
        change.setattr(job, "run_id", "changed_run")
        assert peer.http.get(link).status_code == 409
        fresh = peer.call("bonus_status", case_id=cid)
        current_link = peer.call("bonus_export", case_id=cid, version=fresh["version"])["download_url"]
        assert current_link != link and peer.http.get(current_link).content == old.content
    assert peer.http.get(link.replace(output["sha256"], "0" * 64)).status_code == 409
    # A file swapped after validation must never be served under a prior hash.
    original_audit = state.store.audit
    def replace_after_validation(*args, **kwargs):
        original_audit(*args, **kwargs)
        (out / "result.xlsx").write_bytes(b"unverified")

    with monkeypatch.context() as change:
        change.setattr(state.store, "audit", replace_after_validation)
        direct_result = peer.http.get(direct)
        assert direct_result.status_code == 200 and direct_result.content == old.content
        assert (out / "result.xlsx").read_bytes() == b"unverified"
        (out / "result.xlsx").write_bytes(old.content)
        resp = peer.http.get(link)
        assert resp.status_code == 409 or (resp.status_code == 200 and resp.content == old.content)
    assert (out / "result.xlsx").read_bytes() == b"unverified"
    assert peer.call("bonus_status", case_id=cid)["delivery"]["reason"] == "changed"
    assert "archive" not in peer.call("bonus_status", case_id=cid)["delivery"]
    assert "下载正式结果（Excel）" not in peer.http.get(order["web_url"]).text
    assert peer.http.get(direct).status_code == 409
    assert peer.http.get(link).status_code == 409
    peer.call("bonus_export", error=True, **kw)


def test_failure_proposal_needs_a_new_verified_round(pair, tmp_path):
    from tests.test_goal_award import Script, sources
    from bonus_agent.llm import FakeLLM

    peer, post, state = pair
    script = Script()

    def reject(messages):
        raise RuntimeError("模拟编制故障")

    def llm():
        primary = FakeLLM(reject, name="example-flash")
        primary.checker_llm = FakeLLM(script.chat, name="example-checker")
        return primary

    state.runner.llm_factory = llm
    order = peer.call(
        "bonus_create_case",
        name="trial",
        scenario="other_bonus",
        period="2027-01",
        award_target="试制奖",
        request_id="recheck",
    )
    cid = order["case_id"]
    for p in sources(tmp_path):
        order = peer.call(
            "bonus_attach_materials",
            case_id=cid,
            version=order["version"],
            name=p.name,
            content_base64=base64.b64encode(p.read_bytes()).decode(),
        )
    order = seal(peer, order)
    peer.call("bonus_start", case_id=cid, version=order["version"])
    job = state.runner.jobs[cid]
    job.thread.join(90)
    failure = peer.call("bonus_diagnose", case_id=cid)
    assert failure["status"] == "FAILED" and failure["error"], failure
    args = dict(
        case_id=cid,
        version=failure["version"],
        reason="回查取数条件",
        evidence="口径.txt第一行和试制奖明细表",
        stage="basis",
    )
    pending = peer.call("bonus_propose_revision", **args)
    assert pending["status"] == "REVISION_PENDING", pending
    peer.call("bonus_propose_revision", error=True, **args)
    result = peer.call(
        "bonus_validate_revision",
        case_id=cid,
        version=pending["version"],
        revision_id=pending["revision_id"],
    )
    assert not result["verified"]
    peer.call("bonus_export", case_id=cid, version=pending["version"], error=True)

    def restored():
        primary = FakeLLM(script.chat, name="example-flash")
        primary.checker_llm = FakeLLM(script.chat, name="example-checker")
        return primary

    state.runner.llm_factory = restored
    peer.call("bonus_resume", case_id=cid, version=pending["version"])
    second = state.runner.jobs[cid]
    second.thread.join(90)
    assert second.result == "AWAITING_TOTAL_CONFIRMATION", second.message
    from bonus_agent.web import pending_basis_confirmations

    out = state.store.dir(cid) / "out"
    scheme, _, digest = next(pending_basis_confirmations(cs.load_case(out), out))
    assert post(order["web_url"] + "/confirm-totals", scheme=scheme, digest=digest).status_code == 303
    final = state.runner.jobs[cid]
    final.thread.join(90)
    assert final.result == "OK", final.message
    saved = peer.call("bonus_status", case_id=cid)
    review = peer.call(
        "bonus_validate_revision",
        case_id=cid,
        version=saved["version"],
        revision_id=pending["revision_id"],
    )
    assert review["verified"] and review["revision_status"] == "OK"


def test_preflight_material_delta_does_not_finalize_or_reveal_answers(pair, monkeypatch):
    peer, post, state = pair
    previous = attach(peer, new(peer, "previous"))
    current = new(peer, "current")
    old = current["version"]
    current = peer.call(
        "bonus_attach_materials", case_id=current["case_id"], version=old,
        name="renamed.md", content_base64=base64.b64encode(b"test").decode(),
    )
    previous = peer.call(
        "bonus_attach_materials", case_id=previous["case_id"], version=previous["version"],
        name="scope.md", content_base64=base64.b64encode(b"previous scope").decode(),
    )
    d = state.store.dir(previous["case_id"])
    (d / "expected").mkdir(exist_ok=True)
    (d / "expected" / "never-disclose.md").write_text("private-answer", encoding="utf8")
    args = dict(case_id=current["case_id"], version=current["version"],
                previous_case_id=previous["case_id"], previous_version=previous["version"])
    tool = "bonus_inspect_materials"
    result = peer.call(tool, **args)
    assert result["comparison"]["renamed"] == [{"previous": "rules.md", "current": "renamed.md"}]
    assert result["comparison"]["previous_only"] == ["scope.md"]
    assert result["comparison"]["current_only"] == []
    assert "never-disclose" not in str(result) and "private-answer" not in str(result)
    for case in (previous, current):
        st = peer.call("bonus_status", case_id=case["case_id"])
        assert st["status"] == "NEEDS_MATERIAL_CONFIRMATION" and st["version"] == case["version"]
        assert not state.service.task(case["case_id"])
    for change in ({"version": old}, {"previous_version": ""}, {"previous_version": "old"}):
        assert "版本" in peer.call(tool, **{**args, **change}, error=True)
    with monkeypatch.context() as guard:
        guard.setattr("bonus_agent.agent_cases.material_role_report",
                      lambda directory: dict(reports=[], stale=True, errors=[]))
        assert "用途" in peer.call(tool, **args, error=True)
    assert post(previous["web_url"] + "/agent-access", grant=0).status_code == 303
    denied = peer.call(tool, **args, error=True)
    assert "权限" in denied and "scope.md" not in denied


def test_material_delta_keeps_copy_counts_and_distinguishes_changed_files():
    from bonus_agent.agent_cases import compare_input_lists

    def row(name, digest):
        return dict(name=name, sha256=digest * 64, bytes=123)

    a = [row("rules", "a"), row("same", "b"), row("a2", "b"), row("v1", "c")]
    b = [row("rules", "d"), row("same", "b"), row("new", "e"), row("v2", "c")]
    result = compare_input_lists(a, b)
    assert result["matching_content_count"] == 2
    assert result["same_name_changed"] == ["rules"]
    assert result["current_only"] == ["new"] and result["previous_only"] == []
    assert result["renamed"] == [{"previous": "v1", "current": "v2"}]
    assert result["duplicate_groups"] == [{"previous": ["a2", "same"], "current": ["same"]}]
    assert result == compare_input_lists(a[::-1], b[::-1])
    with pytest.raises(ValueError, match="重复路径"):
        compare_input_lists(a + [a[0]], b)
