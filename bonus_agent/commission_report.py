"""Versioned, model-free re-export of a finished fixed commission case.

A report format correction does not rescind or fabricate a financial
approval. Recompute the full frozen basis and settlement from the actual
sources, require exact equality, then publish a new report file alongside
the original approved round. Never overwrite the historical result.xlsx.
"""
from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from bonus_agent import case as cs, commission_revision as cr
from bonus_agent.commission_calculation import calculate_basis, calculate_settlement
from bonus_agent.commission_chain import NODE_ORDER, basis_contract_digest
from bonus_agent.commission_export import REPORT_FORMAT_VERSION, report_profile, write_workbook
from bonus_agent.commission_history import history_confirmation
from bonus_agent.commission_sources import Catalog
from bonus_agent.infra.atomic import write_text
from bonus_agent.recovery import fingerprint


REPORTS='report_versions'
MANIFEST='manifest.json'


def adaptive_report_profile(*,award=False):
    root=Path(__file__).parent
    if award:
        return fingerprint({name:cs.sha256(root/name) for name in
            ('commission_report.py','award_report.py','award_planner.py','award_sources.py')})
    files=[root/name for name in ('commission_report.py','adaptive_export.py','adaptive_report_contract.py','adaptive_report_eval.py','adaptive_report_layout.py')]
    files.append(root.parent/'bonus_core'/'report'/'xlcalc.py')
    return fingerprint({str(p.relative_to(root.parent)):cs.sha256(p) for p in files})


def _record_revision_evidence(old,new):
    """Only report fields may change on a report-only historical revision.

    Preserve the real dataset, physical source identities, record keys and
    raw input values. A corrected verified query can change included flags,
    reasons and derived row contributions without changing those raw facts.
    """
    old_views={v['id']:v for v in old['views']};new_views={v['id']:v for v in new['views']}
    if (len(old_views)!=len(old['views']) or len(new_views)!=len(new['views']) or set(old_views)!=set(new_views)):
        raise cs.ConfirmError('历史明细与当前实际记录视图不一致，不能作为仅报表修订。')
    result=[]
    for vid,before in old_views.items():
        after=new_views[vid]
        if any(fingerprint(before[k])!=fingerprint(after[k]) for k in ('dataset','record_keys','fields')):
            raise cs.ConfirmError(f'明细「{before["label"]}」实际源或唯一键合同发生变化，需要重新核验计算。')
        a={row['source']:row for row in before['rows']};b={row['source']:row for row in after['rows']}
        if len(a)!=len(before['rows']) or len(b)!=len(after['rows']) or set(a)!=set(b):
            raise cs.ConfirmError(f'明细「{before["label"]}」实际物理记录集合变化，不能沿用旧核算直接修订报表。')
        for source in a:
            raw=lambda r:{'fields':r['fields'],'record_key':r['record_key'],'source_excluded':r.get('source_excluded',False)}
            if fingerprint(raw(a[source]))!=fingerprint(raw(b[source])):
                raise cs.ConfirmError(f'真实记录 {source} 的原始值或身份变化，不能作为仅报表修订。')
        changed=sum(fingerprint(a[source])!=fingerprint(b[source]) for source in a)
        if changed or before['anchor']!=after['anchor']:
            result.append({'view':vid,'label':before['label'],'physical_records':len(a),'changed_report_rows':changed,
                'previous_anchor':before['anchor'],'current_anchor':after['anchor'],
                'previous_included':before['checks']['included'],'current_included':after['checks']['included'],
                'previous_row_digest':before['checks']['row_digest'],'current_row_digest':after['checks']['row_digest'],
                'raw_sources_and_values_unchanged':True})
    return result


