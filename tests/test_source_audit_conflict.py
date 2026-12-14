"""Real-entry regression: a previous independent audit is evidence, not law."""
from copy import deepcopy
from decimal import Decimal as D
import json
from types import SimpleNamespace

import pytest
from hypothesis import given,settings,strategies as st

from bonus_agent import case as cs, commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE, SCHEME
from bonus_agent.llm import FakeLLM
from test_adaptive_commission_workflow import Contracts, _write_sources


LABEL='订单金额 VS 合同实际回款金额'


class SourceDisagreement(Contracts):
    def __init__(self,persistent=False):
        super().__init__();self.bad_gross=False;self.persistent=persistent
        self.adjudications=0;self.revisions=0;self.target=None;self.audit_unit=None

    def reviewer(self,messages):
        packet=json.loads(messages[-1]['content']);task=packet['current_node'];data=packet['input']
        if task.startswith('adaptive/source_obligation_audit/'):
            assert data['business_scope']==self.boundary
            result=self.handle_units(data)
            for uid,source in data['units'].items():
                if source['text']!=LABEL:continue
                self.audit_unit=uid
                if task.startswith('adaptive/source_obligation_audit/reconcile/'):
                    self.adjudications+=1
                    assert 'candidate' not in packet
                    assert data['actual_source_disagreement']['previous_source_audit']['disposition']=='operative'
                    if not self.persistent:continue
                result['units'][uid]={'disposition':'operative','reason':'误把比较标题视为执行义务',
                    'clauses':[{'quote':LABEL,'meaning':LABEL,'kind':'policy','operation':'adjustment','level':'primary','phase':'coefficient_policy'}]}
            return json.dumps(result,ensure_ascii=False)
        if task.startswith('adaptive/rules/') and 'candidate' in packet:
            for uid,unit in packet['candidate']['units'].items():
                if self.units.get(uid,{}).get('text')!=LABEL:continue
                self.target=task
                if unit['disposition']=='operative':
                    self.revisions+=1
                    return json.dumps({'status':'REVISE','reason':'原文只是图表的比较标题，不是计算公式',
                        'replacement':{'units':{uid:{'disposition':'context','reason':'仅说明对比字段，计算规则在其他实际段落','clauses':[]}}},
                        'repair_advice':{'cause':'原文标题被当成额外系数','change':'重新核对这个物理原文单元的分类','checks':['标题不产生额外奖金义务']}},ensure_ascii=False)
                assert self.adjudications==1
                assert self.revisions==1
        return super().reviewer(messages)


@pytest.mark.parametrize('persistent',[False,True])
def test_source_audit_disagreement_returns_to_the_original_evidence_producer(tmp_path,persistent):
    files=_write_sources(tmp_path/'materials')
    policy=next(p for p in files if p.suffix=='.md')
    policy.write_text(policy.read_text('utf8')+'\n'+LABEL+'\n对比图说明，完整计算规则以上文为准。',encoding='utf8')
    fixture=SourceDisagreement(persistent);flash=FakeLLM(fixture.primary,name='fixture-flash')
    flash.checker_llm=FakeLLM(fixture.reviewer,name='fixture-pro')
    fixture.boundary=dict(organization='测试部',award='订单奖',mode='independent')
    out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None,business_scope=fixture.boundary)
    def run():return run_agent(flash,files,out,scenario=scenario,period='2027-01',max_steps=250)
    result=run();state=rv.state_of(cs.load_case(out))
    assert fixture.adjudications==1,(result.status,result.error)
    assert not any(e['node']=='adaptive/rules/source_batch_split' for e in state['events'])
    records=state['source_obligation_reconciliations'];assert len(records)==1
    record=next(iter(records.values()))
    assert record['previous_source_audit']['disposition']=='operative'
    assert record['semantic_review']['thinking'] is True
    assert record['selected']['disposition']==('operative' if persistent else 'context')
    if persistent:
        assert result.status=='FAILED' and fixture.target not in state['receipts']
        assert not (out/'总额预核算.xlsx').exists()
        calls=len(flash.calls)+len(flash.checker_llm.calls)
        assert run().status=='FAILED'
        assert len(flash.calls)+len(flash.checker_llm.calls)==calls
    else:
        assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
        assert state['specs'][fixture.target]['units'][fixture.audit_unit]['disposition']=='context'
        assert state['receipts'][fixture.target]['semantic_review']['decision']=='PASS'
        assert D(state['basis_view']['pool'])==D('108.80')
        cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构财务测试')
        final=run();assert final.status=='OK',final.error
        assert fixture.adjudications==1


