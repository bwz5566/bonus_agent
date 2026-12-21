from copy import deepcopy
from types import SimpleNamespace

import pytest

from bonus_agent import award_scope as awards
from bonus_agent.adaptive_audit import VERSION as DEEP
from bonus_agent.adaptive_questions import attach_question_authority, decision_identity
from bonus_agent.adaptive_rules import validate_clause_chunk
from bonus_agent.recovery import fingerprint
from bonus_agent.scope_decisions import SCOPE, FORMULA, OPTIONS, MISSING, scope_prompt
from bonus_core.engine.adaptive import ProgramError


def fixture(choice, *, code=SCOPE, suffix='', follow=False, authority_relation='context', direct=False):
    from bonus_agent.commission_sources import Catalog
    cat=Catalog([])
    clause='质检岗位另计系数按0%执行'
    cat.blocks={'x':dict(file='手册.docx',where='20',text=clause),
                'y':dict(file='手册.docx',where='3',text='计件奖按合格工单结算')}
    qs=[]
    def answer(origin, message):
        loc=origin['file']+' / '+origin['where']
        q=dict(related='scope_mapping',decision_owner='scope_mapping',decision_type='policy',
               text=scope_prompt(code,'计件奖',loc.replace(' / ','/'),origin['text']),
               options=OPTIONS[code],scope_fingerprint='epoch',missing=MISSING,
               evidence=[dict(file=loc,quote=origin['text'],ok=True,kind='original_quote')])
        if direct and qs:
            q.update(text='复检通过的工单是否另计？',missing='复检工单的费率',options=[])
        q['decision_key']=decision_identity('scope_mapping','epoch',q,q['evidence'])
        q.update(id='q-'+q['decision_key'][:12],answer=message)
        qs.append(q)
        return attach_question_authority(cat,[q],'epoch')[0]
    uid=answer(cat.blocks['x'],OPTIONS[code][choice]+suffix)
    follow_id=answer(cat.blocks['x' if direct else uid],'前一条答复有效。另外复检通过的工单按3%执行。') if follow else None
    state={'questions':qs,'question_scope':'epoch','receipts':{},'adaptive_rule_unit_proofs':{uid:{'stale':True}}}
    events=[]
    def ask(name,owner,data,instructions,validate):
        results={}
        for gid,g in data['groups'].items():
            relation='target'
            if gid=='x' and not suffix:
                if OPTIONS[code][choice]==OPTIONS[SCOPE][1]:relation='other'
                if OPTIONS[code][choice]==OPTIONS[SCOPE][2]:relation='context'
            if gid==uid:relation=authority_relation
            results[gid]={'relation':relation,'award':'其他奖' if relation=='other' else '计件奖',
                          'reason':'核对原文范围','quote_unit':next(iter(g['members']))}
        result=validate({'groups':results})
        state['receipts'][name]={'status':'PASS','reviewer':'fixture-pro','output':fingerprint(result),
            'semantic_review':{'semantic_review_policy':DEEP,'thinking':True,'reasoning_effort':'high',
                               'decision':'PASS','response_digest':'fixture','simulated':True}}
        return result
    compiler=SimpleNamespace(catalog=cat,period='2028-02',ask=ask,event=lambda *a:events.append(a),state=state)
    units=deepcopy(cat.blocks)
    active,contract=awards.compile_scope(compiler,units,'计件奖')
    return cat,uid,follow_id,active,contract,state


@pytest.mark.parametrize('choice,original',[(0,True),(1,False),(2,False)])
@pytest.mark.parametrize('relation',['target','shared','context'])
def test_applied_scope_is_checked_once_and_never_becomes_a_second_duty(choice,original,relation):
    cat,uid,_,active,contract,state=fixture(choice,authority_relation=relation)
    assert uid not in active and uid not in cat.blocks
    assert uid not in state['adaptive_rule_unit_proofs']
    assert ('x' in active)==original
    assert ('x' in awards.calculation_units(cat,active))==original
    assert contract['applied_scope_choices'][uid]['unit']=='x'
    assert contract['groups'][uid]['relation']==relation
    assert state['questions'][0]['answer']==OPTIONS[SCOPE][choice]
    awards.restore_catalog(cat)
    assert uid in cat.blocks
    assert set(awards.apply_scope(cat,deepcopy(cat.blocks),contract))==set(active)


