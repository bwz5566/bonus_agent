from copy import deepcopy

import pytest

from bonus_agent.adaptive_questions import verified_question_evidence,decision_identity,same_business_decision,question_scope
from bonus_agent.commission_chain import canonical_business_question
from bonus_agent.commission_sources import Catalog,Sheet
from bonus_agent.extract_rules import Question


def test_question_requires_meaningful_effect_and_verified_source():
    with pytest.raises(ValueError,match='实际缺项或影响'):
        canonical_business_question({'text':'运费是否计入奖金？','identified':'订单的运费列','missing':'奖金是否包含运费'})
    cat=Catalog([]);cat.blocks['R1']={'file':'rule.md','where':'第2行','text':'按订单实际收入计奖。'}
    cat.sheets['S1']=Sheet('S1','data.xlsx','交易',[('订单','运费'),('X',30)])
    evidence=verified_question_evidence(cat,[{'id':'R1:1','quote':'按订单实际收入计奖'},
        {'sheet':'S1','row':2,'column':'B','value':30}, {'sheet':'S1','row':2,'column':'B','value':40},
        {'id':'R_fake','quote':'不在材料中'}])
    assert len(evidence)==2 and evidence[1]['file']=='data.xlsx/交易!B2'
    assert all(x['ok'] for x in evidence)


def test_business_decision_dedup_is_based_on_actual_source_scope_and_missing_item():
    e=[{'file':'rule.md / 第2行','quote':'按实际员工身份统计','ok':True}]
    q={'text':'两笔同名金额属于一个人吗？','identified':'两条同名记录','missing':'该两条同名记录是否属于同一员工身份','impact':'影响人员汇总','options':['同一人','不同人']}
    scope=question_scope({'rule.md':'hash'},'2027-01',[],'')
    d=decision_identity('roster',scope,q,e)
    existing=Question(text=q['text'],related='roster',options=q['options'],answer='同一人',evidence=e,diagnosis={'missing':q['missing']},decision_key=d,scope_fingerprint=scope)
    alternate={**q,'text':'请确认这两个姓名相同的记录是不是同一个员工？'}
    assert same_business_decision(existing,alternate,owner='roster',scope=scope,evidence=e)
    assert not same_business_decision(existing,alternate,owner='roster',scope='new-material',evidence=e)
    changed={**alternate,'missing':'该两条同名记录的分配比例分别为多少'}
    assert not same_business_decision(existing,changed,owner='roster',scope=scope,evidence=e)


def test_actual_scoped_answer_can_supply_new_parameter_source_but_not_another_batch():
    from bonus_agent.adaptive_questions import attach_question_authority
    from bonus_agent.adaptive_sources import read_literal
    from decimal import Decimal
    cat=Catalog([])
    q=Question(id='q-rate',text='本批实际折扣比例是多少？',related='hold_policy',answer='75%',decision_type='policy',decision_key='actual-decision',
        decision_owner='hold_policy',scope_fingerprint='batch-A',evidence=[{'file':'rules.md / 第2行','quote':'折扣需本批确认','ok':True}],answered_by='实际财务（测试）')
    assert attach_question_authority(cat,[q],'batch-B')==[]
    assert attach_question_authority(cat,[q],'batch-A')==['Rans_q-rate']
    value,where=read_literal(cat,{'block':'Rans_q-rate','quote':'75%','value':'75%'})
    assert value=='75%' and '本批实际财务答复' in where
    # Alternatives/prompt text are not magically authorized value sources.
    assert cat.blocks['Rans_q-rate']['text']=='75%'
    q.withdrawn='新版取代';other=Catalog([]);assert attach_question_authority(other,[q],'batch-A')==[]


