"""Source-backed record inclusion, not a second report-only business formula."""
from copy import deepcopy
from decimal import Decimal as D
import json
from types import SimpleNamespace

import pytest
from openpyxl import load_workbook

from test_adaptive_primary_recipient import fixture,source_units
from test_adaptive_program import op,ref,key,fld,query
from bonus_agent import case as cs,commission_revision as rv
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.llm import FakeLLM
from bonus_core.engine.adaptive import ProgramError


def test_formal_record_output_uses_all_actual_records_and_evaluated_query(tmp_path):
    _,plan,role=fixture();units=source_units();policy=tmp_path/'policy.md';people=tmp_path/'employees.csv';detail=tmp_path/'业务明细.csv'
    texts=[u['text'] for u in units.values()]+[
        '实际计奖基数取该员工状态为已确认的业务明细金额合计。',
        '业务明细按员工编号关联，每条业务编号唯一。',
        '逐条输出业务明细记录的业务编号、是否计入、实际计算指标和排除原因。',
        '员工结果 | 工号、姓名、实际计奖基数、最终税前应发、零金额或封顶原因',
    ]
    policy.write_text('\n'.join(texts),encoding='utf8')
    people.write_text('员工编号,员工姓名\nE1,重名\nE2,重名\n',encoding='utf8')
    detail.write_text('业务编号,员工编号,业务状态,金额\nX1,E1,已确认,1.235\nX2,E1,已作废,99\nX3,E2,已作废,10\nX4,E2,已确认,0\n',encoding='utf8')
    plan['metrics']['actual_base']['expr']=query('records','sum',fld('amount'),match={'employee':key('id')},where=op('eq',fld('status'),'已确认'),empty='zero')
    class Models:
        def __init__(self):self.ids={};self.primary_calls=[];self.checker_calls=[]
        def clauses(self,data):
            choices={}
            for uid,u in data['units'].items():
                txt=u['text'];settings={texts[0]:('scope','scope_mapping','policy','source','population'),texts[1]:('no_pool','hold_policy','policy','primary','funding'),
                    texts[2]:('handoff','roster','policy','person','assignment'),texts[3]:('output','export','output','report','report'),
                    texts[4]:('amount','roster','formula','person','calculation'),texts[5]:('base','project_policy','policy','primary','calculation'),
                    texts[6]:('relation','reference_mapping','policy','source','binding'),texts[7]:('detail_output','export','output','report','report'),texts[8]:('employee_output','export','output','report','report')}
                if txt not in settings:choices[uid]={'disposition':'context','reason':'physical headers','clauses':[]};continue
                name,phase,kind,level,operation=settings[txt];self.ids[name]=uid+':1'
                choices[uid]={'disposition':'output' if kind=='output' else 'operative','reason':'actual original',
                              'clauses':[{'quote':txt,'meaning':name,'phase':phase,'kind':kind,'level':level,'operation':operation}]}
            return {'units':choices}
        def main(self,msg):
            p=json.loads(msg[-1]['content']);node=p['current_node'];d=p['input'];rid=self.ids;self.primary_calls.append(node)
            if node=='adaptive/source_inventory':return {'sheets':{s['id']:{'kind':'data','reason':'actual physical data','rule_ranges':[]} for s in d['sheets']},'unreadable':{}}
            if node.startswith('adaptive/rules/'):return self.clauses(d)
            if node=='scope_mapping':
                fields={k:{'label':label,'kind':typ,'nullable':False} for k,label,typ in [('id','员工编号','id'),('name','员工姓名','text')]}
                return {'datasets':{'people':{'label':'员工','fields':fields,'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A','name':'B'}}],
                    'grain':{'kind':'unique','keys':['id'],'duplicates':'error','rules':[rid['scope']]},'rules':[rid['scope']]}},'population':{'dataset':'people','keys':['id'],'where':True,'rules':[rid['scope']]}}
            if node=='reference_mapping':
                fields={k:{'label':label,'kind':typ,'nullable':False} for k,label,typ in [('record_id','业务编号','id'),('employee','员工编号','id'),('status','业务状态','text'),('amount','金额','money')]}
                return {'datasets':{'records':{'label':'业务明细','fields':fields,'sources':[{'sheet':'S2','header_row':1,'columns':{'record_id':'A','employee':'B','status':'C','amount':'D'}}],
                    'grain':{'kind':'unique','keys':['record_id'],'duplicates':'error','rules':[rid['relation']]},'rules':[rid['relation']],
                    'relationships':[{'fields':['employee'],'target':'people','target_fields':['id'],'cardinality':'exactly_one','rules':[rid['relation']]}]}},'checks':[]}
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
            if node=='adaptive/export/record_views':
                q=next(q for q in d['datasets']['records']['queries'] if q['metric']=='actual_base')
                return {'views':[{'id':'record_view','label':'业务明细核算','dataset':'records','record_keys':['record_id'],'anchor':{'query':q['id'],'mode':'selected'},'columns':[{'label':'计奖金额','query':q['id'],'component':'value'}],'rules':[rid['detail_output']]}]}
            if node=='adaptive/export/column_aliases':
                # Under the old path, a real detail ID is incorrectly
                # expected to be a primary employee object / scalar field.
                actual={}
                for v in d['requested_columns']:
                    label=v['label']
                    if label=='工号':actual[label]=key('id')
                    elif label=='姓名':actual[label]=ref(next(mid for mid,n in d['available_metrics'].items() if '姓名' in n or 'name' in mid))
                    elif label=='最终税前应发':actual[label]=ref('final_pay')
                    elif label=='实际计奖基数':actual[label]=ref('actual_base')
                    elif '业务编号' in label:actual[label]=key('record_id')
                    else:raise AssertionError('unexpected alias '+label)
                assert '零金额或封顶原因' not in actual
                return {'aliases':actual}
            if node=='adaptive/export/layout':
                # The previous implementation could mark the detail rule as
                # covered by a generic trace section, silently omitting X2/X3.
                sections={'summary':{'rules':[rid['output']]},'project':{'rules':[rid['output']]}}
                if rid['detail_output'] in d['rules']:sections['trace']={'rules':[rid['detail_output']]}
                return {'columns':[{'label':'员工编号','source':key('id'),'rules':[rid['output']]}],'sections':sections,'rules':[],'formula_bindings':{},'groups':[]}
            raise AssertionError(node)
        def review(self,msg):
            p=json.loads(msg[-1]['content']);self.checker_calls.append(p['current_node'])
            return self.clauses(p['input']) if p['current_node'].startswith('adaptive/source_obligation_audit/') else {'status':'PASS','reason':'independent actual fixture review'}
    m=Models();sc=SimpleNamespace(id='fictional',execution=ADAPTIVE_MODE,files=[],rule_store=None);out=tmp_path/'out'
    def run():
        llm=FakeLLM(lambda msg:json.dumps(m.main(msg),ensure_ascii=False),name='fixture-flash');llm.checker_llm=FakeLLM(lambda msg:json.dumps(m.review(msg),ensure_ascii=False),name='fixture-pro')
        return run_agent(llm,[people,detail,policy],out,scenario=sc,period='2027-01',max_steps=350)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    s=rv.state_of(cs.load_case(out));assert D(s['basis_view']['pool'])==D('1.24')
    cs.confirm_totals(out,SCHEME,rv.receipt_token(s),'虚构测试财务')
    final=run();assert final.status=='OK',final.error
    doc=json.loads((out/'commission_details.json').read_text('utf8'));assert {r['id']:D(r['amount']) for r in doc['settlement']['people']}=={'E1':D('1.24'),'E2':D(0)}
    explanation=doc['outcome_explanations'];assert len(explanation['rows'])==2
    zero=next(r for r in explanation['rows'].values() if D(r['amount'])==0);assert '实际最终应发 0' in zero['reason']
    records=doc['record_details']['views'][0];assert len(records['rows'])==4
    actual={r['fields']['record_id']:r for r in records['rows']}
    assert {k:r['included'] for k,r in actual.items()}=={'X1':True,'X2':False,'X3':False,'X4':True}
    assert '已作废' in actual['X2']['reason'] and '已确认' in actual['X2']['reason']
    assert actual['X4']['included'] and actual['X4']['values']['计奖金额']== '0'
    assert actual['X2']['values']['计奖金额'] is None
    assert 'adaptive/export/record_views' in m.primary_calls and 'adaptive/export/record_views' in m.checker_calls
    wb=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        ws=wb[records['sheets'][0]];rows=list(ws.values)
        assert len(rows)==5 and any('排除原因' in str(h) for h in rows[0])
        assert all(any(ident in row for row in rows[1:]) for ident in actual)
        main=list(wb['提成奖核算底稿'].values);ci=main[0].index('零金额或封顶原因');assert any('实际最终应发 0' in r[ci] for r in main[1:])
    finally:wb.close()
    # Frozen originals reproduce full output evidence without a model or
    # reference workbook, including all actual excluded physical rows.
    from pathlib import Path
    from bonus_agent.adaptive_compiler import replay_settlement,replay_output_evidence
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.recovery import fingerprint
    case,round_,_=cs._checked_round(out);state=rv.state_of(case);cat=Catalog([Path(x['path']) for x in round_['source_inputs']])
    p,b,s,obligations=replay_settlement(cat,deepcopy(state['adaptive_basis_contract']),deepcopy(state['adaptive_roster_contract']),state['period'])
    replayed=replay_output_evidence(cat,p,b,s,obligations,state)
    assert all(fingerprint(v)==fingerprint(doc[k]) for k,v in replayed.items())
    damaged=deepcopy(state);damaged['adaptive_record_detail_proof']['digest']='invalid'
    with pytest.raises(ProgramError,match='正式回执'):replay_output_evidence(cat,p,b,s,obligations,damaged)