def _rebuild_historical_report_evidence(catalog,program,basis,settlement,obligations,state,frozen,old_layout,layout):
    """Authenticate historical evidence, then compile the CURRENT report.

    The historical report receipt can contain an actual display defect.
    Do not demand unchanged old display semantics as a condition for
    correcting them. The caller has already proved exact financial replay.
    """
    from bonus_agent.adaptive_record_detail import record_output_rules,ordinary_output_rules,build_record_details,verify_record_details
    from bonus_agent.adaptive_outcome import requested_outcome_fields,build_outcome_explanations,verify_outcome_explanations
    from bonus_agent.adaptive_compiler import replay_output_evidence
    rules={k:v for k,v in obligations.items() if v['phase']=='export'};record_rules=record_output_rules(rules);revisions=[]
    old=frozen.get('record_details');receipt=state.get('adaptive_record_detail_proof')
    if old is not None or receipt:
        verify_record_details(old,old_layout.get('record_views',[]))
        if not receipt or receipt.get('digest')!=old['digest'] or receipt.get('contract_digest')!=old['contract_digest']:
            raise cs.ConfirmError('历史逐条明细的真实回执与冻结文件不一致。')
    if record_rules or layout.get('record_views'):
        current=build_record_details(program,basis,layout.get('record_views',[]),record_rules,catalog=catalog)
        verify_record_details(current,layout.get('record_views',[]))
        if old and old['digest']!=current['digest']:
            revisions.append({'kind':'record_detail','previous_digest':old['digest'],'current_digest':current['digest'],
                'views':_record_revision_evidence(old,current),'reason':'从原件和已核验资金依赖重建实际记录明细；旧报表保留。'})
        state['adaptive_record_detail_proof']={'digest':current['digest'],'contract_digest':current['contract_digest'],
            'views':[{'id':v['id'],'dataset':v['dataset'],'label':v['label'],'physical_records':v['checks']['physical_records'],
                      'included':v['checks']['included'],'row_digest':v['checks']['row_digest']} for v in current['views']]}
    old=frozen.get('outcome_explanations');receipt=state.get('adaptive_outcome_proof')
    if old is not None or receipt:
        # Frozen JSON preserves Decimal amounts as strings. Restore ONLY
        # the typed amount field for the existing verifier; its exact
        # serialized fingerprint and the actual approved amount must still
        # match. Do not reinterpret strings in raw identity/source fields.
        from decimal import Decimal
        historical=copy.deepcopy(old)
        if isinstance(historical,dict):
            for row in historical.get('rows',{}).values():
                if isinstance(row.get('amount'),str):row['amount']=Decimal(row['amount'])
        verify_outcome_explanations(historical,basis,old_layout['columns'])
        if not receipt or receipt.get('digest')!=old['digest']:raise cs.ConfirmError('历史结果说明的真实回执与冻结文件不一致。')
    fields=requested_outcome_fields(ordinary_output_rules(rules,record_rules)) if basis.get('primary_grain_proof') else []
    if fields or receipt:
        current=build_outcome_explanations(program,basis,fields)
        verify_outcome_explanations(current,basis,layout['columns'])
        if old and old['digest']!=current['digest']:
            revisions.append({'kind':'outcome_explanations','previous_digest':old['digest'],'current_digest':current['digest'],
                              'reason':'用当前实际资金分支及相同已核验项目原值重新生成报表说明。'})
        state['adaptive_outcome_proof']={'digest':current['digest'],'fields':fields,'objects':len(current['rows'])}
    state['adaptive_output_contract']=layout
    # The strict current-evidence replay remains unchanged for formal runs
    # and segmented consolidation. It now verifies the NEW report receipt,
    # not a claim that the historical display was already correct.
    return replay_output_evidence(catalog,program,basis,settlement,obligations,state),revisions


