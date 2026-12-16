"""Acceptance of goal, trial, correction, review, approval and publication."""
from decimal import Decimal
import json

from openpyxl import Workbook,load_workbook
import pytest
from bonus_agent import case as cs,commission_revision as revision
from bonus_agent.agent import run_agent
from bonus_agent.llm import FakeLLM
from bonus_agent.scenarios.context import AgentScenario


def sources(tmp_path):
    f=tmp_path/'明细.xlsx'
    w=Workbook()
    for row in [['单号','计奖额','负责人'],['A',100,'甲'],['B',-30,'乙'],['C',20,'甲']]:
        w.active.append(row)
    w.save(f)
    rule=tmp_path/'口径.txt'
    rule.write_text('试制奖按每条明细的计奖额乘10%，包含冲减，按分汇总。',encoding='utf8')
    return [f,rule]


class Script:
    def __init__(self,mode='summary',question=False):
        self.mode=mode
        self.question=question
        self.calls=[]

    def chat(self,messages):
        request=json.loads(messages[-1]['content'])
        node=request['current_node']
        self.calls.append(node)
        return json.dumps(self.respond(node,request['input']),ensure_ascii=False)

    def respond(self,node,data):
        if node=='award/goal':
            return dict(mode=self.mode,outputs=['试制奖金'],reason='按口径核算',tables=['S1'],rules=['R1'])
        if node=='award/binding':
            return dict(main='S1',keys=['A'],bindings={'S1':{'header':1,'columns':{
                'A':['单号','text'],'B':['计奖额','number'],'C':['负责人','text']}}})
        if node=='award/formula':
            if self.question and not data['answers']:
                return {'questions':[dict(text='《口径》第1行说按分汇总，逐行金额应何时舍入？',decision_type='policy',
                    source=[{'id':'R1','quote':'按分汇总'}],identified='已明确最终汇总到分',missing='明细是否先舍入',
                    impact='影响总额尾数',example='例如两笔各0.005元，先舍入共0.02元，合并后为0.01元。',
                    options=['逐行先舍入','合并后舍入'])]}
            expr='S1.B * 0.1' if 'correct' in data else 'S1.B / 0'
            metrics={'award':dict(label='试制奖金',expr=expr,sources=['R1'])}
            result=dict(where='True',metrics=metrics,sources=['R1'],outputs=['award'],digits=2)
            if self.mode=='direct':
                result['person']='owner'
                metrics['owner']=dict(label='负责人',expr='S1.C',sources=['S1'])
            return result
        assert node in ('award/coverage','basis_review','settlement_review'),node
        verdict={'status':'PASS','reason':'已核对试制奖比例、冲减行、汇总粒度和金额。'}
        if node=='basis_review':verdict['checked_total']='9.00'
        return verdict


def launch(tmp_path,script):
    files=sources(tmp_path)
    out=tmp_path/'out'
    primary=FakeLLM(script.chat,name='example-flash')
    primary.checker_llm=FakeLLM(script.chat,name='example-checker')
    scenario=AgentScenario('other_bonus','',execution='adaptive',award_target='试制奖',award_scheme='其他奖·试制奖',planning='goal')
    def run(**kwargs):
        result=run_agent(primary,files,out,scenario=scenario,period='2027-01',max_steps=100,**kwargs)
        if result.error:
            print(result.error)
            cp=out/'commission_checkpoint.json'
            if cp.exists():print(json.loads(cp.read_text(encoding='utf8')).get('technical_traceback',''))
        return result
    return run,out


@pytest.mark.parametrize('mode',['summary','direct'])
def test_formal_goal_run(tmp_path,mode):
    script=Script(mode)
    run,out=launch(tmp_path,script)
    first=run()
    assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    assert script.calls.count('award/formula')==2
    assert not (out/'result.xlsx').exists()
    state=revision.state_of(cs.load_case(out))
    assert Decimal(state['basis_view']['pool'])==9
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    before=len(script.calls)
    final=run()
    assert final.status=='OK',final.error
    assert script.calls[before:]==['settlement_review']
    w=load_workbook(out/'result.xlsx',read_only=True)
    assert ('人员汇总' in w.sheetnames)==(mode=='direct')
    if mode=='direct':
        assert {r[1]:r[3] for r in list(w['人员汇总'].values)[1:]}=={'甲':12,'乙':-3}
    w.close()


def test_question_survives_resume(tmp_path):
    script=Script(question=True)
    run,out=launch(tmp_path,script)
    first=run()
    assert first.status=='NEEDS_CONFIRMATION',first.error
    question=first.pending[0]
    assert question['evidence'][0]['ok']
    second=run(answers=[{'id':question['id'],'answer':'合并后舍入'}])
    assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    assert not second.pending
    assert script.calls.count("award/goal")==script.calls.count("award/binding")==1


