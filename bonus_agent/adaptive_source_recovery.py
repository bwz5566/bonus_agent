"""Resolve a conflicting independent source interpretation at its producer.

A source-first audit is a checked interpretation of actual evidence, not a
financial authorization. Another independent review may discover that it was
wrong. A comparison against the actual single-unit validator distinguishes
this disagreement from an invariant that the program must never override.
"""
from copy import deepcopy
import json
import re

from bonus_agent.adaptive_audit import VERSION, request_evidence
from bonus_agent.adaptive_rules import validate_independent_obligations
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


POLICY='source_obligation_reconciliation_v1'


def actual_disagreements(units,requested,independent,preflight):
    """Only reopen upstream evidence if the requested unit is itself valid.

    Mechanical source facts (literal formulas, exclusions, native rates,
    authorized rules, etc.) still constrain the validator. A proposal that
    cannot pass those checks is NOT grounds to withdraw source evidence.
    """
    result={}
    for uid,old in independent.get('units',{}).items():
        if uid not in units or uid not in requested.get('units',{}):continue
        one={uid:units[uid]};trial={'units':{uid:deepcopy(requested['units'][uid])}}
        try:preflight(one,trial)
        except (ProgramError,ValueError,TypeError,KeyError,IndexError):continue
        try:validate_independent_obligations(one,trial,{'units':{uid:old}})
        except ProgramError as exc:
            missing=exc.details.get('missing_independent_obligations',{}).get(uid,[])
            if missing:
                result[uid]={'previous_source_audit':deepcopy(old),'requested_source_interpretation':trial['units'][uid],
                             'actual_disputed_quotes':missing}
    return result


def reconciliation_key(unit,unit_key,*,epoch,profile,reviewer):
    # Stable across rule packet/chunk IDs but scoped to current real source,
    # financial answers, execution policy and reviewer. No case-specific IDs.
    return fingerprint({'policy':POLICY,'source':{k:v for k,v in unit.items() if k not in ('id','source_lines')},
        'unit_key':unit_key,'epoch':epoch,'profile':profile,'reviewer':reviewer})


def source_context(uid,unit,sources,limit=9000,*,cited_by=''):
    """Nearby full actual source units; no rule guessed from a title alone."""
    same=[(key,u) for key,u in sources.items() if u.get('file')==unit.get('file')]
    exact=[(key,u) for key,u in same if key!=uid and u.get('where')==unit.get('where')]
    index=next((i for i,(key,_) in enumerate(same) if key==uid),None)
    adjacent=same[max(0,index-2):index+3] if index is not None else []
    cited=[(key,u) for key,u in sources.items() if u.get('file') and u.get('where') and
           u['file'] in cited_by and re.search(re.escape(u['where'])+r'(?!\d)',cited_by)]
    selected={}
    for key,u in [*exact,*cited,*adjacent]:
        if key==uid or key in selected:continue
        fact={k:u[k] for k in ('file','where','text','active_text','title','table') if k in u}
        if len(json.dumps({**selected,key:fact},ensure_ascii=False,default=str))<=limit:selected[key]=fact
    return selected


def native_table_context(uid,unit,catalog,limit=6000):
    """Actual attached native tables, not a textual guess about a caption.

    A title may define the comparison axes of a rate table without creating
    a separate calculation. Preserve that relationship during adjudication.
    Oversized tables expose bounded genuine row context and remain subject
    to their own complete source/parameter audit; never call a preview full.
    """
    selected={}
    for tid,table in catalog.tables.items():
        if table.file!=unit.get('file') or table.sheet_name or not table.rows:continue
        linked=any(k==uid and text==unit.get('text') for k,text in table.title_sources)
        same_page=table.page and unit.get('where')==f'第{table.page}页'
        if not (linked or same_page):continue
        fact={'file':table.file,'origin':table.location(1,1),'title_is_actual_source':linked,
              'actual_row_count':len(table.rows),'actual_rows':[], 'complete':False}
        if linked:fact['attached_title_source']={'unit':uid,'text':unit['text']}
        if len(json.dumps({**selected,tid:fact},ensure_ascii=False,default=str))>limit:continue
        for n,row in enumerate(table.rows,1):
            entry={'row':n,'where':table.location(n,1),'cells':row}
            trial={**fact,'actual_rows':[*fact['actual_rows'],entry]}
            if len(json.dumps({**selected,tid:trial},ensure_ascii=False,default=str))>limit:break
            fact=trial
        fact['complete']=len(fact['actual_rows'])==len(table.rows)
        selected[tid]=fact
    return selected