def test_followup_with_new_amount_must_remain_executable():
    cat,uid,follow,active,contract,state=fixture(2,follow=True)
    assert uid not in active and follow in active
    assert '3%' in active[follow]['text']
    assert len(state['questions'])==2
    with pytest.raises(ProgramError,match='授权规则不能'):
        validate_clause_chunk({follow:active[follow]}, {'units':{follow:dict(disposition='context',reason='忽略',clauses=[])}})


@pytest.mark.parametrize('change',['other_unit','missing','edited_answer','withdrawn','changed_source'])
def test_replay_checks_both_original_and_decision(change):
    cat,uid,_,_,contract,_=fixture(2)
    awards.restore_catalog(cat)
    units=deepcopy(cat.blocks)
    if change=='other_unit':contract['applied_scope_choices'][uid]['unit']='y'
    if change=='missing':del contract['applied_scope_choices']
    if change=='edited_answer':units[uid]['authority']['value']='临时改为1%'
    if change=='withdrawn':units.pop(uid)
    if change=='changed_source':units['x']['text']='质检岗位另计系数按1%执行'
    with pytest.raises(ProgramError):
        awards.apply_scope(cat,units,contract)


def test_positive_decision_requires_the_original_rule_to_be_compiled():
    cat,uid,_,active,contract,_=fixture(0,authority_relation='target')
    assert uid not in active
    with pytest.raises(ProgramError,match='原文'):
        awards.finalize_scope(cat,{})
    awards.finalize_scope(cat,{'x:1':dict(unit='x',quote=active['x']['text'])})


def test_explicit_formula_phase_and_free_text_cannot_be_reduced_to_scope():
    for code,extra in ((FORMULA,''),(SCOPE,'，且另加100元')):
        cat,uid,_,active,contract,_=fixture(0,code=code,suffix=extra,authority_relation='target')
        assert uid in active and uid not in contract.get('applied_scope_choices',{})
        assert uid in awards.calculation_units(cat,active)


def test_substantive_answer_cannot_be_classified_as_background():
    with pytest.raises(ProgramError,match='答复'):
        fixture(0,suffix='，且另加100元',authority_relation='context')


def test_other_decision_on_same_source_keeps_it_for_conflict_review():
    cat,uid,follow,active,contract,_=fixture(2,follow=True,direct=True)
    assert uid not in active
    assert 'x' in active and follow in active
    with pytest.raises(ProgramError,match='背景'):
        awards.finalize_scope(cat,{'x:1':dict(unit='x',quote=active['x']['text'])})


def test_previous_scope_contract_preserves_historical_units():
    cat,uid,_,_,contract,_=fixture(0,authority_relation='target')
    awards.restore_catalog(cat)
    contract['version']=awards.CHOICE_VERSION
    contract.pop('applied_scope_choices')
    active=awards.apply_scope(cat,deepcopy(cat.blocks),contract)
    assert uid in active and 'x' in active


def test_diagnostic_traces_answer_back_to_source_and_never_assumes_a_changed_answer():
    from bonus_agent.web import current_failure_context, _answered_scope_failure
    cat,uid,_,_,contract,state=fixture(2)
    q=state['questions'][0]
    item=dict(group=uid,file='本批实际财务答复',where=q['id'],
              actual_obligations=[dict(unit=uid,quote=q['answer'])])
    state.update(status='FAILED',error='error',profile='old',award_target='计件奖',
                 adaptive_diagnostic=dict(details=dict(failure_code='award_scope_context_conflict',
                                                      target='计件奖',scope_conflicts=[item])))
    view=current_failure_context(dict(error='error'),state)
    assert view['item']=='《手册.docx》第20段' and q['answer'] in view['identified']
    assert view['version_changed'] and '检查修复版本后续跑' in view['advice']
    q['answer']+='，其他团队按2%计算。'
    assert _answered_scope_failure(state) is None


