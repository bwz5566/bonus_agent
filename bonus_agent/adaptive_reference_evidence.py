"""Executable evidence for source comparisons and policy-table locators.

These are source observations, not target row counts or financial parameters.
Only complete literal source statements are recognized automatically.  Each
proof re-reads the current bound records and physical sources.  Policy
locators have a second, mandatory consumer check at final basis compilation.
"""
from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from pathlib import Path
import re

from openpyxl.utils.cell import column_index_from_string

from bonus_agent.adaptive_rules import normalized
from bonus_agent.adaptive_binding_evidence import _key_pairs,_physical_columns,_physical_subject
from bonus_agent.adaptive_sources import convert_value,physical_field_columns
from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


EFFECTS=frozenset(('reference_key_comparison','policy_source_index'))
_ENTITY=r'项目|合同|订单|对象|主对象|交易|人员|员工'
_COUNT=r'\d+|一|二|两|三|四|五|六|七|八|九|十'
_COUNTS=dict(zip('一二三四五六七八九十',range(1,11)))|{'两':2}


def _q(text):return re.sub(r'^(?:[-*]|\d+[.、)])','',normalized(text)).strip('。.;；')


def reference_observation(quote):
    """Parse a complete observed two-column comparison, not a count policy.

    Column letters, key arity, subject names and recorded observations come
    from the actual statement. The explicit non-target disclaimer is needed
    before treating its numbers as historical observations rather than an
    independently mandated input count. Unknown clauses stay normal rules.
    """
    q=_q(quote)
    m=re.fullmatch(
        r'按(?:本期|当期|本月|当月)(?:非零|有效)[^。；;]{1,30}(?:记录|明细)核对(?P<entity>'+_ENTITY+r')(?P<n>'+_COUNT+r')键。'
        r'(?:原始|实际)[^。；;]{1,40}的(?P<a>[A-Z]{1,3})[、,](?P<b>[A-Z]{1,3})两列(?P<heading>[^。；;，,]{1,40})在(?P<different>\d+)条(?:记录|明细)上不同[;；]'
        r'(?P<selected>[A-Z]{1,3})(?P<n2>'+_COUNT+r')键对(?P<subjects>[^。；;，,]{1,100})均能匹配完整的(?:本期|当期|本月|当月)(?P<full>\d+)个(?:'+_ENTITY+r')[,，]'
        r'(?P<other>[A-Z]{1,3})列只能匹配(?P<partial>\d+)个。'
        r'这里的(?:'+_ENTITY+r')数只是字段选择的覆盖证据[;；]从新材料重新计算[,，]不作为预设行数或验收目标',q)
    if not m:return None
    n=_COUNTS.get(m['n'],int(m['n']) if m['n'].isdigit() else 0)
    n2=_COUNTS.get(m['n2'],int(m['n2']) if m['n2'].isdigit() else 0)
    subjects=m['subjects'].split('、')
    if not n or n!=n2 or len(set(subjects))!=len(subjects) or m['a']==m['b'] or {m['selected'],m['other']}!={m['a'],m['b']}:return None
    return {'kind':'reference_key_comparison','entity':m['entity'],'key_count':n,'heading':m['heading'],
        'columns':[m['a'],m['b']],'selected':m['selected'],'subjects':subjects,
        'recorded_observations':{'different_rows':int(m['different']),'full':int(m['full']),'partial':int(m['partial'])},
        'counts_are_targets':False}


def policy_locator(quote):
    """Source index with optional linked applicability/evidence instruction."""
    q=_q(quote);m=re.fullmatch(r'(?P<topic>[^。;:]{1,80})的定位见(?P<document>[^。;:]{1,120}):(?P<entries>[^。;]+)(?:。(?P<tail>.+))?',q)
    if not m:return None
    entries=[]
    for part in re.split('[、,，]',m['entries']):
        p=re.fullmatch(r'([^。;:]{1,60}?)第(\d+)页',part)
        if not p or int(p[2])<1:return None
        entries.append({'label':p[1],'page':int(p[2])})
    if not entries or len({e['label'] for e in entries})!=len(entries):return None
    # Do not consume a real additional condition or policy just because a
    # paragraph begins with a page index. Only this procedural continuation
    # can share the index proof; all actual financial rules remain separate.
    tail=m['tail'] or ''
    if tail and not re.fullmatch(r'应读取实际页标题[、,][^。;]{1,90}等适用条件[;；]结合补充规则中明确的[^。;]{1,70}例外确认实际表行。不能以模型臆测的[^。;]{1,70}或页码代替原文适用范围',tail):return None
    if re.search(r'[=<>%]|四舍五入|归零|不参与|扣减|扣除|一律',q):return None
    return {'kind':'policy_source_index','topic':m['topic'],'document':m['document'],'entries':entries,'requires_execution_usage':True}


