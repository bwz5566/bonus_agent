"""Regression cases for routing a failed lookup to the responsible stage."""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from bonus_agent.award_planner import AwardPlanner, LABEL, RepairExhausted, _validate_goal
from bonus_agent.award_probes import normalized_tables, lookup_probes
from bonus_agent.award_sources import Evidence
from bonus_core.engine.adaptive import Dataset, Inputs, ProgramError, Record
from bonus_core.engine.award_plan import build, calculate


def dataset(cols, rows):
    fields = {c: dict(label=c, kind=k) for c, k in cols.items()}
    return Dataset(fields, tuple(Record(dict(zip(cols,row)), str(i)) for i,row in enumerate(rows)))


def example():
    return Inputs({
        'S1': dataset(dict(X='text', Y='text'), [('01','a'), ('02','b'), ('03','b'), ('04','a')]),
        'S4': dataset(dict(F='text', U='text'), [('01','I'),('02','II'),('03','III'),('04','IV')]),
        'T6': dataset(dict(Q='text', Z='text', N='mixed'), [
            ('I','a',Decimal('0.04')), ('I','a',Decimal('0.04')), ('I','b',Decimal('0.08')),
            ('II','b',Decimal('0.05')), ('III','b',Decimal('0.02')), ('IV','a',Decimal('0.03')),
            ('V','c','未参加')])})


def test_main_input_samples_never_claim_full_coverage():
    from bonus_agent.award_probes import main_input
    ds=dataset(dict(X='text',Y='number'),[(str(n),n) for n in range(3000)])
    view=main_input(ds)
    assert not view['complete'] and view['count']==3000
    assert 0<len(view['rows'])<=40
    assert view['rows'][0]==['0',0] and view['rows'][-1]==['2999',2999]
    long=dataset({'C':'text'},[('a'*50000,)])
    view=main_input(long)
    assert not view['complete'] and view['rows']==[] and view['count']==1


def test_review_samples_follow_project_sources_and_explicitly_mark_partial_groups():
    from bonus_agent.award_probes import review_input
    original=dataset(dict(ROW='number',N='number'),[(n+2,n) for n in range(121)])
    basis={'projects':{'high':dict(sources=['57']), 'low':dict(sources=['29']),
                       'group':dict(sources=[str(n) for n in range(60,120)])},
           'checks':{'excluded':['34','37']}}
    preview=review_input(original,basis,{'high':{},'low':{},'group':{}})
    assert preview['count']==121 and not preview['complete']
    assert len(preview['rows'])<=40
    assert preview['groups']['high']==dict(count=1,shown_rows=[59],complete=True)
    assert preview['groups']['low']==dict(count=1,shown_rows=[31],complete=True)
    assert preview['groups']['group']['count']==60 and not preview['groups']['group']['complete']
    assert preview['groups']['group']['shown_rows']
    assert set(preview['excluded_rows'])=={36,39}
    assert {r[0] for r in preview['rows']}==set(preview['excluded_rows']).union(
        *(item['shown_rows'] for item in preview['groups'].values()))


def test_review_input_obeys_budget_even_when_first_group_has_huge_values():
    from bonus_agent.award_probes import review_input
    original=dataset(dict(ROW='number',N='text'),[(3,'x'*9000),(7,'small')])
    basis={'projects':{'a':dict(sources=['0']),'b':dict(sources=['1'])}, 'checks':{'excluded':[]}}
    preview=review_input(original,basis,{'a':{},'b':{}})
    assert preview['rows']==[[7,'small']] and not preview['complete']
    assert preview['groups']['a']==dict(count=1,shown_rows=[],complete=False)
    assert preview['groups']['b']['complete']


def test_row_accounting_catches_one_duplicate_replacing_one_omission():
    from bonus_agent.award_planner import _population_evidence
    original=example().datasets['S1']
    basis=dict(projects={'a':dict(sources=['0','1']),'b':dict(sources=['1'])},
               checks=dict(population_rows=3,excluded=['3'],projects=2))
    with pytest.raises(ProgramError) as err:
        _population_evidence(original,basis,{'a':{}})
    assert err.value.details['missing_sources']==['2']
    assert err.value.details['unexpected_sources']==['1']
    basis['projects']['b']['sources']=['2']
    assert _population_evidence(original,basis,{'a':{}})['all_objects_shown'] is False


def test_composite_lookup_probe_agrees_with_execution():
    inputs = example()
    probe = lookup_probes(inputs, 'S1')['T6'][0]
    assert probe == dict(expr='get(T6.N,Q=get(S4.U,F=S1.X),Z=S1.Y)', usable=4,
                         conflicting=0, blank_result=0, unmatched=0)
    small = normalized_tables(inputs, 'S1')
    assert small['T6']['rows'][4] == ['III','b',Decimal('0.02')]
    assert small['T6']['rows'][-1][-1] == '未参加'
    assert 'T6' not in normalized_tables(inputs, 'S1', budget=10)
    plan = dict(main='S1', keys=['X'], where='True', sources=['R1'], outputs=['n'],digits=2,
                metrics={'n':dict(expr=probe['expr'],label='奖金',sources=['T6'])})
    result = calculate(build(inputs,plan,'2027-01',{'R1','T6'}),plan)
    assert result['totals']['奖金合计'] == Decimal('0.14')


