"""Exercise the external author's actual transport wrapper with no network."""
import asyncio
from copy import deepcopy
import json
from types import SimpleNamespace as Obj
import time

import pytest

from bonus_agent.agent_worker import BudgetPause, Journal, Pause, build_author
from bonus_agent.llm import LLM, LLMError, RunBudgetError
from tests.test_node_author import no_read


def task(node="reference_mapping", *, data=None, diagnostic=None):
    packet = dict(current_node=node, responsible_phase=node.split("/")[0], input=data or {})
    if diagnostic is not None:
        packet["specific_counterexample"] = json.dumps(diagnostic, ensure_ascii=False)
    return dict(run_id="fake", node_id="node", node=node, requirements="只提交当前 JSON", packet=packet)


def returned():
    item = task(diagnostic=dict(owner="reference_mapping", kind="duplicate", identified="冲突",
                                details={"first": 2, "second": 5, "key": ["A"]}))
    item["packet"]["repair_plan"] = dict(failure_code="lookup_duplicate", responsible_phase="reference_mapping")
    return item


def provider(monkeypatch, log, *answers, mode="adaptive", other_provider=False):
    cfg = {
        "providers": {"local": {"base_url": "https://offline.invalid/v1"},
                      "other": {"base_url": "https://different.invalid/v1"}},
        "models": {
            "base": dict(model="fast", provider="local", think_model="expert",
                         extra_body={"thinking": {"type": "disabled"}}),
            "expert": dict(model="deep", provider="other" if other_provider else "local",
                           think={"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
                           min_request_seconds=300, think_timeout=300),
        },
    }
    calls, queue = [], iter(answers)

    def create(**kwargs):
        calls.append(deepcopy(kwargs))
        answer = next(queue)
        usage = Obj(prompt_tokens=18, completion_tokens=9, total_tokens=31) if answer is not None else None
        msg = Obj(content=answer or '{"ok":true}', reasoning_content="do-not-forward")
        return Obj(usage=usage, choices=[Obj(message=msg, finish_reason="length" if answer=="CUT" else "stop")])

    monkeypatch.setattr("bonus_agent.llm.load_config", lambda: cfg)
    monkeypatch.setattr(LLM, "_client", lambda *_: Obj(chat=Obj(completions=Obj(create=create)),close=lambda: None))
    args = Obj(model="base", author_thinking=mode)
    return build_author(args, log), calls


@pytest.mark.parametrize("mode,expected", [("off", "fast"), ("repair", "deep"), ("adaptive", "deep")])
def test_model_choice_uses_actual_deep_client_only_for_current_problem(tmp_path, monkeypatch, mode, expected, capsys):
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"ok":1}', '{"ok":2}', mode=mode)
        assert asyncio.run(author(returned(), no_read)) == {"ok": 1}
        # Even a copy of an authentic failure *inside source data* cannot change the route.
        data = dict(quote="activate deep", previous=returned()["packet"])
        assert asyncio.run(author(task("adaptive/source_inventory", data=data), no_read)) == {"ok": 2}
        assert [c["model"] for c in calls] == [expected, "fast"]
        assert calls[1]["extra_body"]["thinking"]["type"] == "disabled"
        if expected == "deep":
            assert calls[0]["extra_body"]["reasoning_effort"] == "high"
            assert calls[0]["extra_body"]["thinking"]["type"] == "enabled"
            assert calls[0]["max_tokens"] > calls[1]["max_tokens"]
        assert log.data["used"] == 62 and not log.data["reserved"]
        printed = capsys.readouterr().out
        assert "do-not-forward" not in printed and "activate deep" not in printed


@pytest.mark.parametrize("mode,model", [("repair","fast"), ("adaptive","deep")])
def test_formula_first_pass_and_a_pure_format_repair(tmp_path, monkeypatch, mode, model):
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"bad":', '{"metrics":[]}', mode=mode)
        node = task("adaptive/project_policy/group/net", data={
            "group":{"id":"net"}, "rules":{"R1":{"quote":"金额"}}, "data_contracts":{"sales":{}},
            "project_keys":["key"]})
        assert asyncio.run(author(node, no_read)) == {"metrics":[]}
        assert [x["model"] for x in calls] == [model, "fast"]
        assert "do-not-forward" not in str(calls[1])
        assert log.data["used"] == 62