def reference_evidence_spans(raw):
    if proof:=reference_observation(raw) or policy_locator(raw):return [(0,len(raw),proof['kind'],proof)]
    # A locator on its own is still a real obligation when the rest of the
    # paragraph contains other unrecognized, non-procedural requirements.
    result=[]
    for m in re.finditer(r'[^。\n]+(?:。|$|\n)',raw):
        if p:=policy_locator(m.group()):result.append((m.start(),m.end(),p['kind'],p))
    return result


def explicit_recipient_sources(catalog,rules):
    """Only original, named workbook/column recipient directions.

    A sheet with names/amounts is not automatically a recipient source.
    Keep the named physical workbook authority independently of a sampled
    data mapping. Ambiguous or mixed directions are not guessed.
    """
    out=[];actual={s.file for s in catalog.sheets.values()}
    for rid,r in rules.items():
        if r.get('phase')!='roster':continue
        q=_q(r['quote'])
        for name in re.findall(r'《([^》]+\.(?:xlsx|xlsm|csv|json))》',q,re.I):
            names=[f for f in actual if normalized(f)==normalized(name)]
            # An explicit file may govern a particular role/share, rather
            # than all allocation data. Require an actual source column and
            # a positive recipient/portion direction, not an illustration.
            tail=q.split('《'+name+'》',1)[1]
            if len(names)>1 or not re.match(r'(?:[^。;]{0,30})[A-Z]{1,3}列',tail) or not re.search(r'姓名|人名|比例|份额|分配',tail) or not re.search(r'实际分配|即|为准|按|取|来自',tail):continue
            if re.match(r'(?:不|不得|禁止|例如|示例)',q):continue
            cols=list(dict.fromkeys(re.findall(r'([A-Z]{1,3})列',tail)))
            # Narrow rule scope is preserved; later allocation must use
            # this named source for the actual role governed by this quote.
            out.append({'rule':rid,'file':names[0] if names else name,'source_present':bool(names),'columns':cols,'quote':r['quote']})
    return out


def validate_named_recipient_contract(catalog,rules,datasets,roles):
    """The actual recipient consumer must use the financial source, too."""
    for authority in explicit_recipient_sources(catalog,rules):
        rid=authority['rule'];quote=normalized(authority['quote']);linked=[]
        for name,role in roles.items():
            rec=role.get('recipients',{});label=normalized(role.get('label','')).strip()
            if rid in role.get('rules',[]) or rid in rec.get('rules',[]) or label and label in quote:linked.append((name,rec))
        # A rule linked only to a rounding/global component isn't evidence
        # that the source-defined person/weight field actually executes.
        if not linked:
            raise ProgramError('原文指定实际姓名/份额工作簿，但没有对应到任何真实归属消费者',owner='roster',kind='coverage',rules=[rid],details={'failure_code':'recipient_source_authority','required_file':authority['file'],'required_columns':authority['columns']})
        proven=[];actual=[]
        for name,rec in linked:
            d=datasets.get(rec.get('dataset'),{});fields={rec.get('text_share')}
            fields.update(x.get(k) for x in rec.get('pairs',[]) for k in ('name','share','id'))
            fields.update(rec.get(k) for k in ('name','share','id') if isinstance(rec.get(k),str));fields.discard(None)
            cols=[(catalog.sheet(s).file,{c for f in fields for c in physical_field_columns(s,f)}) for s in d.get('sources',[])]
            actual.extend({'role':name,'file':f,'columns':sorted(c)} for f,c in cols)
            if cols and all(f==authority['file'] and set(authority['columns'])<=c for f,c in cols):proven.append(name)
        if not proven or any(normalized(roles[n].get('label','')) in quote and n not in proven for n,_ in linked):
            raise ProgramError('当前实际归属公式没有从本批规则指定的名单原件及姓名/份额列取值；不能改用历史金额或只引用条款编号',owner='roster',kind='binding',rules=[rid],details={'failure_code':'recipient_source_authority','required_file':authority['file'],'required_columns':authority['columns'],'actual_sources':actual})


def _label_equal_or_part(label,actual):
    return normalized(label).casefold() in normalized(actual).casefold()


def _known_recipient_subject(subject,authorities):
    names={a['file'] for a in authorities if _label_equal_or_part(subject,a['file'])}
    return next(iter(names)) if len(names)==1 else None


def _comparison_field(main,pop,demand):
    candidates=[]
    for f in pop['keys']:
        cols=[physical_field_columns(src,f) for src in main['sources']]
        if cols and all(c==cols[0] for c in cols) and len(cols[0])==1 and cols[0][0] in demand['columns']:
            candidates.append((f,cols[0][0]))
    return candidates[0] if len(candidates)==1 else None


