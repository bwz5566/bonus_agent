"""Exercise source decisions across an actual correction and resumed scope review."""
from types import SimpleNamespace

import pytest

from bonus_agent.adaptive_questions import attach_question_authority, decision_identity
from bonus_agent.award_scope import group_manifest, prepare_decisions
from bonus_agent.scope_evidence import ScopeEvidence
from bonus_core.engine.adaptive import ProgramError


def source_answer():
    raw='质检岗位系数按原值计算'
    units={'a':dict(file='考评.docx',where='10',text=raw),
           'b':dict(file='考评.docx',where='11',text='其余人员按下表执行'),
           'c':dict(file='账单.xlsx',where='甲!5',text='订单 | 发货')}
    q=dict(related='scope_mapping',decision_owner='scope_mapping',decision_type='policy',
           text=f'《考评.docx/10》写着「{raw}」。本案仅核算“巡检奖”。范围审核将这段列为背景，而规则审核认为它会影响实际计算。请确认，这条规定是否适用于本奖项？',
           options=['本奖项适用这条规定（含共同规则）','只适用于其他奖项，不参与本奖项核算','仅为背景/说明或示例，不产生本次核算义务'],
           scope_fingerprint='epoch',diagnosis={'missing':'需要确定这条规定实际属于哪个奖项或仅是非执行背景。'},
           evidence=[dict(file='考评.docx / 10',quote=raw,ok=True,kind='original_quote')])
    q['decision_key']=decision_identity('scope_mapping','epoch',{**q,**q['diagnosis']},q['evidence'])
    q['id']='q-'+q['decision_key'][:12]
    q['answer']=q['options'][0]
    return units,q


def make_index(units,q,target='巡检奖'):
    cat=SimpleNamespace(tables={},sheets={},blocks=units)
    attach_question_authority(cat,[q],'epoch')
    groups=group_manifest(cat,units)
    return groups,ScopeEvidence(groups,units,[q],'epoch',target=target)


def test_decision_covers_physical_neighbours_authority_and_lookups_only():
    units,q=source_answer()
    groups,ev=make_index(units,q)
    for gid,g in groups.items():
        assert ev.answer_ids({gid:g},[q])==({q['id']} if gid!='c' else set())
    assert ev.answer_ids({'c':groups['c']},[q],[{'id':'a'}])=={q['id']}
    assert ev.answer_ids({'c':groups['c']},[{**q,'withdrawn':'已更正'}])==set()


@pytest.mark.parametrize('edit',['extra','wrong_key','stale','changed','ambiguous','other_award','partial'])
def test_cannot_silently_localize_broad_or_stale_rules(edit):
    units,q=source_answer()
    if edit=='extra':q['answer']+='；补充说明：所有奖项都按这个规则'
    if edit=='wrong_key':q['decision_key']='bad'
    if edit=='stale':q['scope_fingerprint']='old'
    if edit=='changed':units['a']['text']='新规则'
    if edit=='ambiguous':units['d']=dict(units['a'])
    if edit=='partial':units['a']['text']+='。其中售后有单独规定。'
    groups,ev=make_index(units,q,'复购奖' if edit=='other_award' else '巡检奖')
    assert ev.answer_ids({'c':groups['c']},[q])=={q['id']}
    assert not ev.decisions


@pytest.mark.parametrize('choice,allowed',[(0,{'target','shared'}),(1,{'other'}),(2,{'context'})])
def test_answer_survives_model_reclassification(choice,allowed):
    units,q=source_answer()
    q['answer']=q['options'][choice]
    groups,ev=make_index(units,q)
    for relation in ('target','other','shared','context'):
        obj={'groups':{'a':{'relation':relation,'award':'季度奖' if relation=='other' else '巡检奖',
                            'quote_unit':'a','reason':'模拟独立复核结果'}}}
        if relation in allowed:
            prepare_decisions({'a':groups['a']},'巡检奖',obj,decisions=ev.decisions)
        else:
            with pytest.raises(ProgramError,match='答复'):
                prepare_decisions({'a':groups['a']},'巡检奖',obj,decisions=ev.decisions)
            assert 'quote_unit' in obj['groups']['a']