def test_financial_answer_becomes_executable_source_in_formal_runner(tmp_path):
    import json
    from decimal import Decimal as D
    from types import SimpleNamespace
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.llm import FakeLLM
    from test_adaptive_commission_workflow import Contracts,_write_sources
    from test_adaptive_program import op,ref,param
    files=_write_sources(tmp_path/'materials');policy=next(x for x in files if x.suffix=='.md')
    missing='折扣系数由本批财务确认。'
    policy.write_text(policy.read_text('utf8').replace('奖金总额=净销售额×提成率×回款及时率系数','奖金总额=净销售额×提成率×回款及时率系数×折扣系数')+'\n'+missing,encoding='utf8')
    class AnswerContracts(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False
        def handle_units(self,data):
            r=super().handle_units(data)
            for uid,u in data['units'].items():
                if u['text']==missing or u['text'].startswith('折扣系数为'):
                    name='discount_missing' if u['text']==missing else 'discount_answer'
                    self.rules[name]=(uid+':1',uid,u['text'])
                    r['units'][uid]={'disposition':'operative','reason':'actual discount authority','clauses':[{'quote':u['text'],'meaning':name,'phase':'hold_policy','kind':'policy'}]}
            return r
        def needs_answer(self):
            return {'questions':[{'text':'本批折扣系数是多少？','identified':'原文要求财务确认折扣系数','missing':'本批折扣系数的真实数值','impact':'例如折扣75%时，未折扣100元变成75元；100%则仍为100元。','decision_type':'policy','options':['折扣系数为75%','折扣系数为100%'],'source':[{'id':self.rules['discount_missing'][1],'quote':missing}]}]}
        def reply(self,msg):
            p=json.loads(msg[-1]['content']);node=p['current_node']
            if node=='adaptive/coefficient_policy/group/collection' and 'discount_answer' not in self.rules:return self.needs_answer()
            r=super().reply(msg)
            if node=='adaptive/coefficient_policy/outline':
                r['groups'][0]['rules']+=[self.rid(k) for k in ('discount_missing','discount_answer') if k in self.rules]
                r['groups'][0]['metrics']['discount_factor']='本批折扣系数'
            if node=='adaptive/coefficient_policy/group/collection':
                rid,uid,quote=self.rules['discount_answer']
                r['parameters']['discount']={'source':{'block':uid,'quote':quote,'value':'75%'},'kind':'ratio','unit':'raw','rules':[rid,self.rid('discount_missing')]}
                r['metrics']['discount_factor']={'label':'本批折扣系数','expr':param('discount'),'type':'number','rules':[rid,self.rid('discount_missing')]}
            if node=='adaptive/hold_policy/group/amounts':
                r['metrics']['gross']['expr']=op('mul',ref('sales_net'),param('commission'),ref('collect_factor'),ref('discount_factor'))
                r['formula_bindings'][self.rid('gross')]['symbols']['折扣系数']=ref('discount_factor')
            return r
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='adaptive/coefficient_policy/group/collection' and 'discount_answer' not in self.rules:return json.dumps(self.needs_answer(),ensure_ascii=False)
            return super().reviewer(msg)
    c=AnswerContracts();scenario=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None)
    out=tmp_path/'out'
    def run(answers=None):
        llm=FakeLLM(c.primary,name='fixture-flash');llm.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
        return run_agent(llm,files,out,scenario=scenario,period='2027-01',answers=answers,max_steps=350)
    first=run();assert first.status=='NEEDS_CONFIRMATION',first.error
    q=first.pending[0];assert q['decision_type']=='policy' and q['evidence'][0]['ok']
    second=run([{'id':q['id'],'answer':'折扣系数为75%','answered_by':'虚构测试财务'}]);assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    state=rv.state_of(cs.load_case(out));assert D(state['basis_view']['pool'])==D('81.60')
    assert any(k.startswith('Rans_') for k in state['adaptive_rule_sources'])
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'虚构测试财务')
    final=run();assert final.status=='OK',final.error
def test_missing_entire_parameter_table_claim_is_contradicted_only_by_actual_table():
    from bonus_agent.adaptive_questions import contradicted_missing_parameter_table
    from bonus_agent.commission_sources import Catalog,ParameterTable
    c=Catalog([])
    c.tables={'T1':ParameterTable('T1','standards.pdf',1,1,'用工标准',[['用工性质','用工系数'],['全职','1.00'],['兼职','0.50']])}
    q={'text':'用工系数表未随材料提供，无法判断资格。','decision_type':'material','missing':'standards.pdf 中用工系数具体数值表'}
    proof=contradicted_missing_parameter_table(c,q)
    assert proof and proof['table']=='T1' and proof['file']=='standards.pdf' and proof['rows']==2
    assert not contradicted_missing_parameter_table(c,{**q,'text':'用工系数表缺少临时用工的费率。'})
    assert not contradicted_missing_parameter_table(c,{**q,'missing':'unavailable.pdf 中用工系数表'})
    assert not contradicted_missing_parameter_table(c,{**q,'decision_type':'policy'})


def test_finance_question_card_shows_actual_locations_conflict_and_example():
    from bonus_agent.web import render_business_question_details
    q={'text':'本期返工扣款按哪套规定？','decision_type':'policy','options':['按早期规则','按本期规则'],
       'evidence':[{'file':'规则甲.docx / 第4行','quote':'每次扣3元','ok':True},{'file':'规则乙.pdf / 第2页','quote':'每次扣5元','ok':True},{'file':'没有核对的文件','quote':'另一说法','ok':False}],
       'diagnosis':{'identified':'两份原件对同一扣款的数值不同。','missing':'哪份文件是本期生效版本？','impact':'影响每张记录的扣款。','example':'例如一次返工，按甲扣3元，按乙扣5元。'}}
    html=render_business_question_details(q)
    assert all(x in html for x in ('规则甲.docx / 第4行','规则乙.pdf / 第2页','每次扣3元','每次扣5元','系统已经识别到','现在还不能确定','举个例子','一次返工','不作为决定依据'))
    assert '运行下一轮' not in html and 'JSON' not in html
def test_internal_final_packet_question_is_not_a_business_decision():
    from bonus_agent.adaptive_questions import internal_review_packet_question
    question={'text':'本片没有 financial_revision.requests，请提供 required_evidence_ids 或确认可豁免 feedback_findings。',
        'diagnosis':{'missing':'本片缺少 financial_revision.requests 和 required_evidence_ids'},
        'options':['提供 financial_revision.requests','豁免 feedback_findings']}
    assert internal_review_packet_question(question,'basis_review')
    assert not internal_review_packet_question(question,'project_policy')
    genuine={**question,'text':'源材料A列和B列金额不同，financial_revision 中要使用哪个？',
             'diagnosis':{'missing':'确认实际订单金额使用A还是B'},'options':['按A列原值','按B列原值']}
    assert not internal_review_packet_question(genuine,'basis_review')
