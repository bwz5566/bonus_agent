"""Versioned, scoped source candidates and verified repair lessons.

This is retrieval, not authority. Exact current source bytes and physical
unit evidence are required before a historical *candidate* can be presented
for fresh validation and independent review. No prior ledger rows, amounts,
people, expected answers or arbitrary conversation history are stored here.
"""
from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import json
import time

from bonus_agent.adaptive_diagnostics import failure_code,model_repair_plan
from bonus_agent.infra.atomic import write_text
from bonus_agent.recovery import fingerprint


def _plain(value):return json.loads(json.dumps(value,ensure_ascii=False,default=str))


def memory_record_problem(section,record):
    """Corrupt/incomplete historical hints are never decision authority."""
    if not isinstance(record,dict):return '历史记录格式损坏'
    if record.get('status')!='case_validated':return '没有已验收的历史经验凭据'
    if section=='sources':
        proposal=record.get('proposal')
        if not isinstance(proposal,dict) or not isinstance(proposal.get('clauses'),list) or any(not isinstance(c,dict) for c in proposal['clauses']):return '历史原文解释格式不完整'
        if fingerprint(proposal)!=record.get('proposal_digest'):return '保存的历史解释与其核验摘要不一致'
        if not all(isinstance(record.get(k),str) and record[k] for k in ('source_sha','review_receipt','profile','period')):return '缺少原件或历史复核凭据'
    elif not isinstance(record.get('steps'),list) or not record.get('proof') or not record.get('code') or not record.get('owner'):
        return '缺少实际故障、修复步骤或核验凭据'
    return ''


def memory_record_time(record):
    try:return float(record.get('at',0) or 0)
    except (TypeError,ValueError,OverflowError):return 0.0


def source_unit_key(unit,files):
    if unit.get('authority') or unit.get('superseded_entirely') or unit.get('superseded_by'):return None
    file=unit.get('file');digest=files.get(file)
    if not digest:return None
    # Transient R/S/T ids depend on material order and are not identities.
    # Keep physical source coordinate, content/table context and file hash.
    return fingerprint({'sha256':digest,'file':file,**{k:unit[k] for k in ('where','text','active_text','title','table_header','row','structural_header','administrative_preamble','report_field_list','source_segment','image_proof') if k in unit}})


