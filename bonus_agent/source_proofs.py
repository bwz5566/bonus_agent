"""Common executable source-proof operations, not natural language patterns.

Both deterministic literal recognizers and reviewed model proposals compile
to these operations. A proposal describes actual physical coordinates and
key relations; only current source execution can create a proof receipt.
The independent rule reviewer still decides whether that operation covers
the *meaning* of its full source quotation.
"""
from __future__ import annotations

from openpyxl.utils import column_index_from_string
import re

from bonus_agent.adaptive_sources import physical_field_columns,convert_value
from bonus_agent.commission_sources import ChainError
from bonus_core.engine.adaptive import CalculationProgram,ProgramError,contract,validation_program_plan


def execute_key_comparison(cat,datasets,inputs,population,period,rule,*,field,alternatives,references,
                           selected_label='current',expected_header=None):
    """Compare real alternative key bindings on the *same* eligible raw rows.

    alternatives maps an arbitrary candidate ID to {source_view_index:
    physical column}. references maps each complete primary-key tuple to
    explicitly selected actual reference fields. There is no assumed key
    arity, count target, award name, header spelling, or fixed column.
    """
    return _measure_source_keys(cat,datasets,inputs,population,period,rule,field=field,
                                alternatives=alternatives,references=references,
                                selected_label=selected_label,expected_header=expected_header,require_full=True)


