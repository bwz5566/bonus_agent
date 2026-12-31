import time
import json
import os
import hashlib
import pytest
from fastapi.testclient import TestClient
from bonus_agent.web import create_app, Store
from bonus_agent.mcp import session_host as host


def login(web, store, name):
    r = web.post("/login", data=dict(username=name, password="user-pass-2035"), follow_redirects=False)
    assert r.status_code == 303
    return store.csrf(web.cookies["bonus_session"])


def test_web_session_consent_owner_version_and_delivery(tmp_path, monkeypatch):
    monkeypatch.delenv("BONUS_PYTHON_WEB_MODEL", raising=False)
    store = Store(tmp_path)
    for username in ("eva", "leo"):
        store.users.add(username, "user-pass-2035", ["editor"])
    assert TestClient(create_app(tmp_path, lambda: None)).get("/python").status_code == 404
    monkeypatch.setenv("BONUS_PYTHON_WEB_MODEL", "deepseek-flash")
    monkeypatch.setenv("BONUS_PYTHON_REVIEW_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("BONUS_PYTHON_WEB_LIMIT", "9999")
    monkeypatch.setenv("BONUS_PYTHON_WASI", "fake")
    received = []

    async def run(args):
        received.append(args)
        assert args.python and args.auto_export and args.allocation and args.limit == 9000
        assert args.model == "deepseek-flash" and args.review_model == "deepseek-v4-pro"
        file = args.work / "chat.json"
        if len(received) == 1:
            assert args.files[0].read_bytes() == b"hello"
            host.save(
                file,
                dict(
                    status="awaiting_answer",
                    pending=True,
                    events=[],
                    history=[dict(content="Need <proof>")],
                ),
            )
        elif len(received) == 2:
            assert args.reply == "confirmed" and not args.files
            host.save(
                file,
                dict(
                    status="review_interrupted",
                    pending=False,
                    known={},
                    history=[
                        host.message("user", "test"),
                        host.message("assistant", "question"),
                        host.message("user", "confirmed"),
                    ],
                    discussions=[dict(at=1, reply_at=2, revision="origin")],
                ),
            )
        else:
            assert args.correct_reply[:2] == ("1", "changed") and not args.reply
            (args.work / "trial.xlsx").write_bytes(b"abc")
            host.save(
                file,
                dict(
                    status="exported",
                    pending=False,
                    events=[],
                    artifact=dict(saved_attachment="trial.xlsx", sha256=hashlib.sha256(b"abc").hexdigest()),
                ),
            )

    monkeypatch.setattr(host, "resilient_run", run)
    with TestClient(create_app(tmp_path, lambda: None)) as web:
        token = login(web, store, "eva")
        assert "/python" in web.get("/").text
        files = {"files": ("input.csv", b"hello")}
        post = dict(csrf=token, goal="试算", limit="9000", allocation="yes")

        def start(**kw):
            return web.post("/python/new", data={**post, **kw}, files=files, follow_redirects=False)

        assert start().status_code == 400
        assert start(consent="yes", csrf="").status_code == 403
        assert start(consent="yes", limit="10000").status_code == 400
        assert not received
        r = start(consent="yes")
        assert r.status_code == 303
        url = r.headers["location"]

        def await_text(t):
            for _ in range(100):
                body = web.get(url).text
                if t in body:
                    return body
                time.sleep(0.025)
            assert False, body[-640:]

        body = await_text("Need &lt;proof&gt;")
        import re

        version = re.search(r'name="version" value="([0-9a-f]+)"', body)[1]
        assert web.get(url + "/excel").status_code == 409
        reply = dict(csrf=token, reply="confirmed", version=version)
        assert web.post(url, data=dict(reply, version="changed")).status_code == 409
        assert web.post(url, data=reply, follow_redirects=False).status_code == 303
        change = await_text("修订第 1 组答复")
        latest = re.search(r'name="version" value="([0-9a-f]+)"', change)[1]
        edit = dict(csrf=token, version=latest, index="1", correction="changed")
        assert web.post(url, data=dict(edit, version=version)).status_code == 409
        assert web.post(url, data=edit, follow_redirects=False).status_code == 303
        await_text("下载 Excel")
        assert web.post(url, data=reply).status_code == 409
        assert web.get(url + "/excel").content == b"abc"
        (received[-1].work / "trial.xlsx").write_bytes(b"bad")
        assert web.get(url + "/excel").status_code == 409
        login(web, store, "leo")
        assert web.get(url).status_code == 404
        assert web.get(url + "/excel").status_code == 404
        assert len(received) == 3


@pytest.mark.skipif(not os.getenv("BONUS_PYTHON_WASI"), reason="local Python runtime not configured")
def test_web_to_real_mcp_without_provider(tmp_path, monkeypatch):
    """Use real web routes, HTTP MCP, Wasmtime, independent checks and Excel."""
    from io import BytesIO
    from openpyxl import load_workbook

    store = Store(tmp_path)
    store.users.add("eva", "user-pass-2035", ["editor"])
    monkeypatch.setenv("BONUS_PYTHON_WEB_MODEL", "deepseek-flash")
    monkeypatch.setenv("BONUS_PYTHON_REVIEW_MODEL", "deepseek-v4-pro")
    monkeypatch.setenv("BONUS_PYTHON_WEB_LIMIT", "1000000")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "stub")
    for name in ("BONUS_PYTHON_SECRETS", "BONUS_PYTHON_LOOPBACK"):
        monkeypatch.delenv(name, raising=False)
    steps = [
        (
            "program",
            "report=dict(projects=[dict(key=k,qty=v,amount=D(v)*3) for k,v in table('S1')[1:]],total=18)",
        ),
        ("links", "report['excel']={'drivers':['qty'],'formulas':{'amount':'qty*3'}}"),
        (
            "audit",
            "assert {p['key']for p in report['projects']}=={r[0]for r in table('S1')[1:]}; print('checked')",
        ),
        ("links", ""),  # reviewer flags a correction, without executing it
        ("links", "report['excel']={'drivers':['qty'],'formulas':{'amount':'3*qty'}}"),
        ("audit", "for k,v in table('S1')[1:]: expect(k,D(v)*3)"),
    ]
    seen = []

    async def fake(api, meter, req, key):
        i = len(seen)
        seen.append(req["model"])
        cell, code = steps[i]
        fields = dict(cell=cell, code=code)
        if i in (3, 4):
            fields.update(action="revise", note="recheck source")
        return dict(
            id=str(i),
            model=req["model"],
            usage={},
            output=[
                dict(
                    type="function_call", call_id=str(i), name="bonus_python", arguments=json.dumps(fields)
                )
            ],
        )

    monkeypatch.setattr(host, "complete", fake)
    with TestClient(create_app(tmp_path, lambda: None)) as web:
        token = login(web, store, "eva")
        r = web.post(
            "/python/new",
            data=dict(goal="工单按件计奖", csrf=token, limit="1000000", consent="yes"),
            files={"files": ("work.csv", b"job,units\nA,2\nB,4\n")},
            follow_redirects=False,
        )
        assert r.status_code == 303
        url = r.headers["location"]
        # Join the actual worker. A fixed delay for a complete suite of separate
        # WASI validations can expire even when each individual call succeeds.
        # Avoid constantly polling the file system while the worker is running.
        import threading

        worker_name = "calculation-" + url.rsplit("/", 1)[-1]
        worker = next((t for t in threading.enumerate() if t.name == worker_name), None)
        if worker is not None:
            worker.join(timeout=600)
            assert not worker.is_alive(), ("web worker still running", seen)
        assert web.get(url + "/progress").json()["running"] is False
        body = web.get(url).text
        assert "下载 Excel" in body, (seen, body[-700:])
        assert seen == ["deepseek-flash"] * 2 + ["deepseek-v4-pro"] * 2 + [
            "deepseek-flash",
            "deepseek-v4-pro",
        ]
        data = json.loads(next(tmp_path.rglob("chat.json")).read_bytes())
        repeats = [s for s in data["steps"] if s.get("origin") == "local_recheck"]
        assert len(repeats) == 1 and repeats[0]["feedback"]["status"] == "reviewed"
        assert repeats[0]["feedback"]["preview_id"] != repeats[0]["prior_preview"]
        result = web.get(url + "/excel")
        assert result.status_code == 200
        w = load_workbook(BytesIO(result.content), data_only=True)
        assert "项目明细" in w and any(c.value == 18 for row in w["核算汇总"] for c in row)
        w.close()

        from bonus_agent.mcp.acceptance import inspect_case
        from bonus_agent.mcp.python_client import decision_id

        baseline = dict(
            inputs={"work.csv": hashlib.sha256(b"job,units\nA,2\nB,4\n").hexdigest()},
            decision_id=decision_id(data),
            report=dict(projects=[dict(key="B", amount=12), dict(key="A", amount=6)], total=18),
        )
        work = next(tmp_path.rglob("chat.json")).parent
        proof = inspect_case(work, baseline)
        assert proof["exact"] and proof["formula_count"] >= 2 and proof["mode"] == "original_export"
        baseline["decision_id"] = "old"
        with pytest.raises(ValueError, match="基准"):
            inspect_case(work, baseline)


