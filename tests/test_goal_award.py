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


@pytest.mark.parametrize('mode',['direct','summary'])
def test_unique_output_labels_are_bound_once_and_still_reviewed(tmp_path,mode):
    class ByLabel(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/formula':
                result['metrics']['award']['expr']='S1.B * 0.1'
                result['outputs']=['试制奖金']
            if node=='basis_review':
                self.reviewed=data['formula']['outputs']
            return result
    script=ByLabel(mode)
    run,out=launch(tmp_path,script)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    assert script.reviewed==['award']
    assert all(script.calls.count(n)==1 for n in ['award/formula','award/coverage','basis_review'])
    state=revision.state_of(cs.load_case(out))
    assert state['award_steps']['formula']['result']['outputs']==['award']
    assert state['adaptive_basis_contract']['parts']['formula']['outputs']==['award']
    events=[e for e in state['events'] if e['node']=='award/formula/指标对应']
    assert len(events)==1 and events[0]['result']['mapping']=={'试制奖金':'award'}
    assert not [e for e in state['events'] if e['node'].endswith('/纠正')]


@pytest.mark.parametrize('group_component',[True,False])
def test_only_redundant_group_total_is_repaired_before_review(tmp_path,group_component):
    class Grouped(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/goal':
                result.update(grain='group',group_by=['负责人'])
            if node=='award/binding':
                result['keys']=['C']
            if node=='award/formula':
                metrics={}
                if group_component:
                    metrics['net']=dict(label='本组计奖额',expr='sum(S1.B)',sources=['R1'])
                metrics['component']=dict(label='计提金额',sources=['R1'],
                    expr='round(net * 0.1,2)' if group_component else 'S1.B * 0.1')
                metrics.update(result['metrics'])
                metrics['award']['expr']='sum(component)'
                result['metrics']=metrics
            if node=='basis_review':
                self.reviewed=data['formula']['metrics']['award']['expr']
            return result
    script=Grouped('direct')
    run,out=launch(tmp_path,script)
    rule='各负责人合计计奖额（含冲减）乘10%后到分' if group_component else '按每条计奖额（含冲减）乘10%后按负责人求和'
    (tmp_path/'口径.txt').write_text('试制奖按负责人分组。'+rule+'，各组合计为总额，确认后列出每人金额。',encoding='utf8')
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    assert script.calls==['award/goal','award/binding','award/formula','award/coverage','basis_review']
    state=revision.state_of(cs.load_case(out))
    expected='component' if group_component else 'sum(component)'
    assert state['adaptive_basis_contract']['parts']['formula']['metrics']['award']['expr']==script.reviewed==expected
    events=[e for e in state['events'] if e['node']=='award/formula/分组汇总']
    assert len(events)==int(group_component)
    if events:
        assert events[0]['result']['before']=='sum(component)' and events[0]['result']['after']=='component'
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    assert run().status=='OK'
    assert script.calls.count('award/formula')==script.calls.count('settlement_review')==1
    book=load_workbook(out/'result.xlsx',data_only=True,read_only=True)
    try:
        assert {r[0]:r[3] for r in list(book['人员汇总'].values)[1:]}=={'甲':12,'乙':-3}
        assert all(r[3]==0 for r in list(book['金额复算'].values)[1:])
    finally:
        book.close()


def test_group_columns_are_visible_in_review_preview_and_delivery(tmp_path):
    from bonus_agent.award_report import _verify_projection
    from bonus_agent.award_planner import replay_basis
    from bonus_agent.commission_sources import Catalog
    from bonus_core.engine.adaptive import ProgramError
    class Grouped(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/goal':
                result.update(grain='group',group_by=['S1.A','S1.C'])
            if node=='award/binding':
                result['keys']=['负责人','单号']
            if node=='award/formula':
                result['metrics']['award']['expr']='round(sum(S1.B)*0.1,2)'
            if node in ('award/coverage','basis_review','settlement_review'):
                reviewed[node]=data['actual_delivery']['details']
            return result
    reviewed={}
    script=Grouped('direct')
    run,out=launch(tmp_path,script)
    (tmp_path/'口径.txt').write_text('试制奖按单号及负责人分组，计奖额含冲减。各组合计乘10%后到分，确认后给出每人合计。',encoding='utf8')
    path=tmp_path/'明细.xlsx'
    book=load_workbook(path)
    book.active['C2'],book.active['C3'],book.active['C4']='001','01','001'
    book.active.append(['C',0,'001'])
    book.active.append(['D',0,'01'])
    book.save(path)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    assert state['adaptive_basis_contract']['parts']['binding']['keys']==['C','A']
    assert script.calls.count('award/binding')==1
    assert [e['result']['original'] for e in state['events']
            if e['node']=='award/binding/分组列名']==[['负责人','单号']]
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    assert run().status=='OK'
    assert set(reviewed)=={'award/coverage','basis_review','settlement_review'}
    for filename in ('总额预核算.xlsx','result.xlsx'):
        w=load_workbook(out/filename,read_only=True,data_only=True)
        try:
            header,*rows=list(w['计算明细'].values)
            assert all(h==list(header) for h in reviewed.values())
            assert header[2:4]==('负责人 (S1.C)','单号 (S1.A)')
            assert len(rows)==4 and {(r[2],r[3]):r[-1] for r in rows}=={
                ('001','A'):10,('001','C'):2,('01','B'):-3,('01','D'):0}
            if filename=='总额预核算.xlsx':
                # A changed group must be rejected even when every amount matches.
                catalog=Catalog.for_saved_contract([tmp_path/name for name in state['source_order']],state)
                basis=replay_basis(catalog,state['adaptive_basis_contract'],state['period'])[1]
                data={'计算明细':[list(header),*[list(r) for r in rows]]}
                parts=state['adaptive_basis_contract']['parts']
                _verify_projection(data,basis,None,parts=parts)
                data['计算明细'][1][2]='001' if rows[0][2]=='01' else '01'
                with pytest.raises(ProgramError,match='分组'):
                    _verify_projection(data,basis,None,parts=parts)
            if '人员汇总' in w.sheetnames:
                assert {r[0]:r[3] for r in list(w['人员汇总'].values)[1:]}=={'001':12,'01':-3}
        finally:
            w.close()
    assert script.calls.count('award/goal')==1


def test_output_labels_require_a_complete_unambiguous_match():
    from bonus_agent.award_planner import _output_keys
    metrics={'a':{'label':'甲包'},'b':{'label':'乙包'},'pool':{'label':'基数'}}
    candidate=dict(outputs=['乙包','甲包'],metrics=metrics)
    assert _output_keys(candidate,['甲包','乙包'])==['b','a']
    assert candidate['outputs']==['乙包','甲包']
    for changes in [
        {'outputs':['a','b']},{'outputs':['甲包','甲包']},{'outputs':['甲包','基数']},
        {'outputs':['甲包','乙包 ']},{'outputs':['甲包']},{'outputs':['乙包','a']},
        {'outputs':[['甲包'],'乙包']},{'outputs':None},{'person':'a'},
        {'metrics':{**metrics,'extra':{'label':'甲包'}}},
        {'metrics':{**metrics,'甲包':{'label':'别的费用'}}},
        {'metrics':{**metrics,'a':None}},{'metrics':None},
    ]:
        assert _output_keys({**candidate,**changes},['甲包','乙包']) is None


def test_award_preview_covers_its_own_formula_renderer(monkeypatch):
    from bonus_agent import adaptive_export,commission_report,award_planner
    state={'adaptive_basis_contract':{'native':award_planner.VERSION}}
    monkeypatch.setattr(commission_report,'adaptive_report_profile',lambda *,award=False: award)
    assert adaptive_export._formula_profile(state) is True
    assert adaptive_export._formula_profile({}) is False


def test_award_excel_limits_count_literal_and_nested_boundaries():
    from bonus_agent.award_report import _check_limits, _NotExcel
    _check_limits('EXACT("'+','*255+'","A""B")')
    for expr in ('"'+ '额'*256 +'"','IF('*65+'1'+',0,1)'*65,'MIN('+','.join(['1']*256)+')'):
        with pytest.raises(_NotExcel):
            _check_limits(expr)


def test_award_financial_formulas_follow_exact_rows_and_keep_the_approved_snapshot(tmp_path):
    run,out=launch(tmp_path,Script('direct'))
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    def check(filename,final):
        path=out/filename
        book=load_workbook(path,read_only=True)
        values=load_workbook(path,read_only=True,data_only=True)
        try:
            assert {'金额复算','指标复算','复算取数'} <= set(book.sheetnames)
            assert ('归属复算' in book.sheetnames)==final
            assert ('人员汇总' in book.sheetnames)==final
            rows=list(book['指标复算'].values)
            assert all("'复算取数'!" in r[1] and '*0.1' in r[1] for r in rows[1:])
            assert [r[1] for r in list(values['指标复算'].values)[1:]]==[10,-3,2]
            assert all(r[2].startswith('=ROUND(') for r in list(book['金额复算'].values)[1:])
            summary=list(values['金额复算'].values)[1:]
            assert [(r[1],r[2],r[3]) for r in summary[:2]]==[(9,9,0),(9,9,0)]
            assert all(r[1]==r[2] and r[3]==0 for r in summary)
            if final:
                assert sorted(r[2] for r in summary[2:])==[-3,12]
                assert all("'指标复算'!" in r[3] and "'逐笔归属'!" in r[3]
                           for r in list(book['归属复算'].values)[1:])
            else:
                assert len(summary)==2
        finally:
            book.close()
            values.close()
    check('总额预核算.xlsx',False)
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    assert run().status=='OK'
    check('result.xlsx',True)
    proof=revision.state_of(cs.load_case(out))['adaptive_report_validation']['readback']
    assert proof['verified_formulas']>=17 and proof['frozen_metrics']==0


@pytest.mark.parametrize('evidence',[None,[],['R2']])
def test_direct_rounding_does_not_inherit_filter_evidence(tmp_path,evidence):
    class Separate(Script):
        def respond(self,node,data):
            answer=super().respond(node,data)
            if node=='award/goal':
                answer['rules']=['R1','R2']
            if node=='award/formula':
                answer.update(where="S1.A != 'X'",sources=['S1','R1'])
                answer['metrics']['award']['expr']='S1.B * 0.1'
                if evidence is not None:answer['rounding_sources']=evidence
            if node=='basis_review':self.proposed=data['actual_delivery']
            if node=='settlement_review':self.actual=data['result']['rounding']
            return answer

    script=Separate('direct')
    run,out=launch(tmp_path,script)
    last='按人合计后四舍五入到分。' if evidence else '直接归属负责人。'
    (tmp_path/'口径.txt').write_text('剔除单号X，每条计奖额乘10%，包含冲减。\n'+last,encoding='utf8')
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    result=run()
    assert result.status=='OK',result.error
    assert script.actual==dict(when='after_sum',digits=2,rules=evidence or [])
    assert script.proposed['after_confirmation']['人员汇总']['rounding']==script.actual
    for filename in ('总额预核算.xlsx','result.xlsx'):
        book=load_workbook(out/filename,read_only=True,data_only=True)
        try:
            rows={row[0]:row for row in book['规则和公式'].values}
            assert rows['where'][-1]=='S1, R1'
            assert rows['rounding'][-1]==('R2' if evidence else '未单列原文依据')
        finally:book.close()


@pytest.mark.parametrize('wrong',[['S1'],['R404'],'R1',['R1','R1']])
def test_invented_or_data_only_rounding_evidence_returns_to_formula(tmp_path,wrong):
    class Repair(Script):
        def respond(self,node,data):
            answer=super().respond(node,data)
            if node=='award/formula':
                answer['metrics']['award']['expr']='S1.B * 0.1'
                answer['rounding_sources']=['R1'] if 'correct' in data else wrong
            return answer
    script=Repair('direct')
    run,out=launch(tmp_path,script)
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    assert script.calls.count('award/formula')==2
    assert script.calls.count('award/binding')==script.calls.count('basis_review')==1


@pytest.mark.parametrize('review',['basis_review','settlement_review'])
def test_review_needs_a_physical_change_before_discarding_columns(tmp_path,review):
    class Review(Script):
        def respond(self,node,data):
            answer=super().respond(node,data)
            if node=='award/formula':
                answer['metrics']['award']['expr']='S1.B * 0.1'
                answer['rounding_sources']=['R1']
            if node==review:
                if self.calls.count(node)==1:
                    return dict(status='REVISE',redo='binding',reason='需要核对汇总舍入依据。')
                self.feedback=data.get('invalid_previous_response',{})
            return answer
    script=Review('direct')
    run,out=launch(tmp_path,script)
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    result=run()
    assert result.status=='OK',result.error
    assert script.calls.count('award/formula')==script.calls.count('award/binding')==1
    assert script.calls.count(review)==2 and script.feedback.get('redo')=='binding'


def test_direct_half_cent_recovers_export_with_same_people_and_approval(tmp_path,monkeypatch):
    from bonus_agent import award_report

    class HalfCent(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='basis_review':result['checked_total']='9.01'
            if node=='settlement_review':self.proof=data.get('reconciliation')
            return result

    script=HalfCent('direct')
    run,out=launch(tmp_path,script)
    source=tmp_path/'明细.xlsx'
    book=load_workbook(source)
    book.active['B4']=20.05
    book.save(source)
    book.close()
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    assert Decimal(state['basis_view']['pool'])==Decimal('9.01')
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    original=award_report.tables
    def damaged(*args):
        for name,rows,digits in original(*args):
            if name=='核算汇总':rows=[r for r in rows if r[0]!='未转加尾差']
            yield name,rows,digits
    with monkeypatch.context() as bad:
        bad.setattr(award_report,'tables',damaged)
        error=run()
        assert error.status=='FAILED' and '未转加尾差' in error.error
        assert not (out/'result.xlsx').exists()
    calls=len(script.calls)
    assert run().status=='OK'
    assert script.calls.count('settlement_review')==1 and len(script.calls)==calls
    assert script.proof['checked_objects']==3
    assert script.proof['checked_recipients']==2
    assert len(cs.load_case(out)['total_confirmations'])==1
    engine=json.loads((out/'engine_results.json').read_bytes())['其他奖·试制奖']['R0']
    assert Decimal(engine['pool_exact'])==Decimal('9.005')
    assert Decimal(engine['pool'])==Decimal(engine['rounding'][0]['total'])==Decimal('9.01')
    assert Decimal(engine['rounding'][0]['residual'])==0
    w=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        summary=dict(w['核算汇总'].values)
        assert summary['奖金合计']==summary['个人归属合计']==9.01
        assert summary['未转加尾差']==0
        assert [row[-1].split('!')[-1] for row in list(w['逐笔归属'].values)[1:]]==['2','3','4']
        assert [(r[0],r[3]) for r in list(w['人员汇总'].values)[1:]]==[('乙',-3),('甲',12.01)]
    finally:w.close()


@pytest.mark.parametrize('issue',['swapped','source','drop_row','tail','precision','allocated','pending','wrong_total','rounding_evidence'])
def test_direct_prevents_balanced_wrong_recipients_before_paid_review(tmp_path,monkeypatch,issue):
    from bonus_agent import award_report
    original=award_report.settle
    def altered(program,basis,formula,overrides):
        data=original(program,basis,formula,overrides)
        if issue=='swapped':
            for row in data['rows']+data['people']:
                row['name']='乙' if row['name']=='甲' else '甲'
                row['person_id' if 'person_id' in row else 'id']=row['name']
        if issue=='source':data['rows'][0]['source']='其他文件.xlsx/表!7'
        if issue=='rounding_evidence':data['rounding']['rules']=['S1']
        if issue=='drop_row':data['rows'].pop()
        if issue=='tail':data['residual']+=Decimal('.01')
        if issue=='precision':data['people'][0]['raw']+=Decimal('.00001')
        if issue=='allocated':data['allocated']+=Decimal('.01')
        if issue=='pending':data['pending']+=Decimal('.01')
        if issue=='wrong_total':basis['totals']['奖金合计']=Decimal('9.01')
        return data
    script=Script('direct')
    run,out=launch(tmp_path,script)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    before=len(script.calls)
    monkeypatch.setattr(award_report,'settle',altered)
    result=run()
    assert result.status=='FAILED' and not (out/'result.xlsx').exists()
    assert not script.calls[before:]
    assert '核对' in result.error or '核验' in result.error


@pytest.mark.parametrize('change',['formula','cache'])
def test_changed_award_formula_or_cache_prevents_publication(tmp_path,monkeypatch,change):
    import xlsxwriter
    original=xlsxwriter.worksheet.Worksheet.write_formula
    faults=[]
    def changed(self,row,col,formula,cell_format=None,value=0):
        if self.name=='指标复算' and row==1 and col==1:
            faults.append(formula)
            if change=='formula':formula='=1+9'
            else:value+=1
        return original(self,row,col,formula,cell_format,value)
    monkeypatch.setattr(xlsxwriter.worksheet.Worksheet,'write_formula',changed)
    run,out=launch(tmp_path,Script())
    result=run()
    assert faults and result.status!='AWAITING_TOTAL_CONFIRMATION'
    assert not (out/'总额预核算.xlsx').exists() and not (out/'result.xlsx').exists()



def test_award_formulas_preserve_precision_dates_identities_and_group_sums(tmp_path):
    from datetime import date
    from pathlib import Path
    from bonus_agent.award_report import workbook
    from bonus_agent.award_sources import Evidence
    from bonus_agent.award_planner import replay_basis
    from bonus_agent.commission_sources import Catalog

    class Design(Script):
        def respond(self,node,data):
            if node=='award/binding':
                return dict(main='S1',keys=['A'],bindings={'S1':{'header':1,'columns':{
                    'A':['单号','text'],'B':['计奖额','number'],'C':['负责人','text'],
                    'D':['首发','date'],'E':['到达','date']}}})
            if node=='award/formula':
                exprs={'base':'S1.B/3','grouped':'sum_by(S1.B,C=S1.C)',
                       'days':'days_between(S1.D,S1.E)',
                       'award':'round(IF(days>1 and grouped>0,base * 0.1,0),2)'}
                return dict(where='True',metrics={k:dict(label='试制奖金' if k=='award' else k,
                            expr=expr,sources=['R1','S1']) for k,expr in exprs.items()},
                            sources=['R1','S1'],outputs=['award'],digits=2)
            result=super().respond(node,data)
            if node=='basis_review':result['checked_total']='4.00'
            return result

    run,out=launch(tmp_path,Design())
    path=tmp_path/'明细.xlsx'
    w=Workbook()
    w.active.append(['单号','计奖额','负责人','首发','到达'])
    for idx,amount,name in [('a',100,'001'),('b',-30,'002'),('c',20,'001')]:
        w.active.append([idx,amount,name,date(2026,1,1),date(2026,1,3)])
    w.save(path)
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    case=cs.load_case(out)
    state=revision.state_of(case)
    inputs=[Path(f['path']) for f in case['rounds'][-1]['source_inputs']]
    cat=Catalog.for_saved_contract(inputs,state)
    program,basis,*_=replay_basis(cat,state['adaptive_basis_contract'],state['period'])
    trial=tmp_path/'check.xlsx'
    proof=workbook(trial,Evidence(cat,state),state,basis,None,program=program)
    assert proof['expanded_at_rounding']==2 and proof['verified_query_aggregates']>=2
    check=load_workbook(trial,read_only=True)
    actual=load_workbook(trial,read_only=True,data_only=True)
    try:
        rows=list(check['指标复算'].values)
        idx=next(i for i,h in enumerate(rows[0]) if '(award)' in h)
        assert '/3' in rows[1][idx] and rows[1][idx].startswith('=')
        assert any(str(x[3]).startswith('=SUM(') for x in check['复算取数'].values)
        assert [r[idx] for r in list(actual['指标复算'].values)[1:]]==[3.33,0,0.67]
        assert list(actual['金额复算'].values)[-1][1:4]==(4,4,0)
    finally:
        check.close()
        actual.close()


def test_award_native_excel_recalculates_to_each_recipient_without_moving_approval(tmp_path):
    """Only a new synthetic local workbook, read-only, never a user's Excel session."""
    import os
    if os.environ.get('BONUS_TEST_EXCEL')!='1':
        pytest.skip('Set BONUS_TEST_EXCEL=1 on Windows to enable desktop Excel')
    import win32com.client
    run,out=launch(tmp_path,Script('direct'))
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    assert run().status=='OK'
    path=out/'result.xlsx'
    digest=cs.sha256(path)
    app=win32com.client.DispatchEx('Excel.Application')
    try:
        app.Visible=False
        app.AutomationSecurity=3
        app.DisplayAlerts=False
        app.EnableEvents=False
        assert app.Workbooks.Count==0
        w=app.Workbooks.Open(str(path.resolve()),UpdateLinks=0,ReadOnly=True,AddToMru=False)
        try:
            assert w.ReadOnly and not w.LinkSources(1) and not w.Connections.Count
            app.CalculateFullRebuild()
            assert app.CalculationState==0
            sheet=w.Worksheets('金额复算')
            before=sheet.Range('A2:D5').Value2
            assert [v[1:] for v in before[:2]]==[(9,9,0),(9,9,0)]
            assert sorted(v[2] for v in before[2:])==[-3,12]
            source=w.Worksheets('复算取数')
            cells=[i for i,r in enumerate(source.UsedRange.Value2,1) if r[2].endswith('!B2')]
            assert len(cells)==1
            source.Cells(cells[0],4).Value2=150.05
            app.CalculateFullRebuild()
            after=sheet.Range('A2:D5').Value2
            assert all(v[1:]==(9,14.01,5.01) for v in after[:2])
            assert sorted(v[1:] for v in after[2:])==[(-3,-3,0),(12,17.01,5.01)]
            assert sorted(v[3] for v in w.Worksheets('人员汇总').UsedRange.Value2[1:])==[-3,12]
        finally:
            w.Close(SaveChanges=False)
    finally:
        app.Quit()
    assert cs.sha256(path)==digest


def test_stop_does_not_mark_a_rule_as_failed_or_consume_a_repair(tmp_path):
    script=Script("direct")
    run,out=launch(tmp_path,script)
    stopped=run(should_stop=lambda: True)
    assert stopped.status=="STOPPED" and not stopped.failure_context
    assert not stopped.results and not script.calls and not (out/"result.xlsx").exists()
    state=revision.state_of(cs.load_case(out))
    assert not state.get("adaptive_diagnostic") and state["events"][-1]["status"]=="STOPPED"
    assert state["events"][-1]["result"]["reason"]=="user_request"
    assert not (out/"总额预核算.xlsx").exists()
    assert run().status=="AWAITING_TOTAL_CONFIRMATION"


def test_direct_review_reconciles_zero_and_negative_recipients(tmp_path):
    reviewed={}
    class Capture(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/formula':
                result['metrics']['award']['expr']='S1.B * 0.1'
            if node in ('award/coverage','basis_review','settlement_review'):
                reviewed[node]=data['actual_delivery']['after_confirmation']['人员汇总']
            return result

    script=Capture('direct')
    run,out=launch(tmp_path,script)
    book=load_workbook(tmp_path/'明细.xlsx')
    for row in [('D',0,'01'),('E',70,'1'),('F',-70,'1'),('G',0.03,'001')]:
        book.active.append(row)
    book.save(tmp_path/'明细.xlsx')
    book.close()
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    before=reviewed['award/coverage']
    assert before==reviewed['basis_review']
    assert '前导零' in before['method'] and '零金额' in before['method']
    assert before['source_population']==dict(objects=7,distinct_ids=5,zero_objects=1,only_zero_ids=1)
    assert 'verified_people' not in before and 'settlement_review' not in reviewed
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    assert run().status=='OK'
    after=reviewed['settlement_review']
    assert after['source_population']==before['source_population']
    assert after['verified_people']==dict(count=5,zero=3,negative=1)
    book=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        assert {r[0]:r[3] for r in list(book['人员汇总'].values)[1:]}=={'甲':12,'乙':-3,'01':0,'1':0,'001':0}
    finally:book.close()


@pytest.mark.parametrize('change',[False,True])
def test_direct_review_requires_an_actionable_goal_change(tmp_path,change):
    class Scope(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/formula':
                result['metrics']['award']['expr']='S1.B * 0.1'
            if node=='award/goal' and self.calls.count(node)>1:
                result['mode']=self.mode='summary'
            if node=='award/coverage' and self.calls.count(node)==1:
                if change:
                    return dict(status='REVISE',redo='goal',goal_field='mode',reason='本次只要求奖金合计。')
                return dict(status='REVISE',redo='goal',reason='不能确定是否保留零金额人员。')
            if node=='award/coverage' and not change:
                assert 'goal_field' in data['please_correct']['identified']
                assert data['invalid_previous_response']['redo']=='goal'
                assert data['actual_delivery']['after_confirmation']['人员汇总']['source_population']['distinct_ids']==2
            return result
    script=Scope('direct')
    run,out=launch(tmp_path,script)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    assert script.calls.count('award/coverage')==2
    assert script.calls.count('award/goal')==(2 if change else 1)
    state=revision.state_of(cs.load_case(out))
    assert state['adaptive_basis_contract']['parts']['goal']['mode']==('summary' if change else 'direct')


def test_review_separates_bound_rows_from_previews_and_group_count(tmp_path):
    class Capture(Script):
        def chat(self,messages):
            obj=json.loads(messages[-1]['content'])
            if obj['current_node']=='award/formula':
                self.formula_prompt=messages[0]['content']
            if obj['current_node']=='basis_review':
                self.packet=obj['input']
                self.review_prompt=messages[0]['content']
            return super().chat(messages)

        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/goal':
                result.update(grain='group',group_by=['负责人'])
            if node=='award/binding':
                result['keys']=['C']
            if node=='award/formula':
                result['where']='S1.B != 0'
                result['metrics']['award']['expr']='sum(S1.B) * 0.1'
            return result

    script=Capture('direct')
    run,_=launch(tmp_path,script)
    path=tmp_path/'明细.xlsx'
    book=load_workbook(path)
    for row in [('D',0,'乙'),('E',70,'丙'),('F',-70,'丙')]:
        book.active.append(row)
    book.save(path)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    packet=script.packet
    assert '程序自动把各组相加' in script.formula_prompt
    assert 'formula.digits 仅指定汇总精度' in script.review_prompt
    assert 'selected' not in packet
    source=packet['main_input']
    assert source['complete'] and len(source['rows'])==source['count']==6
    assert source['rows'][-1][source['columns'].index('A')]=='F'
    assert packet['population']==dict(input_rows=6,included_rows=5,excluded_rows=1,
                                       objects=3,shown_objects=3,all_objects_shown=True)
    delivery=packet['actual_delivery']
    assert delivery['after_confirmation']['人员汇总']['group_by']=='owner'
    assert delivery['after_confirmation']['人员汇总']['expression']=='S1.C'
    assert '未转加尾差' in delivery['after_confirmation']['核算汇总']['rows']
    assert '不分摊' in delivery['after_confirmation']['核算汇总']['reconciliation']
    assert '待分配' not in delivery['after_confirmation']['核算汇总']['rows']
    assert '不执行付款' in delivery['execution']
    assert delivery['details'][-1]=='本行合计'
    assert 'in_period(S1.B)' not in script.formula_prompt
    assert '"person":"owner"' in script.formula_prompt


@pytest.mark.parametrize('physical',[False,True])
def test_coverage_checks_the_real_post_approval_report_before_discarding_a_mapping(tmp_path,physical):
    class Review(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/binding' and self.calls.count(node)>1:
                result['bindings']['S1']['columns']['D']=['验收状态','text']
            if node=='award/formula':
                result['metrics']['award']['expr']='S1.B * 0.1'
                if 'D' in data['binding']['bindings']['S1']['columns']:
                    result['where']="S1.D == '通过'"
            if node=='award/coverage':
                if self.calls.count(node)==1:
                    if physical:return dict(status='REVISE',redo='binding',change='add',field='S1.D',reason='欠缺验收状态。')
                    return dict(status='REVISE',redo='binding',reason='没有看到尾差行。')
                self.last_coverage=data
            return result

    script=Review('direct')
    run,out=launch(tmp_path,script)
    path=tmp_path/'明细.xlsx'
    w=load_workbook(path)
    for i,value in enumerate(['验收状态','通过','通过','通过'],1):w.active.cell(i,4,value)
    w.save(path)
    w.close()
    (tmp_path/'口径.txt').write_text('验收通过的每笔按计奖额乘10%，按人汇总到分。总额和个人汇总之间的尾差单列，不分摊。',encoding='utf8')
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    assert script.calls.count('award/binding')==(2 if physical else 1)
    assert script.calls.count('award/coverage')==2
    packet=script.last_coverage
    if not physical:
        assert packet['invalid_previous_response']['redo']=='binding'
        assert '原表' in packet['please_correct']['identified']
    declared=packet['actual_delivery']
    assert declared['workbook_totals']==['试制奖金','奖金合计']
    after=declared['after_confirmation']['核算汇总']
    assert '未转加尾差' in after['rows'] and '不分摊' in after['reconciliation']
    assert '待分配' not in after['rows'] and '待分配' not in after['reconciliation']
    before=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(before),'虚构验收')
    assert run().status=='OK'
    book=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        actual=dict(book['核算汇总'].values)
        assert '待分配' not in actual
        assert all(label in actual for label in [*after['rows'],declared['component_reconciliation']])
        assert actual['奖金合计']==sum(actual[label] for label in after['rows'])
    finally:book.close()


def test_large_review_contains_source_for_every_single_row_example(tmp_path):
    class Capture(Script):
        def respond(self,node,data):
            if node=='basis_review':
                self.packet=data
            if node=='award/formula':
                self.formula_preview=data['main_input']
            return super().respond(node,data)

    script=Capture('direct')
    run,_=launch(tmp_path,script)
    f=tmp_path/'明细.xlsx'
    book=load_workbook(f)
    for n in range(5,123):
        book.active.append([f'D{n}',{31:-1000,59:1000}.get(n,0),'甲'])
    book.save(f)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    packet=script.packet
    assert packet['population']['objects']==121 and not packet['population']['all_objects_shown']
    assert not {31,59}.intersection(int(row[0]) for row in script.formula_preview['rows'])
    source=packet['main_input']
    assert source['complete'] is False
    assert source['groups'].keys()==packet['trial']['examples'].keys()
    shown={int(r[0]): r[source['columns'].index('A')] for r in source['rows']}
    assert {31,59} <= shown.keys()
    for key,group in source['groups'].items():
        assert group['complete'] and group['count']==1
        assert [shown[int(group['shown_rows'][0])]]==json.loads(key)


def test_goal_workbook_header_units_reach_the_formula_review_and_export(tmp_path):
    class HeaderSource(Script):
        def respond(self,node,data):
            if node=='award/binding':
                answer=super().respond(node,data)
                answer['bindings']['S1']['columns']['B'][0]='计奖额（万元）'
                return answer
            if node=='award/formula':
                assert data['binding']['bindings']['S1']['columns']['B']==['计奖额（万元）','number','wan']
                result=super().respond(node,data)
                if 'correct' not in data:
                    result['metrics']['award']['expr']='sum(S1.B)*10000*0.1'
                else:
                    issue=data['correct']['counterexample']
                    assert issue['details']['failure_code']=='possible_double_scale'
                    assert issue['details']['binding']=='S1.B' and 'B2' in issue['location']
                self.unit=data['normalized_units']['S1.B']
                assert self.unit['raw']=='0.01' and Decimal(self.unit['normalized'])==100
                return result
            if node=='basis_review':
                assert data['normalized_units']['S1.B']==self.unit
                assert '10000' not in data['formula']['metrics']['award']['expr']
            return super().respond(node,data)

    script=HeaderSource()
    run,out=launch(tmp_path,script)
    path=next(tmp_path.glob("*.xlsx"))
    wb=load_workbook(path)
    wb.active["B1"]="计奖额（万元）"
    wb.active["B2"]=.01
    wb.active["B3"]=-.003
    wb.active["B4"]="20元"
    wb.save(path)
    wb.close()
    first=run()
    assert first.status=="AWAITING_TOTAL_CONFIRMATION", first.error
    state=revision.state_of(cs.load_case(out))
    assert Decimal(state['basis_view']['pool'])==9 and script.calls.count("award/binding")==1
    assert script.calls.count('award/formula')==2 and script.calls.count('basis_review')==1
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    final=run()
    assert final.status=="OK" and (out/"result.xlsx").is_file()


@pytest.mark.parametrize('encoding',['number','percent','percent_points'])
def test_extra_rate_requires_independent_review_of_the_actual_rule_and_replays(tmp_path,encoding):
    rule='试制奖以计奖额乘个人份额，再按独立费率1%计奖，包含冲减，按分汇总。'
    class ExtraRate(Script):
        def respond(self,node,data):
            if node=='award/binding':
                answer=super().respond(node,data)
                answer['bindings']['S1']['columns']['D']=['个人份额',encoding]
                return answer
            if node in ('award/formula','basis_review'):
                unit=data['normalized_units']['S1.D']
                assert unit['raw']==('25' if encoding=='percent_points' else '25%')
                assert Decimal(unit['normalized'])==Decimal('0.25')
            if node=='award/formula':
                answer=super().respond(node,data)
                answer['metrics']['award']['expr']='S1.B*S1.D*0.01'
                return answer
            verdict=super().respond(node,data)
            if node=='basis_review':
                assert data['rate_checks']['r1']['binding']=='S1.D'
                n=self.calls.count(node)
                if n>1:
                    verdict['checked_rates']={'r1':{'source':'R1','quote':'另按1%计算' if n==2 else '再按独立费率1%计奖'}}
            return verdict
    script=ExtraRate()
    run,out=launch(tmp_path,script)
    (tmp_path/'口径.txt').write_text(rule,encoding='utf8')
    path=tmp_path/'明细.xlsx'
    workbook=load_workbook(path)
    sh=workbook.active
    sh['D1']='个人份额'
    for n in range(2,5):
        sh[f'B{n}']=sh[f'B{n}'].value*40
        sh[f'D{n}']=25 if encoding=='percent_points' else '25%'
    workbook.save(path)
    workbook.close()
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    state=revision.state_of(cs.load_case(out))
    assert script.calls.count('basis_review')==3 and script.calls.count('award/formula')==1
    assert state['receipts']['basis_review']['checked_rates']['r1']['quote']=='再按独立费率1%计奖'
    assert Decimal(state['basis_view']['pool'])==9
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    assert run().status=='OK' and script.calls.count('basis_review')==3


@pytest.mark.parametrize('both,extra',[(False,False),(True,False),(False,True)])
def test_dependent_awards_need_positive_source_evidence_before_adding_both(tmp_path,both,extra):
    payable='基本奖和增量奖分别计入应发，两项相加'
    text='按计奖额的10%计算基本奖，按基本奖的20%计算增量奖。'
    text+=payable if both else '基本奖仅单列展示，最终只计增量奖'
    if extra:
        text+='\n本期只出汇总和明细，保留未发放的基本奖作为计算依据。'
    class Dependent(Script):
        def respond(self,node,data):
            if node=='award/goal':
                g=super().respond(node,data)
                g['outputs']=['基本奖','增量奖']
                if 'correct' in data:
                    assert not both and '基本奖' in str(data['correct'])
                    g['outputs']=['增量奖']
                    if extra:g['rules'].append('R2')
                return g
            if node=='award/formula':
                if self.calls.count(node)>1:
                    assert extra
                    repair=data['correct']
                    assert repair['previous']['outputs']==['base','award']
                    assert repair['previous']['metrics']['award']['expr']=='round(base*.2,2)'
                    assert repair['counterexample']['added_rules']==['R2']
                    assert repair['counterexample']['removed']==['基本奖']
                    assert repair['evidence'] and repair['attempt']>=1
                result=super().respond(node,data)
                result['metrics']={'base':dict(label='基本奖',expr='S1.B*.1',sources=['R1']),
                                   'award':dict(label='增量奖',expr='round(base*.2,2)',sources=['R1'])}
                if len(data['goal']['outputs'])==2:
                    result['outputs']=['base','award']
                return result
            verdict=super().respond(node,data)
            if node=='award/coverage' and self.calls.count(node)==1:
                risk=data['addition_checks']['a1']
                assert risk['base']=='基本奖' and risk['derived']=='增量奖'
                assert Decimal(str(risk['base_amount']))==9 and Decimal(str(risk['current_total']))==Decimal('10.8')
                if both:
                    verdict['checked_additions']={'a1':dict(source='R1',quote=payable,decision='both_payable')}
            if node=='basis_review':
                assert len(data['formula']['outputs'])==(2 if both else 1)
                verdict['checked_total']='10.80' if both else '1.80'
            return verdict
    script=Dependent()
    run,out=launch(tmp_path,script)
    (tmp_path/'口径.txt').write_text(text,encoding='utf8')
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    state=revision.state_of(cs.load_case(out))
    assert Decimal(state['basis_view']['pool'])==Decimal('10.80' if both else '1.80')
    assert script.calls.count('award/goal')==(1 if both else 2)
    assert script.calls.count('award/binding')==script.calls.count('award/formula')==(2 if extra else 1)
    assert script.calls.count('award/coverage')==(1 if both else 2)
    assert [e['result']['removed'] for e in state['events']
            if e['node']=='award/formula/调整合计']==([] if both or extra else [['基本奖']])
    assert script.calls.count('basis_review')==1
    coverage=state['receipts']['award/coverage']
    if both:assert coverage['checked_additions']['a1']['quote']==payable
    assert 'base' in state['basis_view']['metric_fields']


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
    assert script.calls[before:]==(['settlement_review'] if mode=='direct' else [])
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


@pytest.mark.parametrize('grain,total,count',[('row','12.00',3),('group','9.00',2)])
def test_personal_summary_keeps_the_calculation_grain(tmp_path,grain,total,count):
    class SameRows(Script):
        def chat(self,messages):
            node=json.loads(messages[-1]['content'])['current_node']
            prompts[node]=messages[0]['content']
            return super().chat(messages)

        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/goal':
                result['grain']=grain
                if grain=='group':
                    result['group_by']=['负责人']
            if node=='award/binding' and grain=='group':
                result['keys']=['C']
            if node=='award/formula':
                base='S1.B' if grain=='row' else 'sum(S1.B)'
                result['metrics']['award']['expr']=f'max({base},0) * 0.1'
            if node=='basis_review':
                result['checked_total']=total
            return result
    prompts={}
    script=SameRows('direct')
    run,out=launch(tmp_path,script)
    # One recipient has a positive and negative order, another has one order.
    path=tmp_path/'明细.xlsx'
    book=load_workbook(path)
    book.active['C3'],book.active['C4']='甲','乙'
    book.save(path)
    rule='每笔单独计奖并保留明细' if grain=='row' else '先按负责人合并全部计奖额，每人只计一次'
    (tmp_path/'口径.txt').write_text(f'{rule}，负基数取零，按10%计奖。列出个人金额与合计，到分。',encoding='utf8')
    result=run()
    assert result.status=='AWAITING_TOTAL_CONFIRMATION',result.error
    basis=revision.state_of(cs.load_case(out))['basis_view']
    assert Decimal(basis['pool'])==Decimal(total)
    assert len(basis['projects'])==count and basis['checks']['population_rows']==3
    assert '逐笔计奖' in prompts['award/goal'] and '先汇总基数' in prompts['award/goal']
    assert ('只使用group_by' in prompts['award/binding'])==(grain=='group')
    assert ('保留逐笔原值' in prompts['award/formula'])==(grain=='row')
    assert script.calls==['award/goal','award/binding','award/formula','award/coverage','basis_review']


@pytest.mark.parametrize('personal',[True,False])
def test_check_final_delivery_before_approving_the_right_total(tmp_path,personal):
    class WrongScope(Script):
        def respond(self,node,data):
            if node=='award/goal' and 'correct' in data:
                error=data['correct']['counterexample']
                assert error['owner']=='scope_mapping' and 'R2' in error['identified']
                assert '口径.txt' in error['identified']
                self.mode='direct' if personal else 'summary'
            result=super().respond(node,data)
            if node=='award/goal' and 'correct' in data:
                result['rules'].append('R2')
            if node=='award/formula':
                result['metrics']['award']['expr']='S1.B * 0.1'
            if node=='award/coverage':
                self.delivery=data['actual_delivery']
            return result
    script=WrongScope('summary' if personal else 'direct')
    run,out=launch(tmp_path,script)
    request='确认后按负责人给出每人合计' if personal else '确认后不需要按负责人给出每人合计'
    path=tmp_path/'口径.txt'
    path.write_text(path.read_text(encoding='utf8')+'\n先核对总额，'+request+'。不执行付款。',encoding='utf8')
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    assert script.calls==['award/goal','award/goal','award/binding','award/formula','award/coverage','basis_review']
    assert script.delivery['personal'] is personal
    assert bool(script.delivery['after_confirmation']['人员汇总']) is personal
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    assert run().status=='OK'
    book=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        assert ('人员汇总' in book.sheetnames) is personal
        assert ('settlement_review' in script.calls) is personal
        rows=list(book['金额复算'].values)[1:]
        assert rows[1][1:4]==(9,9,0)
        assert sorted(row[2] for row in rows[2:])==([-3,12] if personal else [])
    finally:
        book.close()


def test_group_scope_repaired_before_binding_and_proved_on_replay(tmp_path):
    from copy import deepcopy
    from bonus_agent.award_planner import replay_basis
    from bonus_agent.commission_sources import Catalog
    from bonus_core.engine.adaptive import ProgramError

    class Grouped(Script):
        def respond(self,node,data):
            r=super().respond(node,data)
            if node=='award/goal':
                r['grain']='group'
                if 'correct' in data:
                    assert 'group_by' in data['correct']['counterexample']['identified']
                    r['group_by']=['负责人']
            if node=='award/binding':
                r['keys']=['C']
            if node=='award/formula':
                r['metrics']['award']['expr']='max(sum(S1.B),0)*0.1'
            if node=='award/coverage':
                self.proposal=data['actual_delivery']
            if node=='basis_review':
                r['checked_total']='12.00'
            return r
    script=Grouped('direct')
    run,out=launch(tmp_path,script)
    (tmp_path/'口径.txt').write_text('按负责人汇总，合计为负取零，再计奖10%，到分。',encoding='utf8')
    response=run()
    assert response.status=='AWAITING_TOTAL_CONFIRMATION',response.error
    assert script.calls==['award/goal','award/goal','award/binding','award/formula','award/coverage','basis_review']
    s=revision.state_of(cs.load_case(out))
    saved=s['adaptive_basis_contract']
    assert saved['parts']['grouping']==script.proposal['grouping']=={'S1.C':'负责人'}
    catalog=Catalog.for_saved_contract([tmp_path/name for name in s['source_order']],s)
    _,basis,*_=replay_basis(catalog,saved,s['period'])
    assert len(basis['projects'])==2 and basis['pool']==12
    for issue in ['extra','missing','label','proof','row','dropped','version']:
        bad=deepcopy(saved)
        p=bad['parts']
        if issue=='extra':p['binding']['keys']=['A','C']
        if issue=='missing':p['goal'].pop('group_by')
        if issue=='label':p['goal']['group_by']=['单号']
        if issue=='proof':p['grouping']={'S1.A':'负责人'}
        if issue=='row':p['goal']['grain']='row'
        if issue=='dropped':
            p.pop('grouping')
            p['goal'].pop('group_by')
        if issue=='version':bad['grouping_version']='unknown'
        with pytest.raises(ProgramError,match='分组'):
            replay_basis(catalog,bad,s['period'])
    legacy=deepcopy(saved)
    legacy.pop('grouping_version')
    legacy['parts'].pop('grouping')
    legacy['parts']['goal'].pop('group_by')
    assert replay_basis(catalog,legacy,s['period'])[1]==basis


@pytest.mark.parametrize('initial,retries',[(['A','C'],0),(['A'],1)])
def test_employee_grouping_repairs_an_extra_batch_key(tmp_path,initial,retries):
    class SplitGroups(Script):
        def respond(self,node,data):
            response=super().respond(node,data)
            if node=='award/goal':
                response.update(grain='group',group_by=['负责人'])
            if node=='award/binding':
                response['keys']=['C'] if 'correct' in data else initial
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
    assert script.calls.count('award/binding')==1+retries
    assert state['award_steps']['binding']['result']['keys']==['C']
    assert state['adaptive_basis_contract']['parts']['binding']['keys']==['C']
    assert initial==(['A'] if retries else ['A','C'])
    assert len([e for e in state['events'] if e['node']=='award/binding/分组核对'])==1-retries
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


@pytest.mark.parametrize('complaint', ['只显示一位小数', '分项列表没有合计'])
def test_approved_summary_is_reconciled_against_real_workbook(tmp_path, complaint):
    class TeamScript(Script):
        def respond(self,node,data):
            if node=='settlement_review':
                return dict(status='REVISE',redo='goal' if '合计' in complaint else 'formula',
                            reason=complaint)
            r=super().respond(node,data)
            if node=='award/goal':
                r['outputs']=['甲包','乙包']
            if node=='award/formula':
                r.update(outputs=['a','b'],metrics={
                    'a':dict(label='甲包',expr='S1.B*0.07',sources=['R1']),
                    'b':dict(label='乙包',expr='S1.B*0.03',sources=['R1'])})
            return r
    script=TeamScript()
    run,out=launch(tmp_path,script)
    (tmp_path/'口径.txt').write_text('按每笔计奖额计算甲包7%与乙包3%，含冲减，汇总到分。',encoding='utf8')
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    token=revision.receipt_token(state)
    cs.confirm_totals(out,'其他奖·试制奖',token,'虚构验收')
    before=len(script.calls)
    result=run()
    assert result.status=='OK',result.error
    assert not script.calls[before:]
    current=revision.state_of(cs.load_case(out))
    assert revision.approval_matches(current) and revision.receipt_token(current)==token
    receipt=current['receipts']['settlement_review']
    assert receipt['kind']=='summary_reconciliation' and 'semantic_review' not in receipt
    assert receipt['verified_totals']=={'甲包':'6.30','乙包':'2.70','奖金合计':'9.00'}
    w=load_workbook(out/'result.xlsx',read_only=True)
    try:
        summary={row[0].value:row[1] for row in w['核算汇总']}
        for label,value in receipt['verified_totals'].items():
            assert Decimal(str(summary[label].value))==Decimal(value)
            assert summary[label].number_format=='#,##0.00'
        assert '人员汇总' not in w.sheetnames
    finally:w.close()


def test_summary_rechecks_source_plans_after_executable_change(tmp_path,monkeypatch):
    from bonus_agent import commission_chain as chain
    script=Script()
    run,out=launch(tmp_path,script)
    with monkeypatch.context() as old:
        old.setattr(chain,'execution_profile',lambda *a:'previous-code')
        assert run().status=='AWAITING_TOTAL_CONFIRMATION'
        before=revision.state_of(cs.load_case(out))
        cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(before),'虚构验收')
    pos=len(script.calls)
    result=run()
    assert result.status=='OK',result.error
    assert not script.calls[pos:]
    new=revision.state_of(cs.load_case(out))
    assert new['profile']!=before['profile']
    assert new['basis_digest']==before['basis_digest']
    assert new['approval']['revalidated_from']==before['identity']


@pytest.mark.parametrize('problem',['component','hidden_share','residual','total','missing_component'])
def test_summary_rejects_real_settlement_mismatch_without_replanning(tmp_path,monkeypatch,problem):
    from bonus_agent import award_report
    original=award_report.settle
    def broken(program,basis,formula,overrides):
        result=original(program,basis,formula,overrides)
        if problem=='component':result['components']={'试制奖金':Decimal('9.01')}
        if problem=='missing_component':result['components']={}
        if problem=='hidden_share':result['allocated']=Decimal('.01')
        if problem=='residual':result['residual']=Decimal('.01')
        if problem=='total':basis['totals']['奖金合计']=Decimal('9.01')
        return result
    script=Script()
    run,out=launch(tmp_path,script)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    before=len(script.calls)
    monkeypatch.setattr(award_report,'settle',broken)
    result=run()
    assert result.status=='FAILED' and not (out/'result.xlsx').exists()
    assert not script.calls[before:]
    assert '核对' in result.error or '核验' in result.error

def test_summary_keeps_genuine_rounding_difference_and_detects_omitted_excel_total(tmp_path,monkeypatch):
    from bonus_agent import award_report
    class SeparateTotals(Script):
        def respond(self,node,data):
            result=super().respond(node,data)
            if node=='award/goal':result['outputs']=['甲','乙']
            if node=='award/formula':
                result.update(outputs=['a','b'],metrics={
                    'a':dict(label='甲',expr='S1.B/18000',sources=['R1']),
                    'b':dict(label='乙',expr='S1.B/18000',sources=['R1'])})
            if node=='basis_review':result['checked_total']='0.01'
            return result
    script=SeparateTotals()
    run,out=launch(tmp_path,script)
    (tmp_path/'口径.txt').write_text('甲、乙分别按金额除以18000，分项与整体各自汇总后到分。',encoding='utf8')
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=revision.state_of(cs.load_case(out))
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(state),'虚构验收')
    original=award_report.tables
    def remove_total(*args):
        for name,rows,digits in original(*args):
            if name=='核算汇总':rows=[r for r in rows if r[0]!='奖金合计']
            yield name,rows,digits
    pos=len(script.calls)
    with monkeypatch.context() as bad_export:
        bad_export.setattr(award_report,'tables',remove_total)
        failed=run()
        assert failed.status=='FAILED' and '奖金合计' in failed.error
        assert not (out/'result.xlsx').exists()
    result=run()
    assert result.status=='OK',result.error
    state=revision.state_of(cs.load_case(out))
    assert not script.calls[pos:] and revision.approval_matches(state)
    receipt=state['receipts']['settlement_review']
    assert receipt['verified_totals']=={'甲':'0.01','乙':'0.01','奖金合计':'0.01'}
    assert receipt['component_rounding']=='-0.01'


@pytest.mark.parametrize('digits,amount,expected',[(0,'-2','-2'),(2,'3.4','3.40'),(4,'0','0.0000'),(3,'-0.001','-0.001')])
def test_projection_preserves_declared_precision_without_hiding_mismatch(digits,amount,expected):
    from bonus_agent.award_report import amount_text
    from bonus_core.engine.adaptive import ProgramError
    assert amount_text({'a':Decimal(amount)},digits)=={'a':expected}
    with pytest.raises(ProgramError):
        amount_text({'a':Decimal(amount)+Decimal(1).scaleb(-digits-1)},digits)


@pytest.mark.parametrize('mode',['summary','direct'])
def test_reexport_goal_award_from_web_without_reapproval(tmp_path,mode):
    pytest.importorskip('fastapi')
    from tests.test_web import TestClient,create_app,post,PW
    from bonus_agent.commission_report import reports_for_case
    app=create_app(tmp_path/'web',lambda:None)
    store=app.state.store
    store.users.add('alice',PW,['editor','approver'],'财务测试')
    c=TestClient(app);c.sids={}
    r=post(c,store,'/cases',{'name':'独立奖金','period':'2027-01','scenario':'other_bonus','award_target':'试制奖'})
    cid=r.headers['location'].split('/')[-1].split('?')[0]
    url=f'/cases/{cid}'
    script=Script(mode)
    run,out=launch(store.dir(cid),script)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    assert '下载正式结果' not in c.get(url).text
    cs.confirm_totals(out,'其他奖·试制奖',revision.receipt_token(revision.state_of(cs.load_case(out))),'虚构验收')
    assert run().status=='OK'
    digest=cs.sha256(out/'case.json')
    calls=len(script.calls)
    orig=(out/'result.xlsx').read_bytes()
    assert c.get(url+'/dl/out/result.xlsx').content==orig
    assert c.post(url+'/reexport').status_code==403
    response=post(c,store,url+'/reexport',{})
    from urllib.parse import unquote
    msg=unquote(response.headers['location'])
    assert response.status_code==303 and '重新导出失败' not in msg,msg
    reports=reports_for_case(out,cs.load_case(out))
    assert len(reports)==1 and reports[0]['current']
    record=reports[0]
    assert record['metadata']['provider_calls']==0 and record['metadata']['source_recomputed_exactly']
    assert record['metadata']['readback']['mode']==mode
    assert record['metadata']['people']==(2 if mode=='direct' else 0)
    assert cs.sha256(out/'case.json')==digest and (out/'result.xlsx').read_bytes()==orig
    assert len(script.calls)==calls
    href=url+'/dl/out/'+record['relative']
    page=c.get(url).text
    assert href in page and '下载正式结果' in page
    response=c.get(href)
    assert response.status_code==200 and response.content==(out/record['relative']).read_bytes()
    w=load_workbook(out/record['relative'],read_only=True)
    original=load_workbook(out/'result.xlsx',read_only=True)
    try:
        assert w.sheetnames==original.sheetnames
        for title in w.sheetnames:assert list(w[title].values)==list(original[title].values)
    finally:
        w.close();original.close()
    (store.dir(cid)/'口径.txt').write_text('适用口径已变',encoding='utf8')
    refused=post(c,store,url+'/reexport',{})
    assert '重新导出失败' in unquote(refused.headers['location'])
    assert '下载正式结果' not in c.get(url).text
    assert c.get(url+'/dl/out/result.xlsx').status_code==409
    assert len(reports_for_case(out,cs.load_case(out)))==1