def _measure_source_keys(cat,datasets,inputs,population,period,rule,*,field,alternatives,references,
                         selected_label,expected_header=None,require_full=False,reference_scopes=None):
    rid=rule['id'] if rule is not None else None
    keys=population['keys']
    main_id=population['dataset']
    main=datasets[main_id]
    def fail(msg,*,owner='reference_mapping',**detail):
        if rule is None:
            raise ProgramError(msg,owner=owner,kind='binding',details=detail)
        raise ProgramError(msg,owner=owner,kind='binding',rules=[rid],details={'failure_code':'source_key_comparison','actual_rule':rule['quote'],**detail})
    if field not in keys:fail('比较字段必须是实际主对象键，不是未参与核算的列',owner='scope_mapping',field=field,actual_keys=keys)
    if not isinstance(alternatives,dict) or not alternatives or len(alternatives)>8 or selected_label in alternatives:
        fail('关联比较必须登记至少一个其他实际列，候选ID不能重复或占用当前选择')
    view_ids={str(i) for i,_ in enumerate(main['sources'])};views=[]
    for identifier,binding in alternatives.items():
        if not isinstance(identifier,str) or not identifier.strip() or not isinstance(binding,dict) or set(binding)!=view_ids:
            fail('每个候选必须覆盖实际主数据集的全部物理来源视图',candidate=identifier,actual_source_views=sorted(view_ids))
    for i,src in enumerate(main['sources']):
        sh=cat.sheet(src);columns=physical_field_columns(src,field)
        if len(columns)!=1 or field not in src.get('columns',{}):
            fail('需要比较的实际主键必须来自一列可追溯的原始物理数据',owner='scope_mapping',source=sh.id,field=field)
        selected=columns[0];choices={selected_label:selected,**{name:b[str(i)] for name,b in alternatives.items()}}
        if any(not isinstance(c,str) or not re.fullmatch(r'[A-Z]{1,3}',c) for c in choices.values()) or len(set(choices.values()))!=len(choices):
            fail('同一物理视图的候选列必须是不同的有效列坐标',source=sh.id,columns=choices)
        actual={}
        for name,col in choices.items():
            try:heading=sh.header_label(src,column_index_from_string(col),verify=True)
            except ProgramError:raise
            except (ChainError,ValueError,IndexError) as exc:fail('比较列未定位到真实物理表头',source=sh.id,column=col,why=str(exc))
            if heading in (None,''):fail('比较列没有实际可核对的表头',source=sh.id,column=col)
            if expected_header is not None:
                from bonus_agent.adaptive_rules import normalized
                if normalized(heading)!=expected_header:fail('需要比较的实际列标题与原文不一致',owner='scope_mapping',file=sh.file,column=col,actual_header=heading,expected_header=expected_header)
            actual[name]={'column':col,'header':str(heading)}
        views.append((sh,src,choices,actual))
    if not isinstance(references,list) or not references or len(references)>32:fail('关联比较需要明确的实际参考数据集和完整键映射')
    seen=set()
    for ref in references:
        contract(ref,required=('dataset','key_map'),optional=('subject',),label='来源比较的真实参考关系',owner='reference_mapping')
        name=ref['dataset'];mapping=ref['key_map']
        if not isinstance(name,str) or name==main_id or name not in datasets or name not in inputs.datasets or name in seen:
            fail('参考数据集不存在、重复或与主集合相同',dataset=name)
        seen.add(name);d=datasets[name]
        if not isinstance(mapping,dict) or set(mapping)!=set(keys) or any(not isinstance(f,str) or f not in d['fields'] for f in mapping.values()) or len(set(mapping.values()))!=len(keys):
            fail('每份参考资料必须实际绑定完整且不重复的主对象键',dataset=name,actual_keys=keys,received=mapping)
        for k,f in mapping.items():
            left,right=main['fields'][k]['kind'],d['fields'][f]['kind']
            if left!=right and {left,right}!={'id','text'}:fail('主对象键与参考键的数据类型不兼容',dataset=name,field=k,reference_field=f,actual_types=[left,right])
        if d['grain']['kind']=='unique' and not set(mapping.values())<=set(d['grain']['keys']):
            fail('实际参考键不属于已声明的参考唯一粒度',dataset=name,key_map=mapping,actual_grain=d['grain'])
    program=CalculationProgram(inputs,validation_program_plan(population),period)
    groups,_=program.prepare_population();sets={selected_label:set(groups),**{a:set() for a in alternatives}}
    different={a:0 for a in alternatives};examples={a:[] for a in alternatives};index=keys.index(field)
    # Keep one original row for each distinct competing key pair, only
    # for the advisory projection. Strict proof receipts stay unchanged.
    competing = {}
    for key,rows in groups.items():
        for row in rows:
            # All comparisons share the *actual* population. Recover the row
            # from its provenance, never from model row counts or sample IDs.
            suffix=row.source.rsplit('!',1)[-1];line=re.fullmatch(r'(?:[A-Z]+)?([0-9]+)',suffix)
            if not line:fail('本次键比较需要可核对的原始物理明细行',actual_row=row.source)
            number=int(line[1]);matches=[]
            for sh,src,choices,_ in views:
                prefix=f'{sh.file}/{sh.name}!'
                if row.source.startswith(prefix) and row.cells.get(field)==f'{prefix}{choices[selected_label]}{number}':matches.append((sh,choices))
            if not matches or any(x[1]!=matches[0][1] for x in matches[1:]):
                fail('当前对象键无法唯一追溯到比较所需的真实物理列',owner='scope_mapping',actual_row=row.source,actual_cell=row.cells.get(field))
            sh,choices=matches[0]
            for name in alternatives:
                col=choices[name];where=f'{sh.file}/{sh.name}!{col}{number}'
                try:raw=sh.literal(number,column_index_from_string(col),display=main['fields'][field]['kind']=='id')
                except ProgramError:raise
                except (ChainError,ValueError,IndexError) as exc:fail('备用键需要实际原始单元格',source=where,why=str(exc))
                alt=convert_value(raw,main['fields'][field],location=where)
                other=(*key[:index],alt,*key[index+1:]);sets[name].add(other)
                if other!=key:
                    if not require_full:
                        competing.setdefault((key, other, name), row.source)
                    different[name]+=1
                    if len(examples[name])<4:examples[name].append({'row':row.source,'selected':key[index],'alternative':alt})
    paths=[['datasets',main_id,'fields',field]];observed=[]
    for ref in references:
        name=ref['dataset'];mapping=ref['key_map'];d=datasets[name]
        rows = inputs.datasets[name].rows
        scope = (reference_scopes or {}).get(name)
        if scope is not None:
            from bonus_core.data.period import Period
            window = Period.parse(period)
            if not window or scope['window'] != 'period':
                fail('参考表的实际关联期间无法验证', dataset=name)
            within = []
            for row in rows:
                inside = window.contains(row.values[scope['field']])
                if inside is None:
                    fail('参考行缺少可核验的关联期间', dataset=name)
                if inside:
                    within.append(row)
            rows = within
        actual={tuple(row.values[mapping[k]] for k in keys) for row in rows}
        missing=sets[selected_label]-actual
        entry={'subject':ref.get('subject',name),'dataset':name,'actual_keys':{f:k for k,f in mapping.items()},
               'matched':{c:len(values&actual) for c,values in sets.items()},'missing_selected_examples':sorted(missing,key=str)[:5],
               'reference_sources':[cat.sheet(s).file+'/'+cat.sheet(s).name for s in d['sources']]}
        if not require_full:
            if scope is not None:
                entry['scope'] = {'field': scope['field'], 'period': window.label}
            # A tied hit count can hide rows that point in opposite directions.
            for (original, alternative, column), row in competing.items():
                if original not in actual and alternative in actual:
                    entry.setdefault('alternate_only_examples', []).append({
                        'row': row, 'column': column, 'selected': list(original), 'alternate': list(alternative)})
                    if len(entry['alternate_only_examples']) >= 2:
                        break
        if require_full and missing:
            fail('当前真实主对象键未完整覆盖选定参考来源，不能按历史观察数或只贴规则编号通过',actual_population=len(sets[selected_label]),**entry)
        observed.append(entry);paths.append(['datasets',name,'grain'])
    return {'actual_key_counts':{c:len(s) for c,s in sets.items()},'different_rows':different,'different_examples':examples,
            'references':observed,'actual_views':[{'view':i,'sheet':sh.id,'file':sh.file,'fields':actual} for i,(sh,_,_,actual) in enumerate(views)]},paths


