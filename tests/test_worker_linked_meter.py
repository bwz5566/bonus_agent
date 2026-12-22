"""Reconnect without losing usage, charging twice or sending an unreserved request."""
import asyncio
from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

from bonus_agent.agent_transport import TransportError
from bonus_agent.agent_worker import Driver, Journal, Pause
from bonus_agent.author_meter import read_meter, update_meter, view_meter
from bonus_agent.llm import RunBudgetError
from tests.test_node_author import NODE, make_author


class Channel:
    def __init__(self, directory):
        self.path = directory / "author.json"
        self.closed = self.paid_calls = False
        self.drop = None
        self.server_limit = 90000
        self.submits = []
        self.messages = []

    async def __call__(self, name, **args):
        args.pop("case_id")
        entry = read_meter(self.path)
        if name == "bonus_status":
            budget = {"remaining": self.server_limit}
            if entry:
                budget["author_meter"] = view_meter(entry)
            return dict(status="STOPPED" if self.closed else "AWAITING_AGENT", controller="external",
                        node_id=NODE["node_id"], task={"run_id": NODE["run_id"]},
                        author_meter_version=1, remaining_seconds=1200, budget=budget)
        if name == "bonus_next_node":
            return dict(**NODE, status="AWAITING_AGENT")
        if name == "bonus_author_usage":
            self.messages.append(deepcopy(args))
            if self.drop == "before_" + args["stage"]:
                raise TransportError("connection lost")
            entry = update_meter(self.path, remaining=self.server_limit, **args)
            if self.drop == args["stage"]:
                raise TransportError("ack lost")
            return dict(accepted=True, author_meter=view_meter(entry))
        if name == "bonus_read_source":
            assert entry["stage"] == "settle"
            return {"text": "发货日"}
        assert name == "bonus_submit_node"
        assert entry["stage"] == "settle" and entry["reserved"] == 0
        self.submits.append(args["response"])
        self.closed = True
        return dict(accepted=True, run_id=args["run_id"], node_id=args["node_id"])


def _deny_replace(code):
    error = PermissionError("test file unavailable")
    error.winerror = code
    raise error


@pytest.mark.skipif(os.name != "nt", reason="Windows denies replacing an open ledger")
def test_windows_journal_settles_once_after_reader_closes(tmp_path, monkeypatch):
    replace = os.replace
    denials = []
    with Journal(tmp_path, "abc", 90000) as journal:
        journal.reserve(500)
        with journal.file.open("rb") as reader:
            def release_on_denial(source, target):
                try:
                    return replace(source, target)
                except PermissionError as exc:
                    denials.append(exc.winerror)
                    assert journal.data["reserved"] == 500
                    reader.close()
                    raise

            monkeypatch.setattr(os, "replace", release_on_denial)
            journal.settle(80)
        assert denials and set(denials) <= {5, 32, 33}
        assert journal.read() == journal.data == dict(used=80, reserved=0, submitted=0)


@pytest.mark.parametrize("code", [5, 32, 33])
def test_journal_retries_only_the_flushed_file_not_the_paid_step(tmp_path, monkeypatch, code):
    endpoint = Channel(tmp_path)
    replace = os.replace
    seen = {}

    def temporary_denial(source, target):
        if Path(target) == journal.file:
            body = Path(source).read_bytes()
            entry = json.loads(body)
            if entry.get("preparing") or entry.get("owe_settlement"):
                copies = seen.setdefault(Path(source), [])
                copies.append(body)
                if len(copies) == 1:
                    _deny_replace(code)
        return replace(source, target)

    monkeypatch.setattr(os, "replace", temporary_denial)
    with Journal(tmp_path / "worker", "abc", 90000) as journal:
        author, calls, *_ = make_author(monkeypatch, '{"units":[]}', reserve=journal.reserve, settle=journal.settle)
        assert asyncio.run(Driver(endpoint, author, journal, poll=0).run())["status"] == "STOPPED"
        assert journal.read() == journal.data and not journal.data["reserved"]
        assert journal.data["used"] == read_meter(endpoint.path)["used"] == 49
    assert len(seen) >= 2 and all(len(v) == 2 and v[0] == v[1] for v in seen.values())
    assert [m["stage"] for m in endpoint.messages] == ["reserve", "settle"]
    assert len(calls) == 1 and endpoint.submits == [{"units": []}]


