from copy import deepcopy

import pytest
from bonus_agent.adaptive_compiler import preflight_rule_candidate
from bonus_agent.adaptive_rules import validate_clause_chunk
from bonus_agent.adaptive_source_recovery import narrow_source_audit_packet
from bonus_core.engine.adaptive import ProgramError


def example():
    units = {}
    for uid, file, where, text in (
        ('X', '目的.docx', '2', '范围：本季度仅核算北区、南区两个奖金包。'),
        ('N', '制度.docx', '正文/段落6', '（1）南区团队，按月计奖。'),
        ('F', '制度.docx', '正文/段落7', '核算公式：个人奖金= 团队奖金包 * 岗位占比 * 本月考核分数。'),
        ('S', '政策.docx', '正文/段落8', '出货金额按折算后人民币计算。'),
        ('Y', '财务答复', 'q1', '本奖项包含“北区奖金包”和“南区奖金包”两列。'),
    ):
        units[uid] = dict(file=file, where=where, text=text)
    units['Y']['authority'] = {'kind':'question_answer', 'id':'q1'}
    scope = {'target':'季度奖', 'reviews':[{'groups':list(units), 'task':'adaptive/award_scope/3'}],
             'locations':{i:dict(file=u['file'], where=u['where'], units=[i]) for i,u in units.items()},
             'groups':{i:dict(relation='shared',award='季度奖',quote=u['text'],reason='适用') for i,u in units.items()}}
    return units, scope


def proposal(unit):
    return {'units':{'F':dict(disposition='operative',reason='原文实际公式',
        clauses=[dict(quote=unit['text'],meaning='核算个人奖金',kind='formula',level='primary',operation='calculation')])}}


def test_scoped_recipient_formula_kept_even_on_single_source_retry():
    units,scope=example()
    from bonus_agent.rule_scope import bind_rule_scope
    bind_rule_scope(units,scope)
    packet=narrow_source_audit_packet({'units':units},{'F':units['F']})
    u=packet['units']['F']
    assert u['review_scope']['relation']=='shared'
    assert u['review_scope']['preceding']['quote']==units['N']['text']
    assert {a['id'] for a in u['review_scope']['references']}=={'X','Y'}
    assert 'review_scope' not in units['S']
    p=proposal(u)
    preflight_rule_candidate({'F':u},p)
    assert p['units']['F']['clauses'][0]['phase']=='roster'
    with pytest.raises(ProgramError):
        preflight_rule_candidate({'F':u},{'units':{'F':dict(disposition='context',reason='其他团队',clauses=[])}})


def test_known_person_formula_does_not_enter_total_as_primary_arithmetic():
    units,scope=example()
    from bonus_agent.rule_scope import bind_rule_scope
    bind_rule_scope(units,scope)
    u=units['F']
    validate=validate_clause_chunk({'F':u},proposal(u))[0]
    assert validate['F:1']['phase']=='roster'


@pytest.mark.parametrize('text',[
    '项目奖金=团队奖金包*岗位占比', '个人奖金=销售收入*提点比例',
    '个人奖金=团队奖金包增量*基数', '例如个人奖金=团队奖金包*比例',
    '个人奖金=团队奖金包*比例，差额计入项目。', '个人奖金=团队奖金包*比例；团队奖金包=销售额*费率'])
def test_route_does_not_guess_from_labels_or_examples(text):
    from bonus_agent.rule_scope import recipient_equation
    assert not recipient_equation(dict(text=text))


def test_direct_recipient_and_finance_sources_remain_independent():
    from bonus_agent.rule_scope import recipient_equation
    units,_=example()
    assert not recipient_equation(dict(units['F'],primary_grain='direct_recipient_primary'))
    assert not recipient_equation(dict(units['F'],authority={'owner':'project_policy'}))
    assert not recipient_equation(dict(units['F'],superseded_entirely=True))


def test_conflicting_award_decision_returns_to_one_scope_owner():
    from bonus_agent.rule_scope import scope_dispute
    units,scope=example()
    conflicts=[dict(path=['units','F','disposition'],requested='context',effective='operative')]
    error=scope_dispute(scope,units,conflicts,'这是另一个奖的规定')
    assert error.details['repair_tasks']==['adaptive/award_scope/3']
    assert error.details['scope_conflicts'][0]['actual_obligations'][0]['quote']==units['F']['text']
    assert not scope_dispute(scope,units,[dict(conflicts[0],requested='output')],'')
    assert not scope_dispute(None,units,conflicts,'')
    scope['groups']['F']['relation']='context'
    assert not scope_dispute(scope,units,conflicts,'')


def test_local_evidence_never_inherits_a_different_award_or_replaced_answer():
    from bonus_agent.rule_scope import bind_rule_scope
    units,scope=example()
    scope['groups']['X']['relation']='other'
    units['Y']['superseded_entirely']=True
    units['N']['where']='正文/另一个表/段落6'
    bind_rule_scope(units,scope)
    ctx=units['F']['review_scope']
    assert not ctx.get('references') and 'preceding' not in ctx