def _record_fixture(tmp_path):
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.adaptive_sources import compile_inputs
    from bonus_core.engine.adaptive import CalculationProgram
    paths=[tmp_path/'员工档案.csv',tmp_path/'工单明细.csv',tmp_path/'质检记录.csv']
    paths[0].write_text('工号,状态\nA,在岗\nB,停用\n',encoding='utf8')
    paths[1].write_text('编号,员工,业务状态,金额,耗时\nJ1,A,完成,2,4\nJ2,A,处理中,99,20\nJ3,B,完成,5,7\nJ4,A,完成,0,10\nJ5,A,占位,8,8\n',encoding='utf8')
    paths[2].write_text('编号,员工,复核状态,分数\nQ1,A,通过,95\nQ2,A,待复核,50\nQ3,B,通过,85\n',encoding='utf8')
    cat=Catalog(paths)
    def ds(sheet,label,types,columns,keys,skip=None):
        src={'sheet':sheet,'header_row':1,'columns':columns}
        if skip:src['skip']=skip
        return {'label':label,'fields':{name:{'kind':typ,'nullable':False,'label':title} for name,(typ,title) in types.items()},'sources':[src],
                'grain':{'kind':'unique','keys':keys,'duplicates':'error','rules':[]},'rules':[]}
    data={'staff':ds('S1','员工',{'id':('id','工号'),'status':('text','在岗状态')},{'id':'A','status':'B'},['id']),
          'jobs':ds('S2','工单',{'record':('id','工单编号'),'employee':('id','员工编号'),'status':('text','业务状态'),'amount':('money','金额'),'time':('number','耗时')},
                    {'record':'A','employee':'B','status':'C','amount':'D','time':'E'},['record'],[{'column':'C','values':['占位'],'reason':'原件明确占位行不参与','rules':[]}]),
          'qc':ds('S3','质检',{'record':('id','质检编号'),'employee':('id','员工编号'),'status':('text','复核状态'),'score':('number','得分')},
                  {'record':'A','employee':'B','status':'C','score':'D'},['record'])}
    def m(label,expr):return {'label':label,'expr':expr,'rules':[]}
    job_filter=op('eq',fld('status'),'完成');matching={'employee':key('id')}
    metrics={'eligible':m('计奖资格',op('eq',query('$project','unique',fld('status')),'在岗')),
             'jobs_n':m('有效工单数',op('if',ref('eligible'),query('jobs','count',match=matching,where=job_filter),0)),
             'points':m('工单积分',query('jobs','sum',op('mul',fld('amount'),op('if',op('le',fld('time'),10),2,1)),match=matching,where=op('and',ref('eligible'),job_filter),empty='zero')),
             'qc_n':m('有效质检数',query('qc','sum',op('if',op('eq',fld('status'),'通过'),1,0),match=matching,empty='zero')),
             'qc_score':m('质检计入得分',query('qc','sum',fld('score'),match=matching,where=op('eq',fld('status'),'通过'),empty='zero')),
             'total':m('奖金',op('round',op('add',ref('points'),ref('qc_n')),2))}
    plan={'population':{'dataset':'staff','keys':['id'],'where':True,'rules':[]},'metrics':metrics,
          'funding':{'total':'total','payable':'total','alloc':'total','destinations':{},'labels':{'total':'总额','alloc':'应发'},'summary_digits':2,'rules':[]}}
    p=CalculationProgram(compile_inputs(cat,data,{}, {},period='2027-01'),plan,'2027-01');return cat,p,p.basis(),plan