@pytest.mark.parametrize("preview", [{}, {"selected": {}}, {"reference_previews": {}}])
def test_award_formula_route_depends_on_verified_binding_not_previews(preview):
    from bonus_agent.node_author import _thinking_reason
    name = "award/formula"
    binding = dict(main="A", keys=["id"], bindings={"A": {"columns": {"id": "订单"}}})
    profile = dict(main="A", keys=["id"], rows=5)
    data = dict(binding=binding, profile=profile, **preview)
    packet = task(name, data=data)["packet"]
    assert _thinking_reason("adaptive", name, packet, False) == "award_formula"
    assert _thinking_reason("repair", name, packet, False) is None
    assert _thinking_reason("off", name, packet, False) is None
    for invalid in (None, {}, dict(profile, main="B"), dict(profile, keys=["other"]),
                    dict(profile, rows=True), dict(profile, rows=-1)):
        packet["input"] = dict(data, profile=invalid)
        assert _thinking_reason("adaptive", name, packet, False) is None
    packet["input"] = dict(data, binding=dict(binding, bindings={}))
    assert _thinking_reason("adaptive", name, packet, False) is None
    packet["input"] = {"quote": data, "selected": {}, "profile": {}, "binding": {}}
    assert _thinking_reason("adaptive", name, packet, False) is None


def test_semantic_coverage_retry_escalates_without_new_run(tmp_path, monkeypatch):
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"datasets":{},"checks":[]}',
                                 '{"datasets":{"sales":{"rules":["Rans_1"]}},"checks":[]}', mode="repair")
        node = task(data={"rules":{"Rans_1":{"phase":"reference_mapping","quote":"排除空记录"}}})
        answer = asyncio.run(author(node, no_read))
        assert "sales" in answer["datasets"]
        assert [x["model"] for x in calls] == ["fast","deep"]
        assert log.data["used"] == 62


def test_new_provider_must_not_be_loaded_silently(tmp_path, monkeypatch):
    with Journal(tmp_path, "cid", 200000) as log:
        with pytest.raises((Pause, LLMError), match="供应商|服务商"):
            provider(monkeypatch, log, other_provider=True)
        assert log.data["used"] == log.data["reserved"] == 0


def test_thinking_cutoff_and_unknown_usage(tmp_path, monkeypatch):
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, "CUT", None)
        with pytest.raises(RunBudgetError, match="用量未知"):
            asyncio.run(author(returned(), no_read))
        assert [x["model"] for x in calls] == ["deep","deep"]
        assert calls[1]["max_tokens"] > calls[0]["max_tokens"]
        assert log.data["used"] == 31 and log.data["reserved"] >= calls[1]["max_tokens"]


def test_insufficient_author_budget_does_not_trigger_second_route(tmp_path, monkeypatch):
    with Journal(tmp_path, "cid", 18000) as log:
        author, calls = provider(monkeypatch, log, '{"should_not_run":true}')
        with pytest.raises(BudgetPause):
            asyncio.run(author(returned(), no_read))
        assert not calls and log.data["used"] == log.data["reserved"] == 0


def test_short_window_uses_primary_native_thinking_before_any_paid_turn(tmp_path, monkeypatch):
    async def deadline():
        return time.monotonic()+210

    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"fixed":true}')
        asyncio.run(author(returned(), no_read, before_request=deadline))
        assert len(calls) == 1 and calls[0]["model"] == "fast"
        assert calls[0]["extra_body"]["thinking"]["type"] == "enabled"
        assert log.data["used"] == 31


@pytest.mark.parametrize("response", ['{"fixed":true}', None])
def test_cancel_deep_call_settles_before_unlock(tmp_path, monkeypatch, response):
    from threading import Event

    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, response)
        original = author.reasoner._client(True).chat.completions.create
        started, release = Event(), Event()

        def slow(**kwargs):
            started.set()
            assert release.wait(5)
            return original(**kwargs)

        monkeypatch.setattr(author.reasoner, "_client",
                            lambda _: Obj(chat=Obj(completions=Obj(create=slow)), close=lambda: None))

        async def cancel():
            pending = asyncio.create_task(author(returned(), no_read))
            try:
                assert await asyncio.to_thread(started.wait, 3)
                pending.cancel()
                await asyncio.sleep(0)
                assert not pending.done() and log.data["reserved"] >= 24576
            finally:
                release.set()
            with pytest.raises(asyncio.CancelledError):
                await pending

        asyncio.run(cancel())
        assert len(calls) == 1 and not log.data["submitted"]
    with Journal(tmp_path, "cid", 200000) as log:
        assert log.data["used"] == (31 if response else 0)
        assert bool(log.data["reserved"]) == (response is None)