def duplicate_key_observations(cat, datasets, inputs, population, period):
    """Read-only comparisons of directly bound keys. Never approve a choice.

    Only declared links can corroborate a candidate. When no direct links
    exist, identical key schemas can expose counterexamples for review only.
    No guessed relationship is added to the contract.
    """
    from openpyxl.utils import get_column_letter

    main_id = population['dataset']
    main = datasets[main_id]
    keys = population['keys']
    if not main.get('sources') or len(main['sources']) != 1 or not keys:
        return []
    src = main['sources'][0]
    if src.get('unpivot'):
        return []
    sh = cat.sheet(src)
    refs = []
    scopes = {}
    for name, spec in sorted(datasets.items()):
        if name == main_id or spec['grain']['kind'] != 'unique' or len(spec.get('sources', [])) != 1:
            continue
        if cat.sheet(spec['sources'][0]).id == sh.id:
            continue
        maps = {}
        for rel in spec.get('relationships', []):
            if not isinstance(rel, dict) or rel.get('target') != main_id:
                continue
            left, right = rel.get('fields', []), rel.get('target_fields', [])
            if (len(left) == len(right) == len(keys) == len(set(left))
                    and set(right) == set(keys) and set(left) == set(spec['grain']['keys'])):
                scope = rel.get('scope')
                if scope is not None and (not isinstance(scope, dict) or scope.get('window') != 'period'
                        or spec['fields'].get(scope.get('field'), {}).get('kind') not in ('month', 'date')):
                    continue
                scope_field = scope['field'] if scope else None
                maps[(tuple(sorted(zip(right, left))), scope_field)] = scope
        if len(maps) == 1:
            (key_map, _), scopes[name] = next(iter(maps.items()))
            refs.append({'dataset': name, 'key_map': dict(key_map)})
    unlinked = not refs
    if unlinked:
        # A model may bind every component of the same key without declaring
        # a foreign key. Never infer aliases, partial keys or time windows.
        if len(keys) < 2 or len(set(keys)) != len(keys):
            return []
        for name, spec in sorted(datasets.items()):
            if (name == main_id or spec.get('relationships') or spec['grain']['kind'] != 'unique'
                    or len(spec.get('sources', [])) != 1 or set(spec['grain']['keys']) != set(keys)):
                continue
            view = spec['sources'][0]
            if (view.get('unpivot') or cat.sheet(view).file == sh.file
                    or not all(isinstance(view.get('columns', {}).get(k), str)
                               and main['fields'][k]['kind'] == spec['fields'][k]['kind'] for k in keys)):
                continue
            refs.append({'dataset': name, 'key_map': {k: k for k in keys}})
        if len(refs) < 2:
            return []
    if not 1 <= len(refs) <= 32:
        return []
    try:
        headings = sh.header_values(src)
    except (ChainError, ProgramError, IndexError):
        return []
    observations = []
    for key in keys:
        # An alternative must be read as the same scalar type with no
        # per-column transformations, aliases, or header-name heuristics.
        col = src.get('columns', {}).get(key)
        if not isinstance(col, str) or main['fields'][key]['kind'] not in ('id', 'text'):
            continue
        try:
            heading = sh.header_label(src, column_index_from_string(col), verify=True)
            if not isinstance(heading, str) or not heading.strip():
                continue
            options = [get_column_letter(i) for i, h in enumerate(headings, 1)
                       if isinstance(h, str) and h.strip() == heading.strip()]
            if col not in options or not 2 <= len(options) <= 9:
                continue
            if any(str(sh.header_label(src, column_index_from_string(c), verify=True)).strip()
                   != heading.strip() for c in options):
                continue
            proof, _ = _measure_source_keys(cat, datasets, inputs, population, period,
                None, field=key, selected_label=col, alternatives={c: {'0': c} for c in options if c != col},
                references=refs, reference_scopes=scopes)
        except (ValueError, IndexError):
            # The optional comparison must never weaken or replace the
            # mandatory validations for the selected key or source rules.
            continue
        actual = proof['actual_key_counts']
        if not actual[col]:
            continue
        if unlinked:
            # A different count alone is inconclusive. Require an actual row
            # where the alternative matches and the chosen column does not,
            # with full alternative coverage in separate physical workbooks.
            files = {c: set() for c in options if c != col}
            for row in proof['references']:
                hits = row['matched']
                if hits[col] >= actual[col]:
                    continue
                for example in row.get('alternate_only_examples', []):
                    c = example['column']
                    if actual[c] and hits[c] == actual[c]:
                        files[c].add(cat.sheet(datasets[row['dataset']]['sources'][0]).file)
            evidence = {c: len(names) for c, names in files.items() if len(names) >= 2}
            if evidence:
                observations.append(dict(proof, dataset=main_id, field=key, selected_column=col,
                    supporting_source_count=0, unlinked_counterexample=evidence, review_only=True))
            continue
        supports = set()
        conflicts = set()
        for row in proof['references']:
            hits = row['matched']
            physical = row['reference_sources'][0]
            if hits[col] == actual[col] and all(hits[c] < actual[c] for c in actual if c != col):
                supports.add(physical)
            if row.get('alternate_only_examples') or any(
                    hits[c] * actual[col] > hits[col] * actual[c] for c in actual if c != col):
                conflicts.add(physical)
        observations.append(dict(proof, dataset=main_id, field=key, selected_column=col,
            supporting_source_count=len(supports - conflicts), conflicting_sources=sorted(conflicts),
            review_only=True))
    return observations