def test_comparisons_from_different_basis_are_hints_only():
    from bonus_agent.rule_scope import bind_rule_scope
    units,scope=example()
    for i,t in [('X','客户级别 | 核算季度月均出货量：>=8000,"甲",>=3000,"乙","丙"'),
                ('F','未来月均订单量3K-8K支，定义为乙级客户；')]:
        units[i]['text']=t
        scope['groups'][i]['quote']=t
    bind_rule_scope(units,scope)
    link=units['F']['review_scope']['comparison_sources']
    assert len(link)==1 and link[0]['quote']==units['X']['text']
    units['X']['text']=units['X']['text'].replace('3000','5000')
    bind_rule_scope(units,scope)
    assert not units['F'].get('review_scope',{}).get('comparison_sources')

def test_numeric_tier_answer_is_local_only_for_exact_anchored_bands():
    from bonus_agent.scope_evidence import ScopeEvidence
    units={k:dict(file='办法.docx',where=str(i),text=v) for i,(k,v) in enumerate(
        [('H','月销量8K箱以上，定义为甲级客户'),('M','月销量3K-8K箱，定义为乙级客户'),
         ('L','月销量3K箱以下，定义为丙级客户'),('O','交通费原票核销。'),
         ('A','客户级别 | >=8000,"甲",>=3000,"乙","丙"')])}
    groups={uid:{'members':{uid:u['text']}} for uid,u in units.items()}
    raw='统一采用含下限不含上限：8K以上为≥8K，3K-8K为3K≤x<8K，3K以下为<3K'
    q=dict(id='q',scope_fingerprint='s',decision_type='policy',decision_key='d',
           text='客户等级区间的端点归属规则？',answer=raw,options=[raw],
           evidence=[dict(ok=True,kind='original_quote',file=u['file']+' / '+u['where'],quote=u['text'])
                     for k,u in units.items() if k in 'HML'])
    def relevant(question):
        idx=ScopeEvidence(groups,units,[question],'s')
        return {k for k in units if idx.answer_ids({k:groups[k]},[question])}
    assert relevant(q)==set('HMLA')
    for change in [dict(evidence=q['evidence'][:1]),dict(scope_fingerprint='other'),
                   dict(evidence=[dict(x,ok=False) for x in q['evidence']]),dict(text='所有奖金的计算方式？')]:
        assert relevant(dict(q,**change))==set(units)
    for bad in [raw+'，其他部门不适用',raw.replace('8K','9K')]:
        assert relevant(dict(q,answer=bad,options=[bad]))==set(units)


@pytest.mark.parametrize('persistent',[False,True])
@pytest.mark.parametrize('kind',['primary','recipient_patch','recipient_replacement'])
def test_repeated_formula_removal_revisits_scope_once(tmp_path,persistent,kind):
    """Drive the official entry point through two rejected Pro replacements."""
    import json
    from types import SimpleNamespace
    from docx import Document
    from bonus_agent import case, commission_revision
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.llm import FakeLLM

    doc=Document()
    equation=('区域奖金包=有效订单净额*兑现比例' if kind=='primary'
              else '个人奖金=区域奖金包*岗位比例*绩效系数')
    doc.add_paragraph(equation)
    policy=tmp_path/'巡检办法.docx'
    doc.save(policy)
    data=tmp_path/'工单.csv'
    data.write_text('编号,原值\nA,500\n',encoding='utf8')
    scenario=SimpleNamespace(id='other_bonus',execution=ADAPTIVE_MODE,files=[],rule_store=None,award_target='巡检奖')
    calls=[]
    passed=[]
    def model(messages,review):
        p=json.loads(messages[-1]['content'])
        name=p['current_node']
        d=p['input']
        calls.append(name)
        ok={'status':'PASS','reason':'已对照本次奖项和条款用途'}
        if name=='adaptive/source_inventory':
            return ok if review else {'sheets':{s['id']:{'kind':'data','reason':'工单','rule_ranges':[]} for s in d['sheets']},'unreadable':{}}
        if name.startswith('adaptive/award_scope/'):
            if review:return ok
            return {'groups':{gid:{'relation':'target','award':'巡检奖','quote_unit':next(iter(g['members'])),
                     'reason':'巡检激励分配'} for gid,g in d['groups'].items()}}
        if name.startswith(('adaptive/rules/','adaptive/source_obligation_audit/')):
            uid,u=next(iter(d['units'].items()))
            assert u['review_scope']['relation']=='target'
            if not review or name.startswith('adaptive/source_obligation_audit/'):
                return {'units':{uid:proposal(u)['units']['F']}}
            assert p['candidate']['units'][uid]['disposition']=='operative'
            if not persistent and calls.count('adaptive/award_scope/1')>2:
                return ok
            changes={'replacement':{'units':{uid:dict(disposition='context',reason='其他奖',clauses=[])}}}
            if kind!='primary':
                assert p['program_owned_candidate_fields']['fields']
                if kind=='recipient_patch':
                    changes={'patches':[{'op':'set','path':['units',uid,'disposition'],'value':'context'},
                                        {'op':'set','path':['units',uid,'clauses'],'value':[]}]}
            return {'status':'REVISE','reason':'该公式属于其他部门，建议删除',**changes,
                    'repair_advice':{'cause':'认为岗位归属不适用','change':'删除此公式','checks':['核对实际归属']}}
        raise AssertionError(name)
    def step(n,s):
        if s.tool.startswith('adaptive/rules/') and s.tool.count('/')==2 and s.ok:
            if json.loads(s.result).get('receipt',{}).get('status')=='PASS':
                passed.append(s.tool)
    llm=FakeLLM(lambda m:json.dumps(model(m,False),ensure_ascii=False),name='fixture-flash')
    llm.checker_llm=FakeLLM(lambda m:json.dumps(model(m,True),ensure_ascii=False),name='fixture-pro')
    out=tmp_path/'out'
    result=run_agent(llm,[policy,data],out,scenario=scenario,period='2027-01',
                     max_steps=60,on_step=step,should_stop=lambda:bool(passed))
    state=commission_revision.state_of(case.load_case(out))
    events=[e['node'] for e in state['events']]
    assert events.count('adaptive/award_scope/context_conflict')==1,(result.error,calls,events[-8:])
    assert 'adaptive/rules/semantic_repair_handoff' not in events
    assert not (out/'总额预核算.xlsx').exists()
    if persistent:
        assert result.status=='NEEDS_CONFIRMATION' and not passed,(result.error,calls,events[-8:])
        assert equation in result.pending[0]['text'] and not result.pending[0]['answer']
    else:
        assert len(passed)==1,(result.error,calls,events[-8:])
        assert state['receipts'][passed[0]]['status']=='PASS'
        current=next(iter(state['specs'][passed[0]]['units'].values()))
        assert current['clauses'][0]['quote']==equation
        if kind!='primary':assert current['clauses'][0]['phase']=='roster'


