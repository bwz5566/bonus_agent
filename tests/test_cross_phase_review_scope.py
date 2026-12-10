"""A full source sentence is not one node's entire obligation."""
from copy import deepcopy
from types import SimpleNamespace

import pytest
from hypothesis import given, strategies as st

from bonus_agent.adaptive_audit import VERSION
from bonus_agent.adaptive_phase_scope import clause_review_scope, overbroad_phase_question, previous_phase_question
from bonus_agent.adaptive_questions import verified_question_evidence
from bonus_agent.recovery import fingerprint


def fixture(first='计算每份订单的奖励基数', second='按员工汇总实际归属金额', owner='project_policy', later='roster'):
    src={'file':'rule.md','where':'第7行'}
    unit='R17'; current=unit+':1'; other=unit+':2'; text=first+'；'+second
    catalog=SimpleNamespace(blocks={unit:{**src,'text':text}},tables={})
    rules={current:{'unit':unit,'quote':first,'source':src,'phase':owner},
           other:{'unit':unit,'quote':second,'source':src,'phase':later}}
    q={'text':second+'，人员字段尚未绑定，请确认从哪里读取？','identified':second+'尚未执行',
       'missing':'尚未提供后续人员绑定','impact':'影响后续个人份额','decision_type':'binding',
       'options':['使用表A','使用表B'],'source':{'id':current,'quote':text}}
    return catalog,rules,q,owner,current,other


@given(st.sampled_from(['先核算项目金额','计算订单奖','计算考勤基数','统计本期奖池']),
       st.sampled_from(['最后汇总人员奖金','按部门分配预算','生成逐人实际归属','生成明细报表']),
       st.sampled_from(['roster','export']))
def test_actual_disjoint_source_clauses_stay_in_their_own_node(first,second,later):
    cat,rules,q,owner,current,other=fixture(first,second,later=later)
    originals=deepcopy(rules);scope=clause_review_scope(cat,rules,{current:rules[current]},owner)
    proof=overbroad_phase_question(cat,scope,q)
    assert proof['current_rule']==current
    assert proof['later_clauses']=={other:{'quote':second,'phase':later,'relation':'later'}}
    assert proof['action']=='re_review_same_candidate_not_financial_answer'
    assert rules==originals


@pytest.mark.parametrize('mode',['precise','other_source','wrong_location','altered_source','material','two_sources',
                                 'earlier','overlapping','wrong_id','not_described','additional_evidence'])
def test_current_material_or_unproven_question_still_blocks(mode):
    cat,rules,q,owner,current,other=fixture()
    if mode=='precise':q['source']['quote']=rules[current]['quote']
    elif mode=='other_source':rules[other]['unit']='R99'
    elif mode=='wrong_location':rules[other]['source']={'file':'other.md','where':'第7行'}
    elif mode=='altered_source':cat.blocks['R17']['text']=rules[current]['quote']+'，不同的后续内容'
    elif mode=='material':q['decision_type']='material'
    elif mode=='two_sources':q['source']=[q['source'],{'id':'R88:1','quote':'真实额外规则'}]
    elif mode=='earlier':rules[other]['phase']='reference_mapping'
    elif mode=='overlapping':rules[current]['quote']=cat.blocks['R17']['text']
    elif mode=='wrong_id':q['source']['id']='R99:1'
    elif mode=='not_described':q.update(text='当前基数计算范围无法确认',identified='当前订单',missing='当前金额字段')
    elif mode=='additional_evidence':q['evidence']=[{'id':'R25','quote':'实际另一条证据'}]
    scope=clause_review_scope(cat,rules,{current:rules[current]},owner)
    assert overbroad_phase_question(cat,scope,q) is None


def previous_fixture():
    cat,rules,raw,owner,current,other=fixture()
    candidate={'metrics':{'base':{'rules':[current]}}}
    question={k:raw[k] for k in ('text','options','decision_type')}
    question.update(id='q-test',round=5,related=owner,answer=None,withdrawn='',
                    diagnosis={k:raw[k] for k in ('identified','missing','impact')},
                    evidence=verified_question_evidence(cat,raw['source']))
    task='adaptive/'+owner+'/group/a'
    request={'semantic_review_policy':VERSION,'thinking':True,'reasoning_effort':'high','model':'test-pro',
             'response_received':True,'response_id':'actual-id'}
    ev={'node':task+'/独立复核','status':'PASS','round':5,'request':request,'result':{'questions':[raw]},
        'review_base':candidate,'review_base_digest':fingerprint(candidate)}
    previous={'status':'NEEDS_CONFIRMATION','adaptive_rule_obligation_index':rules,'questions':[question],
              'task_owners':{task:owner},'events':[ev]}
    return cat,previous,question,ev


def test_exact_previous_independent_question_reopens_without_answer():
    cat,previous,q,ev=previous_fixture(); before=deepcopy(previous)
    proof=previous_phase_question(cat,previous,q)
    assert proof['candidate_digest']==ev['review_base_digest']
    assert proof['previous_response_id']=='actual-id' and proof['question_id']==q['id']
    assert previous==before and q['answer'] is None


@pytest.mark.parametrize('mode',['answered','withdrawn','simulated','wrong_round','bad_candidate','question_changed',
                                 'not_pending','bad_diagnosis','bad_evidence','bad_owner','no_actual_response'])
def test_no_reopening_unverified_history_or_real_user_decision(mode):
    cat,previous,q,ev=previous_fixture()
    if mode=='answered':q['answer']='财务已答复'
    elif mode=='withdrawn':q['withdrawn']='已撤回'
    elif mode=='simulated':ev['request']['simulated']=True
    elif mode=='wrong_round':ev['round']=4
    elif mode=='bad_candidate':ev['review_base']['metrics'].clear()
    elif mode=='question_changed':q=deepcopy(q);q['text']+='另一个新问题'
    elif mode=='not_pending':previous['status']='OK'
    elif mode=='bad_diagnosis':q['diagnosis']['missing']='另一实际材料'
    elif mode=='bad_evidence':q['evidence'][0]['quote']='不同的原文'
    elif mode=='bad_owner':previous['task_owners'].clear()
    elif mode=='no_actual_response':ev['request']['response_received']=False
    assert previous_phase_question(cat,previous,q) is None