def duplicate_key_review_feedback(questions, evidence, observations):
    """One local reconsideration for an already measured column choice.

    This is never a business decision. The same question on a second review
    is left for the user, as are incompatible or incomplete observations.
    """
    if not questions or len(questions) != len(evidence):
        return None
    reconsider = []
    for question, citations in zip(questions, evidence):
        if not isinstance(question, dict):
            return None
        if question.get('decision_type', question.get('kind')) != 'binding':
            return None
        options = question.get('options')
        if not isinstance(options, list) or len(options) < 2 or not all(isinstance(v, str) for v in options):
            return None
        matches = []
        for proof in observations:
            if (proof.get('supporting_source_count', 0) < 2 or proof.get('conflicting_sources')
                    or not proof.get('review_only') or len(proof['actual_views']) != 1):
                continue
            counts = proof['actual_key_counts']
            if len(options) != len(counts) or len(set(counts.values())) != 1 or not all(proof['different_rows'].values()):
                continue
            # Each answer must designate exactly one physical alternative.
            opts = [set(re.findall(r'(?<![a-zA-Z])[A-Z]{1,3}(?![a-zA-Z])', v)) & counts.keys()
                    for v in options]
            if any(len(x) != 1 for x in opts) or set.union(*opts) != counts.keys():
                continue
            # Never use a guessed sheet ID or a bare column letter alone.
            # Both physical cells on the same differing row must be verified.
            cells = {(item['file'], str(item['quote']).strip()) for item in citations
                     if item.get('kind') == 'physical_cell' and item.get('ok')}
            selected = proof['selected_column']
            def cited(example, alt):
                path, _, number = example['row'].rpartition('!')
                if not number.isdigit():
                    return False
                return all((f'{path}!{c}{number}', str(example[k]).strip()) in cells
                           for c, k in ((selected, 'selected'), (alt, 'alternative')))
            others = set(counts) - {selected}
            if not all(any(cited(ex, alt) for ex in proof['different_examples'][alt]) for alt in others):
                continue
            matches.append({'field': proof['field'], 'selected_column': selected,
                            'actual_key_counts': counts, 'reference_matches': {
                                r['dataset']: r['matched'] for r in proof['references']}})
        if len(matches) != 1:
            return None
        reconsider.extend(matches)
    return {'actual_key_comparison': reconsider,
            'action': '请用已核验的原件、答复和逐表匹配数复核本次列选择。同名本身不能证明有误。若仍有业务冲突或需要用户决定，保留问题并明确指出冲突，不自动批准。'}