@given(st.integers(min_value=1,max_value=99))
@settings(max_examples=12,deadline=None)
def test_explicit_actual_formula_cannot_be_removed_by_challenging_an_audit(rate):
    from bonus_agent.adaptive_source_recovery import actual_disagreements
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    text=f'奖金总额=净销售额×{rate}%'
    source={'R1':{'file':'new_rules.md','where':'第1行','text':text}}
    actual={'units':{'R1':{'disposition':'operative','reason':'公式','clauses':[{'quote':text,'kind':'formula','level':'primary','operation':'funding','meaning':text}]}}}
    preflight_rule_candidate(source,actual)
    requested={'units':{'R1':{'disposition':'context','reason':'错误要求删掉公式','clauses':[]}}}
    assert not actual_disagreements(source,requested,actual,preflight_rule_candidate)


def test_reconciled_source_evidence_requires_actual_response_and_current_source():
    from bonus_agent.adaptive_source_recovery import POLICY,validated_resolution
    from bonus_agent.adaptive_audit import VERSION
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    from bonus_agent.recovery import fingerprint
    unit={'file':'new_rules.md','where':'第1行','text':LABEL};raw={'units':{'R1':{'disposition':'context','reason':'实际标题','clauses':[]}}}
    selected=deepcopy(raw);preflight_rule_candidate({'R1':unit},selected)
    rec={'policy':POLICY,'source_digest':fingerprint(unit),'raw_response':raw,'selected':selected['units']['R1'],
        'selected_digest':fingerprint(selected['units']['R1']),'semantic_review':{'semantic_review_policy':VERSION,'thinking':True,
        'reasoning_effort':'high','decision':'source_obligations','response_digest':fingerprint(raw)}}
    assert validated_resolution(rec,'R1',unit,preflight_rule_candidate)==selected['units']['R1']
    forged=deepcopy(rec);forged['raw_response']['units']['R1']['reason']='伪造响应'
    assert validated_resolution(forged,'R1',unit,preflight_rule_candidate) is None
    assert validated_resolution(rec,'R1',{**unit,'text':'新的真实规则'},preflight_rule_candidate) is None


def test_real_native_table_caption_keeps_its_parameter_relationship(tmp_path):
    from pptx import Presentation
    from pptx.util import Inches
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.adaptive_source_recovery import native_table_context,source_context
    p=tmp_path/'policy.pptx';prs=Presentation();slide=prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_textbox(Inches(.2),Inches(.2),Inches(8),Inches(.5)).text=LABEL
    t=slide.shapes.add_table(2,3,Inches(.2),Inches(1),Inches(8),Inches(2)).table
    for i,row in enumerate([['实际回款口径','低于50%','其余'],['回款系数','0.4','1']]):
        for j,value in enumerate(row):t.cell(i,j).text=value
    other=prs.slides.add_slide(prs.slide_layouts[6]);other.shapes.add_textbox(Inches(.2),Inches(.2),Inches(8),Inches(.5)).text='另一页其他奖'
    other.shapes.add_table(2,2,Inches(.2),Inches(1),Inches(8),Inches(2))
    prs.save(p);cat=Catalog([p]);uid,unit=next((k,v) for k,v in cat.blocks.items() if v['text']==LABEL)
    context=native_table_context(uid,unit,cat)
    assert len(context)==1
    proof=next(iter(context.values()))
    assert proof['title_is_actual_source'] and proof['complete']
    assert proof['actual_rows'][1]['cells']==['回款系数','0.4','1']
    assert proof['attached_title_source']['text']==LABEL
    sources={**cat.blocks,'actual10':{'file':'补充规则.xlsx','where':'Sheet1!10','text':'回款比例为实际回款金额/订单金额'},
        'actual1':{'file':'补充规则.xlsx','where':'Sheet1!1','text':'其他规则'}}
    neighborhood=source_context(uid,unit,sources,cited_by='实际公式在补充规则.xlsx Sheet1!10')
    assert 'actual10' in neighborhood and 'actual1' not in neighborhood
