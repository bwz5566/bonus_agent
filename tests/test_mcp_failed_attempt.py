"""A failed worker may save a stop checkpoint before the formal round can be committed."""

import json
import time
from datetime import datetime

import pytest

pytest.importorskip("mcp.server.mcpserver")
from bonus_agent import case as cs
from tests.test_mcp_service import attach, new, pair, seal  # noqa: F401


def write(path, payload):
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf8")


@pytest.fixture
def failed_attempt(pair):  # noqa: F811
    peer, _, state = pair
    cid = seal(peer, attach(peer, new(peer)))["case_id"]
    directory = state.store.dir(cid)
    out = directory / "out"
    saved = dict(status="NEEDS_CONFIRMATION", checkpoint_at=time.time() - 300)
    cs.save_case(
        out,
        dict(
            rounds=[dict(n=8, status="NEEDS_CONFIRMATION", pending=["q1"])],
            workspace={"workflow": {"fixed_commission": saved}},
        ),
    )
    answer = dict(id="q1", text="按季还是按月？", answer="按季")
    write(out / "questions.yaml", [answer])
    run_id = "a" * 16
    check = dict(
        status="FAILED",
        period="202609",
        error="分母为零，请核对预算",
        attempt_run_id=run_id,
        attempt_round=9,
        checkpoint_at=time.time(),
        questions=[answer],
        files=cs.fingerprint([directory / "materials" / "rules.md"]),
        events=[dict(round=9, node="stop", status="FAIL")],
    )
    task = dict(
        run_id=run_id,
        status="failed",
        phase="calculation",
        started=datetime.fromtimestamp(time.time() - 5).isoformat(timespec="seconds"),
        steps=127,
    )
    write(out / "commission_checkpoint.json", check)
    write(directory / "task.json", task)
    return peer, cid, out, check, task


@pytest.mark.parametrize("legacy", [False, True])
def test_report_current_failed_round_without_replacing_case(failed_attempt, legacy):
    peer, cid, out, check, task = failed_attempt
    if legacy:
        check.pop("attempt_run_id")
        check.pop("attempt_round")
        write(out / "commission_checkpoint.json", check)
        write(out.parent / "task.json", task)
    before = (out / "case.json").read_bytes()
    st = peer.call("bonus_status", case_id=cid)
    assert st["status"] == "FAILED"
    assert st["round"] == 9 and st["saved_round"] == 8
    assert st["task"]["run_id"] == task["run_id"]
    assert "已收到答复" not in st["next_action"]
    why = peer.call("bonus_diagnose", case_id=cid)
    assert why["version"] == st["version"]
    assert "分母为零" in why["error"]
    assert (out / "case.json").read_bytes() == before


@pytest.mark.parametrize(
    "change", ["answer", "revision", "material", "run", "round", "task", "old", "phase", "period", "waiting"]
)
def test_old_failure_must_not_override_current_state(failed_attempt, change):
    peer, cid, out, check, task = failed_attempt
    old_version = peer.call("bonus_status", case_id=cid)["version"]
    if change == "answer":
        write(out / "questions.yaml", [dict(check["questions"][0], answer="按月")])
    elif change == "revision":
        write(out / "commission_revisions.json", {"revisions": [{"id": "new", "status": "REVISION_PENDING"}]})
    elif change == "material":
        (out.parent / "materials" / "rules.md").write_text("new", encoding="utf8")
    elif change == "period":
        path = out.parent / "meta.json"
        write(path, dict(json.loads(path.read_text(encoding="utf8")), period="2026-08"))
    elif change == "waiting":
        check["questions"][0].pop("answer")
        write(out / "questions.yaml", check["questions"])
        write(out / "commission_checkpoint.json", check)
    elif change == "run":
        write(out.parent / "task.json", dict(task, run_id="b" * 16))
    elif change == "round":
        write(out / "commission_checkpoint.json", dict(check, attempt_round=8))
    elif change == "task":
        write(out.parent / "task.json", dict(task, status="done"))
    elif change == "old":
        check.pop("attempt_run_id")
        check.pop("attempt_round")
        write(out / "commission_checkpoint.json", dict(check, checkpoint_at=time.time() - 100))
        write(out.parent / "task.json", task)
    else:
        write(out.parent / "task.json", dict(task, phase="approval"))
    current = peer.call("bonus_status", case_id=cid)
    expected = {"revision": "REVISION_PENDING", "waiting": "NEEDS_CONFIRMATION"}
    assert current["status"] == expected.get(change, "READY_TO_RESUME")
    assert current["round"] == 8 and "saved_round" not in current
    if change in ("answer", "revision", "material", "run", "round"):
        assert current["version"] != old_version
        assert "已变化" in peer.call("bonus_resume", case_id=cid, version=old_version, error=True)