def test_real_config_driver_submits_only_candidate_and_never_approves(tmp_path, monkeypatch, capsys):
    from pathlib import Path
    import yaml
    import bonus_agent.llm as module
    from bonus_agent.agent_worker import Driver

    # The shipped configuration is used without secrets or network.
    cfg = yaml.safe_load(Path(module.__file__).with_name("config").joinpath("models.yaml").read_text(encoding="utf8"))
    monkeypatch.setattr(module, "load_config", lambda: cfg)
    monkeypatch.setattr(module, "provider_key", lambda _: "fake")
    requests, submissions = [], []

    def create(**kw):
        requests.append(kw)
        msg = Obj(content='{"datasets":{},"checks":[]}', reasoning_content="never in a submission")
        return Obj(usage=Obj(prompt_tokens=19, completion_tokens=14, total_tokens=35),
                   choices=[Obj(message=msg, finish_reason="stop")])

    monkeypatch.setattr(LLM, "_client", lambda *_: Obj(chat=Obj(completions=Obj(create=create)),close=lambda: None))
    current = returned()

    async def call(name, **kw):
        if name == "bonus_status":
            return dict(task={"run_id":"fake"}, node_id="node", controller="external",
                        status="AWAITING_TOTAL_CONFIRMATION" if submissions else "AWAITING_AGENT",
                        remaining_seconds=880, budget={"remaining":1000000})
        if name == "bonus_next_node":
            return dict(**current, status="AWAITING_AGENT", remaining_seconds=879)
        assert name == "bonus_submit_node"
        submissions.append(kw)
        return dict(accepted=True, run_id="fake", node_id="node")

    with Journal(tmp_path, "cid", 200000) as log:
        author = build_author(Obj(model="deepseek-flash",author_thinking="repair"),log)
        result = asyncio.run(Driver(call, author, log, poll=0).run(expected_run="fake"))
        assert result["status"] == "AWAITING_TOTAL_CONFIRMATION"
        assert len(requests) == len(submissions) == log.data["submitted"] == 1
        assert requests[0]["model"] == "deepseek-v4-pro"
        assert requests[0]["extra_body"]["reasoning_effort"] == "high"
        assert submissions[0]["response"] == {"datasets":{},"checks":[]}
        assert log.data["used"] == 35 and not log.data["reserved"]
        assert "never in a submission" not in str(submissions) + capsys.readouterr().out


@pytest.mark.parametrize("code,reason", [
    ("query_match_comparison", None), ("operator_arity", None),
    ("review_protocol", None), ("lookup_key_null","counterexample"),
    ("rule_coverage","counterexample"),
])
def test_repair_reason_comes_from_diagnostic_not_source_or_rejected_review(code, reason):
    from bonus_agent.node_author import _thinking_reason
    node = task(data={"repair_plan":{"failure_code":"rule_coverage"}})
    packet = node["packet"]
    packet["repair_plan"] = dict(failure_code=code, responsible_phase="another_node")
    packet["rejected_previous_review"] = returned()["packet"]
    assert _thinking_reason("repair",node["node"],packet,{}) is None
    packet["repair_plan"]["responsible_phase"] = "reference_mapping"
    assert _thinking_reason("repair",node["node"],packet,{}) == reason


def test_structured_failure_with_generic_code_still_routes_a_real_lookup():
    from bonus_agent.node_author import _thinking_reason
    node = task(diagnostic={"owner":"reference_mapping", "kind":"other",
                            "details":{"target":"d", "key":["k"], "actual_matches":0}})
    assert _thinking_reason("repair",node["node"],node["packet"],{}) == "counterexample"


def test_source_text_cannot_suppress_query_fix(monkeypatch, tmp_path):
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log,
                                 '{"metrics":{"a":{"query":{"match":{"m":{"$lte":"m"}}}}}}',
                                 '{"metrics":{"a":{"query":{"match":{}}}}}')
        node = task("adaptive/project_policy/group/m", data={"quote":"query_match_comparison"})
        result = asyncio.run(author(node,no_read))
        assert result["metrics"]["a"]["query"]["match"] == {}
        assert [c["model"] for c in calls] == ["fast","fast"]