def typed_source_check_receipts(cat,rules,datasets,inputs,population,period,checks):
    """Compile model-selected source-proof operators against actual originals."""
    if checks is None:return {}
    if not isinstance(checks,dict) or len(checks)>32:
        raise ProgramError('结构化来源检查须为有限的真实条款ID映射',owner='reference_mapping',kind='contract')
    result={}
    for rid,spec in checks.items():
        rule=rules.get(rid)
        if (not isinstance(rule,dict) or rule.get('phase')!='reference_mapping' or rule.get('formula') or rule.get('source_effect')
                or rule.get('operation') not in ('binding','validation') or rule.get('level')!='source'):
            raise ProgramError('结构化来源检查仅能证明本节点尚未由程序承担的真实来源义务，不能替代金额公式或其他节点',owner='reference_mapping',kind='coverage',rules=[rid])
        if not isinstance(spec,dict) or spec.get('quote')!=rule['quote']:
            raise ProgramError('来源检查必须绑定当前真实规则的完整原文，不能生成或改写规则',owner='reference_mapping',kind='coverage',rules=[rid])
        kind=spec.get('kind')
        if kind=='key_coverage_comparison':
            contract(spec,required=('kind','quote','key_field','alternatives','references'),label='实际键比较合同',owner='reference_mapping')
            evidence,paths=execute_key_comparison(cat,datasets,inputs,population,period,rule,field=spec['key_field'],alternatives=spec['alternatives'],references=spec['references'])
            evidence.update(kind='reference_key_comparison',actual_rule=rule['quote'],selected_column={str(x['view']):x['fields']['current']['column'] for x in evidence['actual_views']},actual_key_field=spec['key_field'],structured_contract=True)
        elif kind=='policy_table_index':
            contract(spec,required=('kind','quote','entries','usage'),optional=('dispatch_required',),label='实际制度来源索引合同',owner='reference_mapping')
            if 'dispatch_required' in spec and type(spec['dispatch_required']) is not bool:
                raise ProgramError('制度索引的分类派发标识必须为布尔值',owner='reference_mapping',kind='contract',rules=[rid])
            if spec['usage'] not in ('tier','parameters') or not isinstance(spec['entries'],list) or not 1<=len(spec['entries'])<=32:
                raise ProgramError('制度索引需明确真实表及资金使用方式',owner='reference_mapping',kind='contract',rules=[rid])
            entries=[];paths=[];seen=set()
            from bonus_agent.adaptive_reference_evidence import _label_matches
            for e in spec['entries']:
                contract(e,required=('table','file','label'),optional=('page','sheet'),label='实际制度表来源',owner='reference_mapping')
                tid=e['table'];t=cat.tables.get(tid) if isinstance(tid,str) else None
                if (not t or tid in seen or e['file']!=t.file or e.get('page')!=t.page or (e.get('sheet') or None)!=(t.sheet_name or None)
                        or not isinstance(e['label'],str) or not _label_matches(e['label'],t.title)):
                    raise ProgramError('实际制度索引与真实文件、页码/工作表、标题或表ID不一致',owner='reference_mapping',kind='binding',rules=[rid],details={'failure_code':'policy_source_index','declared':e,'actual_table':t.profile() if t else None})
                seen.add(tid);entries.append({**e,'actual_title':t.title,'origin':t.location(1,1),'header':t.rows[0]});paths.append(['policy_catalog','tables',tid])
            evidence={'kind':'policy_source_index','actual_rule':rule['quote'],'entries':entries,'usage_pending':True,'structured_contract':True,'usage_contract':spec['usage'],**({'dispatch_required':spec['dispatch_required']} if 'dispatch_required' in spec else {})}
        else:raise ProgramError(f'未支持的来源证明算子 {kind!r}',owner='reference_mapping',kind='unsupported',rules=[rid])
        result[rid]={'components':[{'phase':'reference_mapping','path':p} for p in paths],'execution_evidence':evidence}
    return result