def test_retry_identity_per_obligation_not_sibling_errors_or_unrelated_decisions():
    from bonus_agent.scope_decisions import untried_conflicts
    a=dict(group='a',file='制度',where='10',actual_obligations=[dict(unit='a',quote='甲'),dict(unit='a',quote='乙')])
    b=dict(group='b',file='制度',where='11',actual_obligations=[dict(unit='b',quote='丙')])
    state={'award_target':'季度奖','question_scope':'batch','questions':[]}
    def retry(conflicts):
        return untried_conflicts(state,'award_scope_context_conflict',conflicts)
    assert retry([a,b])==[a,b]
    state['questions']=[dict(id='q1',related='scope_mapping',answer='包含',evidence=[
        dict(file='制度 / 12',ok=True,kind='original_quote',quote='另行约定')])]
    for group in ([b,a],[a],[b]):
        assert retry(group)==[]
    new=dict(unit='a',quote='丁')
    assert retry([{**a,'actual_obligations':[*a['actual_obligations'],new]}])==[{**a,'actual_obligations':[new]}]
    state['questions'][0]['evidence'][0].update(file='制度 / 10',quote='乙')
    assert retry([a,b])==[{**a,'actual_obligations':[a['actual_obligations'][1]]}]
    state['question_scope']='other'
    assert retry([a,b])==[a,b]

def test_local_guards_survive_targeted_feedback_and_respect_unknown_feedback():
    import json
    from bonus_agent.source_review import scoped_review_blocks
    f={'details':{'failure_code':'award_scope_context_conflict','scope_conflicts':[
        {'group':'a','actual_obligations':[{'unit':'a','quote':'另定费率：甲=……'}]}]}}
    assert scoped_review_blocks({}, {'a','b'})==set()
    assert scoped_review_blocks({'scope_mapping':json.dumps(f)}, {'a','b'})=={'a'}
    assert scoped_review_blocks({'scope_mapping':'未知反馈'}, {'a','b'})=={'a','b'}
    assert scoped_review_blocks({'scope_mapping':{'details':{}}}, {'a','b'})=={'a','b'}



def test_previous_prefix_must_match_before_local_answer():
    from bonus_agent.scope_evidence import previous_scope_input
    from bonus_agent.recovery import fingerprint
    before=[('global','all'),('old','decision')]
    active=[('global','all'),('sheet','table'),('old','decision'),('new','context')]
    wanted={'identity':'new','answers':active[:1],'node':'scope','data':{'where':'procurement'}}
    receipt={'inputs':fingerprint({**wanted,'answers':before,'identity':'old'})}
    def replay(pairs, required=wanted):
        return previous_scope_input(required,receipt,'old',pairs,scope_ids={'old','new'})['answers']
    assert replay(active)==before
    assert replay([*active[:2],('old','revised'),active[-1]])==wanted['answers']
    assert replay(active,{**wanted,'answers':[active[0],active[-1]]})==[active[0],active[-1]]


def test_old_empty_prompt_must_still_be_unique_unanswered_and_completely_blank():
    from bonus_agent.scope_decisions import blank_scope_question,scope_prompt,SCOPE
    units,q=source_answer()
    q['answer']=None
    def fill(text):
        units['a']['text']=q['evidence'][0]['quote']=text
        q['text']=scope_prompt(SCOPE,'巡检奖','考评.docx/10',text)
        q['decision_key']=decision_identity('scope_mapping','epoch',{**q,**q['diagnosis']},q['evidence'])
    fill('另定金额／说明：甲＝……；乙＝……')
    assert blank_scope_question(q,'巡检奖','epoch',blocks=units)
    assert not blank_scope_question(q,'巡检奖','epoch',blocks={**units,'d':units['a']})
    assert not blank_scope_question({**q,'answer':q['options'][0]},'巡检奖','epoch',blocks=units)
    assert not blank_scope_question(q,'巡检奖','different',blocks=units)
    units['a']['text']+='实际按8%执行'
    assert not blank_scope_question(q,'巡检奖','epoch',blocks=units)
    fill('另定金额／说明：甲＝0；乙＝……')
    assert not blank_scope_question(q,'巡检奖','epoch',blocks=units)