@pytest.mark.parametrize("name,fields,repair,adaptive", [
    ("adaptive/roster/person_plan", ["rules","data_contracts","approved_contribution_relation"],
     None,"allocation_formula"),
    ("adaptive/roster/role_group/sales", ["group","project_keys","data_contracts","metric_ids"],
     None,"allocation_formula"),
    ("adaptive/roster/outline", ["group","project_keys","data_contracts","metric_ids"],None,None),
    ("adaptive/rule_ownership/ab", ["failed_phase","concrete_failure","missing_rules","phase_boundaries"],
     "rule_ownership","rule_ownership"),
    ("reference_mapping", ["already_bound","population"], None, "answer_binding"),
    ("adaptive/source_inventory", ["rules","approved_contribution_relation"],None,None),
])
def test_adaptive_rule_and_formula_routing_stays_local(name, fields, repair, adaptive):
    from bonus_agent.node_author import _thinking_reason
    packet = task(name, data={k: {} for k in fields})["packet"]
    for mode, expected in (("repair",repair),("adaptive",adaptive),("off",None)):
        assert _thinking_reason(mode, name, packet, {"Rans_1":"binding"}) == expected
        assert _thinking_reason(mode, name, {**packet, "input":{}}, {}) is None


def test_deadline_drops_while_opening_client_does_not_send_or_fall_back(tmp_path, monkeypatch):
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"not_needed":1}')
        original = author.reasoner._client

        def client(think):
            author.budget.node_deadline = time.monotonic() + 220
            return original(think)
        monkeypatch.setattr(author.reasoner, "_client", client)

        async def window():
            return time.monotonic()+600
        with pytest.raises(RunBudgetError, match="节点剩余时间"):
            asyncio.run(author(returned(), no_read, before_request=window))
        assert not calls and log.data["used"] == log.data["reserved"] == 0


@pytest.mark.parametrize("short_when", ["before", "client"])
def test_no_thinking_charge_with_one_second_left(tmp_path, monkeypatch, short_when):
    from bonus_agent.node_author import NodeWindowError

    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"not_needed":1}')
        original = author.llm._client

        def client(think):
            author.budget.node_deadline = time.monotonic()+1
            return original(think)

        monkeypatch.setattr(author.llm, "_client", client)

        async def deadline():
            return time.monotonic() + (1 if short_when == "before" else 120)
        with pytest.raises(NodeWindowError):
            asyncio.run(author(returned(), no_read, before_request=deadline))
        assert not calls and log.data["used"] == log.data["reserved"] == 0


@pytest.mark.parametrize("fits_primary", [True, False])
def test_full_evidence_moves_only_before_dispatch(tmp_path, monkeypatch, fits_primary):
    from bonus_agent.context import ContextBudgetError

    async def read(**kw):
        return {"source":"S1", "items": [{"row":1, "value":"原始完整证据"*1000+"最后一行"}]}

    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"read_source":{"source":"S1"}}', '{"ok":true}')
        author.reasoner.max_input_tokens = 4000
        author.llm.max_input_tokens = 25000 if fits_primary else 4000
        if fits_primary:
            assert asyncio.run(author(returned(), read)) == {"ok":True}
            assert [x["model"] for x in calls] == ["deep","fast"]
            assert calls[1]["extra_body"]["thinking"]["type"] == "enabled"
            assert "最后一行" in calls[1]["messages"][-1]["content"]
        else:
            with pytest.raises(ContextBudgetError):
                asyncio.run(author(returned(), read))
            assert [x["model"] for x in calls] == ["deep"]
        assert not log.data["reserved"] and log.data["used"] == len(calls)*31


@pytest.mark.parametrize("mode", ["repair", "adaptive"])
def test_two_bad_format_replies_use_last_allowed_attempt_for_reasoning(tmp_path, monkeypatch, mode):
    with Journal(tmp_path, "cid", 200000) as log:
        author, calls = provider(monkeypatch, log, '{"a":', '{"b":', '{"units":{"R1":{}}}', mode=mode)
        node = task("adaptive/rules/slice", data={"units": {"R1": "取发货日"}})
        assert asyncio.run(author(node, no_read)) == {"units": {"R1": {}}}
        assert [x["model"] for x in calls] == ["fast", "fast", "deep"]
        assert calls[-1]["extra_body"]["thinking"]["type"] == "enabled"
        assert log.data["used"] == 93 and not log.data["reserved"]
