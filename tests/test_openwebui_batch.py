import asyncio
import hashlib

import pytest

from tools.openwebui_batch import Batch, Problem, launch_follower, local_files, prepare

CID = "cafef00d1234"
SCOPE = {
    "period": "2026-09",
    "scenario": "sales_commission",
    "organization": "测试部门",
    "award": "",
}


def digest(b):
    return hashlib.sha256(b).hexdigest()


@pytest.fixture(scope="module")
def run():
    # Fake transports do not share tasks. A single Runner avoids creating a new
    # Windows event loop and socket pair for each synchronous fixture call.
    with asyncio.Runner() as runner:
        yield runner.run


@pytest.fixture()
def batch(tmp_path):
    (tmp_path / "订单.xlsx").write_bytes(b"test")
    (tmp_path / "口径.md").write_bytes(b"rules")
    return Batch(
        tmp_path, SCOPE, {"订单.xlsx": digest(b"test"), "口径.md": digest(b"rules")}
    )


class Fake:
    def __init__(self):
        self.status = "NEEDS_MATERIALS"
        self.scope = dict(SCOPE)
        self.files = []
        self.events = []
        self.rev = 0
        self.fail_once = False

    async def __call__(self, tool, **kw):
        from bonus_agent.agent_transport import TransportError
        import base64

        self.events.append(tool)
        if (
            self.status in ("AWAITING_AGENT", "RUNNING")
            and tool == "bonus_inspect_materials"
        ):
            raise Problem("service.idle rejects material reads during a run")
        assert kw["case_id"] == CID
        if tool == "bonus_attach_materials":
            assert kw["version"] == str(self.rev)
            buf = base64.b64decode(kw["content_base64"])
            self.files.append(
                {"name": kw["name"], "bytes": len(buf), "sha256": digest(buf)}
            )
            self.status = "NEEDS_MATERIAL_CONFIRMATION"
            self.rev += 1
            if self.fail_once:
                self.fail_once = False
                raise TransportError("lost reply", retryable=True)
        elif tool == "bonus_finalize_materials":
            assert kw["version"] == str(self.rev) and kw["expected_files"] == self.files
            self.rev += 1
            self.status = "READY"
        else:
            assert tool in ("bonus_inspect_materials", "bonus_status")
        task = {"run_id": "aabbcc"} if self.status == "AWAITING_AGENT" else {}
        return dict(
            self.scope,
            controller="external",
            case_id=CID,
            files=self.files,
            version=str(self.rev),
            status=self.status,
            round=0,
            task=task,
            source_release="version",
        )


def test_partial_batch_and_lost_reply_are_not_replayed(run, batch):
    api = Fake()
    api.fail_once = True
    for _ in range(2):
        assert run(prepare(api, CID, batch, "version"))["status"] == "READY"
    assert (
        api.events.count("bonus_attach_materials") == 2
        and api.events.count("bonus_finalize_materials") == 1
    )


@pytest.mark.parametrize(
    "fault", ["hash", "extra", "scope", "duplicate", "controller", "server", "started"]
)
def test_refuse_before_writing(run, batch, fault):
    api = Fake()
    if fault == "hash":
        (batch.root / "订单.xlsx").write_bytes(b"new")
    if fault == "extra":
        api.files.append({"name": "extra", "sha256": digest(b"x"), "bytes": 1})
    if fault == "duplicate":
        api.files.extend([dict(name="订单.xlsx", sha256=digest(b"test"), bytes=4)] * 2)
    if fault == "scope":
        api.scope["period"] = "2025-01"
    if fault == "started":
        api.status = "RUNNING"

    async def call(*args, **kwargs):
        st = await api(*args, **kwargs)
        if fault == "controller":
            st["controller"] = "internal"
        if fault == "server":
            st["source_release"] = "other"
        return st

    with pytest.raises(Problem):
        run(prepare(call, CID, batch, "version"))
    assert not any(
        t in api.events for t in ("bonus_attach_materials", "bonus_finalize_materials")
    )


@pytest.mark.parametrize(
    "name",
    [
        "../wrong.md",
        "参考答案.xlsx",
        "验收答案.xlsx",
        "04_期望结果.xlsx",
        "bad:C.xlsx",
        "x.txt.exe",
        "~$a.xlsx",
        "a\\b.xlsx",
    ],
)
def test_reject_unsafe_input(batch, name):
    with pytest.raises(Problem):
        local_files(Batch(batch.root, SCOPE, {name: digest(b"test")}))


def test_follows_real_running_case_only_does_not_start_or_resume(run, batch):
    api = Fake()
    st = run(prepare(api, CID, batch, "version"))
    api.status = "AWAITING_AGENT"
    seen = []

    async def follow():
        seen.append(True)
        return "OK"

    assert run(launch_follower(api, CID, st, follow, poll=0)) == "OK"
    assert (
        seen == [True]
        and "bonus_start" not in api.events
        and "bonus_resume" not in api.events
    )
    api.status = "STOPPED"
    with pytest.raises(Problem):
        run(launch_follower(api, CID, st, follow, poll=0))
    assert seen == [True]