def test_probe_reports_ambiguity_blanks_and_missing_separately():
    inputs = example()
    ref = inputs.datasets['T6']
    inputs.datasets['T6'] = dataset(dict(Q='text', Z='text', N='mixed'),[
        ('I','a',Decimal('1')),('I','a',Decimal('2')),('II','b',None),('IV','a',Decimal('0'))])
    probe = lookup_probes(inputs, 'S1')['T6'][0]
    assert [probe[k] for k in ('usable','conflicting','blank_result','unmatched')] == [1,1,1,1]
    inputs.datasets['T6'] = ref
    inputs.datasets['S4'] = dataset(dict(F='text', U='text'), [('01','I'),('01','II')])
    assert all('get(S4.' not in p['expr'] for p in lookup_probes(inputs,'S1')['T6'])


@pytest.fixture
def planner():
    catalog = SimpleNamespace(tables={}, blocks={}, sheets={})
    state = dict(period='2027-01', questions=[], receipts={}, award_drafts={LABEL['binding']:{}})
    events = []
    llm = SimpleNamespace(name='fake')
    p = AwardPlanner(catalog,state,None,llm,llm,lambda *args:events.append(args),None)
    p.cache['binding'] = dict(result={'main':'S1','keys':['A'],'bindings':{'S1':{'columns':{'A':['单号','text']}}}})
    p.ev.tables['S1'] = dict(columns=['A','B'])
    p.log = events
    return p


def test_large_award_reviews_sources_and_formula_before_monetary_receipt(planner):
    from bonus_agent.adaptive_audit import VERSION,deep_receipt
    from bonus_agent.award_planner import _review_parts
    data=dict(award='试制',period='202701',goal={'outputs':['试制奖']},answers={},population={'objects':1},
              binding={'keys':['A']},formula={'where':'True','outputs':['reward']},rules={'R4':'根据销售额计奖'},
              profile={},main_input={'complete':True},normalized={str(x):'按单号关联'*450 for x in range(9)},
              trial={'totals':{'奖金合计':3}})
    sections,last=_review_parts('basis_review',data)
    assert set(sections)=={'binding','formula'} and 'normalized' not in last
    assert last['trial']==data['trial'] and last['rules']==data['rules']
    seen=[]
    planner.state['events']=[]
    def ask(model,task,payload,prompt,**kw):
        seen.append(task)
        assert kw['think'] and kw['review']
        result={'status':'PASS','reason':'引文核对无误'}
        if task=='basis_review':
            result['checked_total']='3.00'
        planner.state['events'].append(dict(node=task+'/独立复核',result=result,status='PASS',
            request=dict(semantic_review_policy=VERSION,thinking=True,reasoning_effort='high',response_id=str(len(seen)))))
        return result
    planner.ask=ask
    planner._review('basis_review',data,'核对','formula')
    receipt=planner.state['receipts']['basis_review']
    assert deep_receipt(receipt) and receipt['verified_total']=='3'
    assert seen[-1]=='basis_review' and len(seen)>3 and all('/facet/' in t for t in seen[:-1])
    receipt['semantic_review']['section_review']['facets'].clear()
    assert not deep_receipt(receipt)


def test_large_coverage_includes_unselected_business_exceptions():
    from bonus_agent.award_planner import _review_parts
    rows=[[f'R{n}','规则',('大区独立计奖'*90)] for n in range(50)]
    rows.append(['R50','补充说明','亏损不计奖'])
    data={'documents':{'制度':rows},'chosen':{'rules':['R0']},'used_tables':['S1'],
          'actual_delivery':{},'sheets':{'S1':{}},'tables':{}}
    sections,final=_review_parts('award/coverage',data)
    assert sections['rules'][3]['R50'][-1]=='亏损不计奖'
    assert len(sections['rules'][3])==len(rows)
    assert final['documents']=={'制度':[rows[0]]}


@pytest.mark.parametrize('change',['input','reply','model','prompt'])
def test_smaller_sum_rejects_stale_formula_source_or_context(planner,change):
    from bonus_agent.award_planner import VERSION
    from bonus_agent.recovery import fingerprint
    p=planner
    old=dict(goal=dict(outputs=['计奖额','奖金']),main_input={'sample':[100]})
    data={**old,'goal':dict(outputs=['奖金'])}
    original=dict(outputs=['base','pay'],metrics={},digits=2)
    p.cache['formula']=dict(input=fingerprint([VERSION,'formula',old,'query',p.model.name]),
                            result=original,output=fingerprint(original))
    patch=dict(previous=old['goal']['outputs'],removed=['计奖额'],keep=['pay'],formula=fingerprint(original))
    prompt='query'
    if change=='input':data['main_input']={'sample':[200]}
    if change=='reply':original['digits']=0
    if change=='model':p.model.name='replacement'
    if change=='prompt':prompt='new query'
    calls=[]
    def ask(model,node,*args,**kwargs):
        calls.append(node)
        return dict(outputs=['new'],metrics={'new':{'label':'奖金'}})
    p.ask=ask
    result,_=p._propose('formula',data,prompt,lambda f:None,reduction=patch)
    assert calls==['award/formula'] and result['outputs']==['new']