def test_scope_evidence_deduplication_preserves_ownership_and_retry_inputs():
    from bonus_agent.rule_scope import bind_rule_scope,compact_scope_packet
    units,scope=example()
    units['S']['text']='个人奖金=部门奖金包*业绩系数'
    scope['groups']['S']['quote']=units['S']['text']
    bind_rule_scope(units,scope)
    packet={'units':{k:units[k] for k in ('F','S')}}
    before=deepcopy(packet)
    transport=compact_scope_packet(packet)
    assert set(transport['linked_scope_sources'])=={'X','Y'}
    for k,u in transport['units'].items():
        assert [transport['linked_scope_sources'][ref] for ref in u['review_scope']['references']]==before['units'][k]['review_scope']['references']
    assert packet==before
    single=narrow_source_audit_packet(packet,{'F':units['F']})
    assert compact_scope_packet(single)=={'units':{'F':units['F']}}

def test_scope_for_a_short_answer_keeps_current_award_evidence_across_audit():
    from bonus_agent.award_scope import VERSION
    from bonus_agent.rule_scope import bind_rule_scope
    from bonus_agent.adaptive_rules import independent_source_units
    units,scope=example()
    scope['version']=VERSION
    units['Y']['authority']['scope']='current'
    def add(uid,body,**auth):
        units[uid]=dict(file='财务答复',where=uid,text=body,
                        authority=dict(kind='question_answer',id=uid,scope='current',owner='scope_mapping',**auth))
        scope['locations'][uid]=dict(file='财务答复',where=uid,units=[uid])
        scope['groups'][uid]=dict(relation='shared',award='季度奖',quote=body,reason='适用')
    add('Q','北区奖金包照常计算，南区奖金包按0%计算。')
    add('U','本奖项包含“北区奖金包”和“南区奖金包”两列。')
    units['U']['authority']['scope']='old'
    prior=bind_rule_scope(units,scope)
    audited=independent_source_units({'Q':units['Q']})
    ctx=audited['Q']['review_scope']
    assert [ref['id'] for ref in ctx['references']]==['X','Y']
    assert 'recipient_equation' not in ctx
    units['X']['text']='范围：本季度仅核算北区奖金包。'
    assert bind_rule_scope(units,scope)['Q']!=prior['Q']
    add('Z','季度奖包含两个奖金包。',evidence=[dict(kind='original_quote',file='财务答复 / Q',ok=True,quote=units['Q']['text'])])
    assert 'Q' not in bind_rule_scope(units,scope)
    assert 'review_scope' not in units['Q']
    units['Z']['authority']['evidence'][0]['ok']=False
    assert 'Q' in bind_rule_scope(units,scope)
    scope['version']='single_award_scope_v4'
    assert 'Q' not in bind_rule_scope(units,scope)