def _comparison_pairs(cat,scope,dataset,demand):
    pairs=_key_pairs(cat,scope,dataset)
    if pairs:return pairs
    # Occurrence suffixes of duplicate literal headings identify physical
    # columns, not separate business concepts. When the current comparison
    # actually selects the other occurrence, uniquely match that semantic
    # key by the original heading, then compare the actual values below.
    pop=scope['population'];main=scope['datasets'][pop['dataset']];actual=_comparison_field(main,pop,demand)
    if not actual:return None
    field,_=actual;left=_physical_columns(cat,dataset);right=_physical_columns(cat,main);pairs={}
    for k in pop['keys']:
        labels={x['heading'] for x in right.get(k,[])};kind=main['fields'][k]['kind']
        found=[]
        for f,cols in left.items():
            fk=dataset['fields'][f]['kind'];names={c['heading'] for c in cols}
            if fk!=kind and {fk,kind}!={'id','text'}:continue
            if (k==field and all(re.fullmatch(re.escape(demand['heading'])+r'\d*',n) for n in names)) or names==labels or kind=='month' and fk=='month':found.append(f)
        if len(found)!=1:return None
        pairs[found[0]]=k
    if len(pairs)!=len(pop['keys']) or dataset['grain']['kind']=='unique' and not set(pairs)<=set(dataset['grain']['keys']):return None
    return pairs


def _physical_key_projection(cat,main,pop,fields,target_sheet,*,demand=None):
    """Find exactly the physical headings of all actual keys on a source."""
    source_fields=_physical_columns(cat,main);candidates=[]
    for h in sorted(set([1,*target_sheet.header_candidates(6)])):
        spec={'header_row':h};headers=[normalized(x) if x is not None else '' for x in target_sheet.header_values(spec)]
        cols={}
        for f,k in fields.items():
            labels={x['heading'] for x in source_fields.get(k,[])}
            found=[]
            for i,head in enumerate(headers):
                label=head+str(headers[:i+1].count(head)) if head and headers.count(head)>1 else head
                compared=_comparison_field(main,pop,demand) if demand else None
                if label in labels or compared and k==compared[0] and re.fullmatch(re.escape(demand['heading'])+r'\d*',label):found.append(i+1)
            if len(found)!=1:break
            from openpyxl.utils import get_column_letter
            cols[f]=get_column_letter(found[0])
        if len(cols)==len(pop['keys']) and len(set(cols.values()))==len(cols):candidates.append({'sheet':target_sheet.id,'header_row':h,'columns':cols})
    return candidates[0] if len(candidates)==1 else None


def attach_confirmed_existing_relationships(cat,scope,reference,rules):
    """A real answer confirming an already-correct relationship needs coverage.

    Bind the new rule ID only when its actual authoritative answer names the
    same two affirmative physical columns, quotes an original rule already
    consumed by the relation, and its verified question evidence locates
    both actual sources. This never changes a key, value, aggregation, or
    reference table. The full edited contract still requires fresh review.
    """
    from bonus_agent.adaptive_review_packets import _rule_ids
    datasets={**scope.get('datasets',{}),**reference.get('datasets',{})}
    covered=_rule_ids(reference);proofs={}
    def direct(ds,field):
        result=[]
        for source in ds.get('sources',[]):
            col=source.get('columns',{}).get(field)
            if isinstance(col,dict):col=col.get('column')
            if not isinstance(col,str) or not isinstance(source.get('header_row'),int):continue
            sheet=cat.sheet(source);h=source['header_row'];ci=column_index_from_string(col)
            result.append({'file':sheet.file,'sheet':sheet.name,'col':col,'header':h,'heading':str(sheet.literal(h,ci,display=True)),
                           'location':f'{sheet.file}/{sheet.name}!{col}{h}'})
        return result
    def original_evidence(e):
        if not e.get('ok') or e.get('kind')!='original_quote' or not e.get('quote'):return False
        return any(not u.get('authority') and e.get('file') in (u.get('file','')+' / '+u.get('where',''),u.get('file','')+'/'+u.get('where',''))
                   and normalized(e['quote']) in normalized(u.get('text','')) for u in cat.blocks.values())
    for rid,rule in rules.items():
        if rule.get('phase')!='reference_mapping' or rid in covered:continue
        unit=cat.blocks.get(rule.get('unit'),{});a=unit.get('authority') or {}
        text=a.get('value')
        if a.get('kind')!='question_answer' or a.get('owner')!='reference_mapping' or not isinstance(text,str) or not text.strip():continue
        if rule.get('source',{}).get('where')!=a.get('id') or normalized(rule.get('quote','')) not in normalized(text):continue
        raw=normalized(text)
        # Confirmation is an affirmative relationship declaration. A quoted
        # negative alternative alone can never prove its selected columns.
        first=re.split(r'不改用|不使用|不按|不得|不要|不能|不取|而非|不是',raw,maxsplit=1)[0]
        if re.search(r'改为|改用|替换|重新计算|汇总金额|扣减|调整比例',first):continue
        cited=[normalized(q) for q in re.findall(r'[“「"]([^”」"]+)[”」"]',text) if len(normalized(q))>=6]
        if not cited:continue
        evidence=a.get('evidence',[]);actual_original=[e for e in evidence if original_evidence(e)]
        actual_physical=[e for e in evidence if e.get('ok') and e.get('kind')=='physical_cell' and e.get('quote')]
        if not actual_original or not actual_physical:continue
        matches=[]
        for dsid,ds in reference.get('datasets',{}).items():
            for rel in ds.get('relationships',[]):
                target=rel.get('target')
                if target not in datasets:continue
                existing=[r for r in rel.get('rules',[]) if r in rules and r!=rid and rules[r].get('source',{}).get('file')!='本批实际财务答复'
                          and any(q in normalized(rules[r].get('quote','')) for q in cited)]
                if len(existing)!=1:continue
                for f,tf in zip(rel.get('fields',[]),rel.get('target_fields',[])):
                    local=direct(ds,f);other=direct(datasets[target],tf)
                    if len(local)!=1 or len(other)!=1:continue
                    l,t=local[0],other[0]
                    if not any(e['file']==l['location'] and normalized(e['quote'])==normalized(l['heading']) for e in actual_physical):continue
                    if not any(t['file'] in re.findall(r'《([^》]+)》',e['quote']) and
                           re.search(r'(?<![A-Z])'+re.escape(t['col'])+r'列',normalized(e['quote'])) for e in actual_original):continue
                    pattern=r'(?<![A-Z])'+re.escape(l['col'])+r'列[^。；;]{0,80}(?:对应|匹配|关联)[^。；;]{0,80}(?<![A-Z])'+re.escape(t['col'])+r'列'
                    if not re.search(pattern,first):continue
                    matches.append((rel,{'kind':'confirmed_existing_physical_relationship','question':a['id'],'answer_digest':fingerprint(text),
                         'rule':rid,'original_relationship_rule':existing[0],'original_quote':rules[existing[0]]['quote'],
                         'dataset':dsid,'field':f,'target':target,'target_field':tf,'local_source':l,'target_source':t,
                         'meaning':'真实答复仅确认候选已存在的真实关联；补齐该答复的执行规则引用，不修改任何关联字段、来源、值或金额。'}))
        if len(matches)==1:
            rel,proof=matches[0];rel['rules']=list(dict.fromkeys(rel.get('rules',[])+[rid]));proofs[rid]=proof;covered.add(rid)
    return proofs