@pytest.mark.parametrize(
    "state",
    [
        "NEEDS_CONFIRMATION",
        "AWAITING_TOTAL_CONFIRMATION",
        "READY_TO_RESUME",
        "APPROVED",
        "OK",
    ],
)
def test_handles_fast_jobs_that_finish_before_first_status_poll(run, batch, state):
    api = Fake()
    ready = run(prepare(api, CID, batch, "version"))

    async def status(tool, **kwargs):
        assert tool == "bonus_status"
        return dict(
            ready,
            status=state,
            task={"run_id": "1234", "status": "done"},
            round=1,
            version="next",
        )

    async def follow():
        return state

    assert run(launch_follower(status, CID, ready, follow, poll=0)) == state


@pytest.mark.parametrize(
    "change",
    [
        {"version": "other"},
        {"status": "NEEDS_CONFIRMATION", "task": {}},
        {"status": "FAILED", "task": {"run_id": "old"}},
        {"status": "RUNNING", "task": {"run_id": "old", "cancelled": True}},
        {"status": "RUNNING", "task": {"run_id": "old", "canceled": True}},
    ],
)
def test_changed_or_cancelled_launch_never_follows(run, batch, change):
    ready = run(prepare(Fake(), CID, batch, "version"))

    async def status(tool, **kwargs):
        assert tool == "bonus_status"
        return dict(ready, **change)

    with pytest.raises(Problem):
        run(launch_follower(status, CID, ready, None, poll=0))


def test_explicit_selection_does_not_add_an_answer_or_overwrite(batch, tmp_path):
    from tools.openwebui_batch import save_manifest, load_manifest

    (batch.root / "参考答案.xlsx").write_bytes(b"secret")
    plan = tmp_path / "manifest.json"
    save_manifest(plan, batch.root, SCOPE, list(batch.hashes))
    assert load_manifest(plan, batch.root) == batch
    assert "参考答案" not in plan.read_text(encoding="utf-8")
    with pytest.raises(Problem):
        save_manifest(plan, batch.root, SCOPE, ["订单.xlsx"])
    assert load_manifest(plan, batch.root) == batch


@pytest.mark.parametrize(
    "names", [[], ["订单.xlsx", "订单.xlsx"], ["参考答案.xlsx"], ["..\\外部.txt"]]
)
def test_reject_empty_duplicate_or_unsafe_manifest(batch, tmp_path, names):
    from tools.openwebui_batch import save_manifest

    plan = tmp_path / "manifest.json"
    with pytest.raises(Problem):
        save_manifest(plan, batch.root, SCOPE, names)
    assert not plan.exists()


@pytest.mark.parametrize(
    "raw",
    ["{", "[]", '{"scope":{},"hashes":{},"hashes":{}}', '{"scope":null,"hashes":{}}'],
)
def test_malformed_manifest_is_explained_before_network(tmp_path, raw):
    from tools.openwebui_batch import load_manifest

    path = tmp_path / "manifest.json"
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(Problem):
        load_manifest(path, tmp_path)


def test_only_chat_launch_instruction_uses_verified_case_and_ticket(run, batch):
    from tools.openwebui_batch import chat_request

    ready = run(prepare(Fake(), CID, batch, "version"))
    ready["version"] = "d" * 64
    note = chat_request(ready)
    assert CID in note and ready["version"] in note
    assert "单案跟进" in note and "bonus_start" in note
    assert "禁止领取" in note and "总额" in note
    assert not any(k in note for k in batch.hashes)
    for change in ({"case_id": "bad"}, {"version": "bad"}, {"status": "RUNNING"}):
        with pytest.raises(Problem):
            chat_request(dict(ready, **change))


def test_lost_status_before_handoff_retries_read_only(run, batch):
    from bonus_agent.agent_transport import TransportError

    ready = run(prepare(Fake(), CID, batch, "version"))
    events = []

    async def call(tool, **kwargs):
        events.append(tool)
        if len(events) == 1:
            raise TransportError("temporary", retryable=True)
        return dict(ready, status="NEEDS_CONFIRMATION", task={"run_id": "a"})

    async def follow():
        return "HUMAN"

    assert run(launch_follower(call, CID, ready, follow, poll=0)) == "HUMAN"
    assert events == ["bonus_status", "bonus_status"]


def test_does_not_compete_with_dispatch_or_proceed_on_changed_scope(run, batch):
    ready = run(prepare(Fake(), CID, batch, "version"))

    async def status(tool, **kwargs):
        assert tool == "bonus_status"
        return dict(ready, agent_dispatch=True)

    assert run(launch_follower(status, CID, ready, None, poll=0)) == "SERVER_WORKER"

    async def changed(tool, **kwargs):
        assert tool == "bonus_status"
        return dict(ready, period="2000-03", status="RUNNING", task={"run_id": "a"})

    with pytest.raises(Problem):
        run(launch_follower(changed, CID, ready, None, poll=0))
