import asyncio
import json
from types import SimpleNamespace

import pytest

from bonus_agent import agent_worker as worker
from bonus_agent.author_meter import view_meter
from bonus_agent.commission_chain import source_release


def test_release_label_is_cross_platform_ignores_secrets_and_detects_changed_code(tmp_path):
    p = tmp_path / "bonus_agent"
    (p / "config").mkdir(parents=True)
    (p / "config/models.yaml").write_bytes(b"models: {}\r\n")
    src = p / "a.py"
    src.write_bytes(b"X=1\r\n")
    before = source_release(tmp_path)
    assert before and len(before) == 64
    (p / "config/secrets.yaml").write_bytes(b"private")
    src.write_bytes(b"X=1\n")
    assert source_release(tmp_path) == before
    src.write_bytes(b"X=2\n")
    assert source_release(tmp_path) != before


@pytest.mark.parametrize("variant", ["legacy", "synced", "mismatch", "missing", "wrong_release",
                                     "missing_version", "busy", "bad_aggregate", "broken",
                                     "wrong_scope", "wrong_server", "fresh", "no_usage"])
def test_check_only_reads_status_and_local_original_no_models(tmp_path, monkeypatch, variant):
    cid = "abc123def456"
    url = "http://127.0.0.1:18080/mcp"
    args = SimpleNamespace(case=cid, url=url, allow_lan=False, author_limit=5000, state_dir=tmp_path)
    path = tmp_path / worker.digest(url)[:24] / (cid+".json")
    entry = dict(ledger_id="1"*32, sequence=0, stage="sync", used=800, reserved=0, run_id="", node_id="")
    journal = dict(used=800, reserved=0, submitted=5, candidate={"private":123456789})
    budget = dict(limit=4000, remaining=3000, actual_used_tokens=1000)
    st = dict(case_id=cid, controller="external", status="READY_TO_RESUME", round=3,
              source_release=source_release(), budget=budget)
    if variant in ("synced", "mismatch", "bad_aggregate"):
        journal.update(meter=entry)
        budget.update(author_meter=view_meter(entry),combined=dict(actual_used_tokens=1800,remaining=2200))
    if variant == "bad_aggregate":
        budget["combined"]["remaining"] += 10
    elif variant == "mismatch":
        journal["used"] = 0
    elif variant == "busy":
        journal["reserved"] = 200
        st["status"] = "RUNNING"
    elif variant == "wrong_release":
        st["source_release"] = "f"*64
    elif variant == "missing_version":
        st.pop("source_release")
    elif variant == "wrong_scope":
        budget["scope"] = "combined"
    elif variant == "wrong_server":
        budget["remaining"] = 3500
    elif variant == "no_usage":
        budget.pop("actual_used_tokens")
    elif variant == "fresh":
        st.update(status="READY", round=0)
        st["budget"] = dict(limit=4000)
    if variant not in ("missing", "fresh"):
        path.parent.mkdir()
        path.write_text("{" if variant == "broken" else json.dumps(journal), encoding="utf8")
    snapshot = {p:p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
    calls = []

    class ReadOnly:
        def __init__(self, url, **kw):
            self.url = url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def call(self, name, **params):
            calls.append(name)
            assert name == "bonus_status" and params == {"case_id":cid}
            return st

    monkeypatch.setattr(worker,"MCPTransport",ReadOnly)
    monkeypatch.setattr(worker,"build_author",lambda *a: pytest.fail("No model calls"))
    if variant == "broken":
        with pytest.raises(worker.Pause):
            asyncio.run(worker.check_case(args))
    else:
        result = asyncio.run(worker.check_case(args))
        assert result["same_code"] is (None if variant == "missing_version" else variant != "wrong_release")
        assert "private" not in str(result) and entry["ledger_id"] not in str(result)
        if variant in ("missing", "mismatch", "bad_aggregate", "wrong_scope", "wrong_server", "no_usage"):
            assert "combined_remaining" not in result and result["notes"]
        else:
            expected = {"fresh": 4000, "busy": 2000}.get(variant, 2200)
            assert result["combined_remaining"] == expected
            assert result["combined_used"] + result["combined_reserved"] + expected == 4000
            assert result["synchronized"] is (variant == "synced")
    assert calls == ["bonus_status"]
    assert snapshot == {p:p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}
