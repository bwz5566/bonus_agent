"""Primary grain is actual business scope, not the word project/person."""
from decimal import Decimal as D
from copy import deepcopy

import pytest

from bonus_agent.adaptive_primary import direct_witness,annotate_direct_primary,direct_phase,direct_scope_check,direct_funding_check,direct_settlement_check,DIRECT
from bonus_core.engine.adaptive import CalculationProgram,Dataset,Inputs,Record,ProgramError
from test_adaptive_program import fld,query,key,ref,op


def test_direct_primary_calculation_prerequisites_share_one_dependency_graph():
    source={'primary_grain':DIRECT}
    for quote,phase,level,operation,formula in [
        ('计奖资格须同时满足出勤和用工系数。','coefficient_policy','primary','adjustment',None),
        ('类别系数 | 1.25','coefficient_policy','primary','parameter',None),
        ('无资格人员最终应发为0，其明细不计件。','hold_policy','primary','funding',None),
        ('质检仅计入本周期内已复核的记录。','scope_mapping','source','population',None),
        ('质量事件按检测日期归期，不要求关联交易在当月完成。','reference_mapping','primary','binding',None),
    ]:
        routed=direct_phase({'quote':quote,'kind':'policy'},source,phase,level,operation,formula)
        assert routed[0:2]==('project_policy','primary'),(quote,routed)
    assert direct_phase({'quote':'员工编号唯一','kind':'validation'},source,'reference_mapping','source','validation',None)==('reference_mapping','source','validation')
    assert direct_phase({'quote':'最终应发=ROUND(原值,2)','kind':'formula'},source,'project_policy','primary','calculation','ROUND(原值,2)')==('hold_policy','primary','funding')
    for quote in ('上限作用于折算后的最终金额，不折算上限。','先以完整精度计算原值，再归零、封顶，最后保留到分。','只在基础奖和最终应发两\n处保留2位小数，其余不提前舍入。'):
        assert direct_phase({'quote':quote,'kind':'policy'},source,'project_policy','primary','calculation',None)==('hold_policy','primary','funding')
    assert direct_phase({'quote':'逐人核对最终金额至0.01元。','kind':'validation'},source,'project_policy','primary','validation',None)==('hold_policy','primary','validation')


def source_units():
    return {'R1':{'file':'policy.md','where':'1','text':'每名员工独立计算，整批合计在个人金额确定后求和。'},
            'R2':{'file':'policy.md','where':'2','text':'本制度不设奖金池、不跨员工分配。'},
            'R3':{'file':'policy.md','where':'3','text':'最终应得即本次税前应发。'},
            'R4':{'file':'policy.md','where':'4','text':'最终输出须保留全部员工，包括零金额。'},
            'R5':{'file':'policy.md','where':'5','text':'个人最终应发=ROUND(实际计奖基数,2)'}}


def test_object_draft_cannot_override_direct_earning_sources():
    from bonus_agent.adaptive_primary import prepare_primary_draft
    draft={'mode':'object_primary','reason':'表里列了项目编号。'}
    with pytest.raises(ProgramError,match='冲突'):
        prepare_primary_draft(source_units(),draft)
    assert 'evidence' not in draft


def test_actual_primary_witness_requires_distinct_real_declarations():
    units=source_units();proof=annotate_direct_primary(units)
    assert proof and proof['include_all'] and all(u['primary_grain']==DIRECT for u in units.values())
    assert direct_phase({'quote':units['R5']['text'],'kind':'formula'},units['R5'],'roster','person','calculation','ROUND(实际计奖基数,2)')==('hold_policy','primary','funding')
    assert direct_witness({'R1':units['R1']}) is None
    assert direct_witness({'R2':units['R2'],'R3':units['R3']}) is None