def prepare_authoritative_key_views(cat,scope,reference,rules):

    """A source audit needs keys, not stale person/workpaper amounts.

    When an actual source-comparison rule requires a named roster that is
    independently designated by a current recipient rule, a wrong roster
    candidate can be replaced with a *key-only* view of that real workbook.
    Never remove an actual non-key basis/check/relationship dependency or
    infer its amount/share conversion. Person fields are bound separately.
    """
    pop=scope['population'];main=scope['datasets'][pop['dataset']];auth=explicit_recipient_sources(cat,rules);changes=[]
    for rid,r in rules.items():
        if r.get('source_effect')!='reference_key_comparison':continue
        demand=reference_observation(r['quote'])
        if not demand:continue
        for subject in demand['subjects']:
            wanted=_known_recipient_subject(subject,auth)
            if not wanted:continue
            candidates=[(n,d) for n,d in reference['datasets'].items() if _physical_subject(cat,d,subject)]
            correct=[n for n,d in candidates if all(cat.sheet(s).file==wanted for s in d['sources'])]
            if len(candidates)!=1 and not correct:continue  # normal evidence gate reports absence/ambiguity
            for name,data in candidates:
                pairs=_comparison_pairs(cat,scope,data,demand)
                if not pairs or set(pairs)!=set(data.get('grain',{}).get('keys',[])):continue
                if any(s.get('skip') or s.get('row_scope') or s.get('excluded_ranges') or s.get('unpivot') or s.get('constants')
                       or s.get('start_row',s['header_row']+1)!=s['header_row']+1
                       or s.get('end_row',len(cat.sheet(s).rows))!=len(cat.sheet(s).rows) for s in data['sources']):continue
                other=set(data['fields'])-set(pairs)
                if not other and (name in correct or correct):continue
                used=[f for f in other if any(rules.get(x,{}).get('phase')!='roster' for x in data['fields'][f].get('rules',[]))]
                relations=[rel for d in [*scope['datasets'].values(),*reference['datasets'].values()] for rel in d.get('relationships',[]) if rel.get('target')==name and set(rel.get('target_fields',[]))&other]
                # An actual all-table quality requirement or a non-key
                # monetary/lookup dependency forbids a key-only projection.
                global_quality=any(r.get('binding_assertions') or r.get('source_effect') in ('input_quality_contract','physical_schema_manifest') for r in rules.values())
                if global_quality or used or relations or reference.get('checks') or any(set(rel.get('fields',[]))&other for rel in data.get('relationships',[])):
                    if name in correct:continue
                    raise ProgramError('当前绑定采用了其他人员名单，但实际规则指定另一份原件；已有非键依赖不能直接移除，须逐项核对真实来源',owner='reference_mapping',kind='binding',dataset=name,rules=[rid],details={'failure_code':'recipient_source_authority','required_file':wanted,'actual_sources':[cat.sheet(s).file for s in data['sources']],'nonkey_dependencies':used})
                if correct:
                    # Preserve distinct supporting inputs and physical row
                    # identities, but do not read their historical payouts.
                    options=[{**s,'columns':{k:v for k,v in s['columns'].items() if k in pairs}} for s in data['sources']]
                else:
                    options=[x for s in cat.sheets.values() if s.file==wanted and (x:=_physical_key_projection(cat,main,pop,pairs,s,demand=demand))]
                    if len(options)!=1:continue
                before=deepcopy(data);data['fields']={k:v for k,v in data['fields'].items() if k in pairs};data['sources']=options
                data['label']=('实际规则指定原件的主对象键视图：' if not correct or name in correct else '辅助名单的主对象键视图：')+cat.sheet(options[0]).file
                if data==before:continue
                changes.append({'rule':rid,'dataset':name,'old_sources':[cat.sheet(s).file+'/'+cat.sheet(s).name for s in before['sources']],
                    'actual_sources':options,'deferred_nonkey_fields':sorted(other),'authority':[x for x in auth if x['file']==wanted],
                    'reason':'仅建立当前实际键匹配证明；人员份额仍须在归属节点按真实原件重新编译与独立复核'})
    return changes