def reexport_fixed_case(out: Path,by: str):
    out=Path(out)
    if not str(by).strip():raise cs.ConfirmError('请记录实际报表修订人。')
    with cs.case_lock(out):
        case,rnd,outputs=cs._checked_round(out);state=cr.state_of(case)
        if not state or 'details' not in outputs or 'excel' not in outputs:
            raise cs.ConfirmError('仅支持已完成核验并留有核算明细的正式结果重新导出。')
        if state.get('receipts',{}).get('settlement_review',{}).get('status')!='PASS' or state.get('node_receipts',{}).get('export',{}).get('status')!='PASS':
            raise cs.ConfirmError('缺少原核算的最终核对或报表回读记录，无法重新导出。')
        details=out/outputs['details'][0];original=out/outputs['excel'][0]
        original_case_hash=cs.sha256(out/cs.CASE_FILE)
        frozen=json.loads(details.read_text(encoding='utf8'))
        paths=[Path(x['path']) for x in rnd['source_inputs']]
        if cs.fingerprint(paths)!=state['files']:raise cs.ConfirmError('实际来源已变化，不能按旧核验金额直接导出。')
        catalog=Catalog.for_saved_contract(paths,state);specs=copy.deepcopy(state['specs']);rules=state.get('active_rules',[])
        overrides=cr.recipient_overrides(cr.load(out),state['period'])
        if overrides!=state.get('recipient_overrides',[]):raise cs.ConfirmError('人员修订版本已变化，须重新核算。')
        award=False
        dynamic=state.get('mode')=='sales_commission_v2'
        if dynamic:
            from bonus_agent.adaptive_rules import attach_authorized_rules,attach_image_authority
            from bonus_agent.adaptive_questions import attach_question_authority
            from bonus_agent.adaptive_compiler import replay_settlement,saved_plan_kind
            from bonus_agent.adaptive_export import FORMAT,write_adaptive_workbook,default_layout,verify_explicit_output_fields
            from bonus_agent.adaptive_report_contract import derive_report_requirements,enforce_report_requirements,report_context
            attach_authorized_rules(catalog,rules)
            attach_image_authority(catalog,state.get('questions',[]),state.get('question_scope'))
            from bonus_agent.adaptive_images import attach_reviewed_images
            attach_reviewed_images(catalog,state)
            attach_question_authority(catalog,state.get('questions',[]),state.get('question_scope'))
            program,basis,settlement,obligations=replay_settlement(catalog,state['adaptive_basis_contract'],state['adaptive_roster_contract'],state['period'],overrides=overrides)
            kind=saved_plan_kind(state['adaptive_basis_contract'])
            award=kind=='award'
            if kind=='grid':
                # Re-export the verified operator ledger with its original formula layout.
                monthly=state['adaptive_basis_contract']['parts']['monthly']
                specs={**next(iter(monthly.values())),'monthly':monthly,'roster':state['adaptive_roster_contract']['spec']}
                dynamic=False
        else:
            for node in (*NODE_ORDER[:5],'roster'):cr.apply_rule_versions(catalog,specs[node],node,rules)
            if fingerprint(specs)!=fingerprint(state['specs']):raise cs.ConfirmError('当前规则合同与已核验合同不同，不能仅修订报表。')
            source_key=fingerprint(state['files'])[:16]
            basis=calculate_basis(catalog,specs,state['period'],context={
                'history_single_month_confirmed':history_confirmation(state.get('questions',[]),state['period'],source_key),'source_key':source_key})
            cr.attach_recipient_sources(catalog,overrides)
            settlement=calculate_settlement(catalog,specs['roster'],basis,state['period'],recipient_overrides=overrides)
        if fingerprint(basis)!=state['basis_digest'] or fingerprint(basis)!=fingerprint(frozen['basis']):
            raise cs.ConfirmError('逐项目复算与原批准的实际核算不一致；须发起财务修订，不能只更改报表。')
        if fingerprint(settlement)!=fingerprint(frozen['settlement']):
            raise cs.ConfirmError('逐角色/人员复算与原正式结果不一致；须重新核验人员金额。')
        if award:
            from bonus_agent.award_sources import Evidence
            from bonus_agent.award_report import reconcile_summary,workbook as write_award
            award_sources=Evidence(catalog,state)
            if award_sources.key!=state['adaptive_basis_contract']['parts']['evidence']:
                raise cs.ConfirmError('本案的来源、答复或适用范围已变化，无法直接重新导出。')
            if settlement.get('summary_only'):
                # Older approvals predate the local projection check. Verify on
                # this in-memory report only, without changing any case receipt.
                verified=reconcile_summary(state,basis,settlement)
                state={**state,'receipts':{**state['receipts'],'settlement_review':verified}}
        elif dynamic:
            # The new report uses the actual original output obligations and
            # the same frozen calculation. Old accepted report aliases are
            # not automatically correct just because their numbers existed.
            state=copy.deepcopy(state);old_layout=copy.deepcopy(state.get('adaptive_output_contract') or default_layout());layout=copy.deepcopy(old_layout)
            metrics,scope=report_context(state)
            requirements=derive_report_requirements(obligations,basis,settlement,metrics,scope,state['period'],program=program,catalog=catalog)
            corrections=enforce_report_requirements(layout,basis,settlement,requirements,metrics,repair=True)
            evidence,evidence_revisions=_rebuild_historical_report_evidence(catalog,program,basis,settlement,obligations,state,frozen,old_layout,layout)
            verify_explicit_output_fields(layout,basis,settlement,obligations)
        rid='report-'+datetime.now().strftime('%Y%m%d-%H%M%S')+'-'+uuid4().hex[:8]
        dest=out/REPORTS/rid;dest.mkdir(parents=True,exist_ok=False)
        final_confirmation=case.get('confirmed') or {}
        meta={'id':rid,'created_by':str(by).strip(),'created_at':datetime.now().isoformat(timespec='seconds'),
              'source_round':rnd['n'],'period':state['period'],'source_calculation_profile':state['profile'],
              'source_basis_digest':state['basis_digest'],'source_basis_contract':basis_contract_digest(state),
              'source_settlement_digest':fingerprint(settlement),'source_details_sha256':cs.sha256(details),
              'source_workbook_sha256':cs.sha256(original),'source_case_sha256':original_case_hash,
              'source_total_approval':state['approval'],'source_final_confirmation':final_confirmation if final_confirmation.get('round')==rnd['n'] else None,
              'format':FORMAT if dynamic else REPORT_FORMAT_VERSION,'export_profile':adaptive_report_profile(award=award) if dynamic else report_profile(),'provider_calls':0,
              'financial_amounts_changed':False,'new_financial_approval':False}
        workbook=dest/'result.xlsx'
        if award:
            proof=write_award(workbook,award_sources,state,basis,settlement)
            if adaptive_report_profile(award=True)!=meta['export_profile']:
                raise cs.ConfirmError('导出期间报表程序发生变化，请重新导出。')
        elif dynamic:
            proof=write_adaptive_workbook(workbook,basis,settlement,state,layout=layout,
                record_details=evidence.get('record_details'),outcome_details=evidence.get('outcome_explanations'),program=program,catalog=catalog)
            meta['report_corrections']=corrections
            meta['report_evidence_revisions']=evidence_revisions
            evidence_path=dest/'report_evidence.json'
            write_text(evidence_path,json.dumps({'report_contract':layout['report_requirements'],'corrections':corrections,
                'revisions':evidence_revisions,**evidence},ensure_ascii=False,indent=2,default=str))
            meta['report_evidence_sha256']=cs.sha256(evidence_path)
            if adaptive_report_profile()!=meta['export_profile']:raise cs.ConfirmError('报表生成过程中导出代码发生变化，未发布新版。')
        else:
            proof=write_workbook(workbook,basis,settlement,specs,state,catalog=catalog,report_metadata=meta)
            if proof['export_profile']!=meta['export_profile']:raise cs.ConfirmError('报表生成过程中导出程序版本发生变化，未发布新版。')
        if cs.fingerprint(paths)!=state['files'] or cs.sha256(details)!=outputs['details'][1] or cs.sha256(original)!=outputs['excel'][1] or cs.sha256(out/cs.CASE_FILE)!=original_case_hash:
            raise cs.ConfirmError('报表导出期间核验版本发生变化；未发布本版报表。')
        meta.update(status='PASS',workbook='result.xlsx',workbook_sha256=cs.sha256(workbook),readback=proof,
                    totals=frozen['basis']['totals'],project_count=len(basis['projects']),role_rows=len(settlement['rows']),
                    people=settlement['checks']['people'],source_recomputed_exactly=True)
        write_text(dest/MANIFEST,json.dumps(meta,ensure_ascii=False,indent=2,default=str))
        return workbook,meta