@pytest.mark.parametrize("code", [5, 112])
def test_journal_write_failure_keeps_last_reservation_across_restart(tmp_path, monkeypatch, code):
    from bonus_agent.infra import atomic

    attempted = []

    def unavailable(source, target):
        attempted.append(source)
        _deny_replace(code)

    with Journal(tmp_path, "abc", 90000) as journal:
        journal.reserve(500)
        saved = journal.file.read_bytes()
        with monkeypatch.context() as patch:
            patch.setattr(atomic, "_BACKOFF", (0, 0))
            patch.setattr(os, "replace", unavailable)
            with pytest.raises(Pause, match="编制账本"):
                journal.settle(80)
        assert len(attempted) == (3 if code == 5 else 1)
        assert journal.file.read_bytes() == saved and journal.read() == journal.data
        assert set(tmp_path.iterdir()) == {journal.file, journal.file.with_suffix(".lock")}
    with Journal(tmp_path, "abc", 90000) as reopened:
        assert reopened.data["used"] == 0 and reopened.data["reserved"] == 500
        assert reopened.snapshot()["author_reservable"] == 0
        with pytest.raises(Pause):
            reopened.reserve(200)
        assert reopened.file.read_bytes() == saved and reopened.data == reopened.read()


@pytest.mark.parametrize("drop", ["before_reserve", "reserve", "before_settle", "settle"])
def test_lost_receipt_replays_usage_not_the_model(tmp_path, monkeypatch, drop):
    endpoint = Channel(tmp_path)
    endpoint.drop = drop
    calls = []
    for attempt in range(2):
        with Journal(tmp_path / "worker", "abc", 90000) as journal:
            author, requests, *_ = make_author(monkeypatch, '{"units":[]}', reserve=journal.reserve, settle=journal.settle)
            driver = Driver(endpoint, author, journal, poll=0)
            if not attempt:
                journal.save(used=901)
                with pytest.raises(TransportError):
                    asyncio.run(driver.run())
                assert len(requests) == int("settle" in drop)
                if "settle" in drop:
                    assert journal.data["candidate"] == {"units": []}
                endpoint.drop = None
            else:
                assert asyncio.run(driver.run())["status"] == "STOPPED"
                assert journal.data["used"] == 950 and journal.data["reserved"] == 0
            calls.extend(requests)
    assert len(calls) == 1 and endpoint.submits == [{"units": []}]
    assert read_meter(endpoint.path)["used"] == 950


@pytest.mark.parametrize("legacy", [False, True])
def test_cancellation_during_paid_response_closes_without_replaying(tmp_path, monkeypatch, legacy):
    class Cancelled(Channel):
        async def __call__(self,name,**args):
            if name=="bonus_submit_node" and self.closed:
                self.submits.append(args["response"])
                raise TransportError("expired", tool_error=True)
            result=await super().__call__(name,**args)
            if name=="bonus_author_usage" and args["stage"]=="settle":
                self.closed=True
                if not legacy:
                    result["node_active"]=False
            if name=="bonus_status" and self.closed:
                result["task"]["cancelled"]=True
                result["status"]="FAILED"
            return result

    endpoint=Cancelled(tmp_path)
    with Journal(tmp_path,"worker",90000) as journal:
        author,calls,*_=make_author(monkeypatch,'{"units":[]}',reserve=journal.reserve,settle=journal.settle)
        state=asyncio.run(Driver(endpoint,author,journal,poll=0).run())
        assert state["task"]["cancelled"]
        assert len(calls)==1 and len(endpoint.submits)==int(legacy)
        assert not journal.data["candidate"] and not journal.data["owe_settlement"]
        assert journal.data["used"]==read_meter(endpoint.path)["used"]==49
        assert not journal.data["reserved"]