def _loc(sheet,src,field,row):
    col,=physical_field_columns(src,field)
    return f'{sheet.file}/{sheet.name}!{col}{row}'


def prove_reference_comparison(cat,datasets,inputs,pop,period,rule,demand,*,authorities=()):
    """Compile a literal recognition to the common physical-key proof."""
    from bonus_agent.source_proofs import execute_key_comparison
    rid=rule['id'];scope={'datasets':datasets,'population':pop};main=datasets[pop['dataset']];keys=pop['keys']
    def fail(msg,*,owner='reference_mapping',**detail):
        raise ProgramError(msg,owner=owner,kind='binding',rules=[rid],details={'failure_code':'source_key_comparison','actual_rule':rule['quote'],'demand':demand,**detail})
    if len(keys)!=demand['key_count']:fail('实际主对象键数与原文核对的真实键不一致',owner='scope_mapping',actual_keys=keys)
    columns=demand['columns'];binding=_comparison_field(main,pop,demand)
    if binding is None:fail('原文要求核对的两列都没有唯一进入真实主对象键',owner='scope_mapping',candidate_columns=columns,actual_key_bindings=[{k:physical_field_columns(s,k) for k in keys} for s in main['sources']])
    field,selected=binding;other=next(x for x in columns if x!=selected)
    refs=[]
    for subject in demand['subjects']:
        hits=[(n,d,pairs) for n,d in datasets.items() if n!=pop['dataset'] and _physical_subject(cat,d,subject) and (pairs:=_comparison_pairs(cat,scope,d,demand))]
        if wanted:=_known_recipient_subject(subject,authorities):
            actual=[n for n,d,_ in hits if all(cat.sheet(s).file==wanted for s in d['sources'])]
            if not actual:fail('当前实际名单键来源不是本批规则明确指定的原件',subject=subject,required_file=wanted,actual_sources=[cat.sheet(s).file for _,d,_ in hits for s in d['sources']])
            hits=[x for x in hits if x[0] in actual]
        if len(hits)!=1:fail('原文要求逐个实际参考来源核对完整键；当前无法唯一找到该来源和键关系',subject=subject,candidate_datasets=[n for n,_,_ in hits])
        n,d,pairs=hits[0];refs.append({'dataset':n,'key_map':{k:f for f,k in pairs.items()},'subject':subject})
    observed,paths=execute_key_comparison(cat,datasets,inputs,pop,period,rule,field=field,
        alternatives={other:{str(i):other for i,_ in enumerate(main['sources'])}},references=refs,
        selected_label=selected,expected_header=demand['heading'])
    return {'kind':demand['kind'],'actual_rule':rule['quote'],'selected_column':selected,'historically_observed_column':demand['selected'],'actual_key_field':field,
        'actual_key_counts':observed['actual_key_counts'],'different_rows':observed['different_rows'][other],
        'different_examples':observed['different_examples'][other],'references':observed['references'],'recorded_observations_not_targets':demand['recorded_observations']},paths


def _label_tokens(label):
    return [x for x in re.split(r'[\s_\-/、,，]+|相关|地区|区域|国家区',normalized(label).casefold()) if x]


def _label_matches(label,title):
    tokens=_label_tokens(label);t=normalized(title).casefold()
    return bool(tokens) and all((bool(re.search(r'(?<![a-z0-9])'+re.escape(x)+r'(?![a-z0-9])',t)) if x.isascii() and x.isalnum() and len(x)<=2 else x in t) for x in tokens)