def test_two_actual_record_sources_lazy_and_binary_flags_physical_exclusions(tmp_path):
    from bonus_agent.adaptive_record_detail import record_output_rules,ordinary_output_rules,record_profiles,build_record_details,verify_record_details
    cat,p,b,_=_record_fixture(tmp_path)
    raw='| 输出层次 | 必需字段 |\n| 员工结果 | 工号、姓名、零金额或封顶原因 |\n| 记录明细 | 每条工单及质检是否计入、计算指标及排除原因 |'
    rules={'R:1':{'phase':'export','quote':raw}};record=record_output_rules(rules)
    assert '员工结果' not in record['R:1']['record_spans'][0] and '员工结果' in ordinary_output_rules(rules,record)['R:1']['quote']
    profiles,required,entries=record_profiles(p,record);assert set(required)=={'jobs','qc'}
    by_metric={e['metric']:e for e in entries.values()};points=by_metric['points'];factor=next(k for k,c in points['components'].items() if isinstance(c['expr'],dict) and c['expr'].get('op')=='if')
    specs=[{'id':'jobs','label':'工单明细','dataset':'jobs','record_keys':['record'],'anchor':{'query':by_metric['jobs_n']['id'],'mode':'selected'},
            'columns':[{'label':'速度系数','query':points['id'],'component':factor},{'label':'实际积分','query':points['id'],'component':'value'}],'rules':['R:1']},
           {'id':'qc','label':'质检明细','dataset':'qc','record_keys':['record'],'anchor':{'query':by_metric['qc_n']['id'],'mode':'one_value'},'columns':[],'rules':['R:1']}]
    details=build_record_details(p,b,specs,record,catalog=cat);verify_record_details(details,specs)
    jobs={r['fields']['record']:r for r in details['views'][0]['rows']};qc={r['fields']['record']:r for r in details['views'][1]['rows']}
    assert {k:r['included'] for k,r in jobs.items()}=={'J1':True,'J2':False,'J3':False,'J4':True,'J5':False}
    assert jobs['J1']['values']['速度系数']==2 and jobs['J1']['values']['实际积分']==4 and jobs['J4']['values']['实际积分']==0
    assert '处理中' in jobs['J2']['reason'] and '完成' in jobs['J2']['reason']
    assert '计奖资格' in jobs['J3']['reason'] and '未执行' in jobs['J3']['reason']
    assert jobs['J5']['source_excluded'] and '占位' in jobs['J5']['reason']
    assert {k:r['included'] for k,r in qc.items()}=={'Q1':True,'Q2':False,'Q3':True} and '待复核' in qc['Q2']['reason']
    assert details['views'][0]['checks']['physical_records']==5 and details['views'][0]['checks']['source_excluded']==1
    with pytest.raises(ProgramError,match='每个记录集'):build_record_details(p,b,specs[:1],record,catalog=cat)
    bad=deepcopy(specs);bad[1]['anchor']['mode']='selected'
    with pytest.raises(ProgramError,match='one_value'):build_record_details(p,b,bad,record,catalog=cat)
    bad=deepcopy(specs);bad[0]['record_keys']=['employee']
    with pytest.raises(ProgramError,match='为空或重复'):build_record_details(p,b,bad,record,catalog=cat)
    bad=deepcopy(details);bad['views'][0]['rows'][1]['included']=True
    with pytest.raises(ProgramError,match='回执'):verify_record_details(bad,specs)
    bad=deepcopy(b);traces=bad['projects'][next(iter(bad['projects']))]['traces']['jobs_n'];ev=next(x for x in traces if x['kind']=='query_ref');bad['trace_pool'][ev['id']]['rows']=[]
    with pytest.raises(ProgramError,match='不一致'):build_record_details(p,bad,specs,record,catalog=cat)