def fixture():
    fields={k:{'kind':v,'nullable':False} for k,v in {'id':'id','name':'text','base':'money'}.items()}
    data=Dataset(fields,(Record({'id':'E1','name':'same','base':D('1.235')},'source!2'),Record({'id':'E2','name':'same','base':D(0)},'source!3')),())
    inputs=Inputs({'people':data},{},{},{},{})
    plan={'population':{'dataset':'people','keys':['id'],'where':True,'rules':['R1:1']},
          'metrics':{'actual_base':{'label':'实际计奖基数','expr':query('$project','unique',fld('base')),'rules':[]},
                     'final_pay':{'label':'个人最终应发','expr':op('round',ref('actual_base'),2),'rules':['R5:1']}},
          'funding':{'total':'final_pay','alloc':'final_pay','payable':'final_pay','destinations':{},'labels':{'total':'合计','alloc':'最终应发'},'summary_digits':2,'rules':['R5:1']}}
    roster={'roles':{'direct':{'label':'本人','rate':1,'rules':['R3:1'],'recipients':{'kind':'rows','dataset':'people','match':{'id':key('id')},'pairs':[{'name':'name','id':'id'}],'missing_share':'single','default_share':1,'missing':'error','duplicates':'error','rules':['R3:1']}}},
            'rounding':{'when':'none','digits':2,'rules':['R3:1']},'rules':['R3:1']}
    return inputs,plan,roster


def test_every_actual_person_is_own_primary_object_and_only_own_recipient():
    inputs,plan,roster=fixture();program=CalculationProgram(inputs,plan,'2027-01');basis=program.basis()
    proof=direct_witness(source_units());direct_scope_check(proof,program,basis)
    direct_funding_check(proof,program,{'R5:1':{'formula':'ROUND(实际计奖基数,2)','quote':'个人最终应发=ROUND(实际计奖基数,2)'}},{'R5:1':{'target':'final_pay'}})
    settlement=program.settlement(roster,basis);roster['distribution_kind']='direct';direct_settlement_check(proof,program,basis,settlement,roster)
    assert {p['id']:p['amount'] for p in settlement['people']}=={'E1':D('1.24'),'E2':D(0)}
    settlement['rows'][0]['person_id']='E2'
    with pytest.raises(ProgramError,match='直接归属'):direct_settlement_check(proof,program,basis,settlement,roster)
    filtered=deepcopy(plan);filtered['population']['where']=op('gt',fld('base'),0);bad=CalculationProgram(inputs,filtered,'2027-01');b=bad.basis()
    with pytest.raises(ProgramError,match='被过滤或合并'):direct_scope_check(proof,bad,b)


def test_person_report_columns_alias_actual_primary_recipient_metrics():
    from bonus_agent.adaptive_export import validate_layout,verify_explicit_output_fields
    inputs,plan,roster=fixture();program=CalculationProgram(inputs,plan,'2027-01');basis=program.basis();basis['primary_grain_proof']=direct_witness(source_units())
    layout={'columns':[],'person_columns':[{'label':'员工编号','source':key('id'),'rules':['R4:1']},{'label':'实际应发','source':ref('final_pay'),'rules':['R4:1']}],
            'sections':{'person':{'rules':['R4:1']}},'rules':[],'formula_bindings':{}}
    checked=validate_layout(layout,basis,program.settlement(roster,basis));assert not checked.get('person_columns') and [c['label'] for c in checked['columns']]==['员工编号','实际应发']
    verify_explicit_output_fields(checked,basis,program.settlement(roster,basis),{'R4:1':{'phase':'export','quote':'输出人员字段：员工编号、实际应发'}})