def validated_resolution(record,uid,source,preflight):
    """A fresh response plus source revalidation, never a synthesized PASS."""
    if not isinstance(record,dict) or record.get('policy')!=POLICY:return None
    raw=record.get('raw_response');proof=record.get('semantic_review')
    if not isinstance(raw,dict) or not request_evidence(proof) or proof.get('decision')!='source_obligations' or proof.get('response_digest')!=fingerprint(raw):return None
    if record.get('source_digest')!=fingerprint(source) or not isinstance(raw.get('units'),dict) or set(raw['units'])!={uid}:return None
    current={'units':deepcopy(raw['units'])}
    try:preflight({uid:source},current)
    except (ProgramError,ValueError,TypeError,KeyError,IndexError):return None
    selected=current['units'][uid]
    if fingerprint(selected)!=record.get('selected_digest') or fingerprint(selected)!=fingerprint(record.get('selected')):return None
    return selected
def accepted_source_audit_units(units, response, preflight):
    """Retain only independently returned, individually validated units.

    A whole packet failure does not invalidate unrelated units, but a unit
    that has not been returned or cannot pass the current production gate
    must stay pending. The caller still validates the complete assembled
    packet before accepting a source audit.
    """
    from copy import deepcopy
    from bonus_core.engine.adaptive import ProgramError
    values=response.get('units') if isinstance(response,dict) else None
    if not isinstance(values,dict) or set(values)-set(units):return {},{}
    accepted={};failed={}
    for uid,unit in units.items():
        if uid not in values:continue
        candidate={'units':{uid:deepcopy(values[uid])}}
        try:preflight({uid:unit},candidate)
        except ProgramError as exc:failed[uid]=exc.diagnostic();continue
        except (ValueError,TypeError,KeyError,IndexError):continue
        accepted[uid]=candidate['units'][uid]
    # Do not hide a cross-unit conflict if every individual unit passes.
    if set(accepted)==set(units):return {},failed
    return accepted,failed


def audit_failure_signature(diagnostic, candidate):
    """An unimplemented expression remains the same failure across rewordings."""
    from bonus_agent.adaptive_diagnostics import semantic_failure_identity
    from bonus_agent.adaptive_recovery import candidate_progress
    from bonus_agent.recovery import fingerprint
    d=diagnostic.get('details') or {}
    if d.get('source_unit') and d.get('actual_source') and d.get('unresolved_source_formulas'):
        return fingerprint({'owner':diagnostic.get('owner'),'source':d['actual_source'],'unit':d['source_unit'],
                            'missing':sorted(d['unresolved_source_formulas'])})
    return fingerprint({'issue':semantic_failure_identity(diagnostic),'candidate':candidate_progress(candidate)})


def narrow_source_audit_packet(packet, pending):
    """Keep exact per-unit evidence and native context for the reduced scope."""
    from copy import deepcopy
    from bonus_agent.adaptive_source_semantics import select_native_context_links,select_native_table_row_scope
    result=deepcopy(packet);selected=set(pending);result['units']=deepcopy(pending)
    for k,v in list(result.items()):
        if k=='units' or not isinstance(v,dict):continue
        if k=='program_verified_native_source_contexts':
            result[k]=select_native_context_links(v,selected)
        elif k=='program_verified_native_table_row_scope':
            result[k]=select_native_table_row_scope(v,selected)
        elif isinstance(v.get('units'),dict):
            result[k]={**v,'units':{u:e for u,e in v['units'].items() if u in selected}}
        elif k.startswith(('program_verified_','program_observed_','actual_source_rechecks')):
            result[k]={u:e for u,e in v.items() if u in selected}
    return result