def test_constant_match_filter_explains_actual_rejection_and_missing_primary_query_routes_early(tmp_path):
    from bonus_agent.adaptive_record_detail import record_output_rules,query_catalog,build_record_details,validate_primary_record_obligations
    from bonus_core.engine.adaptive import CalculationProgram
    cat,p,b,plan=_record_fixture(tmp_path);rules={'R':{'phase':'export','quote':'逐条输出工单明细是否计入及排除原因'}}
    q=plan['metrics']['jobs_n']['expr']['args'][1]['query'];q['match']['status']='完成';q.pop('where')
    program=CalculationProgram(p.inputs,plan,'2027-01');basis=program.basis();entry=next(e for e in query_catalog(program).values() if e['metric']=='jobs_n')
    spec=[{'id':'jobs','label':'工单','dataset':'jobs','record_keys':['record'],'anchor':{'query':entry['id'],'mode':'selected'},'columns':[],'rules':['R']}]
    report=build_record_details(program,basis,spec,record_output_rules(rules),catalog=cat)
    record=next(r for r in report['views'][0]['rows'] if r['fields']['record']=='J2');assert record['object'] and '处理中' in record['reason'] and '完成' in record['reason']
    modified=deepcopy(plan);modified['metrics']['qc_n']['expr']=0;modified['metrics']['qc_score']['expr']=0
    missing=CalculationProgram(p.inputs,modified,'2027-01')
    with pytest.raises(ProgramError) as exc:validate_primary_record_obligations(missing,{'R':{'phase':'export','quote':'每条质检记录是否计入及排除原因'},'C':{'phase':'coefficient_policy','quote':'质检分数按实际复核状态选择。'}})
    assert exc.value.owner=='coefficient_policy' and exc.value.rules==['C'] and exc.value.details['failure_code']=='record_detail_missing_query'
    modified=deepcopy(plan);modified['metrics']['jobs_n']['expr']['args'][1]['query']['match']={'status':'完成'}
    broad=CalculationProgram(p.inputs,modified,'2027-01');bb=broad.basis();entry=next(e for e in query_catalog(broad).values() if e['metric']=='jobs_n');spec[0]['anchor']['query']=entry['id']
    with pytest.raises(ProgramError,match='多个实际主对象'):build_record_details(broad,bb,spec,record_output_rules(rules),catalog=cat)