@pytest.mark.parametrize('scoped',[False,True,'repair_context','large_other','large_recheck'])
def test_formal_direct_primary_no_second_person_program(tmp_path,scoped):
    import json
    from types import SimpleNamespace
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
    from bonus_agent.llm import FakeLLM
    _,plan,role=fixture();units=source_units();policy=tmp_path/'policy.md';data=tmp_path/'recipients.csv'
    texts=[u['text'] for u in units.values()]+['实际计奖基数取员工数据中的真实计奖基数。']
    other_formula='竞赛奖金额=计奖基数×20%'
    if scoped:
        from docx import Document
        doc=Document();outer=doc.add_table(rows=1,cols=1).cell(0,0)
        outer.paragraphs[0].text=texts[0]
        for txt in texts[1:]:outer.add_paragraph(txt)
        outer.add_paragraph('另设独立竞赛奖，与专项核定奖无关。')
        if scoped=='repair_context':outer.add_paragraph(other_formula)
        table=outer.add_table(rows=141 if scoped in ('large_other','large_recheck') else 2,cols=2)
        table.cell(0,0).text,table.cell(0,1).text='竞赛奖等级','独立固定奖励（元）'
        table.cell(1,0).text,table.cell(1,1).text='第一名','9999'
        if scoped in ('large_other','large_recheck'):
            for row in range(2,141):
                table.cell(row,0).text=f'竞赛奖第{row}档：'+('仅对独立竞赛奖的真实参赛对象适用。'*8)
                table.cell(row,1).text=str(200+row)
        policy=policy.with_suffix('.docx');doc.save(policy)
    else:policy.write_text('\n'.join(texts),encoding='utf8')
    data.write_text('员工编号,员工姓名,计奖基数\nE1,重名,1.235\nE2,重名,0\n',encoding='utf8')
    class Models:
        def __init__(self):self.ids={}
        def clauses(self,data):
            choices={}
            for uid,u in data['units'].items():
                txt=u['text'];settings={texts[0]:('scope','scope_mapping','policy','source','population'),texts[1]:('no_pool','hold_policy','policy','primary','funding'),
                    texts[2]:('handoff','roster','policy','person','assignment'),texts[3]:('output','export','output','report','report'),
                    texts[4]:('amount','roster','formula','person','calculation'),texts[5]:('base','project_policy','policy','primary','calculation')}
                if scoped=='repair_context':
                    settings[other_formula]=('other_award_formula','project_policy','formula','primary','calculation')
                if txt not in settings:choices[uid]={'disposition':'context','reason':'physical headers','clauses':[]};continue
                name,phase,kind,level,operation=settings[txt];self.ids[name]=uid+':1'
                choices[uid]={'disposition':'output' if kind=='output' else 'operative','reason':'actual original',
                              'clauses':[{'quote':txt,'meaning':name,'phase':phase,'kind':kind,'level':level,'operation':operation}]}
            return {'units':choices}
        def main(self,msg):
            p=json.loads(msg[-1]['content']);node=p['current_node'];d=p['input'];rid=self.ids
            if node=='adaptive/source_inventory':return {'sheets':{s['id']:{'kind':'data','reason':'actual employee master','rule_ranges':[]} for s in d['sheets']},'unreadable':{}}
            if node.startswith('adaptive/award_scope/'):
                choices={}
                for gid,g in d['groups'].items():
                    quote=next(iter(g['members'].values()))
                    other=bool(g.get('table')) or quote not in texts
                    relation='other' if other else 'target'
                    if scoped=='repair_context' and quote==other_formula and gid not in d.get('actual_context_conflicts',{}):
                        relation='context'
                    if scoped=='large_recheck' and d.get('scope_part')=='physical_slice' and gid.endswith(':part:1') and not d.get('actual_context_conflicts'):
                        other=False;relation='target'
                    choices[gid]={'relation':relation,'award':'独立竞赛奖' if other else d['target_award'],
                        'quote':quote,'reason':'独立竞赛评奖规则不参与人员专项核定奖' if other else '本次专项核定奖原件中的实际计算或归属规则'}
                return {'groups':choices}
            if node.startswith('adaptive/rules/'):return self.clauses(d)
            if node=='scope_mapping':
                fields={k:{'label':label,'kind':typ,'nullable':False} for k,label,typ in [('id','员工编号','id'),('name','员工姓名','text'),('base','计奖基数','money')]}
                return {'datasets':{'people':{'label':'员工','fields':fields,'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A','name':'B','base':'C'}}],
                    'grain':{'kind':'unique','keys':['id'],'duplicates':'error','rules':[rid['scope']]},'rules':[rid['scope']]}},'population':{'dataset':'people','keys':['id'],'where':True,'rules':[rid['scope']]}}
            if node=='reference_mapping':return {'datasets':{},'checks':[]}
            if node=='adaptive/project_policy/outline':return {'groups':[{'id':'base','purpose':'实际计奖基数','rules':[rid['base']],'metrics':{'actual_base':'实际计奖基数'}}]}
            if node=='adaptive/project_policy/group/base':
                m=deepcopy(plan['metrics']['actual_base']);m['rules']=[rid['base']];return {'metrics':{'actual_base':m},'parameters':{},'schedules':{},'checks':[],'formula_bindings':{}}
            if node=='adaptive/hold_policy/outline':return {'groups':[{'id':'amount','purpose':'最终应发','rules':[rid['amount'],rid['no_pool']],'metrics':{'final_pay':'个人最终应发'}}]}
            if node=='adaptive/hold_policy/group/amount':
                m=deepcopy(plan['metrics']['final_pay']);m['rules']=[rid['amount'],rid['no_pool']];return {'metrics':{'final_pay':m},'parameters':{},'schedules':{},'checks':[],'formula_bindings':{rid['amount']:{'target':'final_pay','symbols':{'实际计奖基数':ref('actual_base')}}}}
            if node=='adaptive/hold_policy/funding':
                f=deepcopy(plan['funding']);f['rules']=[rid['amount'],rid['no_pool']];return f
            if node=='adaptive/roster/mapping':return {'datasets':{}}
            if node=='roster':
                r=deepcopy(role);r['rules']=[rid['handoff']];r['rounding']['rules']=r['rules'];r['roles']['direct']['rules']=r['rules'];r['roles']['direct']['recipients']['rules']=r['rules'];r.update(distribution_kind='direct',person_program_required=False,parameters={},schedules={},formula_bindings={});return r
            if node=='adaptive/export/layout':return {'columns':[{'label':'员工编号','source':key('id'),'rules':[rid['output']]}],'sections':{'summary':{'rules':[rid['output']]},'project':{'rules':[rid['output']]}},'rules':[],'formula_bindings':{},'groups':[]}
            raise AssertionError(node)
        def review(self,msg):
            p=json.loads(msg[-1]['content'])
            return self.clauses(p['input']) if p['current_node'].startswith('adaptive/source_obligation_audit/') else {'status':'PASS','reason':'independent fixture review'}
    model=Models();sc=SimpleNamespace(id='other_bonus' if scoped else 'fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None,award_target='专项核定奖' if scoped else '');out=tmp_path/'out'
    def run():
        llm=FakeLLM(lambda m:json.dumps(model.main(m),ensure_ascii=False),name='fixture-flash');llm.checker_llm=FakeLLM(lambda m:json.dumps(model.review(m),ensure_ascii=False),name='fixture-pro')
        return run_agent(llm,[data,policy],out,scenario=sc,period='2027-01',max_steps=300)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    s=rv.state_of(cs.load_case(out));assert s['basis_view']['primary_grain_proof']['mode']==DIRECT and D(s['basis_view']['pool'])==D('1.24')
    if scoped:
        assert s['scheme']=='其他奖·专项核定奖' and s['award_target']=='专项核定奖'
        scope=s['adaptive_basis_contract']['award_scope_contract'];assert any(v['relation']=='other' for v in scope['groups'].values())
        assert '9999' not in json.dumps(s['adaptive_basis_contract']['clause_proposals'],ensure_ascii=False)
        if scoped=='repair_context':
            assert any(e['node']=='adaptive/award_scope/context_conflict' for e in s['events'])
            assert any(v['relation']=='other' and v['quote']==other_formula for v in scope['groups'].values())
            assert other_formula not in json.dumps(s['adaptive_basis_contract']['clause_proposals'],ensure_ascii=False)
        if scoped in ('large_other','large_recheck'):
            assert scope['large_group_proofs'] and all(len(v['slices'])>1 for v in scope['large_group_proofs'].values())
            assert any(len(rec['decision']['quote'])>400 for proof in scope['large_group_proofs'].values() for rec in proof['slices'].values())
        if scoped=='large_recheck':
            assert any(e['node']=='adaptive/award_scope/mixed_group_recheck' for e in s['events'])
            assert not s['questions']
    cs.confirm_totals(out,s.get('scheme',SCHEME),rv.receipt_token(s),'虚构测试财务')
    final=run();assert final.status=='OK',final.error
    details=json.loads((out/'commission_details.json').read_text('utf8'));assert {r['id']:D(r['amount']) for r in details['settlement']['people']}=={'E1':D('1.24'),'E2':D(0)}
    if scoped:
        from openpyxl import load_workbook
        book=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
        try:assert any(row[4]=='其他奖项（不计入）' for row in list(book['奖项范围'].values)[1:])
        finally:book.close()
