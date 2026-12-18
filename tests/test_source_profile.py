"""Focused profiling only uses physical previews authorized for this external node."""

import time
from types import SimpleNamespace

import pytest

from bonus_agent.commission_sources import ParameterTable, Sheet
from bonus_agent.external_author import NodeChannel
from bonus_agent.source_workbook import FormulaCell


def channel_for(rows, formats=None):
    sheet = Sheet("S1", "source.xlsx", "销售", rows, formats=formats)
    table = ParameterTable("T1", "rules.pptx", 1, 1, "比例", [["部门"], ["A"], ["B"], ["A"]])
    channel = NodeChannel(SimpleNamespace(), SimpleNamespace(cancel=False))
    channel.catalog = SimpleNamespace(sheets={"S1": sheet}, tables={"T1": table}, blocks={"R1": {}})
    channel.pending = ({"node_id": "n"}, {}, "{}", time.monotonic()+120)
    return channel


def test_exact_display_groups_without_formula_cache_or_type_coercion():
    f = FormulaCell("销售", "B4", "=B2*10", cached=75555)
    channel = channel_for(
        [("ID", "占比"), (1, 0.2), ("001", "20.0%"), ("X", f), (True, None), (1, None)],
        formats={(2, 1): "000", (2, 2): "0.0%"},
    )
    profile = channel.source("n", "S1", 2, 30, 1, group_columns=[2, 1])
    assert profile["complete"] and profile["omitted_groups"] == 0
    assert profile["scanned_rows"] == 5 and profile["distinct_count"] == 4
    assert profile["items"][0] == dict(values=["20.0%", "001"], count=2, first_row=2)
    assert "75555" not in str(profile)
    assert profile["items"][1]["values"] == [str(f), "X"]
    assert profile["items"][2]["values"][1] is True
    assert type(profile["items"][3]["values"][1]) is int


def test_profile_frequencies_over_all_rows_are_not_a_sample():
    channel = channel_for([("A",), ("A",), ("B",)] + [("C",)]*31)
    result = channel.source("n", "S1", 1, 1, 1, group_columns=[1])
    assert result["items"] == [dict(values=["C"], count=31, first_row=4)]
    assert result["scanned_rows"] == 34 and result["distinct_count"] == 3
    assert not result["complete"] and result["omitted_groups"] == 2
    result = channel.source("n", "T1", 2, 2, 1, group_columns=[1])
    assert result["items"] == [
        dict(values=["A"], count=2, first_row=2), dict(values=["B"], count=1, first_row=3),
    ]
    assert result["complete"]


@pytest.mark.parametrize("columns", [[], [0], [-1], [True], ["2"], [1, 1], [1, 2, 3, 4, 5]])
def test_invalid_column_profiles(columns):
    with pytest.raises(ValueError):
        channel_for([("x", "y")]).source("n", "S1", 1, 2, 1, group_columns=columns)


def test_profile_requires_real_rows_and_bounded_groups(monkeypatch):
    channel = channel_for([("A", 1), ("B",)])
    with pytest.raises(ValueError, match="R2C2"):
        channel.source("n", "S1", 1, 1, 1, group_columns=[2])
    for source, start in [("", 1), ("R1", 1), ("S1", 3), ("T1", 0)]:
        with pytest.raises(ValueError):
            channel.source("n", source, start, 2, 1, group_columns=[1])
    monkeypatch.setattr("bonus_agent.external_author.MAX_PROFILE_GROUPS", 1)
    with pytest.raises(ValueError, match="组合"):
        channel.source("n", "S1", 1, 1, 1, group_columns=[1])


def test_profile_mcp_requires_authorized_worker_and_bound_node(tmp_path, monkeypatch):
    pytest.importorskip("mcp.server.mcpserver")
    from fastapi.testclient import TestClient
    from tests.test_mcp_author import Peer, Script, setup_case, start

    monkeypatch.setenv("BONUS_AGENT_DISPATCH", "1")
    app, token = setup_case(tmp_path, Script("direct"))
    with TestClient(app, base_url="http://127.0.0.1:8080") as http:
        peer = Peer(http, token)
        run = start(peer, tmp_path)
        cid = run["case_id"]
        job = app.state.runner.jobs[cid]
        try:
            with job.external.condition:
                assert job.external.condition.wait_for(lambda: job.external.pending, timeout=25)
            st = peer.call("bonus_status", case_id=cid)
            assert st["source_profile"] is True
            args = dict(**run, worker_id="a"*32, node_id=st["node_id"], source="S1", start=2)
            peer.call("bonus_read_source", **args, group_columns=[3], error=True)
            peer.call("bonus_next_node", **run, worker_id=args["worker_id"])
            original = peer.call("bonus_read_source", **args)
            assert original["items"][0]["values"] == ["A", 100, "甲"]
            profile = peer.call("bonus_read_source", **args, group_columns=[3])
            assert profile["items"][0] == dict(values=["甲"], count=2, first_row=2)
            for change in ({"case_id": "x"}, {"worker_id": "b"*32}, {"run_id": "wrong"},
                           {"node_id": "wrong"}, {"source": "R1"}, {"group_columns": [True]},
                           {"group_columns": [1.0]}, {"group_columns": ["1"]}, {"group_columns": [4]}):
                peer.call("bonus_read_source", error=True, **{**args, "group_columns": [3], **change})
        finally:
            peer.call("bonus_stop", **run)
            job.thread.join(15)