def test_official_resume_preserves_original_award_without_recompiling_the_answer(tmp_path):
    """A business decision about an equation-shaped example must reach data binding."""
    import json
    from docx import Document
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.llm import FakeLLM

    active='区域奖金包=有效订单净额*兑现比例'
    alternative='备用奖金包=订单金额*备用系数'
    policy=tmp_path/'备案办法.docx'
    data=tmp_path/'订单.csv'
    doc=Document()
    doc.add_paragraph(active)
    doc.add_paragraph(alternative)
    doc.save(policy)
    data.write_text('编号,有效订单净额,兑现比例\nB2,100,0.02\n',encoding='utf8')
    scenario=SimpleNamespace(id='other_bonus',execution=ADAPTIVE_MODE,files=[],rule_store=None,award_target='工单奖')
    seen=[]
    class AtBinding(BaseException):
        pass
    def model(messages,review):
        p=json.loads(messages[-1]['content'])
        task=p['current_node']
        d=p['input']
        ok={'status':'PASS','reason':'已核对本批制度'}
        if task=='adaptive/source_inventory':
            if review:return ok
            return {'sheets':{s['id']:{'kind':'data','reason':'订单','rule_ranges':[]} for s in d['sheets']},'unreadable':{}}
        if task.startswith('adaptive/award_scope/'):
            if review and not p['financial_answers']:
                uid,g=next((i,g) for i,g in d['groups'].items() if alternative in g['members'].values())
                return {'questions':[dict(decision_type='policy',text=scope_prompt(SCOPE,'工单奖',policy.name+'/'+g['where'],alternative),
                    options=OPTIONS[SCOPE],identified='有一条备用公式',missing=MISSING,impact='可能多计一个奖金包',
                    source=[dict(id=uid,quote=alternative)])]}
            if review:return ok
            return {'groups':{gid:dict(relation='target' if active in g['members'].values() else 'context',
                       award='工单奖',quote_unit=next(iter(g['members'])),reason='核对实际范围') for gid,g in d['groups'].items()}}
        if task.startswith(('adaptive/rules/','adaptive/source_obligation_audit/')):
            assert [u['text'] for u in d['units'].values()]==[active]
            seen.append(task)
            if review and task.startswith('adaptive/rules/'):return ok
            return {'units':{uid:dict(disposition='operative',reason='制度公式',clauses=[
                dict(quote=active,meaning='核算区域奖金包',kind='formula',level='primary',operation='calculation')]) for uid in d['units']}}
        assert task=='scope_mapping',task
        assert not p['financial_answers']
        # Arithmetic belongs to a later phase. Check the signed source
        # index, not the current (binding-only) model prompt.
        cp=json.loads((tmp_path/'out'/'commission_checkpoint.json').read_text(encoding='utf-8-sig'))
        assert [v['quote'] for v in cp['adaptive_rule_obligation_index'].values()]==[active]
        proof=next(e['result'] for e in reversed(cp['events']) if e['node']=='adaptive/rules/source_semantic_contracts')
        assert proof['digest']==cp['adaptive_source_semantics']['digest']
        assert all(v['unit'] in cp['adaptive_rule_decisions'] for v in cp['adaptive_rule_obligation_index'].values())
        assert alternative not in json.dumps(d,ensure_ascii=False)
        raise AtBinding()
    def run(answers=None):
        llm=FakeLLM(lambda m:json.dumps(model(m,False),ensure_ascii=False),name='fixture-flash')
        llm.checker_llm=FakeLLM(lambda m:json.dumps(model(m,True),ensure_ascii=False),name='fixture-pro')
        return run_agent(llm,[policy,data],tmp_path/'out',scenario=scenario,period='2028-03',answers=answers,max_steps=45)
    first=run()
    assert first.status=='NEEDS_CONFIRMATION',first.error
    q=first.pending[0]
    with pytest.raises(AtBinding):
        second=run([dict(id=q['id'],answer=q['options'][2])])
        pytest.fail(f'{second.status}: {second.error}')
    assert any(t.startswith('adaptive/source_obligation_audit/') for t in seen)
