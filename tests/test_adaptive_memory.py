"""Cross-case source memory is a revalidated hint, never an old result."""
from decimal import Decimal as D
import json
from types import SimpleNamespace

from bonus_agent.agent import run_agent
from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.llm import FakeLLM
from test_adaptive_commission_workflow import Contracts,_write_sources


def _run(c,files,out,scenario):
    flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    return run_agent(flash,files,out,scenario=scenario,period='2027-01',max_steps=300),flash


class MemoryContracts(Contracts):
    def __init__(self):super().__init__();self.bad_gross=False;self.rule_requests=0;self.current_reviews=0;self.written=set();self.audited=set()
    def reply(self,msg):
        if json.loads(msg[-1]['content'])['current_node'].startswith('adaptive/rules/'):self.rule_requests+=1
        self.written.add(json.loads(msg[-1]['content'])['current_node'])
        return super().reply(msg)
    def reviewer(self,msg):
        p=json.loads(msg[-1]['content'])
        if p['current_node'].startswith('adaptive/rules/'):
            # Interpret from the new case's source units; the fixture must not
            # require that Flash always compiled every source before review.
            self.handle_units(p['input']);self.current_reviews+=1
        self.audited.add(p['current_node'])
        return super().reviewer(msg)


def test_memory_is_retrieved_for_exact_rule_sources_and_switch_really_disables_it(tmp_path, monkeypatch):
    store=tmp_path/'scenario'/'adaptive_memory.json'
    scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None,use_memory=True,memory_store=store)
    files1=_write_sources(tmp_path/'first_materials');out1=tmp_path/'first';c1=MemoryContracts()
    first,_=_run(c1,files1,out1,scenario);assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    s1=rv.state_of(cs.load_case(out1));cs.confirm_totals(out1,SCHEME,rv.receipt_token(s1),'虚构测试财务')
    finished,_=_run(c1,files1,out1,scenario);assert finished.status=='OK',finished.error
    mem=json.loads(store.read_text('utf8'));assert mem['sources'];assert 'projects' not in mem and 'people' not in mem
    files2=_write_sources(tmp_path/'new_materials');transaction=next(f for f in files2 if f.name=='transactions.csv');transaction.write_text(transaction.read_text('utf8').replace(',1000',',1500',1),encoding='utf8')
    # Excel saves the archive timestamp too. Keep the exact same policy
    # bytes; the only deliberate business value change is in transactions.
    (tmp_path/'new_materials'/'rate.xlsx').write_bytes((tmp_path/'first_materials'/'rate.xlsx').read_bytes())
    c2=MemoryContracts();out2=tmp_path/'second';second,flash=_run(c2,files2,out2,scenario)
    assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    # The second batch adds 500 to the first contract only. Its revenue is
    # 1,500 + 200, with 10% commission, 80% collection and 20% retention.
    from openpyxl import load_workbook
    import pytest

    s2 = rv.state_of(cs.load_case(out2))
    assert D(s1['basis_view']['pool']) == D('108.80')
    assert D(s2['basis_view']['pool']) == D('140.80')
    assert {p['key_values']['agreement']: D(p['alloc']) for p in s2['basis_view']['projects'].values()} == {
        '0007': D('108.80'), '0008': D('32.00')
    }
    assert any(e['node'].endswith('/当前原件经验候选') for e in s2['events']) and c2.rule_requests<c1.rule_requests and c2.current_reviews>0
    groups = {n for n in c1.written if '/group/' in n and '_policy/' in n}
    assert len(groups) == 3
    assert not (c2.written & groups)
    assert groups <= c2.audited
    assert {e['node'].rsplit('/',1)[0] for e in s2['events'] if e['node'].endswith('/本批公式草稿重验')} == groups
    assert not s2.get('approval')
    assert rv.receipt_token(s1) != rv.receipt_token(s2)
    with pytest.raises(cs.ConfirmError, match='当前版本没有该待确认总额'):
        cs.confirm_totals(out2, SCHEME, rv.receipt_token(s1), '虚构测试财务')
    assert not rv.state_of(cs.load_case(out2)).get('approval')
    assert not (out2 / 'result.xlsx').exists()
    cs.confirm_totals(out2, SCHEME, rv.receipt_token(s2), '虚构测试财务')
    finished2, _ = _run(c2, files2, out2, scenario)
    assert finished2.status == 'OK', finished2.error
    final_case, _, _ = cs._checked_round(out2)
    assert rv.approval_matches(rv.state_of(final_case))
    from bonus_agent.adaptive_memory import experience_summary
    summary = experience_summary(final_case)
    assert summary["recorded_rounds"] == 2 and summary["formula_passed"] == len(groups)
    assert summary["source_units"] == len(mem["sources"]) and not summary["formula_rejected"]

    # Names are deliberately identical. Compare by destination and employee ID.
    expected = {
        ('person', 'A001'): D('84.48'),
        ('person', 'B001'): D('43.52'),
        ('pending', '售后服务待分配'): D('12.80'),
    }
    settlement = json.loads((out2 / 'commission_details.json').read_text('utf8'))['settlement']
    assert len(settlement['people']) == len(expected)
    assert {(r['destination'], r['id']): D(r['amount']) for r in settlement['people']} == expected
    assert D(settlement['residual']) == 0
    book = load_workbook(out2 / 'result.xlsx', data_only=True, read_only=True)
    try:
        rows = list(book['核算汇总'].values)
        people = [r for r in rows if r[3] in ('person', 'pending')]
        assert len(people) == len(expected)
        assert {(r[3], r[2]): D(str(r[1])) for r in people} == expected
        totals = {
            '合计': D('176.00'), '履约暂扣': D('35.20'), '可分配': D('140.80'),
            '实名人员合计': D('128.00'), '待分配合计': D('12.80'), '人员及待分配合计': D('140.80'),
        }
        assert {r[0]: D(str(r[1])) for r in rows if r[0] in totals} == totals
    finally:
        book.close()
    # A stale local draft is not business authority. Force one mismatched
    # join. Its concrete counterexample must reach the current author once.
    from bonus_agent import formula_drafts
    original = formula_drafts.current_candidate
    target = "adaptive/coefficient_policy/group/collection"
    def misbound(*args, **kwargs):
        result = original(*args, **kwargs)
        if result and "collect_factor" in result[0]["metrics"]:
            query = result[0]["metrics"]["collect_factor"]["expr"]["query"]
            query["match"] = {"agreement": {"key": "office"}}
        return result
    class Capture(MemoryContracts):
        def __init__(self):
            super().__init__()
            self.errors = []
        def reply(self, msg):
            data = json.loads(msg[-1]["content"])
            if data["current_node"] == target:
                self.errors.append(data.get("specific_counterexample"))
            return super().reply(msg)
    with monkeypatch.context() as scoped:
        scoped.setattr(formula_drafts, "current_candidate", misbound)
        c4 = Capture()
        fourth, _ = _run(c4, files2, tmp_path / "stale_formula", scenario)
        assert fourth.status == "AWAITING_TOTAL_CONFIRMATION", fourth.error
        assert len(c4.errors) == 1 and "lookup_empty" in str(c4.errors[0])
        assert target in c4.audited and (c4.written & groups) == {target}
        s4 = rv.state_of(cs.load_case(tmp_path / "stale_formula"))
        assert D(s4["basis_view"]["pool"]) == D("140.80") and not s4.get("approval")
        report = experience_summary(cs.load_case(tmp_path / "stale_formula"))
        assert report["formula_rejected"] == 1 and report["formula_passed"] == len(groups)-1

    # Same inputs but an explicit no-memory switch really bypasses retrieval.
    scenario.use_memory=False;c3=MemoryContracts();out3=tmp_path/'third';third,_=_run(c3,files2,out3,scenario)
    assert third.status=='AWAITING_TOTAL_CONFIRMATION',third.error
    s3=rv.state_of(cs.load_case(out3));assert not s3['adaptive_memory']['enabled'] and not any(e['node'].endswith('/当前原件经验候选') for e in s3['events'])
    assert D(s3['basis_view']['pool'])==D(s2['basis_view']['pool'])
    assert groups <= c3.written and not s3.get('adaptive_formula_inputs')