def test_response_reopens_only_the_confirmed_paragraph_through_official_entry(tmp_path):
    import json
    from docx import Document
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.llm import FakeLLM
    from bonus_agent.scope_decisions import scope_prompt,OPTIONS,SCOPE,MISSING
    from bonus_agent import case, commission_revision
    path=tmp_path/'核算制度.docx'
    orders=tmp_path/'明细.csv'
    orders.write_text('编号,订单值\nA,300\n',encoding='utf8')
    doc=Document()
    for i in range(30):
        doc.add_paragraph(f'巡检奖第{i+1}条记录单独归档。')
    clause='外包人员的这项补贴按0元计算'
    doc.add_paragraph(clause)
    doc.save(path)
    scenario=SimpleNamespace(id='other_bonus',execution=ADAPTIVE_MODE,files=[],rule_store=None,award_target='巡检奖')
    calls=[]
    verified=[]
    def model(messages,review):
        p=json.loads(messages[-1]['content'])
        task=p['current_node']
        d=p['input']
        calls.append(task)
        ok={'status':'PASS','reason':'已比对每个实际条款和财务决定'}
        if task=='adaptive/source_inventory':
            if review:return ok
            return {'sheets':{x['id']:{'kind':'data','reason':'订单','rule_ranges':[]} for x in d['sheets']},'unreadable':{}}
        assert task.startswith('adaptive/award_scope/'),task
        if not review:
            return {'groups':{gid:{'relation':'target','award':'巡检奖','quote_unit':next(iter(g['members'])),
                             'reason':'按所属制度审核'} for gid,g in d['groups'].items()}}
        for gid,g in d['groups'].items():
            if clause not in g['members'].values():continue
            if not p['financial_answers']:
                return {'questions':[{'decision_type':'policy','text':scope_prompt(SCOPE,'巡检奖',path.name+'/'+g['where'],clause),
                         'options':OPTIONS[SCOPE],'identified':'外包的补贴适用范围不清楚','missing':MISSING,'impact':'可能计入其他奖',
                         'source':[{'id':next(iter(g['members'])),'quote':clause}]}]}
            assert d['confirmed_scope_choices'][gid]['relations']==['target','shared']
            verified.append(p['financial_answers'][0]['answer'])
        return ok
    steps=[]
    def run(answers=None):
        llm=FakeLLM(lambda m:json.dumps(model(m,False),ensure_ascii=False),name='fixture-flash')
        llm.checker_llm=FakeLLM(lambda m:json.dumps(model(m,True),ensure_ascii=False),name='fixture-pro')
        return run_agent(llm,[path,orders],tmp_path/'out',scenario=scenario,period='2028-01',answers=answers,
                         max_steps=80,on_step=lambda n,s:steps.append(s.tool),should_stop=lambda:'adaptive/award_scope/verified' in steps)
    first=run()
    assert first.status=='NEEDS_CONFIRMATION',first.error
    q=first.pending[0]
    calls.clear()
    second=run([{'id':q['id'],'answer':q['options'][0]}])
    assert 'adaptive/award_scope/verified' in steps,second.error
    assert verified==[q['options'][0]]
    assert set(calls)=={'adaptive/award_scope/2'}
    result=commission_revision.state_of(case.load_case(tmp_path/'out'))
    assert all(r['receipt']['status']=='PASS' for r in result['award_scope_contract']['reviews'])


def test_filled_rate_in_an_otherwise_empty_form_never_disappears():
    units,q=source_answer()
    units['a']['text']='另定费率／说明：甲档＝……；乙档＝……'
    units['b']['text']='另定费率／说明：甲档＝0%；乙档＝……'
    groups,index=make_index(units,q)
    assert index.empty_groups=={'a'}
    assert 'b' in groups


def test_closed_formula_scope_no_cross_award_reinterpretation():
    from bonus_agent.scope_decisions import scope_prompt,FORMULA,OPTIONS
    units,q=source_answer()
    formula='个人奖励=考核总额*个人系数'
    units['a']['text']=q['evidence'][0]['quote']=formula
    q.update(text=scope_prompt(FORMULA,'巡检奖','考评.docx/10',formula),options=OPTIONS[FORMULA],
             answer=OPTIONS[FORMULA][0])
    q['decision_key']=decision_identity('scope_mapping','epoch',{**q,**q['diagnosis']},q['evidence'])
    groups,index=make_index(units,q)
    assert index.decisions['a']['relations']==['target','shared']
    assert index.answer_ids({'c':groups['c']},[q])==set()


def test_changed_answer_or_conflicting_prose_must_not_disappear():
    from bonus_agent.scope_decisions import verified_choices
    units,q=source_answer()
    groups,index=make_index(units,q)
    assert index.decisions==verified_choices(groups,units,'巡检奖')
    alt={**q,'id':'corrected','answer':q['options'][1]}
    cat=SimpleNamespace(tables={},sheets={},blocks=units)
    attach_question_authority(cat,[alt],'epoch')
    unstable=group_manifest(cat,units)
    with pytest.raises(ProgramError,match='冲突'):
        verified_choices(unstable,units,'巡检奖')