class AdaptiveMemory:
    def __init__(self,path,scenario):
        self.path=Path(path);self.scenario=str(scenario);self.warning='';self.data=self._load()

    def _empty(self):return {'version':1,'scenario':self.scenario,'sources':{},'repairs':{},'withdrawals':{'sources':{},'repairs':{}}}

    def _load(self):
        if not self.path.is_file():return self._empty()
        try:
            data=json.loads(self.path.read_text('utf-8'))
            if data.get('version')!=1 or data.get('scenario')!=self.scenario or not isinstance(data.get('sources'),dict) or not isinstance(data.get('repairs'),dict):raise ValueError('记忆版本或场景不匹配')
            if any(not isinstance(v,dict) for section in ('sources','repairs') for v in data[section].values()):raise ValueError('记忆条目格式不完整')
            withdrawn=data.setdefault('withdrawals',{'sources':{},'repairs':{}})
            if not isinstance(withdrawn,dict) or any(not isinstance(withdrawn.get(k),dict) for k in ('sources','repairs')):raise ValueError('记忆撤回记录不完整')
            return data
        except (OSError,ValueError,AttributeError) as exc:
            self.warning='场景经验记录无法读取；本批按实际原文独立编制，不依赖历史。'+type(exc).__name__
            return self._empty()

    def source_candidates(self,units,files):
        result={};proof={}
        for uid,u in units.items():
            key=source_unit_key(u,files);r=self.data['sources'].get(key,{})
            if key in self.data.get('withdrawals',{}).get('sources',{}):continue
            if not r or memory_record_problem('sources',r):continue
            if r.get('source_sha')!=files.get(u['file']):continue
            result[uid]=deepcopy(r['proposal']);proof[uid]={'source_key':key,'source_sha':r['source_sha'],'review_receipt':r['review_receipt'],'prior_profile':r['profile'],'prior_period':r['period']}
        return result,proof

    def repair_hints(self,diagnostic):
        if isinstance(diagnostic,str):
            try:diagnostic=json.loads(diagnostic)
            except (ValueError,TypeError):return []
        if not isinstance(diagnostic,dict) or not diagnostic.get('owner') or not diagnostic.get('kind'):return []
        code=failure_code(diagnostic)
        matches=[r for key,r in self.data['repairs'].items() if key not in self.data.get('withdrawals',{}).get('repairs',{}) and not memory_record_problem('repairs',r) and r.get('code')==code and r.get('owner')==diagnostic['owner']]
        matches.sort(key=memory_record_time,reverse=True)
        return [{k:r[k] for k in ('code','owner','steps','proof','profile') if k in r} for r in matches[:3]]

    def withdraw(self,selections,reason,actor):
        """User-authorized correction of advisory memory, never deletion.

        Keep the original candidate/proof and a durable tombstone. A later
        automated case cannot silently resurrect a memory the user disabled.
        Existing financial approvals and actual historical case logs remain
        unchanged; only future retrieval is affected.
        """
        from bonus_agent.case import case_lock
        if not isinstance(reason,str) or not reason.strip():raise ValueError('请写明为什么不再使用选中的历史经验')
        if not selections:raise ValueError('请先选择要停用的历史经验')
        if self.warning:raise ValueError(self.warning)
        with case_lock(self.path.parent/('.'+self.path.stem+'_lock')):
            latest=self._load()
            if self.warning:raise ValueError(self.warning)
            for section,key in selections:
                if section not in ('sources','repairs') or key not in latest[section]:raise ValueError('选中的历史经验已变化，请刷新后核对')
            count=0
            for section,key in selections:
                if key in latest['withdrawals'][section]:continue
                record=latest[section][key];proof={'reason':reason.strip(),'by':str(actor),'at':time.time(),'previous_digest':fingerprint(record),'effect':'停止未来参考，不改变历史财务结果'}
                latest['withdrawals'][section][key]=proof;record['status']='withdrawn';record['withdrawn']=proof;count+=1
            write_text(self.path,json.dumps(latest,ensure_ascii=False,default=str,indent=1));self.data=latest
        return count

    def remember_case(self,state,units):
        """Retain only proof-backed hints after an actually accepted run."""
        from bonus_agent.commission_revision import approval_matches
        from bonus_agent.case import case_lock,CaseBusyError
        if state.get('status')!='OK' or not approval_matches(state) or any(state.get('receipts',{}).get(k,{}).get('status')!='PASS' for k in ('basis_review','settlement_review')):return {'sources':0,'repairs':0,'status':'not_accepted'}
        sources={};lessons={};files=state['files'];now=time.time()
        for uid,proof in state.get('adaptive_rule_unit_proofs',{}).items():
            if uid not in units:continue
            u=units[uid];key=source_unit_key(u,files);receipt=proof.get('receipt',{});proposal=proof.get('proposal')
            if not key or proof.get('digest')!=fingerprint(u) or receipt.get('status')!='PASS' or not receipt.get('reviewer') or receipt.get('reviewer')=='程序' or not isinstance(proposal,dict):continue
            sources[key]={'status':'case_validated','source_sha':files[u['file']],'proposal':_plain(proposal),'proposal_digest':fingerprint(proposal),
                'review_receipt':fingerprint(receipt),'profile':state['profile'],'period':state['period'],'at':now,'source_location':{'file':u['file'],'where':u['where']}}
        for tid,t in state.get('repair_tickets',{}).items():
            if t.get('status')!='VERIFIED' or not t.get('resolution'):continue
            diag=t.get('diagnostic')
            if not isinstance(diag,dict):continue
            card=model_repair_plan(diag)
            if not card:continue
            key=fingerprint({'code':card['failure_code'],'owner':diag.get('owner'),'profile':state['profile'],'resolution_type':t['resolution'].get('type')})[:24]
            lessons[key]={'status':'case_validated','code':card['failure_code'],'owner':diag['owner'],'steps':card['repair_steps'],
                'proof':fingerprint({'ticket':tid,'resolution':t['resolution']}),'profile':state['profile'],'at':now}
        if self.warning:return {'sources':0,'repairs':0,'status':'memory_unavailable','warning':self.warning}
        try:
            # Multiple cases may complete together. Serialized read-merge-
            # replace avoids losing a verified lesson from the other case.
            with case_lock(self.path.parent/('.'+self.path.stem+'_lock')):
                latest=self._load()
                if self.warning:return {'sources':0,'repairs':0,'status':'memory_unavailable','warning':self.warning}
                sources={k:v for k,v in sources.items() if k not in latest['withdrawals']['sources']}
                lessons={k:v for k,v in lessons.items() if k not in latest['withdrawals']['repairs']}
                latest['sources'].update(sources);latest['repairs'].update(lessons)
                from bonus_agent.formula_drafts import accepted_drafts
                drafts=accepted_drafts(state,sources)
                if drafts:
                    prior=latest.get('formula_drafts')
                    if not isinstance(prior,dict):prior={}
                    # Only symbolic proposals. Withdrawing any supporting
                    # source disables every proposal that depends on it.
                    latest['formula_drafts']=dict(list({**prior,**drafts}.items())[-64:])
                for k,limit in [('sources',1500),('repairs',300)]:
                    disabled={key:v for key,v in latest[k].items() if key in latest['withdrawals'][k]}
                    active=[(key,v) for key,v in latest[k].items() if key not in disabled]
                    latest[k]={**dict(sorted(active,key=lambda kv:memory_record_time(kv[1]),reverse=True)[:limit]),**disabled}
                write_text(self.path,json.dumps(latest,ensure_ascii=False,default=str,indent=1));self.data=latest
        except (OSError,CaseBusyError) as exc:
            return {'status':'memory_save_deferred','sources':0,'repairs':0,'reason':type(exc).__name__}
        return {'status':'saved','sources':len(sources),'repairs':len(lessons),'digest':fingerprint(latest)}