def test_record_inclusion_does_not_use_validation_query_even_when_all_values_zero(tmp_path):
    from bonus_agent.adaptive_record_detail import record_output_rules,query_catalog,build_record_details,verify_record_details
    from bonus_core.engine.adaptive import CalculationProgram
    cat,p,_,plan=_record_fixture(tmp_path)
    match={'employee':key('id')}
    # This query checks a forbidden status; it may correctly select no rows.
    # It is not the set of valid monthly records or a monetary calculation.
    plan['metrics']['check_status']={'label':'状态合法性','expr':op('eq',query('jobs','count',match=match,where=op('eq',fld('status'),'非法'),empty='zero'),0),'type':'bool','rules':[]}
    plan['metrics']['total']['expr']=op('add',ref('points'),ref('jobs_n'),ref('qc_n'))
    program=CalculationProgram(p.inputs,plan,'2027-01');basis=program.basis()
    entries={e['metric']:e for e in query_catalog(program).values()}
    rules=record_output_rules({'R':{'phase':'export','quote':'逐条输出工单明细是否计入及排除原因'}})
    specs=[{'id':'jobs','label':'真实工单明细','dataset':'jobs','record_keys':['record'],'anchor':{'query':entries['check_status']['id'],'mode':'selected'},
            'columns':[{'label':'实际积分','query':entries['points']['id'],'component':'value'}],'rules':['R']}]
    details=build_record_details(program,basis,specs,rules,catalog=cat)
    assert specs[0]['anchor']=={'query':entries['jobs_n']['id'],'mode':'selected'}
    verify_record_details(details,specs)
    rows={r['fields']['record']:r for r in details['views'][0]['rows']}
    assert {k:r['included'] for k,r in rows.items()}=={'J1':True,'J2':False,'J3':False,'J4':True,'J5':False}
    assert rows['J4']['values']['实际积分']==0
    assert rows['J1']['values']['实际积分']==4


