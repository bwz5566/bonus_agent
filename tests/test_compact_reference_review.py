"""Small-table batching must keep all source evidence, edit constraints and independent review."""
from copy import deepcopy
import json

import pytest

from bonus_agent.adaptive_review_packets import (
    compact_reference_reviews, mapping_review_facets, validate_facet_review,
)
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError
from tests.test_mapping_structure_evidence import example


def packets():
    catalog, candidate = example({"key":"A", "value":"B"}, ["地区", "费率"], "key")
    data = {"rules":{"r":{"quote":"本表按地区给出费率"}}}
    ds = candidate["datasets"]["records"]
    ds["rules"] = ["r"]
    ds["fields"]["value"]["rules"] = ["r"]
    return candidate, mapping_review_facets(data, candidate, actual_catalog=catalog)


def test_long_shared_evidence_does_not_allow_two_large_distinct_payloads():
    candidate, facets = packets()
    for f in facets[:2]:
        f["input"]["source_excerpt"] = "甲" * 8200
    combined = compact_reference_reviews(facets, candidate)
    assert len(combined) == 2
    assert combined[0]["input"]["source_excerpt"] == "甲" * 8200
    facets[1]["input"]["extra_evidence"] = "乙" * 3500
    facets[0]["input"]["other"] = "丙" * 3500
    assert compact_reference_reviews(facets, candidate) == facets
    del facets[0]["input"]["other"]
    for f in facets[:2]:
        del f["input"]["source_excerpt"]
    facets[0]["input"]["other"] = "丙" * 3500
    assert compact_reference_reviews(facets, candidate) == facets


def test_one_small_sheet_uses_one_review_and_preserves_full_evidence():
    candidate, facets = packets()
    before = deepcopy((candidate, facets))
    original = [x for x in facets if not x["global_scope"]]
    assert len(original) == 2
    combined, final = compact_reference_reviews(facets, candidate)
    assert final == facets[-1] and final["global_scope"]
    assert combined["kind"] == "small_table" and combined["candidate"] == candidate
    assert combined["input"]["actual_structure_column_bindings"]["omitted"] == 0
    assert combined["input"]["reviewed_fields"] == ["key","value"]
    assert combined["input"]["rules"]["r"]["quote"] == "本表按地区给出费率"
    assert combined["rule_ids"] == ["r"]
    assert set(map(tuple,combined["allowed_paths"])) == {
        tuple(p) for f in original for p in f["allowed_paths"]}
    assert not combined["global_scope"] and (candidate, facets)==before
    assert len(json.dumps(combined,ensure_ascii=False)) < sum(len(json.dumps(f,ensure_ascii=False)) for f in original)
    for path in (["datasets", "records"], ["datasets","records","sources",0,"columns","unseen"],
                 ["datasets","other","fields","key"]):
        with pytest.raises(ProgramError):
            validate_facet_review(combined, {"status":"REVISE","patches":[{"op":"set","path":path,"value":"x"}]},
                                  candidate, owner="reference_mapping")
    changed = deepcopy(facets)
    changed[0]["input"]["actual_structure_column_bindings"]["sources"][0]["file"]="新版.xlsx"
    assert fingerprint(compact_reference_reviews(changed,candidate)) != fingerprint([combined,final])


@pytest.mark.parametrize("case", ["different", "large", "headers", "omitted", "partial", "cached", "extra_source", "inconsistent"])
def test_complex_tables_and_previous_passes_stay_separate(case):
    candidate, facets=packets()
    a,b=facets[:2]
    if case=="different":
        b["input"]["dataset_id"]="elsewhere"
    elif case=="large":
        a["input"]["other"]="大"*20000
    elif case=="headers":
        a["input"]["actual_structure_column_bindings"]["sources"][0]["bindings"]["key"]["heading"]="费率"
    elif case=="omitted":
        a["input"]["actual_structure_column_bindings"]["omitted"]=1
    elif case=="partial":
        b["input"]["reviewed_fields"]=["key"]
    elif case=="extra_source":
        candidate["datasets"]["records"]["sources"].append({"sheet":"other"})
    elif case=="inconsistent":
        b["input"]["period"]="different"
    assert compact_reference_reviews(facets,candidate,retained=lambda f:case=="cached" and f is b)==facets


@pytest.mark.parametrize("truncate", [False, True])
def test_compact_receipts_and_truncation_fallback_through_engine(tmp_path, monkeypatch, truncate):
    from types import SimpleNamespace
    from decimal import Decimal
    from bonus_agent import adaptive_review_packets, case, commission_revision
    from bonus_agent.agent import run_agent
    from bonus_agent.llm import FakeLLM, LLMError
    from test_adaptive_commission_workflow import Contracts, _write_sources, ADAPTIVE_MODE

    original = adaptive_review_packets.mapping_review_needed
    monkeypatch.setattr(adaptive_review_packets, "mapping_review_needed",
                        lambda name, draft: name=="reference_mapping" or original(name,draft))
    observed=[]
    class Reviewer(Contracts):
        def reviewer(self,msg):
            payload=json.loads(msg[-1]["content"])
            if payload["current_node"].startswith("reference_mapping/review_facets/"):
                kind=payload["review_facet"]["kind"]
                observed.append(kind)
                if kind=="small_table":
                    ds=payload["candidate"]["datasets"]["collection"]
                    assert ds["fields"] and ds["grain"] and ds["sources"][0]["columns"]
                    if truncate:
                        raise LLMError("未能完整审核（finish_reason=length）")
                return json.dumps({"complete":True,"findings":[],"assessment":"原表字段、来源列和回款粒度、关联一致"})
            return super().reviewer(msg)
    inputs=_write_sources(tmp_path/"materials")
    out=tmp_path/"case"
    model=Reviewer()
    primary=FakeLLM(model.primary,name="fixture-flash")
    primary.checker_llm=FakeLLM(model.reviewer,name="fixture-pro")
    result=run_agent(primary,inputs,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),
                     period="2027-01",max_steps=250)
    assert result.status=="AWAITING_TOTAL_CONFIRMATION", (result.error, observed)
    assert "small_table" in observed and "global" in observed
    assert ("structure" in observed and "fields" in observed) if truncate else len(observed)==2
    state=commission_revision.state_of(case.load_case(out))
    assert Decimal(state["basis_view"]["pool"])==Decimal("108.8")
    assert state["receipts"]["reference_mapping"]["status"]=="PASS"