def prove_policy_index(cat,rule,demand):
    doc=demand['document'];files={t.file for t in cat.tables.values() if not t.sheet_name}
    exact={f for f in files if normalized(Path(f).stem) in normalized(doc) or normalized(f) in normalized(doc)}
    if not exact and re.search(r'PPT|幻灯片',doc,re.I):exact={f for f in files if Path(f).suffix.lower() in ('.pptx','.ppt')}
    def fail(msg,**detail):raise ProgramError(msg,owner='reference_mapping',kind='material',rules=[rule['id']],details={'failure_code':'policy_source_index','actual_material_conflict':True,'actual_rule':rule['quote'],**detail})
    if len(exact)!=1:fail('制度页索引不能唯一定位当前实际制度文件',document=doc,actual_files=sorted(exact))
    file=next(iter(exact));entries=[];paths=[]
    for e in demand['entries']:
        tables=[(tid,t) for tid,t in cat.tables.items() if t.file==file and t.page==e['page'] and not t.sheet_name and t.rows and _label_matches(e['label'],t.title)]
        if len(tables)!=1:fail('制度原文索引的类别和实际页标题/表不能唯一对应',declared=e,actual_tables=[{'id':tid,'title':t.title,'page':t.page} for tid,t in cat.tables.items() if t.file==file and t.page==e['page']])
        tid,t=tables[0];entries.append({**e,'table':tid,'file':file,'actual_title':t.title,'origin':t.location(1,1),'header':t.rows[0]});paths.append(['policy_catalog','tables',tid])
    return {'kind':demand['kind'],'actual_rule':rule['quote'],'entries':entries,'usage_pending':True},paths


def verify_policy_index_usage(receipts,metrics,schedules,financial_ids,parameters=None):
    """No final coverage for a source index unless actual money uses it."""
    tiers=[]
    def walk(x,mid):
        if isinstance(x,dict):
            if set(x)=={'tier'}:tiers.append((mid,x['tier']))
            else:
                for v in x.values():walk(v,mid)
        elif isinstance(x,list):
            for v in x:walk(v,mid)
    # A set's iteration order changes across Python processes. This receipt
    # is part of the published basis fingerprint, so independent axes must
    # have a stable order even though their financial dependencies form a set.
    for mid in sorted(financial_ids):
        if mid in metrics:walk(metrics[mid]['expr'],mid)
    def tables(s):
        result=set()
        def collect(x):
            if isinstance(x,dict):
                if isinstance(x.get('table'),str):result.add(x['table'])
                for v in x.values():collect(v)
            elif isinstance(x,list):
                for v in x:collect(v)
        collect(s);return result
    for rid,item in receipts.items():
        evidence=item['execution_evidence']
        if evidence['kind']!='policy_source_index':continue
        wanted={e['table'] for e in evidence['entries']};used=set();dispatch=[]
        if evidence.get('usage_contract')=='parameters':
            # Other awards may use a fixed amount, limit or coefficient
            # directly, not a sales tier. Prove actual parameter dependency,
            # not merely the existence of an indexed table or a same value.
            def refs(value):
                if isinstance(value,dict):
                    if set(value)=={'param'}:return {value['param']}
                    return set().union(*(refs(x) for x in value.values()))
                if isinstance(value,list):return set().union(*(refs(x) for x in value))
                return set()
            for mid in sorted(financial_ids):
                if mid not in metrics:continue
                for param in sorted(refs(metrics[mid]['expr'])):
                    actual=tables((parameters or {}).get(param,{}));matched=actual&wanted
                    if matched:
                        used|=matched;dispatch.append({'metric':mid,'parameter':param,'tables':sorted(matched)})
            if wanted-used:
                raise ProgramError('原文索引的制度表没有通过真实参数进入资金依赖，定位成功不代表实际使用',owner='project_policy',kind='coverage',rules=[rid],details={'failure_code':'policy_source_index','missing_actual_tables':sorted(wanted-used),'actual_dispatch':dispatch})
            evidence.update(usage_pending=False,actual_dispatch=dispatch)
            item['components'].extend({'phase':'project_policy','path':['metrics',mid,'expr']} for mid in sorted({x['metric'] for x in dispatch}))
            continue
        for mid,t in tiers:
            cases=t.get('cases',[]) or ([{'schedule':t['schedule'],'values':[]}] if 'schedule' in t else [])
            if not any(tables(schedules.get(case.get('schedule'),{}))&wanted for case in cases):continue
            for case in cases:
                actual=tables(schedules.get(case.get('schedule'),{}))
                used|=actual&wanted
                values=case.get('values',[]);direct={e['table'] for e in evidence['entries'] if any(isinstance(v,str) and _label_matches(e['label'],v) for v in values)}
                if len(direct)==1 and direct!=actual:
                    raise ProgramError('实际类别对应的制度页与原文索引冲突，不能仅因费率恰好相同而通过',owner='project_policy',kind='binding',metric=mid,rules=[rid],details={'failure_code':'policy_source_index','actual_values':values,'actual_tables':sorted(actual),'required_tables':sorted(direct)})
                dispatch.append({'metric':mid,'schedule':case.get('schedule'),'tables':sorted(actual),'values':values,'selectors':t.get('selectors',[])})
        # An explicit generic source index may contain several independent
        # axes (e.g. a reward rate and a performance factor), not several
        # categories of one axis. Legacy region dispatch retains its selector
        # obligation; a typed index can expressly request it too.
        require_dispatch=not evidence.get('structured_contract') or evidence.get('dispatch_required',False)
        if wanted-used or require_dispatch and len(wanted)>1 and not any(x['selectors'] for x in dispatch):
            raise ProgramError('原文已定位的制度表尚未进入实际分类阶梯和资金计算，来源定位不等于已执行',owner='project_policy',kind='coverage',rules=[rid],details={'failure_code':'policy_source_index','missing_actual_tables':sorted(wanted-used),'actual_dispatch':dispatch})
        evidence.update(usage_pending=False,actual_dispatch=dispatch)
        item['components'].extend({'phase':'project_policy','path':['metrics',mid,'expr']} for mid in sorted({x['metric'] for x in dispatch}))