@pytest.mark.parametrize('review',[False,True])
def test_terminal_error_is_reported_once_at_original_owner(planner, review):
    p = planner
    p.attempts['binding']=7
    calls = []
    def ask(*args, **kw):
        calls.append(args[1])
        return dict(status='REVISE', redo='binding', change='add', field='S1.B', reason='需要原表金额列')
    p.ask = ask
    with pytest.raises(RepairExhausted, match='需要原表金额列') as err:
        if review:
            p._review('award/coverage',{},'','goal')
        else:
            p._propose('formula',{},'',None)
    assert err.value.details['stage']=='binding'
    assert err.value.details['attempts']==8
    assert list(p.drafts)==['binding']
    assert len(calls)==1
    assert len([e for e in p.log if not e[1]])==1


@pytest.mark.parametrize('delivery',[None,{}, {'personal':False}, {'personal':True}])
def test_goal_field_check_is_local_to_direct_delivery(planner,delivery):
    calls=[]
    class PromptCaptured(Exception):pass
    def ask(model,node,data,prompt,**kwargs):
        calls.append(prompt)
        raise PromptCaptured()
    planner.ask=ask
    with pytest.raises(PromptCaptured):
        planner._review('award/coverage',{'actual_delivery':delivery},'','goal')
    assert len(calls)==1
    assert ('goal_field' in calls[0])==(delivery=={'personal':True})


@pytest.mark.parametrize('request_body', [
    dict(reason='不支持组合键'), dict(reason='增加已存在的字段',change='add',field='S1.A'),
    dict(reason='需要不存在的拼接列',change='add',field='S1.X'),
    dict(reason='改未绑定列类型',change='type',field='S1.B')])
def test_unverified_binding_redo_stays_with_formula_author(planner,request_body):
    p=planner
    p.ask=lambda *a,**k:dict(redo='binding',**request_body)
    from bonus_agent.award_planner import Replan
    with pytest.raises(Replan):
        p._propose('formula',{},'',None)
    assert 'binding' in p.cache and list(p.drafts)==['formula']
    assert 'lookup_tests' in p.drafts['formula']['counterexample']['identified']


def test_bad_mode_has_a_specific_remedy():
    with pytest.raises(ProgramError, match='mode=award.*summary'):
        _validate_goal(None, dict(mode='award',reason='团队奖',rules=['R1'],tables=['S1'],outputs=['奖金']))


def test_short_answer_stays_with_its_question_but_does_not_authorize_options():
    blocks = {
        'R5': ('口径.docx','11','1. 试用期入职人员如何计算季度奖？'),
        'R6': ('口径.docx','12','只针对本季度新入职的人员。'),
        'R7': ('口径.docx','13','☐ 按全额发放'),
        'R9': ('口径.docx','15','按40%计算'),
        'R10': ('口径.docx','16','2. 是否为主管额外加分？'),
        'R11': ('口径.docx','17','不加'),
        'R12': ('别的.docx','18','适用其他条件'),
        'R13': ('口径.docx','30','备注')}
    catalog=SimpleNamespace(tables={},sheets={},blocks={
        k:dict(file=f,where=w,text=t) for k,(f,w,t) in blocks.items()})
    ev=Evidence(catalog,dict(period='2027-06'))
    ctx=ev.question_context(['R9','R11','R12','R13'])
    assert ctx['R5']['selected']==['R9']
    assert ctx['R5']['context']=={'R6':blocks['R6'][2]}
    assert ctx['R10']['selected']==['R11']
    assert 'R7' not in str(ctx)


def test_more_complete_map_wins_over_same_named_but_partially_matching_column():
    inputs=example()
    inputs.datasets['S1']=dataset(dict(X='text', Y='text'), [('01','a'),('02','b'),('III','b'),('04','a')])
    inputs.datasets['S1'].fields['X']['label']='Q'
    inputs.datasets['S4']=dataset(dict(F='text',U='text'), [('01','I'),('02','II'),('III','III'),('04','IV')])
    probe=lookup_probes(inputs,'S1')['T6'][0]
    assert probe['expr']=='get(T6.N,Q=get(S4.U,F=S1.X),Z=S1.Y)'
    assert probe['usable']==4


def test_candidates_keep_every_other_key_and_never_rewrite_the_input():
    from bonus_agent.award_probes import lookup_alternatives
    inputs=example()
    failed={'Q':'I','Z':'missing'}
    alternatives=lookup_alternatives(inputs,'T6',failed)
    assert alternatives=={'Z':['a','b']}
    assert failed=={'Q':'I','Z':'missing'}
    assert lookup_alternatives(inputs,'T6',{'Q':'X','Z':'missing'})=={}
    assert lookup_alternatives(inputs,'T6',{'Q':'missing','Z':'a'})=={'Q':['I','IV']}
    assert lookup_alternatives(inputs,'bad',failed)=={}
    assert lookup_alternatives(inputs,'T6',{'BAD':'a'})=={}