def test_reviewer_cannot_approve_an_unreconciled_total(tmp_path):
    class WrongReview(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='basis_review':result['checked_total']='90.00'
            return result
    script=WrongReview()
    run,out=launch(tmp_path,script)
    response=run()
    assert response.status=='FAILED'
    assert '独立审核给出的合计' in response.error
    assert not (out/'总额预核算.xlsx').exists()
    assert script.calls.count('basis_review')==3


def test_read_only_questions_in_web(tmp_path):
    import pytest
    pytest.importorskip('fastapi')
    from tests.test_web import TestClient,create_app,post,PW
    app=create_app(tmp_path/'data',lambda:None)
    store=app.state.store
    store.users.add('alice',PW,['editor','approver'],'虚构验收')
    c=TestClient(app)
    c.sids={}
    response=post(c,store,'/cases',{'name':'试制奖验证','period':'2027-01','scenario':'other_bonus','award_target':'试制奖'})
    cid=response.headers['location'].split('/')[-1].split('?')[0]
    run,out=launch(store.dir(cid),Script())
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    url=f'/cases/{cid}'
    page=c.get(url).text
    assert '确认本版本总额并生成汇总报表' in page
    assert '查金额和依据' in page
    assert '之后计算人员金额' not in page
    assert '生成汇总报表，本次不分配到个人' in page
    digest=cs.sha256(out/'case.json')
    data={'version':state['basis_digest'],'query':'总额是多少'}
    assert c.post(url+'/analysis',data=data).status_code==403
    assert post(c,store,url+'/analysis',dict(data,version='wrong')).status_code==409
    answer=post(c,store,url+'/analysis',data)
    assert answer.status_code==200 and '9.00' in answer.json()['answer']
    assert cs.sha256(out/'case.json')==digest


def test_unchanged_rejection_goes_to_repair_instead_of_repeating_coverage(tmp_path):
    class IncorrectTarget(Script):
        def respond(self,node,data):
            response=super().respond(node,data)
            if node=='award/goal':
                response['reason']='本轮说明 '+str(self.calls.count('award/goal'))
                if self.calls.count('award/goal')>=3:
                    self.mode='direct'
                    response['mode']='direct'
            if node=='award/coverage' and self.mode=='summary':
                return dict(status='REVISE',reason='需要按个人归属',redo='goal')
            return response
    script=IncorrectTarget()
    run,out=launch(tmp_path,script)
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    assert script.calls.count('award/coverage')==2
    assert script.calls.count('award/goal')==3
    state=revision.state_of(cs.load_case(out))
    assert state['adaptive_basis_contract']['parts']['goal']['mode']=='direct'


def test_employee_grouping_repairs_an_extra_batch_key(tmp_path):
    class SplitGroups(Script):
        def respond(self,node,data):
            response=super().respond(node,data)
            if node=='award/goal':
                response.update(grain='group',group_by=['负责人'])
            if node=='award/binding':
                response['keys']=['C'] if 'correct' in data else ['A','C']
            if node=='award/formula':
                response['metrics']['raw']=dict(label='批次原值',expr='S1.B*0.1',sources=['R1'])
                response['metrics']['award']['expr']='round(sum(raw),2)'
            return response
    script=SplitGroups('direct')
    run,out=launch(tmp_path,script)
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    state=revision.state_of(cs.load_case(out))
    basis=state['basis_view']
    assert len(basis['projects'])==2 and basis['checks']['population_rows']==3
    assert script.calls.count('award/binding')==2
    assert script.calls.count('award/goal')==1
    assert script.calls.count('award/formula')==1


def test_formula_corrects_a_false_lookup_limitation_without_rebinding(tmp_path):
    class UnsupportedLookup(Script):
        def respond(self, node, data):
            if node=='award/formula':
                if 'correct' not in data:
                    return dict(redo='binding',reason='没有拼接键，无法同时按两个条件匹配')
                assert 'lookup_tests' in data['correct']['counterexample']['identified']
            return super().respond(node, data)

    script=UnsupportedLookup()
    run,out=launch(tmp_path,script)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    assert script.calls.count('award/binding')==1
    assert script.calls.count('award/formula')==2


def test_verified_binding_failure_stops_with_reason_and_no_workbook(tmp_path):
    class MissingColumn(Script):
        def respond(self,node,data):
            if node=='award/formula':
                return dict(redo='binding',change='add',field='S1.B',reason='缺少计奖额')
            result=super().respond(node,data)
            if node=='award/binding':
                del result['bindings']['S1']['columns']['B']
            return result

    script=MissingColumn()
    run,out=launch(tmp_path,script)
    response=run()
    assert response.status=='FAILED'
    assert '缺少计奖额' in response.error and 'KeyError' not in response.error
    assert not (out/'总额预核算.xlsx').exists()
    state=revision.state_of(cs.load_case(out))
    assert not state.get('technical_traceback')
    assert state['adaptive_diagnostic']['details']['stage']=='binding'
    assert list(state['award_drafts'])==['binding']
    assert script.calls.count('award/binding')==script.calls.count('award/formula')==3