def current_policy_index_review(proofs,projects,rules):
    """Distinguish a declared financial route from its actual execution.

    Only complete, real per-object engine traces support a zero-use finding.
    This is review evidence for this population, not a financial rule, an
    authorization for future populations or a change to the accepted basis.
    """
    from bonus_core.engine.adaptive import _category_value
    result=deepcopy(proofs)
    for proof in result.values():
        if proof.get('kind')!='policy_source_index' or not proof.get('actual_dispatch'):continue
        proof['dispatch_semantics']='actual_dispatch列出实际合同声明的查表/参数依赖，包括本批未触发的条件；current_execution由全部当前对象的实际引擎轨迹核对。零命中不代表新材料也没有命中，不授权未决规则。'
        for entry in proof.get('entries',[]):
            # Cite the actual same-page clause, not the source-index rule ID
            # or a guessed physical cell containing a slide's title/notes.
            related=[];title=normalized(str(entry.get('actual_title','')))
            for rid,item in rules.items():
                clause=item.get('clause',{});source=clause.get('source',{});quote=clause.get('quote','')
                where=str(source.get('where',''))
                page=re.search(r'第\s*(\d+)\s*页|(?:^|[/\s])(?:P|page|slide)\s*(\d+)(?=[.\s/]|$)',where,re.I)
                if (source.get('file')==entry.get('file') and page and
                    int(next(g for g in page.groups() if g is not None))==entry.get('page') and
                    isinstance(quote,str) and normalized(quote) and normalized(quote) in title):
                    related.append({'id':rid,'quote':quote,'source':deepcopy(source),'phase':clause.get('phase')})
            if related:entry['related_original_rules']=related
        for route in proof['actual_dispatch']:
            mid=route['metric'];selectors=route.get('selectors',[]);expected=tuple(_category_value(v) for v in route.get('values',[]))
            if selectors:
                scope='classified_route'
                def match(e):return (e.get('kind')=='schedule_selection' and e.get('selectors')==selectors and
                                    e.get('schedule')==route.get('schedule') and isinstance(e.get('values'),list) and
                                    tuple(_category_value(v) for v in e['values'])==expected)
            elif 'parameter' in route:
                scope='parameter_read'
                def match(e):return e.get('kind')=='parameter' and e.get('id')==route['parameter']
            else:
                scope='schedule_read'
                def match(e):return e.get('kind')=='schedule' and e.get('id')==route.get('schedule')
            available=observed=calls=0;example=None
            for key,project in projects.items():
                trace=project.get('traces',{}).get(mid)
                if mid not in project.get('metrics',{}) or not isinstance(trace,list) or not all(isinstance(e,dict) for e in trace):continue
                available+=1;count=sum(bool(match(e)) for e in trace)
                if count:
                    observed+=1;calls+=count
                    if example is None:example=key
            complete=available==len(projects)
            observation={'scope':scope,'population_projects':len(projects),'available_project_traces':available,
                         'all_project_traces_available':complete,'observed_projects':observed if complete else None,
                         'observed_calls':calls if complete else None}
            if example is not None:observation['example_project']=example
            route['current_execution']=observation
    return result


