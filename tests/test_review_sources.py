import asyncio
import json

import pytest

from bonus_agent.calculation_author import context
from bonus_agent.calculation_materials import profile
from bonus_agent.calculation_run import NeedEvidence


def fixture(values):
    rows = [["类别"]] + [[x] for x in values]
    inv = dict(scope={}, documents={}, sheets={"T7": dict(
        name="var.csv", sheet="Sheet", count=len(rows), **profile(rows))})
    binding = dict(primary="list", keys=[], tables={"list": dict(
        source="T7", fields={"kind": [1,"text"]})})
    return rows, inv, binding


@pytest.mark.parametrize("size", [2, 7, 8, 9, 10, 11, 12, 13, 31, 101])
def test_no_sample_is_an_exhaustive_list(size):
    items = [f"item{i}" for i in range(size)]
    _, inv, b = fixture(items * 50)
    packet = context(inv, b)
    values = packet["distinct"]["T7"].get("1类别")
    if values is not None:
        assert set(values) == set(items)
    else:
        info = packet["value_samples"]["T7"]["1类别"]
        assert info["complete"] is False and info["distinct_count"] == size


def test_truncated_text_never_proves_membership():
    _, inv, b = fixture(["a"*80+"1", "a"*80+"2","other"] * 40)
    p = context(inv,b)
    assert "1类别" not in p["distinct"]["T7"]
    assert p["value_samples"]["T7"]["1类别"]["distinct_count"] == 3


def test_short_table_preserves_all_values():
    _, inv, b = fixture(["M","N"])
    assert context(inv,b)["small_tables"]["T7"]["rows"] == [["类别"],["M"],["N"]]


def environment(tmp_path, damage=None):
    from bonus_agent.calculation_materials import inventory, import_sheets
    from bonus_agent.calculation_workflow import Workflow
    from bonus_agent.mcp.calculator import Snapshots
    path = tmp_path/"other.csv"
    path.write_text("地区,员工\n" + "".join(f"X{i%11},worker{i%18}\n" for i in range(241)), encoding="utf8")
    snapshots = Snapshots(tmp_path, "test")

    class Client:
        calls = []
        async def call(self, method, **p):
            if method=="bonus_import":
                return snapshots.upload(**p)
            assert method=="bonus_inspect"
            self.calls.append(p["offset"])
            page = snapshots.inspect(**p, group_by=None)
            if damage and p["offset"]==100:
                damage(page)
            return json.loads(json.dumps(page))

    class Reviewer:
        events = []
        requests = []
        def on_tick(self, **kw):
            self.events.append(kw)
        async def request(self, node, instruction, task, **kw):
            assert node=="independent_allocation" and kw["review"]
            self.requests.append(task)
            note=dict(version=task["version"],evidence=["来源", "口径", "样例"])
            if not task.get("source_observations"):
                return dict(note,verdict="inspect",issues=["需要核实人员"],lookups=[lookup()])
            return dict(note,verdict="pass",issues=[])

    host = Workflow(Client(), Reviewer(), tmp_path/"run", [path], {"period":"203001"})
    spec = host.identify()
    async def scan():
        return dict(scope=spec["scope"], **inventory([path]))
    inv = asyncio.run(host.j.step("inventory",spec,scan))
    asyncio.run(host.j.step("sources",spec,lambda:import_sheets(host.client,[path],inv)))
    host.index_documents(inv)
    b = dict(primary="staff",keys=[],tables=dict(staff=dict(source="T1",fields={"person":[2,"text"]})))
    return host,inv,b


def lookup():
    return dict(table="staff",part=1,field="person")


def proof(host, inv, b, name="worker3"):
    from bonus_agent.calculation_attestation import independent
    roster=dict(roles={"维护":dict(recipients=dict(kind="columns",dataset="staff",pairs=[dict(name="person")]))})
    rec=dict(status="calculated",stage="allocation",result_id="f"*64,checks=dict(projects=1),
             distribution=dict(checks=dict(role_rows=1)))
    records=[dict(role="维护",destination="person",role_rate="1",share="1",source="other.csv/CSV!203",name=name)]
    return asyncio.run(independent(host.model,inv,b,dict(metrics={}),rec,[dict(metrics={})],
                                   host.j.capture,allocation=roster,records=records))


def test_actual_inspection_requires_new_review(tmp_path):
    h,inv,b=environment(tmp_path)
    assert proof(h,inv,b)["status"]=="agent_reviewed"
    assert h.client.calls==[0,100,200]
    assert len(h.model.model.requests)==2
    facts=h.model.model.requests[-1]["source_observations"]["observations"][0]
    assert facts["complete"] and facts["distinct_count"]==18 and facts["scanned"]==241
    assert facts["role_checks"]["维护"]["checked"]==1
    assert not h.j.has("interaction")


@pytest.mark.parametrize("damage",[
    lambda p:p.update(next_offset=None),
    lambda p:p.update(source_id="different"),
    lambda p:p.update(columns=[1]),
    lambda p:p["items"][0].update(row=1111),
    lambda p:p["items"][0].update(values=["wrong"]),
])
def test_bad_evidence_stops_before_decision(tmp_path,damage):
    h,inv,b=environment(tmp_path,damage)
    with pytest.raises(NeedEvidence):
        proof(h,inv,b)
    assert len(h.model.model.requests)==1 and not h.j.has("allocation-verified")


def test_different_recipient_is_not_explained_away(tmp_path):
    h,inv,b=environment(tmp_path)
    with pytest.raises(NeedEvidence,match="第203行"):
        proof(h,inv,b,"someone else")
    assert len(h.model.model.requests)==1


def test_recheck_is_neither_a_reply_nor_an_approval(tmp_path):
    from bonus_agent.calculation_dialog import WaitingForUser
    from bonus_agent.calculation_feedback import describe
    from bonus_agent.calculation_workflow import Journal
    h,inv,b=environment(tmp_path)
    j=h.j
    p=Journal(j.root/"basis")
    p.put("basis",dict(result_id="b"*64))
    p.put("current",dict(bindings=b))
    with pytest.raises(WaitingForUser) as pending:
        h.model.dialogue.ask(describe("independent_basis"),"有待解决的问题。T1 第2列样本不足",subject=["x"])
    ident=pending.value.card["issue_id"]
    with pytest.raises(NeedEvidence):
        h.recheck_sources("0"*64)
    assert j.has("interaction")
    h.recheck_sources(ident)
    assert j.has("archived-"+ident) and not j.has("reply-"+ident)
    assert not j.has("local-confirmation") and not p.has("verified")
    assert p.read("review-source-request")["lookups"]==[lookup()]
    with pytest.raises(NeedEvidence):
        h.recheck_sources(ident)
