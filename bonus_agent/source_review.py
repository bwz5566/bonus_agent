"""Local, source-bound evidence for reviewing heterogeneous rule packets."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
import re
from unicodedata import normalize

from openpyxl.utils import get_column_letter

from bonus_agent.recovery import fingerprint
from bonus_core.engine.adaptive import ProgramError


def compact(value):
    return re.sub(r'\s+', '', normalize('NFKC', str(value)))


def answer_needs_detail(option):
    """A promise to supply a parameter has no value or table reference yet."""
    text = compact(option)
    if re.search(r'\d(?:%|‰|元)|《[^》]+》|按表|沿用|使用|按现有|不参与|不提供', text):
        return False
    return bool(re.fullmatch(r'(?:请|需|另行|另外|自行|由财务|由业务)?(?:补充|提供|另定|自定义|另填|填写)'
                             r'.{0,38}(?:比例|费率|数值|系数|金额|日期|档位|单价|分摊方式|口径|规则)'
                             r'(?:[，,。:（(].{0,15})?', text))


def detail_supplied(option, text):
    text=compact(text)
    if not text or re.fullmatch(r'(?:稍后|待|另行|已|再|后续)?(?:提供|补充|确认|上传|填写)[。!！]?', text):
        return False
    if re.search(r'比例|费率|数值|系数|金额|日期|单价', option):
        if re.match(r'(?:稍后|以后|待定|明天|日后|后续|另行|届时|等会|待)(?:再)?(?:提供|上传|补充|发|确认|填)',text):
            return False
        # Digits embedded in a code such as S2 are not a rate. This only
        # checks completeness. Actual values and references still need review.
        if re.fullmatch(r'(?:按|见|详见|参见|对照)?(?:附件|工作表|清单|表格|费率表|比例表)[。.]?',text):
            return False
        return bool(re.search(r'(?<![A-Za-z0-9_])\d+(?![A-Za-z0-9_])|《[^》]+》|[\w-]{1,100}\.(?:xlsx?|xlsm|docx|pdf)\b'
                              r'|[\w-]{2,100}(?:表|清单)|按.{1,12}档|[零一二三四五六七八九十]成', text,re.I))
    return True


def _loc(unit):
    return unit['file'] + ' / ' + str(unit['where'])


def _active(unit):
    return not any(unit.get(k) for k in ('superseded_entirely', 'illustrative_example', 'administrative_preamble',
                                         'source_segment', 'report_declaration', 'report_field_list'))


def date_bindings(catalog, inventory, units, active):
    """Bind plain identifier + name + date rows only. Never choose a date policy."""
    positions = defaultdict(list)
    for uid, u in units.items():
        positions[(u['file'], str(u['where']))].append(uid)
    result = {}
    for sid, sheet in catalog.sheets.items():
        if inventory['sheets'].get(sid, {}).get('kind') != 'data' or sheet.merges or len(sheet.rows) < 2:
            continue
        headers = positions.get((sheet.file, sheet.name+'!1'), [])
        if len(headers)!=1:
            continue
        labels = [compact(v or '') for v in sheet.rows[0]]
        header = units[headers[0]]
        if (not _active(header) or 'active_text' in header or header.get('authority')
                or compact(header['text']) != '|'.join(labels)):
            continue
        if not 2 <= len(labels) <= 8 or len(set(labels)) != len(labels):
            continue
        fields = []
        for name in labels:
            if re.fullmatch(r'\w*(?:编号|编码|代码|ID|id)', name):
                fields.append('key')
            elif re.fullmatch(r'\w*(?:姓名|简称|名称)', name):
                fields.append('name')
            elif re.fullmatch(r'\w*(?:日期|时间)', name):
                fields.append('date')
        if (len(fields) != len(labels) or fields.count('key') != 1 or 'date' not in fields
                or any(re.search(r'公式|条件|规则|剔除|奖金|费率|金额|比例|系数|截止|门槛', h) for h in labels)):
            continue
        rows = {}
        seen = set()
        for i, row in enumerate(sheet.rows[1:], 2):
            if len(row) != len(labels):
                break
            code = row[fields.index('key')]
            if not re.fullmatch(r'[A-Za-z0-9_]{1,48}', str(code or '')) or str(code) in seen:
                break
            seen.add(str(code))
            if (not any(isinstance(v, date) for v in row) or
                    any((kind == 'date' and v is not None and not isinstance(v, date)) or
                        (kind == 'name' and (not isinstance(v, str) or len(v) > 100 or
                         re.search(r'[=|%；;<>×÷\n]|计算|按比例|剔除|不发|例外|不计|除外|不含', v)))
                        for kind, v in zip(fields, row))):
                break
            matches = positions.get((sheet.file, f'{sheet.name}!{i}'), [])
            if len(matches) != 1:
                break
            uid = matches[0]
            unit = active.get(uid)
            if not unit or not _active(unit) or unit.get('authority') or 'active_text' in unit:
                continue
            quote = unit['text']
            if compact(quote) != compact('|'.join(str(v) for v in row if v is not None)):
                continue
            values = '，'.join(f'{get_column_letter(j)}{i} {h}={v if v is not None else "空白"}'
                              for j, (h, v) in enumerate(zip(labels, row), 1))
            rows[uid] = {'disposition':'operative', 'reason':'已核对数据表的表头、唯一编号和日期单元格。',
                         'clauses':[{'quote':quote,'meaning':values,'kind':'table','level':'source',
                                     'operation':'binding','phase':'reference_mapping'}]}
        else:
            result.update(rows)
    return result


def verify_local_bindings(proved, proposals):
    changed = [key for key, item in proved.items() if proposals.get(key) != item]
    if changed:
        raise ProgramError('原表的日期、空白列或绑定结果已经变化，请按当前单元格重新核验。',
                           owner='scope_mapping', kind='coverage', rules=changed)


def physical_answer_links(units, rows, answer_ids, questions, scope):
    """An example row proves table identity. Keep the answer as a separate duty."""
    if not scope or not rows:
        return set()
    answers={q['id']:q for q in questions if q.get('id')}
    authorities={a['id']:u for u in units.values() if (a:=u.get('authority'))
                 and a.get('kind')=='question_answer' and a.get('scope')==scope and a.get('id')}
    linked=set()
    for uid,proposal in rows.items():
        ids=answer_ids.get(uid,set())
        if len(ids)!=1 or uid not in units:
            continue
        qid=next(iter(ids))
        q=answers.get(qid,{})
        answer=q.get('answer') or ''
        authority=authorities.get(qid)
        if (not authority or authority['text']!=answer or q.get('decision_type')!='binding'
                or q.get('withdrawn') or not q.get('decision_key') or q.get('scope_fingerprint')!=scope
                or authority['authority'].get('decision_key')!=q['decision_key']
                or answer not in (q.get('options') or [])
                or not re.fullmatch(r'(?:适用[:,])?(?:本|该)表(?:是|为|用于)[\w/、]{1,60}(?:数据|资料|依据|清单)[。]?',compact(answer))
                or re.search('仅|不|除|改|计入|排除|全部|按|筛选|剔除|例外|只取',answer)):
            continue
        evidence=q.get('evidence') or []
        if len(evidence)!=1 or not isinstance(evidence[0],dict):
            continue
        e=evidence[0]
        u=units[uid]
        if (e.get('ok') and e.get('kind')=='original_quote' and e.get('file')==_loc(u)
                and compact(e.get('quote') or '')==compact(u['text'])):
            authority['physical_cells']=_loc(u)+' '+proposal['clauses'][0]['meaning']
            linked.add(uid)
    return linked


def _mentions(key, raw):
    return bool(re.search(r'(?<![a-zA-Z0-9_])'+re.escape(key)+r'(?![a-zA-Z0-9_])', raw))


def _tables(units):
    """Index contiguous rate rows only, retaining physical locations and conflicts."""
    sheets = defaultdict(dict)
    for uid, u in units.items():
        if not _active(u) or u.get('authority') or 'active_text' in u:
            continue
        name, bang, row = str(u['where']).rpartition('!')
        if u.get('table') and u.get('row'):
            name, bang, row = u['table'], True, str(u['row'])
        if bang and row.isdecimal() and '|' in u['text']:
            group = sheets[(u['file'],name)]
            group[int(row)] = None if int(row) in group else (uid,u)
    for (file, sheet), data in sheets.items():
        if 1 not in data or len(data) < 2 or max(data) != len(data) or not all(data.values()):
            continue
        _, header = data[1]
        names = compact(header['text']).split('|')
        rate = [i for i, v in enumerate(names) if re.search(r'比例|费率|提成率|分成率', v)]
        dimensions = [i for i, v in enumerate(names) if i not in rate and
                      re.search(r'分组|档位|类别|分类|等级|分级|类型|品类|分类码|客户级别|组别|编码|代号',v)]
        if not rate or not dimensions or not all(names) or len(set(names)) != len(names):
            continue
        seen, buckets = set(), defaultdict(list)
        for i in range(2, len(data)+1):
            uid, u = data[i]
            parts = compact(u['text']).split('|')
            key = tuple(v for j,v in enumerate(parts) if j not in rate)
            if (len(parts)!=len(names) or not all(parts) or key in seen
                    or not all(re.fullmatch(r'\d+(?:\.\d+)?[%‰]', parts[j]) for j in rate)):
                break
            seen.add(key)
            for col in dimensions:
                if re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{1,24}|[\u3400-\u9fff]{2,12}', parts[col]):
                    buckets[(col,parts[col])].append((uid, u))
        else:
            for (_,key), rows in buckets.items():
                yield key, file, sheet, header, rows


def rate_reference(proof):
    if not proof or not proof['file'].lower().endswith(('.xlsx','.xlsm','.xls')):
        return ''
    return f"按《{proof['file']}》的“{proof['sheet']}”表"


def local_rate_groups(groups, units, questions, scope):
    """Limit a verified, closed category choice only for award applicability."""
    if not scope:
        return {}
    owner = {uid:g for g,v in groups.items() for uid in v['members']}
    result = {}
    for q in questions:
        choice, _, extra = str(q.get('answer') or '').partition('；补充说明：')
        if (q.get('decision_type')!='policy' or not q.get('decision_key') or q.get('scope_fingerprint')!=scope
                or not choice or q.get('withdrawn') or choice not in (q.get('options') or [])
                or not re.search('比例|费率', choice)
                or re.search(r'全局|所有|全部|统一|其他奖|适用范围|改用|期间|不参与|排除|纳入|例外|仅限|一律|同时|其他|除外|部门均', choice)):
            continue
        evidence = q.get('evidence', [])
        if not evidence or any(not isinstance(e,dict) or not e.get('ok') or e.get('kind')!='original_quote'
                               or not e.get('quote') for e in evidence):
            continue
        tables = [(key,file,name) for key,file,name,_,_ in _tables(units)
                  if _mentions(key,choice) and all(_mentions(key,e['quote']) for e in evidence)]
        if len(tables) != 1:
            continue
        key,file,name = tables[0]
        reference=rate_reference({'file':file,'sheet':name})
        if extra and extra!=reference and not re.fullmatch(r'(?:按|见|采用|使用)?(?:附件)?《?'+re.escape(file)+r'》?(?:的?《?'+re.escape(name)+r'》?)?[。.]?',extra):
            continue
        if not re.fullmatch(r'(?:另行|单独)?(?:提供|补充|使用|采用|按|另定)?'+re.escape(key)+r'(?:单独|独立|专用|专项|指定|对应|档|的)*[\u3400-\u9fff、和]{0,18}(?:比例|费率)(?:表)?[。.]?',choice):
            continue
        if not all(sum(_loc(u)==e.get('file') and compact(e['quote']) in compact(u['text'])
                       for u in units.values())==1 for e in evidence):
            continue
        selected = {owner[uid] for uid,u in units.items() if uid in owner and (
            (u['file']==file and (str(u['where']).startswith(name+'!') or u.get('table')==name)) or
            (u.get('authority') or {}).get('id')==q['id'] or
            _mentions(key, u['text']+' '+str(u.get('title',''))))}
        if selected:
            result[q['id']] = selected
    return result

def _confirmed(rows, questions, scope):
    for q in questions:
        if (not scope or q.get('scope_fingerprint')!=scope or q.get('decision_type')!='binding'
                or not q.get('decision_key') or not q.get('answer') or q.get('withdrawn')
                or q['answer'] not in (q.get('options') or []) or not re.search(r'用于|适用|参与',q['answer'])
                or re.search(r'其他|另一|别的|不|仅供|排除|无关', q['answer'])):
            continue
        for e in q.get('evidence') or []:
            if (isinstance(e,dict) and e.get('ok') and e.get('kind')=='original_quote' and e.get('quote')
                    and any(e.get('file')==_loc(u) and compact(e['quote']) in compact(u['text']) for _,u in rows)):
                return q['id']
    return None


def scoped_review_blocks(feedback, units, *, verified_blanks=False):
    """Only a well located scope dispute can leave unrelated local checks intact."""
    import json
    msg = feedback.get('scope_mapping')
    if not msg:
        return set()
    if isinstance(msg,str):
        try:
            msg=json.loads(msg)
        except ValueError:
            return set(units)
    details=msg.get('details') if isinstance(msg,dict) else None
    if not isinstance(details,dict) or details.get('failure_code') not in (
            'award_scope_context_conflict','award_scope_rule_dispute'):
        return set(units)
    conflicts=details.get('scope_conflicts')
    if not isinstance(conflicts,list) or not conflicts:
        return set(units)
    blocked=set()
    for conflict in conflicts:
        rules=conflict.get('actual_obligations') if isinstance(conflict,dict) else None
        if not isinstance(rules,list) or not rules:
            return set(units)
        for rule in rules:
            if not isinstance(rule,dict) or not isinstance(rule.get('unit'),str) or not rule['unit']:
                return set(units)
            blocked.add(rule['unit'])
    # A reclassification request cannot supply a missing value. The caller
    # still needs the complete empty syntax, reviewed context, no answer
    # and no separate rejection of this source.
    if verified_blanks and details['failure_code']=='award_scope_context_conflict':
        return set()
    return blocked


def empty_form_prompts(units, executable):
    """Only wholly empty slots already independently reviewed as context."""
    prompts=set()
    for uid,u in units.items():
        if (uid in executable or not _active(u) or u.get('authority') or u.get('table')
                or 'active_text' in u or not u['file'].lower().endswith('.docx')):
            continue
        raw=compact(u['text'])
        if re.fullmatch(r'其他[\w/]{1,22}:在此填写(?:\(如无可留空\))?',raw):
            prompts.add(uid)
        elif re.fullmatch(r'另定(?:费率|比例|金额)(?:/说明)?:\w{1,20}=[._]{3,}(?:;\w{1,20}=[._]{3,})*',raw):
            prompts.add(uid)
        elif re.fullmatch(r'\w{1,24}补充(?:口径|说明):在此填写或附(?:比例|费率)表',raw):
            links=u.get('related_rate_sources',[])
            if len(links)==1 and links[0].get('confirmed_by') and raw.startswith(links[0]['key']+'补充'):
                prompts.add(uid)
    return prompts


def link_review_sources(units, questions, scope, *, form_units=None):
    """Expose small related excerpts to the requesting packet, never as new rules."""
    paragraphs = {}
    for uid, u in (form_units if form_units is not None else units).items():
        u.pop('related_rate_sources', None)
        u.pop('nearby_form_reply', None)
        if u['file'].lower().endswith('.docx') and str(u['where']).isdecimal() and not u.get('table') and _active(u):
            paragraphs[(u['file'],int(u['where']))] = (uid,u)
    for (file, line), (_,prompt) in paragraphs.items():
        if not re.fullmatch(r'请(?:确认|填写|答复|说明):',compact(prompt['text'])):
            continue
        reply_id,reply = paragraphs.get((file,line+1),(None,None))
        if not reply or re.search(r'待定|在此|…|[？?☐☒]|_{2,}',reply['text']) or len(reply['text'])>160:
            continue
        if not re.search(r'☑|按[^。]{0,20}\d+(\.\d+)?[%％]|采用|确认为',reply['text']):
            continue
        for i in range(line-1,max(0,line-6),-1):
            uid,u=paragraphs.get((file,i),(None,None))
            if not u:
                continue
            if re.search(r'☑|☐|在此填写|^请确认', u['text']):
                break
            if uid in units and re.search(r'[？?]|缺少|没有|请确定|未明确|哪档',u['text']):
                u['nearby_form_reply']={'unit':reply_id,'where':reply['where'],'quote':reply['text'],
                                        'context_only':reply_id not in units}
            if re.match(r'^\d+[.、]', u['text']):
                break

    targets=[u for uid,u in (form_units if form_units is not None else units).items()
             if _active(u) and not u.get('table') and '!' not in str(u['where'])
             and (uid in units or '在此填写或附' in u['text']) and re.search(r'比例|费率|对应档|费率档', u['text'])]
    for key,file,sheet,head,rows in _tables(units):
        linked=[u for u in targets if _mentions(key,u['text'])]
        if not linked:
            continue
        info={'key':key,'file':file,'sheet':sheet,'header':head['text'],'rows':len(rows),
              'confirmed_by':_confirmed(rows,questions,scope),
              'examples':[{'where':u['where'],'quote':u['text']} for _,u in rows[:2]],
              'digest':fingerprint([(u['where'], u['text']) for _,u in rows])}
        for u in linked:
            if len(u.setdefault('related_rate_sources',[]))<2:
                u['related_rate_sources'].append(info)


def question_source_note(units, evidence):
    """Show both sides of unresolved questions without changing their identity."""
    notes=[]
    for u in units.values():
        if not any(e.get('ok') and e.get('file')==_loc(u) and e.get('quote') and
                   compact(e['quote']) in compact(u['text']) for e in evidence):
            continue
        if reply:=u.get('nearby_form_reply'):
            comment='这条内容目前未作为计算依据，请核对是否适用于这里。' if reply['context_only'] else '请核对是否适用于这里。'
            notes.append(f"同一份《{u['file']}》第{reply['where']}段写着“{reply['quote']}”。{comment}")
        for link in u.get('related_rate_sources',[]):
            notes.append(f"《{link['file']}》的“{link['sheet']}”中有 {link['rows']} 行对应“{link['key']}”。"
                         f"例如 {link['examples'][0]['where']} 原文为“{link['examples'][0]['quote']}”。"
                         "请核对需要采用的档位或缺少的条件。")
    return ' '.join(dict.fromkeys(notes))[:950]


def missing_rate_evidence(units, q, evidence):
    """Supply a single counterexample to a claim of absence. Never infer the rate."""
    if q.get('decision_type') not in ('policy','material') or q.get('answer'):
        return None
    missing = str(q.get('missing') or (q.get('diagnosis') or {}).get('missing') or '')
    text = str(q.get('text',''))
    if (not re.search(r'未提供|缺少|缺失|没有|未找到|未给出', missing)
            or not re.search(r'比例|费率',missing)
            or re.search(r'冲突|矛盾|不一致|不完整|漏行|空白|缺行|重复|未覆盖|边界|第.{1,5}档|哪张|是否适用', text+missing)):
        return None
    for u in units.values():
        links = u.get('related_rate_sources',[])
        if len(links)!=1 or not links[0].get('confirmed_by') or not _mentions(links[0]['key'],text):
            continue
        if any(e.get('ok') and e.get('file')==_loc(u) and e.get('quote') and
               compact(e['quote']) in compact(u['text']) for e in evidence):
            return links[0]
    return None

def native_renderings(catalog, units, scope, *, blocked=()):
    """Identify a whole Word table rendered twice at precisely one location.

    Keep all actual native cells and all their reviews. A missing row, an
    edit, a financial answer tied to the rendering, or a nonidentical span
    makes the original prose subject to the usual independent checks.
    """
    from bonus_agent.parsing.docs import md_table
    from bonus_agent.commission_sources import string
    from bonus_agent.adaptive_compiler import preflight_rule_candidate
    result={}
    if not scope:
        return result
    for tid, table in catalog.tables.items():
        if table.sheet_name or not table.file.lower().endswith('.docx') or not table.rows:
            continue
        if scope['groups'].get(tid,{}).get('relation') not in ('target','shared'):
            continue
        ids=scope.get('locations',{}).get(tid,{}).get('units',[])
        if not ids or set(ids).intersection(blocked) or any(uid not in units for uid in ids):
            continue
        if any('active_text' in units[uid] or any(units[uid].get(k) for k in
               ('authority','superseded_entirely','superseded_by')) for uid in ids):
            continue
        native=[uid for uid in ids if units[uid].get('table')==tid]
        mirrors=[uid for uid in ids if not units[uid].get('table')]
        if not mirrors or len(native)!=len(table.rows) or len(native)+len(mirrors)!=len(ids):
            continue
        rows={units[k].get('row'):units[k] for k in native}
        if any((row:=rows.get(n)) is None or row['file']!=table.file or row['where']!=table.location(n,1)
               or row['text']!=' | '.join(map(string,cells)).strip()
               for n,cells in enumerate(table.rows,1)):
            continue
        location=table.source_location or str(table.page)
        raw=md_table(table.rows).strip()
        parents={(units[k].get('source_segment') or {}).get('parent',k) for k in mirrors}
        if len(parents)!=1 or not raw:
            continue
        parent=catalog.blocks.get(next(iter(parents)),{})
        if parent.get('file')!=table.file or parent.get('where')!=location or parent.get('text')!=raw:
            continue
        offset=0
        for n,uid in enumerate(sorted(mirrors,key=lambda k:units[k].get('source_segment',{}).get('start',0)),1):
            u=units[uid]
            segment=u.get('source_segment')
            end=offset+len(u['text'])
            if u['file']!=table.file or u['where']!=location or raw[offset:end]!=u['text']:
                break
            if segment and (segment.get('start'),segment.get('end'),segment.get('ordinal'),segment.get('count'))!=(offset,end,n,len(mirrors)):
                break
            offset=end
        else:
            if offset!=len(raw):
                continue
            proposal={'units':{k:{'disposition':'context','reason':f'同一张表的文本副本，全部 {len(native)} 行保留在原表 {tid} 逐行核对。','clauses':[]} for k in mirrors}}
            try:
                preflight_rule_candidate({k:units[k] for k in mirrors},proposal)
            except ProgramError:
                continue
            if any(v.get('disposition')!='context' or v.get('clauses') for v in proposal['units'].values()):
                continue
            proof=fingerprint({'file':table.file,'location':location,'table':tid,'rows':table.rows,'source':raw,'units':native})
            for k in mirrors:
                result[k]={'table':tid,'digest':proof,'proposal':proposal['units'][k]}
    return result