def test_actual_outcome_reasons_use_branch_and_terminal_cap_without_changing_money():
    from bonus_agent.adaptive_outcome import requested_outcome_fields,build_outcome_explanations,verify_outcome_explanations
    from bonus_agent.adaptive_primary import direct_witness
    from bonus_core.engine.adaptive import Dataset,Inputs,Record,CalculationProgram
    data=Dataset({k:{} for k in ('id','status','base','limit')},tuple(Record({'id':ident,'status':state,'base':D(base),'limit':D(limit)},'people!'+ident)
                 for ident,state,base,limit in [('A','外包',1200,800),('B','在岗',1200,800),('C','在岗',300,800)]))
    def m(label,expr):return {'label':label,'expr':expr,'rules':[]}
    metrics={'eligible':m('计奖资格',op('eq',query('$project','unique',fld('status')),'在岗')),
             'base':m('折算后金额',query('$project','unique',fld('base'))),'limit':m('实际岗位上限',query('$project','unique',fld('limit'))),
             'raw':m('最终金额限制',op('if',ref('eligible'),op('min',op('max',ref('base'),0),ref('limit')),0)),
             'paid':m('最终应发',op('round',ref('raw'),2))}
    p=CalculationProgram(Inputs({'people':data}),{'population':{'dataset':'people','keys':['id'],'where':True,'rules':[]},'metrics':metrics,
        'funding':{'total':'raw','payable':'raw','alloc':'paid','destinations':{},'labels':{'total':'应得','alloc':'实发'},'summary_digits':2,'rules':[]}},'2027-01')
    b=p.basis();b['primary_grain_proof']=direct_witness(source_units());fields=requested_outcome_fields({'R':{'phase':'export','quote':'输出人员最终金额和零金额或封顶原因。'}})
    proof=build_outcome_explanations(p,b,fields);columns=[{'label':fields[0]['label'],'source':{'explanation':'primary_outcome'},'rules':['R']}]
    verify_outcome_explanations(proof,b,columns)
    rows={json.loads(k)[0]:v for k,v in proof['rows'].items()}
    assert rows['A']['amount']==0 and '计奖资格（实际 否）' in rows['A']['reason']
    assert rows['B']['amount']==800 and '实际触发上限' in rows['B']['reason'] and '1200' in rows['B']['reason'] and '实际岗位上限（实际 800）' in rows['B']['reason']
    assert rows['C']['amount']==300 and '未触发该上限' in rows['C']['reason'] and '实际取 300' in rows['C']['reason']
    assert b['pool']==1100


