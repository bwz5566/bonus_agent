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

    def _empty(self):return {'version':1,'scenario':self.scenario,'sources':{},'repairs':{}}

    def _load(self):
        if not self.path.is_file():return self._empty()
        try:
            data=json.loads(self.path.read_text('utf-8'))
            if data.get('version')!=1 or data.get('scenario')!=self.scenario or not isinstance(data.get('sources'),dict) or not isinstance(data.get('repairs'),dict):raise ValueError('记忆版本或场景不匹配')
            return data
        except (OSError,ValueError,AttributeError) as exc:
            self.warning='场景经验记录无法读取；本批按实际原文独立编制，不依赖历史。'+type(exc).__name__
            return self._empty()

    def source_candidates(self,units,files):
        result={};proof={}
        for uid,u in units.items():
            key=source_unit_key(u,files);r=self.data['sources'].get(key,{})
            if not r or r.get('status')!='case_validated' or r.get('proposal_digest')!=fingerprint(r.get('proposal')) or not r.get('review_receipt'):continue
            if r.get('source_sha')!=files.get(u['file']):continue
            result[uid]=deepcopy(r['proposal']);proof[uid]={'source_key':key,'source_sha':r['source_sha'],'review_receipt':r['review_receipt'],'prior_profile':r['profile'],'prior_period':r['period']}
        return result,proof

    def repair_hints(self,diagnostic):
        if isinstance(diagnostic,str):
            try:diagnostic=json.loads(diagnostic)
            except (ValueError,TypeError):return []
        if not isinstance(diagnostic,dict) or not diagnostic.get('owner') or not diagnostic.get('kind'):return []
        code=failure_code(diagnostic)
        matches=[r for r in self.data['repairs'].values() if r.get('status')=='case_validated' and r.get('code')==code and r.get('owner')==diagnostic['owner'] and r.get('proof')]
        matches.sort(key=lambda r:r.get('at',0),reverse=True)
        return [{k:r[k] for k in ('code','owner','steps','proof','profile') if k in r} for r in matches[:3]]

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
                'review_receipt':fingerprint(receipt),'profile':state['profile'],'period':state['period'],'at':now}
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
                latest['sources'].update(sources);latest['repairs'].update(lessons)
                for k,limit in [('sources',1500),('repairs',300)]:
                    latest[k]=dict(sorted(latest[k].items(),key=lambda kv:kv[1].get('at',0),reverse=True)[:limit])
                write_text(self.path,json.dumps(latest,ensure_ascii=False,default=str,indent=1));self.data=latest
        except (OSError,CaseBusyError) as exc:
            return {'status':'memory_save_deferred','sources':0,'repairs':0,'reason':type(exc).__name__}
        return {'status':'saved','sources':len(sources),'repairs':len(lessons),'digest':fingerprint(latest)}