def read_report(path):
    """Validate an explicit historical report before serving it."""
    path=Path(path);manifest=path.parent/MANIFEST
    if path.name!='result.xlsx' or not manifest.is_file() or not path.is_file():raise cs.ConfirmError('没有已核验的报表修订文件。')
    meta=json.loads(manifest.read_text(encoding='utf8'))
    if meta.get('id')!=path.parent.name or meta.get('status')!='PASS' or meta.get('workbook')!=path.name or meta.get('workbook_sha256')!=cs.sha256(path):
        raise cs.ConfirmError('报表修订文件指纹不符，请重新导出。')
    if meta.get('report_evidence_sha256'):
        evidence=path.parent/'report_evidence.json'
        if not evidence.is_file() or cs.sha256(evidence)!=meta['report_evidence_sha256']:
            raise cs.ConfirmError('新版报表的实际验收证据指纹不符，请重新导出。')
    return meta


def reports_for_case(out,case):
    """Reports tied to another financial round stay visible as historical."""
    out=Path(out);root=out/REPORTS
    if not root.is_dir():return []
    last=((case or {}).get('rounds') or [{}])[-1];state=cr.state_of(case) or {};records=[]
    revision=cr.active(cr.load(out))
    for folder in sorted(root.iterdir(),reverse=True):
        if not folder.is_dir() or not (folder/MANIFEST).is_file():continue
        try:meta=read_report(folder/'result.xlsx')
        except (ValueError,OSError,cs.ConfirmError):continue
        current=(last.get('status')=='OK' and state.get('status')=='OK' and meta['source_round']==last.get('n')
                 and meta['source_basis_digest']==state.get('basis_digest') and meta['source_details_sha256']==last.get('outputs',{}).get('details',[None,None])[1]
                 and (not revision or (revision['status']=='OK' and state.get('revision_id')==revision['id'])))
        records.append({'metadata':meta,'current':bool(current),'relative':(folder/'result.xlsx').relative_to(out).as_posix()})
    return records