def current_full_key_reference_consumption(basis):
    """Distinguish a loaded reference population from actual object lookups.

    A reference table may legitimately contain other periods or objects. Do
    not demand physical filtering just because its loaded row count exceeds
    the current financial object count. Prove the actually executed complete
    key lookups from *every* object's real traces. Do not generalize this
    proof to grouped/history queries, incomplete trace sets, or partial keys.
    """
    projects=basis.get('projects');metric_fields=basis.get('metric_fields');pool=basis.get('trace_pool');keys=basis.get('key_fields');bindings=basis.get('data_bindings')
    if not isinstance(projects,dict) or not projects or not isinstance(metric_fields,dict) or not metric_fields or not isinstance(pool,dict) or not isinstance(keys,list) or not keys or len(set(keys))!=len(keys) or not isinstance(bindings,dict):return {}
    observations=defaultdict(list)
    for pid,p in projects.items():
        if not isinstance(p,dict):return {}
        traces=p.get('traces');values=p.get('key_values')
        if not isinstance(traces,dict) or set(traces)!=set(metric_fields) or not isinstance(values,dict) or not set(keys)<=set(values):return {}
        for mid,events in traces.items():
            if not isinstance(events,list):return {}
            for e in events:
                if not isinstance(e,dict):return {}
                if e.get('kind')=='query_ref':
                    e=pool.get(e.get('id'))
                    if not isinstance(e,dict) or e.get('kind')!='query':return {}
                if e.get('kind')=='query' and e.get('dataset') in bindings:observations[e['dataset']].append((pid,mid,values,e))
    result={}
    for name,actual in observations.items():
        binding=bindings[name];grain=binding.get('grain',{});unique=grain.get('keys');loaded=binding.get('included')
        if grain.get('kind')!='unique' or not isinstance(unique,list) or len(unique)!=len(keys) or len(set(unique))!=len(keys) or type(loaded) is not int or loaded<0:continue
        shapes={};used_keys=set();row_origins=set();queried=set();matched=set();metrics=set();verified_items=0;selected_calls=0;example=None
        for pid,mid,values,e in actual:
            q=e.get('query');rows=e.get('rows');items=e.get('items')
            if not isinstance(q,dict) or q.get('dataset')!=name or not isinstance(q.get('match'),dict) or not isinstance(rows,list) or any(not isinstance(r,str) for r in rows) or e.get('selected')!=len(rows) or len(rows)>1 or not isinstance(items,list):break
            pairs={}
            for f in unique:
                expr=q['match'].get(f)
                if not isinstance(expr,dict) or set(expr)!={'key'} or expr['key'] not in keys:break
                pairs[f]=expr['key']
            if len(pairs)!=len(unique) or set(pairs.values())!=set(keys):break
            # All executed queries for this dataset must be complete primary
            # key matches. An extra where/match predicate may only restrict
            # that selection, never make an outside key eligible.
            signature=fingerprint(pairs);shapes[signature]=pairs
            queried.add(pid);metrics.add(mid)
            if not rows:continue
            selected_calls+=1;matched.add(pid);row_origins.update(rows)
            actual_key={f:values[k] for f,k in pairs.items()}
            used_keys.add(fingerprint(actual_key))
            # For value-returning lookups, retain an independent comparison
            # against the real selected row's item fields when available.
            # count/exists and ignored-null rows need not expose such items;
            # their actual complete-key trace still proves scope.
            available=[item for item in items if isinstance(item,dict) and item.get('source') in rows and isinstance(item.get('fields'),dict) and set(unique)<=set(item['fields'])]
            if available:
                if any(any(item['fields'][f]!=actual_key[f] for f in unique) for item in available):break
                verified_items+=1
            if example is None:example={'project':pid,'actual_primary_key_values':{k:values[k] for k in keys},'actual_reference_key_values':actual_key,'physical_selected_rows':rows}
        else:
            # Unique logical bound keys, not physical worksheet rows (which
            # may repeat across a legitimate wide-to-long transformation).
            if len(used_keys)>loaded:continue
            result[name]={'kind':'all_current_complete_primary_key_lookup_consumption','loaded_reference_rows':loaded,
                'actual_primary_objects':len(projects),'objects_with_actual_lookup':len(queried),'objects_with_selected_reference_row':len(matched),
                'all_object_metric_traces_available':True,'all_actual_metric_queries_are_complete_primary_key_matches':True,
                'actual_reference_key_mappings':list(shapes.values()),'actual_lookup_metrics':sorted(metrics),'actual_query_calls':len(actual),
                'actual_selected_query_calls':selected_calls,'selected_calls_with_matching_item_key_values':verified_items,
                'distinct_selected_logical_reference_keys':len(used_keys),'distinct_selected_physical_rows':len(row_origins),
                'loaded_reference_rows_not_selected_by_current_metric_queries':loaded-len(used_keys),
                'selected_reference_keys_digest':fingerprint(sorted(used_keys)),
                **({'actual_selected_example':example} if example else {}),
                'note':'加载全部参考记录不等于将它们纳入本期核算；实际每个指标查询按完整主对象键选取，才是消费范围。未选记录未进入这些实际指标查询的金额/参数，原始数据质量检查仍单独执行。没有物理relationships声明不代表没有逻辑查表关联；依据实际查询合同、键值和全量轨迹判断。仅本期实际执行证据，不授权其他期间或非完整键匹配。'}
    return result