def test_native_required_field_rows_cannot_be_classified_as_background():
    from bonus_agent.adaptive_rules import mark_contiguous_report_fields,validate_clause_chunk
    from bonus_agent.adaptive_record_detail import record_output_rules,ordinary_output_rules
    from bonus_agent.adaptive_report_layout import report_plan
    header=['输出层次','必需字段'];texts=['输出层次 | 必需字段','员工结果 | 工号、姓名、零金额或封顶原因','计件过程 | 有效单量N、积分S、实际折算前后金额','记录明细 | 每条工单及质检是否计入、计算指标及排除原因']
    units={f'T1R{i}':{'file':'policy.docx','where':f'T1:R{i}','table':'T1','row':i,'table_header':header,'title':'最终输出字段','text':t} for i,t in enumerate(texts,1)}
    mark_contiguous_report_fields(units)
    draft={'units':{uid:{'disposition':'context','reason':'错误模型未识别输出表','clauses':[]} for uid in units}}
    rules,_=validate_clause_chunk(units,draft);assert len(rules)==3
    rr=record_output_rules(rules);assert set(rr)=={'T1R4:1'}
    plan=report_plan(ordinary_output_rules(rules,rr),direct_primary=True,automatic_labels=['零金额或封顶原因'])
    assert {x['label'] for x in plan['base']}=={'工号','姓名','有效单量N','积分S','实际折算前金额','实际折算后金额'}
    assert [x['label'] for x in plan['automatic']]==['零金额或封顶原因']


from hypothesis import given,settings,strategies as st


@settings(max_examples=45,deadline=None)
@given(rows=st.lists(st.tuples(st.booleans(),st.integers(-10000,10000)),min_size=0,max_size=35))
def test_record_membership_is_source_filter_not_sign_or_nonzero_amount(rows):
    from bonus_agent.adaptive_record_detail import build_record_details,query_catalog,record_output_rules
    from bonus_core.engine.adaptive import Dataset,Inputs,Record,CalculationProgram
    staff=Dataset({'id':{}},(Record({'id':'E'},'staff!2'),));records=Dataset({k:{} for k in ('id','staff','valid','amount')},tuple(Record({'id':str(i),'staff':'E','valid':v,'amount':D(a)},f'raw!{i+2}') for i,(v,a) in enumerate(rows)))
    m={'label':'实际计入金额','expr':query('records','sum',fld('amount'),match={'staff':key('id')},where=fld('valid'),empty='zero'),'rules':[]}
    p=CalculationProgram(Inputs({'staff':staff,'records':records}),{'population':{'dataset':'staff','keys':['id'],'where':True,'rules':[]},'metrics':{'total':m},
      'funding':{'total':'total','payable':'total','alloc':'total','destinations':{},'labels':{'total':'总额','alloc':'应发'},'summary_digits':2,'rules':[]}},'2027-01')
    b=p.basis();q=next(iter(query_catalog(p)));rules=record_output_rules({'R':{'phase':'export','quote':'输出每条记录是否计入及排除原因'}})
    v=[{'id':'v','label':'记录','dataset':'records','record_keys':['id'],'anchor':{'query':q,'mode':'selected'},'columns':[{'label':'实际金额','query':q,'component':'value'}],'rules':['R']}]
    detail=build_record_details(p,b,v,rules)['views'][0]
    assert len(detail['rows'])==len(rows) and detail['checks']['included']==sum(v for v,a in rows)
    assert [r['included'] for r in detail['rows']]==[v for v,a in rows]
    assert sum((r['values']['实际金额'] for r in detail['rows'] if r['included']),D(0))==b['pool']