def test_user_can_withdraw_incorrect_advisory_memory_without_erasing_or_resurrecting_it(tmp_path,monkeypatch):
    from bonus_agent.adaptive_memory import AdaptiveMemory,source_unit_key
    from bonus_agent.recovery import fingerprint
    monkeypatch.setattr(rv,'approval_matches',lambda state:True)  # synthetic acceptance fixture only
    unit={'file':'fictional_policy.docx','where':'2','text':'本批按实际有效记录核算。'};files={'fictional_policy.docx':'a'*64}
    proposal={'disposition':'operative','reason':'实际口径','clauses':[{'quote':unit['text'],'meaning':'按有效记录核算','kind':'policy'}]}
    receipt={'status':'PASS','reviewer':'fixture-pro','output':fingerprint(proposal)}
    state={'status':'OK','files':files,'profile':'synthetic','period':'2027-05','receipts':{'basis_review':{'status':'PASS'},'settlement_review':{'status':'PASS'}},
           'adaptive_rule_unit_proofs':{'R1':{'digest':fingerprint(unit),'proposal':proposal,'receipt':receipt}},'repair_tickets':{}}
    from copy import deepcopy
    proof=state["adaptive_rule_unit_proofs"]["R1"]
    from bonus_agent.adaptive_audit import VERSION
    from bonus_agent.adaptive_questions import SOURCE_ANSWER_SCOPE_VERSION
    receipt = proof["receipt"]
    task = "adaptive/rules/one"
    packet = {"units": {"R1": deepcopy(proposal)}}
    receipt.update(output=fingerprint(packet), semantic_review={"semantic_review_policy": VERSION,
                   "decision": "PASS", "thinking": True, "response_digest": "proof"})
    proof.update(task=task, answer_scope_version=SOURCE_ANSWER_SCOPE_VERSION, answer_ids=[], answer_key=fingerprint([]))
    state["receipts"][task] = deepcopy(receipt)
    state["specs"] = {task: packet}
    path=tmp_path/'memory'/'adaptive_memory.json';mem=AdaptiveMemory(path,'fictional')
    assert mem.remember_case(state,{'R1':unit})['sources']==1
    key=source_unit_key(unit,files);assert mem.source_candidates({'R1':unit},files)[0]['R1']==proposal
    assert mem.withdraw([('sources',key)],'旧经验理解不准确','测试用户')==1
    reloaded=AdaptiveMemory(path,'fictional');assert reloaded.source_candidates({'R1':unit},files)[0]=={}
    assert reloaded.data['sources'][key]['proposal']==proposal and reloaded.data['sources'][key]['withdrawn']['by']=='测试用户'
    assert reloaded.remember_case(state,{'R1':unit})['sources']==0
    assert AdaptiveMemory(path,'fictional').data['sources'][key]['status']=='withdrawn'
