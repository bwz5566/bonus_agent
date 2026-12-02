"""Actual effective-period branches and exact whole-batch consolidation.

Segments are selected from authorized version intervals, never from desired
amounts. Independent compiler branches keep their own original evidence.
Only a proven month-grain contract without an unresolved cross-branch
dependency may be combined by this adapter; other semantics need an explicit
global calculation contract, not a guessed sum of monthly results.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal as D, localcontext
from fractions import Fraction as F
from pathlib import Path
import json

from bonus_core.engine.adaptive import ProgramError,_decimal,_round,_same
from bonus_agent.recovery import fingerprint


def _items(value):
    if isinstance(value,dict):
        yield value
        for v in value.values():yield from _items(v)
    elif isinstance(value,list):
        for v in value:yield from _items(v)


def validate_partition_contract(segment,state,basis):
    saved=state['adaptive_basis_contract'];scope=saved['parts']['scope_mapping'];pop=scope['population']
    main=scope['datasets'][pop['dataset']];months=[k for k in pop['keys'] if main['fields'].get(k,{}).get('kind')=='month']
    if len(months)!=1:
        raise ProgramError(f"{segment['period']} 的主对象键没有唯一实际月份，不能证明不同生效版本各自只计算适用对象。",owner='scope_mapping',kind='coverage',
            details={'failure_code':'segment_scope','actual_keys':pop['keys'],'month_keys':months,'segment':segment['period']})
    month_key=months[0]
    for key,p in basis['projects'].items():
        value=str(p['key_values'][month_key]).replace('-','')
        if value not in segment['months']:raise ProgramError(f'项目 {key} 不属于已授权规则期间 {segment["period"]}',owner='scope_mapping',kind='coverage',key=key)
    # Do not accidentally turn a yearly-average or cross-month denominator
    # into a segment-relative denominator. Same-month $population queries are
    # provably local; anything broader needs a separate global contract.
    for part_name,part in saved['parts'].items():
        if part_name in ('scope_mapping','reference_mapping'):continue
        for metric,m in part.get('metrics',{}).items():
            for node in _items(m.get('expr')):
                q=node.get('query')
                if isinstance(q,dict) and q.get('dataset')=='$population' and not any(v=={'key':month_key} and main['fields'].get(k,{}).get('kind')=='month' for k,v in (q.get('match') or {}).items()):
                    raise ProgramError(f'{segment["period"]} 的指标 {m.get("label",metric)} 读取跨项目/月份全集，需要明确全期历史范围与各版本适用关系后才能分段；不能缩小分母。',
                        owner='project_policy',kind='coverage',metric=metric,rules=m.get('rules',[]),details={'failure_code':'segment_global_dependency','actual_query':q,'segment':segment['period']})
                if node.get('op')=='in_period' or 'period' in node:
                    raise ProgramError(f'{segment["period"]} 的指标 {m.get("label",metric)} 使用相对核算期，尚不能证明应取本段还是全期；需明确该指标实际期间。',
                        owner='project_policy',kind='coverage',metric=metric,rules=m.get('rules',[]),details={'failure_code':'segment_global_dependency','segment':segment['period']})
    return month_key


def combine_basis(branches):
    """Merge actual branch program values, using exact funding arithmetic."""
    if not branches:raise ProgramError('没有完整已验收的规则区间',owner='scope_mapping',kind='coverage')
    projects={};objects={};evidence=[];exact=defaultdict(F);labels={};metric_fields={};checks={'projects':0,'population_rows':0,'arithmetic_checks':0,'funding_checks':0,'excluded':[]}
    digits=None;key_fields=None;covered=set();physical_sources={};risk={}
    with localcontext() as ctx:
        ctx.prec=40
        for segment,state,program,basis in branches:
            validate_partition_contract(segment,state,basis)
            if covered.intersection(segment['months']):raise ProgramError('规则生效月份重复进入核算',owner='scope_mapping',kind='coverage')
            covered.update(segment['months']);f=basis['funding']
            if digits is None:digits=f['summary_digits'];key_fields=basis['key_fields']
            if digits!=f['summary_digits'] or key_fields!=basis['key_fields']:
                raise ProgramError('各生效区间的项目身份粒度或总额展示精度不一致；需要明确全期身份及汇总口径',owner='hold_policy',kind='coverage',details={'failure_code':'segment_summary_policy'})
            dest={mid:'destination:'+label for mid,label in f['destinations'].items()}
            if len(set(dest.values()))!=len(dest):raise ProgramError('同一期间两种资金去向具有相同显示名，无法无歧义跨期合并',owner='hold_policy',kind='coverage')
            for mid,name in dest.items():labels[name]=f['destinations'][mid];exact[name]+=F(0)
            for field in ('total','payable','alloc','round_delta'):exact[field]+=F(0)
            for key,p in basis['projects'].items():
                if key in projects:raise ProgramError(f'同一业务对象跨区间重复：{key}',owner='scope_mapping',kind='duplicate',key=key)
                for source in p.get('sources',[]):
                    if source in physical_sources and physical_sources[source]!=key:
                        raise ProgramError(f'同一实际原始行在两个项目/制度区间被重复计入：{source}',owner='scope_mapping',kind='duplicate',key=key,location=source)
                    physical_sources[source]=key
                ec=program._contexts[key][1].metrics
                values={name:F(ec[f[name]]) for name in ('total','payable','alloc')};values['round_delta']=values['alloc']-values['payable']
                values.update({name:F(ec[mid]) for mid,name in dest.items()})
                if values['total']-sum((values[name] for name in dest.values()),F(0))!=values['payable'] or any(not _same(D(p[k]),values[k]) for k in ('total','payable','alloc','round_delta')):
                    raise ProgramError('区间资金明细与独立精确路径不一致',owner='hold_policy',kind='balance',key=key)
                for k,v in values.items():exact[k]+=v
                projects[key]={**p,'segment':segment['period'],'exact_alloc':[values['alloc'].numerator,values['alloc'].denominator],
                               'destinations':{dest[mid]:p['destinations'][mid] for mid in dest}}
                objects[key]=basis['objects'][key]
            for k in ('projects','population_rows','arithmetic_checks','funding_checks'):checks[k]+=basis['checks'][k]
            checks['excluded'].extend(basis['checks'].get('excluded',[]))
            metric_fields.update({segment['period']+'/'+k:v for k,v in basis['metric_fields'].items()})
            for mid,v in basis.get('indicator_confidence',{}).items():risk[segment['period']+'/'+mid]=v
            evidence.append({'period':segment['period'],'months':segment['months'],'rules_digest':fingerprint(segment['rules']),
                             'basis_digest':fingerprint(basis),'basis_review':state['receipts']['basis_review'],'projects':len(basis['projects'])})
        sums={k:_decimal(v) for k,v in exact.items()}
        totals={'可分配金额':_decimal(_round(exact['alloc'],digits,True))}
        totals.update({label:_decimal(_round(exact[k],digits,True)) for k,label in labels.items()})
        totals['提成总额']=_decimal(_round(exact['total'],digits,True))
        return {'projects':projects,'objects':objects,'key_fields':key_fields,'pool':sums['alloc'],'sums':sums,'totals':totals,
            'funding':{'total':'total','payable':'payable','alloc':'alloc','destinations':labels,'labels':{'total':'提成总额','alloc':'可分配金额'},'summary_digits':digits},
            'checks':checks,'metric_fields':metric_fields,'indicator_confidence':risk,'segment_evidence':evidence,
            'exact_sums':{k:[v.numerator,v.denominator] for k,v in exact.items()}}


def combine_settlements(branches,basis):
    """Aggregate exact contributions before the single global rounding step."""
    rows=[];names={};raw=defaultdict(F);amounts=defaultdict(F);project_raw=defaultdict(F);rounding=None;proof=[]
    for segment,state,s in branches:
        if state.get('adaptive_roster_contract',{}).get('person_plan') or s.get('person_basis') or s.get('funding_bridge'):
            raise ProgramError(f'{segment["period"]} 存在独立人员层系数、抵扣或封顶等计算，需要全期人员程序，而不是累加各段实发。',owner='roster',kind='coverage',details={'failure_code':'segment_person_program'})
        r=s['rounding'];policy=(r['when'],r['digits'])
        if rounding is None:rounding=policy
        if rounding!=policy:raise ProgramError('各有效区间的人员舍入时点/位数不同，需要明确本次跨期汇总的财务口径',owner='roster',kind='coverage',details={'failure_code':'segment_person_rounding','previous':rounding,'current':policy})
        when,digits=policy
        for row in s['rows']:
            if row['project'] not in basis['projects'] or basis['projects'][row['project']]['segment']!=segment['period']:
                raise ProgramError('角色记录不属于本次已确认的实际规则期间',owner='roster',kind='balance')
            exact=row.get('exact_raw')
            if not isinstance(exact,list) or len(exact)!=2:raise ProgramError('缺少逐角色独立精确贡献，不允许按已经舍入的月人员金额累计',owner='roster',kind='arithmetic')
            value=F(*exact);ident=(row['destination'],row['person_id'])
            if ident in names and names[ident]!=row['name']:raise ProgramError(f'同一人员身份 {ident[1]} 跨期对应不同姓名：{names[ident]} / {row["name"]}',owner='roster',kind='data')
            names[ident]=row['name'];raw[ident]+=value;amounts[ident]+=_round(value,digits,True) if when=='per_record' else value
            project_raw[row['project']]+=value;rows.append({**row,'segment':segment['period']})
        proof.append({'period':segment['period'],'rounding':r,'rows':len(s['rows'])})
    if rounding is None:raise ProgramError('没有经过验收的实际人员区间',owner='roster')
    when,digits=rounding
    with localcontext() as ctx:
        ctx.prec=40
        for key,p in basis['projects'].items():
            if project_raw[key]!=F(*p['exact_alloc']):raise ProgramError(f'项目 {key} 未完整归属实际人员及待分配',owner='roster',kind='balance',key=key)
        people=[{'id':pid,'name':names[(dest,pid)],'destination':dest,'raw':_decimal(raw[(dest,pid)]),
                 'amount':_decimal(v if when=='none' else _round(v,digits,True))} for (dest,pid),v in sorted(amounts.items())]
        allocated=sum((p['amount'] for p in people if p['destination']=='person'),D(0));pending=sum((p['amount'] for p in people if p['destination']=='pending'),D(0))
        return {'rows':rows,'people':people,'allocated':allocated,'pending':pending,'residual':basis['sums']['alloc']-allocated-pending,
                'rounding':{'when':when,'digits':digits,'rules_by_segment':proof},'checks':{'projects':len(basis['projects']),'role_rows':len(rows),
                'people':sum(p['destination']=='person' for p in people),'pending_categories':sum(p['destination']=='pending' for p in people)}}


def _branch(out,record):
    path=(Path(out)/record['relative']).resolve();root=(Path(out)/'segments').resolve()
    if not path.is_relative_to(root):raise ProgramError('规则区间案卷引用无效',owner='scope_mapping',kind='contract')
    return path


def replay_branch(out,record,*,settlement=False):
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.commission_chain import execution_profile,ADAPTIVE_MODE,basis_contract_digest
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.adaptive_rules import attach_authorized_rules,attach_image_authority
    from bonus_agent.adaptive_questions import attach_question_authority
    from bonus_agent.adaptive_images import attach_reviewed_images
    from bonus_agent.adaptive_compiler import replay_basis,replay_settlement
    child=_branch(out,record);case=cs.load_case(child);state=rv.state_of(case) or {}
    if not state or state.get('period') not in (record['period'],record['period'].replace('-','')) or state.get('profile')!=execution_profile(ADAPTIVE_MODE):
        raise ProgramError(f"{record['period']} 区间需要当前版本重验",owner='scope_mapping',kind='coverage')
    rv.validate_current(child,case,final=settlement)
    if state.get('active_rules',[])!=record['rules'] or state.get('receipts',{}).get('basis_review',{}).get('status')!='PASS':
        raise ProgramError('区间有效规则或独立总额复核凭据不完整',owner='basis_review',kind='coverage')
    paths=[Path(x['path']) for x in case['rounds'][-1]['source_inputs']]
    if cs.fingerprint(paths)!=state['files']:raise ProgramError('区间原始材料已改变',owner='scope_mapping',kind='material')
    cat=Catalog(paths);attach_authorized_rules(cat,state.get('active_rules',[]));attach_image_authority(cat,state.get('questions',[]))
    attach_question_authority(cat,state.get('questions',[]),state.get('question_scope'));attach_reviewed_images(cat,state)
    if settlement:
        if state.get('adaptive_roster_contract',{}).get('person_plan'):raise ProgramError('区间存在独立人员层程序，需要明确全期人员运算合同，不能按月实发相加',owner='roster',kind='coverage',details={'failure_code':'segment_person_program','period':record['period']})
        _,rnd,outputs=cs._checked_round(child)
        overrides=rv.recipient_overrides(rv.load(child),state['period'])
        p,b,s,_=replay_settlement(cat,deepcopy(state['adaptive_basis_contract']),deepcopy(state['adaptive_roster_contract']),state['period'],overrides=overrides,exact_records=True)
        actual=json.loads((child/outputs['details'][0]).read_text(encoding='utf8'))['settlement']
        stripped={**s,'rows':[{k:v for k,v in row.items() if k!='exact_raw'} for row in s['rows']]}
        if fingerprint(stripped)!=fingerprint(actual):raise ProgramError('区间个人结果的精确复算与正式结果不一致',owner='roster',kind='arithmetic')
        return state,p,b,s
    p,b,*_=replay_basis(cat,deepcopy(state['adaptive_basis_contract']),state['period'])
    if fingerprint(b)!=state.get('basis_digest') or (record.get('basis_digest') and record['basis_digest']!=state['basis_digest']) or (record.get('contract_digest') and record['contract_digest']!=basis_contract_digest(state)):
        raise ProgramError('区间完整金额或业务合同指纹不一致',owner='basis_review',kind='arithmetic')
    return state,p,b


def write_combined(path,basis,settlement=None):
    """Single cumulative workbook; original detailed segment files remain intact."""
    import xlsxwriter
    from openpyxl import load_workbook
    from tempfile import NamedTemporaryFile
    import os
    path=Path(path)
    with NamedTemporaryFile(dir=path.parent,suffix='.xlsx',delete=False) as temp:target=Path(temp.name)
    try:
        with xlsxwriter.Workbook(str(target),{'strings_to_formulas':False,'strings_to_urls':False}) as book:
            header=book.add_format({'bold':True,'bg_color':'#204965','font_color':'white','text_wrap':True})
            def sheet(name,fields):
                ws=book.add_worksheet(name);ws.write_row(0,0,fields,header);ws.freeze_panes(1,0);ws.set_column(0,len(fields)-1,20);return ws
            def cell(v):return float(v) if isinstance(v,D) else (json.dumps(v,ensure_ascii=False,default=str) if isinstance(v,(dict,list)) else v)
            summary=sheet('核算汇总',['实际金额项目','本期金额'])
            totals=dict(basis['totals'])
            if settlement:totals.update({'人员已归属':settlement['allocated'],'待分配':settlement['pending'],'人员汇总尾差':settlement['residual']})
            for i,(k,v) in enumerate(totals.items(),1):summary.write_row(i,0,[k,cell(v)])
            dest=basis['funding']['destinations'];metric_columns=list(basis['metric_fields'])
            project=sheet('项目核算底稿',['实际项目键','适用规则期间','提成总额','未舍入可分配','项目可分配金额','项目舍入差']+list(dest.values())+[basis['metric_fields'][k]+' ['+k.split('/',1)[0]+']' for k in metric_columns])
            for i,(key,p) in enumerate(basis['projects'].items(),1):
                values=[key,p['segment'],p['total'],p['payable'],p['alloc'],p['round_delta']]+[p['destinations'].get(k,D(0)) for k in dest]
                values.extend(p['metrics'].get(k.split('/',1)[1]) if k.startswith(p['segment']+'/') else None for k in metric_columns)
                project.write_row(i,0,[cell(v) for v in values])
            scope=sheet('制度适用区间',['期间','月份','实际制度版本指纹','独立核验金额指纹','项目数'])
            for i,s in enumerate(basis['segment_evidence'],1):scope.write_row(i,0,[s['period'],','.join(s['months']),s['rules_digest'],s['basis_digest'],s['projects']])
            if settlement:
                roles=sheet('角色分配',['实际项目键','规则期间','角色','人员唯一ID','姓名或去向','角色比例','个人份额','精确原始金额','去向','来源'])
                for i,r in enumerate(settlement['rows'],1):roles.write_row(i,0,[cell(v) for v in (r['project'],r['segment'],r['role'],r['person_id'],r['name'],r['role_rate'],r['share'],str(F(*r['exact_raw'])),r['destination'],r['source'])])
                people=sheet('人员汇总',['人员唯一ID','姓名或去向','去向','全期累计原值','本期金额'])
                for i,r in enumerate(settlement['people'],1):people.write_row(i,0,[r['id'],r['name'],r['destination'],str(r['raw']),cell(r['amount'])])
        # Compare every published monetary row, not just file existence.
        wb=load_workbook(target,read_only=True,data_only=True)
        try:
            from bonus_agent.adaptive_export import _money_equal
            digits=basis['funding']['summary_digits'];got=list(wb['项目核算底稿'].iter_rows(min_row=2,values_only=True))
            if len(got)!=len(basis['projects']):raise ProgramError('跨期报表项目数量回读不一致',owner='export',kind='check')
            for row,(key,p) in zip(got,basis['projects'].items()):
                if row[0]!=key or row[1]!=p['segment'] or any(not _money_equal(row[i],p[field],digits) for i,field in ((2,'total'),(3,'payable'),(4,'alloc'))):raise ProgramError('跨期报表实际项目金额回读不一致',owner='export',kind='check',key=key)
            got=list(wb['核算汇总'].iter_rows(min_row=2,values_only=True))
            if len(got)!=len(totals) or any(row[0]!=key or not _money_equal(row[1],value,max(digits,settlement['rounding']['digits'] if settlement else digits)) for row,(key,value) in zip(got,totals.items())):raise ProgramError('跨期报表总额回读不一致',owner='export',kind='check')
            if settlement:
                got=list(wb['人员汇总'].iter_rows(min_row=2,values_only=True))
                if len(got)!=len(settlement['people']) or any(tuple(row[:3])!=(p['id'],p['name'],p['destination']) or not _money_equal(row[4],p['amount'],settlement['rounding']['digits']) for row,p in zip(got,settlement['people'])):raise ProgramError('全期人员金额回读不一致',owner='export',kind='check')
        finally:wb.close()
        os.replace(target,path)
    finally:target.unlink(missing_ok=True)


def approve_segmented(out,case,scheme,digest,by):
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.commission_chain import SCHEME,execution_profile,basis_contract_digest,ADAPTIVE_MODE
    from bonus_agent.infra.atomic import write_text
    from datetime import datetime
    import time
    state=rv.state_of(case);rv.validate_current(out,case)
    if scheme!=SCHEME or not by.strip() or state.get('profile')!=execution_profile(ADAPTIVE_MODE):raise cs.ConfirmError('需要本版正式财务确认，当前程序或方案已变化')
    if state.get('status')!='AWAITING_TOTAL_CONFIRMATION' or rv.receipt_token(state)!=digest or state.get('receipts',{}).get('basis_review',{}).get('status')!='PASS':raise cs.ConfirmError('没有本版完整待确认的跨期总额')
    try:
        branches=[(r,*replay_branch(out,r)) for r in state['segment_records']]
        basis=combine_basis(branches)
    except (ProgramError,ValueError,OSError) as exc:raise cs.ConfirmError(f'跨期逐项复算失败：{exc}') from exc
    if fingerprint(basis)!=state['basis_digest']:raise cs.ConfirmError('全期金额与各实际规则区间独立复算不一致')
    record={'status':'PASS','scheme':scheme,'digest':state['basis_digest'],'token':digest,'contract':basis_contract_digest(state),
            'identity':state['identity'],'by':by,'at':datetime.now().isoformat(timespec='seconds'),'round':case['rounds'][-1]['n'],
            'segment_approvals':{r['period']:r['basis_digest'] for r in state['segment_records']}}
    state['approval']=record;state['status']='APPROVED';state['checkpoint_at']=time.time()
    case.setdefault('total_confirmations',[]).append(record);cs.save_case(out,case)
    rv.status_update(out,rv.active(rv.load(out)),'APPROVED',case['rounds'][-1]['n'])
    return record


def run_segmented(llm,files,material_files,out,*,scenario,period,segments,ledger,rule_store,old,answers,resume,max_tokens,max_steps,run_budget,on_step,should_stop,by):
    """Use the same real compiler/reviewer/engine for each actual interval.

    One parent approval binds every branch. Child continuation is authorized
    only by that recorded human approval, never by the model or by a target
    amount. Unconfirmed children are not delivered as final parent outputs.
    """
    import time,yaml
    from types import SimpleNamespace
    from bonus_agent import case as cs,commission_revision as rv
    from bonus_agent.agent import AgentResult,Workspace,run_agent,_code_version
    from bonus_agent.auto import build_inventory
    from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME,execution_profile,model_route_profile,basis_contract_digest,prior_approved_basis,approve_fixed
    from bonus_agent.commission_export import result_object
    from bonus_agent.extract_rules import Question
    from bonus_agent.recovery import RunBudget
    from bonus_agent.infra.atomic import write_text
    from bonus_agent.commission_artifacts import StateProjection
    from bonus_agent.llm import LLMError,RunBudgetError
    if out is None:raise ProgramError('不同规则生效期间需要可恢复的案卷目录',owner='scope_mapping',kind='contract')
    out=Path(out);previous=rv.state_of(old) or {};hashes=cs.fingerprint(files);profile=execution_profile(ADAPTIVE_MODE)
    identity=fingerprint({'files':hashes,'period':period,'segments':segments,'profile':profile,'model':model_route_profile(llm),'revision':rv.active_id(ledger)})
    revision=rv.active(ledger);rnd=cs.new_round(old,hashes);budget=run_budget or RunBudget(llm.usage.prompt_tokens+llm.usage.completion_tokens,max_tokens)
    budget.tighten(max_tokens);budget.bind(llm);started=time.monotonic();u0=vars(llm.usage).copy();steps=[];outputs={};results={};error='';diagnosis={}
    if resume and previous.get('identity')==identity and previous.get('segment_plan')==segments:state=deepcopy(previous)
    else:
        state={'mode':ADAPTIVE_MODE,'profile':profile,'identity':identity,'period':period,'files':hashes,'source_order':[p.name for p in files],
            'rule_store':rule_store,'segment_plan':deepcopy(segments),'segment_records':[], 'segment_questions':{},'questions':[],
            'active_rules':list({v['id']:v for seg in segments for v in seg['rules']}.values()),'revision_id':rv.active_id(ledger),
            'specs':{},'receipts':{},'node_receipts':{},'events':[],'confirmation_version':2}
        for segment in segments:
            sid=fingerprint([identity,segment])[:20];state['segment_records'].append({**deepcopy(segment),'id':sid,'relative':f'segments/{sid}'})
    ws=Workspace(llm,build_inventory(files));ws.workflow={'fixed_commission':state};ws.round=rnd['n'];ws.summary=f'{period} 按实际制度生效区间分段、全期人员原值累计核算';ws.report_required=True
    approved=bool(prior_approved_basis(state,old) and rv.approval_matches(state));state['status']='RUNNING'
    questions={q['id']:Question.model_validate(q) for q in state.get('questions',[])}
    if answers is None and (out/'questions.yaml').is_file() and resume:answers=yaml.safe_load((out/'questions.yaml').read_text('utf8')) or []
    cs.apply_answers(list(questions.values()),answers)
    parent_projection=StateProjection(out)
    def checkpoint():
        state['questions']=[q.model_dump(mode='json') for q in questions.values()];state['checkpoint_at']=time.time()
        write_text(out/'commission_checkpoint.json',json.dumps(parent_projection.project(state),ensure_ascii=False,separators=(',',':'),default=str))
    def progress(record,n,step):
        from copy import copy
        step=copy(step);step.tool=f'{record["period"]} / {step.tool}';steps.append(step)
        if on_step:on_step(len(steps),step)
    def collect_questions(record,child_state):
        for raw in child_state.get('questions',[]):
            root_id='seg-'+record['id']+'-'+raw['id'];q={**raw,'id':root_id,'text':f'【规则适用期间 {record["period"]}】'+raw['text']}
            questions[root_id]=Question.model_validate(q);state['segment_questions'][root_id]={'segment':record['id'],'child_id':raw['id']}
    def run_child(record):
        if should_stop and should_stop():raise ProgramError('已手动停止，保留已经完成的区间',owner='scope_mapping',kind='contract')
        if problem:=budget.check(llm):raise RunBudgetError(problem)
        if len(steps)>=max_steps:raise ProgramError(f'达到最大步数 {max_steps}，保留已完成的规则区间',owner='scope_mapping',kind='contract')
        child=_branch(out,record);child.mkdir(parents=True,exist_ok=True)
        rules_path=child/'effective_rule_versions.json';write_text(rules_path,json.dumps({'versions':record['rules']},ensure_ascii=False,default=str))
        child_scenario=SimpleNamespace(id=getattr(scenario,'id','sales_commission'),execution=ADAPTIVE_MODE,files=[],rule_store=rules_path,use_memory=getattr(scenario,'use_memory',False),
            memory_store=getattr(scenario,'memory_store',None),memory_requested=getattr(scenario,'memory_requested',None),period_confirmation=getattr(scenario,'period_confirmation',''))
        child_answers=[]
        for qid,link in state['segment_questions'].items():
            q=questions.get(qid)
            if link['segment']==record['id'] and q and q.answer and not q.withdrawn:
                child_answers.append({'id':link['child_id'],'answer':q.answer,'answered_by':q.answered_by,'answered_at':q.answered_at})
        result=run_agent(llm,files,child,scenario=child_scenario,period=record['period'],answers=child_answers,resume=True,max_steps=max_steps-len(steps),
            max_tokens=budget.max_tokens,run_budget=budget,on_step=lambda n,s:progress(record,n,s),should_stop=should_stop,by=by,
            partition_parent_period=period,partition_material_files=material_files)
        child_state=rv.state_of(cs.load_case(child)) or {};collect_questions(record,child_state)
        record.update(status=result.status,last_round=result.round,error=result.error)
        checkpoint()
        return result,child_state
    basis=None;settlement=None
    try:
        if revision and revision.get('status')=='REVISION_PENDING' and any(r['kind'] not in ('rule_change','material_correction') for r in revision.get('requests',[])):
            raise ProgramError('跨区间财务异议需定位到实际生效区间及原规则或材料；当前未提供可自动应用的分段修订合同，历史结果不作为本版交付。',owner='scope_mapping',kind='coverage',details={'failure_code':'segment_revision_scope'})
        branches=[]
        for record in state['segment_records']:
            child=_branch(out,record);child_case=cs.load_case(child);child_state=rv.state_of(child_case) or {}
            if not (child_state.get('basis_digest') and child_state.get('receipts',{}).get('basis_review',{}).get('status')=='PASS'):
                result,child_state=run_child(record)
                if result.status not in ('AWAITING_TOTAL_CONFIRMATION','APPROVED','OK'):
                    state['status']=result.status;error=result.error;diagnosis=result.failure_context;break
            if child_state.get('basis_digest'):
                record['basis_digest']=child_state['basis_digest'];record['contract_digest']=basis_contract_digest(child_state)
                child_state,p,b=replay_branch(out,record);branches.append((record,child_state,p,b))
                record['status']='BASIS_REVIEWED';checkpoint()
        if len(branches)==len(segments):
            basis=combine_basis(branches);digest=fingerprint(basis)
            if approved and (state.get('basis_digest')!=digest or state['approval'].get('segment_approvals')!={r['period']:r['basis_digest'] for r in state['segment_records']}):
                state.pop('approval',None);approved=False
            state['basis_view']=json.loads(json.dumps(basis,ensure_ascii=False,default=str));state['basis_digest']=digest
            state['receipts']['basis_review']={'status':'PASS','reviewer':'各实际制度区间独立模型+全期精确合并','confidence':'independent_branch_reviews_and_exact_union',
                'review':'每个实际月键只在适用制度区间计算一次；每段独立复核，完整精确资金图合并','segments':[{k:r[k] for k in ('period','basis_digest','contract_digest')} for r in state['segment_records']]}
            outputs['basis']=out/'总额预核算.xlsx';write_combined(outputs['basis'],basis)
            if not approved:state['status']='AWAITING_TOTAL_CONFIRMATION';ws.done=True
            else:
                settled=[]
                for record in state['segment_records']:
                    child=_branch(out,record);child_case=cs.load_case(child);child_state=rv.state_of(child_case)
                    if not rv.approval_matches(child_state):
                        with cs.case_lock(child):
                            child_case=cs.load_case(child);child_state=rv.state_of(child_case)
                            authority={'parent_period':period,'parent_identity':state['identity'],'parent_token':state['approval']['token'],'parent_basis_digest':digest,
                                       'approved_segment_digest':record['basis_digest'],'human':state['approval']['by'],'at':state['approval']['at']}
                            approve_fixed(child,child_case,SCHEME,rv.receipt_token(child_state),state['approval']['by'],parent_authority=authority)
                    if child_state.get('status')!='OK':
                        result,child_state=run_child(record)
                        if result.status!='OK':state['status']=result.status;error=result.error;diagnosis=result.failure_context;break
                    child_state,p,b,s=replay_branch(out,record,settlement=True)
                    if fingerprint(b)!=record['basis_digest']:raise ProgramError('人员阶段改变已经确认的规则区间总额',owner='roster',kind='balance')
                    settled.append((record,child_state,s));record['status']='OK';checkpoint()
                if len(settled)==len(segments):
                    settlement=combine_settlements(settled,basis)
                    state['receipts']['settlement_review']={'status':'PASS','reviewer':'各规则区间独立复核+精确归属累计','review':'逐项目原值归属守恒，实际身份和共同舍入口径经全期累计重验'}
                    outputs['excel']=out/'result.xlsx';write_combined(outputs['excel'],basis,settlement)
                    final=result_object(basis,settlement,state);results={SCHEME:{'R0':final}}
                    outputs['details']=out/'commission_details.json';write_text(outputs['details'],json.dumps({'basis':basis,'settlement':settlement},ensure_ascii=False,default=str,separators=(',',':')))
                    for name,obj in [('engine_results',{SCHEME:{'R0':final.to_dict()}}),('results',cs.digest(results))]:
                        outputs[name]=out/(name+'.json');write_text(outputs[name],json.dumps(obj,ensure_ascii=False,default=str))
                    state['status']='OK';ws.done=True
    except (ProgramError,LLMError,RunBudgetError,ValueError,OSError) as exc:
        error=str(exc);state['status']='FAILED';diagnosis={'identified':error,'item':'规则区间及全期合并','missing':'实际期间/全期计算合同或具体报错证据未通过检查','impact':'不发布未完整核验的跨期结果'}
        from bonus_agent.adaptive_recovery import record_stop
        from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
        category='budget' if isinstance(exc,RunBudgetError) else 'provider' if isinstance(exc,LLMError) else 'storage' if isinstance(exc,OSError) else 'contract'
        if isinstance(exc,ProgramError):
            state['adaptive_diagnostic']=exc.diagnostic();guidance=describe_adaptive_failure(state['adaptive_diagnostic']);diagnosis.update(cause=guidance['cause'],missing=guidance['problem'],repair=guidance['repair'])
        record_stop(state,epoch=identity,profile=profile,round_number=rnd['n'],category=category,owner=getattr(exc,'owner','segment_execution'),message=error,details=getattr(exc,'details',{}))
    if state['status']=='RUNNING':state['status']='FAILED';error=error or '规则区间尚未完整验收'
    if error:state['error']=error
    else:state.pop('error',None)
    state['events'].append({'round':rnd['n'],'node':'segment_execution','status':'PASS' if not error else 'FAIL','result':{'segments':[{k:r.get(k) for k in ('period','status','basis_digest','error')} for r in state['segment_records']]}})
    ws.questions=list(questions.values());pending=[q.model_dump(mode='json') for q in ws.questions if not q.answer and q.blocking and not q.withdrawn];checkpoint()
    usage={k:max(0,getattr(llm.usage,k,0)-u0.get(k,0)) for k in ('calls','prompt_tokens','completion_tokens','cached_tokens')};usage.update(steps=len(steps),secs=round(time.monotonic()-started),budget=budget.snapshot())
    outputs['chain']=out/'commission_chain.json';write_text(outputs['chain'],json.dumps(parent_projection.project(state),ensure_ascii=False,default=str,separators=(',',':')))
    outputs['questions']=out/'questions.yaml';write_text(outputs['questions'],yaml.safe_dump(state['questions'],allow_unicode=True,sort_keys=False))
    rnd.update(period=period,model=llm.name,code=_code_version(),execution_profile=profile,status=state['status'],error=error,usage=usage,failure_context=diagnosis,summary=ws.summary,
               pending=[q['id'] for q in pending],source_inputs=[{'name':p.name,'path':str(p),'hash':hashes[p.name]} for p in files],inputs=[str(p) for p in files],
               outputs={k:[p.name,cs.sha256(p)] for k,p in outputs.items()},drafts={},digest=cs.digest(results) if results else None,financial_digest=cs.financial_digest(results) if results else None,revision_id=rv.active_id(ledger))
    record=old or {'created':rnd['at'],'rounds':[]};record['rounds'].append(rnd);record['workspace']=cs.snapshot(ws,fixed_projection=parent_projection.project(state));outputs['case']=cs.save_case(out,record);cs.archive(out,rnd['n'],outputs)
    rv.status_update(out,revision,state['status'],rnd['n'],basis_digest=state.get('basis_digest'),confirmation_token=rv.receipt_token(state),error=error)
    ar=AgentResult(ws,steps,None,next(iter(results.values()))['R0'] if results else None,error,results=results,outputs=outputs,round=rnd['n'],usage=usage,pending=pending,failure_context=diagnosis)
    return ar