def test_unconfirmed_usage_blocks_following_worker_and_review(tmp_path, monkeypatch):
    endpoint = Channel(tmp_path)
    with Journal(tmp_path, "worker", 90000) as journal:
        author, calls, *_ = make_author(monkeypatch, None, reserve=journal.reserve, settle=journal.settle)
        with pytest.raises(RunBudgetError, match="未知"):
            asyncio.run(Driver(endpoint, author, journal).run())
        assert journal.data["reserved"] == read_meter(endpoint.path)["reserved"] > 0
        with pytest.raises(Pause, match="尚未确认"):
            asyncio.run(Driver(endpoint, author, journal).run())
        assert len(calls) == 1 and not endpoint.submits
    with Journal(tmp_path, "another", 90000) as wrong:
        author, calls, *_ = make_author(monkeypatch, '{"units":[]}', reserve=wrong.reserve, settle=wrong.settle)
        with pytest.raises(Pause, match="不同"):
            asyncio.run(Driver(endpoint, author, wrong).run())
        assert not calls


def test_request_for_source_has_its_own_receipt_and_charge(tmp_path, monkeypatch):
    endpoint = Channel(tmp_path)
    with Journal(tmp_path, "worker", 90000) as journal:
        author, calls, *_ = make_author(monkeypatch, '{"read_source":{"source":"R1"}}', '{"units":[]}',
                                      reserve=journal.reserve, settle=journal.settle)
        assert asyncio.run(Driver(endpoint, author, journal).run())["status"] == "STOPPED"
        assert len(calls) == 2 and journal.data["used"] == 98
        assert [(x["sequence"], x["stage"], x["used"]) for x in endpoint.messages] == [
            (1, "reserve", 0), (1, "settle", 49), (2, "reserve", 49), (2, "settle", 98)]


def test_migrate_existing_usage_without_start_or_model_access(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    from bonus_agent import agent_worker as worker
    from tests.test_mcp_author import Peer, Script, TestClient, setup_case

    app, key = setup_case(tmp_path, Script("direct"), max_tokens=150000)
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, key)
        case = peer.call("bonus_create_case", request_id="migration", name="试制奖", controller="external",
                         scenario="other_bonus", period="2027-01", award_target="试制奖")
        cid = case["case_id"]
        path = app.state.store.dir(cid) / ".model_budget" / "usage.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(dict(version=1, actual_used_tokens=100000,
                                        unconfirmed_reserved_tokens=250, inflight_reserved_tokens=0)))
        original = path.read_bytes()
        url = "http://127.0.0.1:8080/mcp"
        folder = tmp_path / "workers"
        sub = folder / worker.digest(url)[:24]
        sub.mkdir(parents=True)
        (sub / (cid + ".json")).write_text(json.dumps(dict(used=30000, reserved=0, submitted=4)))
        args = SimpleNamespace(case=cid, url=url, allow_lan=False, state_dir=folder, author_limit=50000)

        class Local:
            def __init__(self, url, **kwargs):
                self.url = url

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_):
                pass

            async def call(self, name, **kwargs):
                assert name in ("bonus_status", "bonus_author_usage")
                return peer.call(name, **kwargs)

        monkeypatch.setattr(worker, "MCPTransport", Local)
        monkeypatch.setattr(worker, "build_author", lambda *_: pytest.fail("不可启动编制"))
        for _ in range(2):
            asyncio.run(worker.sync_usage(args))
            st = peer.call("bonus_status", case_id=cid)
            assert st["version"] == case["version"] and st["budget"]["combined"]["remaining"] == 19750
            assert path.read_bytes() == original
        assert capsys.readouterr().out.count("USAGE_SYNCED") == 2