def test_status_poll_releases_the_form_without_reloading(tmp_path, monkeypatch):
    from pathlib import Path
    from urllib.parse import urlsplit

    api = pytest.importorskip("playwright.sync_api")
    store = Store(tmp_path)
    store.users.add("worker", "user-pass-2035", ["editor"])
    monkeypatch.setenv("BONUS_PYTHON_WEB_MODEL", "deepseek-flash")
    monkeypatch.setenv("BONUS_PYTHON_WEB_LIMIT", "5000")
    monkeypatch.setenv("BONUS_PYTHON_WASI", "unused")
    monkeypatch.delenv("BONUS_PYTHON_REVIEW_MODEL", raising=False)
    import threading

    release = threading.Event()

    async def pause(args):
        release.wait(55)
        host.save(
            args.work / "chat.json",
            dict(status="awaiting_answer", pending=True, history=[dict(content="Which rate?")]),
        )

    monkeypatch.setattr(host, "resilient_run", pause)
    with TestClient(create_app(tmp_path, lambda: None)) as web, api.sync_playwright() as pw:
        exe = os.environ.get("BONUS_TEST_CHROMIUM") or pw.chromium.executable_path
        if not Path(exe).is_file():
            pytest.skip("Chromium unavailable")
        browser = pw.chromium.launch(executable_path=exe)
        try:
            csrf = login(web, store, "worker")
            result = web.post(
                "/python/new",
                data=dict(csrf=csrf, goal="check rates", consent="yes", limit="5000"),
                files={"files": ("jobs.csv", b"qty\n4")},
                follow_redirects=False,
            )
            assert result.status_code == 303
            url = result.headers["location"]
            page = browser.new_page()
            navigations = []

            def intercept(route):
                u = urlsplit(route.request.url)
                if u.hostname != "testserver" or route.request.method != "GET":
                    return route.abort()
                if route.request.is_navigation_request():
                    navigations.append(u.path)
                response = web.get(u.path)
                route.fulfill(
                    status=response.status_code, body=response.content, headers=dict(response.headers)
                )

            page.route("**/*", intercept)
            page.goto("http://testserver" + url)
            assert page.locator("#session-progress script").count() == 1
            release.set()
            field = page.locator('textarea[name="reply"]')
            field.wait_for(timeout=20000)
            field.fill("user draft")
            assert page.locator("main").inner_text().count("Which rate?") == 1
            assert field.input_value() == "user draft" and navigations == [url]
        finally:
            release.set()
            browser.close()
