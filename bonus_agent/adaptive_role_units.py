"""Source-scoped units of institutional role shares, not new money formulas.

The unit scale is an operator property. It is not a business parameter that
needs a fabricated quotation of 100 or 0.01. Only complete, affirmative source
declarations about role/position shares are recognized. A table's actual unit
and the exact cell format take precedence over an applicable default. Nothing
here changes the general numeric/money/coefficient conversion functions.
"""
from __future__ import annotations

from decimal import Decimal
import re
import unicodedata

from bonus_core.engine.adaptive import ProgramError
from bonus_core.data.numeric import scale_decimal,UNIT_SUFFIX
from bonus_agent.recovery import fingerprint


def _norm(value):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC',str(value)))


_SUBJECT=r'(?:制度)?(?:角色|岗位|崗位)(?:分成比例|分配比例|份额|份額|比例|权重|權重)'
_UNIT=r'百分数(?:\(%\))?|百分數(?:\(%\))?|百分比(?:\(%\))?|%|千分数(?:\(‰\))?|千分數(?:\(‰\))?|千分比(?:\(‰\))?|‰|小数(?:比例|比率)?|小數(?:比例|比率)?|比例原值'
_TARGET=r'(?:(?P<table>[^。；;\n,，:：|]{1,100}?)表(?:中)?(?:的)?)?'
_DEFAULT=re.compile(_TARGET+_SUBJECT+r'(?:在)?(?:未标(?:明|注)?单位|未注明单位|未標(?:明|注)?單位|未註明單位|无单位|無單位|没有注明单位|没有标明单位|裸数)(?:时|時|的)?[,，]?(?:一律)?(?:默认|默認)?(?:按|以)(?P<unit>'+_UNIT+r')(?:计算|計算|处理|處理|解释|換算|换算|读取|讀取|录入|錄入|表示|参与分配|參與分配|计|計)?')
_EXPLICIT=re.compile(_TARGET+_SUBJECT+r'(?:的)?(?:单位(?:为|是|:)|單位(?:為|是|:))(?P<unit>'+_UNIT+r')|'+
    _TARGET.replace('?P<table>','?P<table2>')+_SUBJECT+r'以(?P<unit2>'+_UNIT+r')(?:表示|录入|錄入)')
_NUM=r'[+-]?(?:\d+(?:\.\d+)?|\.\d+)'
_EXAMPLE=re.compile(r'(?:例如[:,：]?|如[:,：]?)?(?:填(?:写|寫)?)?(?P<bare>'+_NUM+r')\s*(?:与|與|和|或)(?:填(?:写|寫)?)?(?P<explicit>'+_NUM+r')(?P<mark>[%‰])[,，]?(?:均|都|皆)(?:按|为|為|算作|折算为|折算為)(?P<ratio>'+_NUM+r')(?:参与分配|參與分配|计算|計算|处理|處理)?')
_PRECEDENCE=re.compile(r'(?:数值|數值)(?:、|,)(?:行列表头|行列表頭|行列标题|行列標題|行或列表头|行、列表头)(?:或|及|和)(?:本期|本批|当前|當前)?制度(?:明示|明确|明確)(?:的)?单位(?:时|時)[,，]?(?:按|以)(?:明示|明确|明確)(?:的)?单位(?:计算|計算|为准|為準|处理|處理)')


def _unit(text):
    if text.startswith(('小数','小數','比例原值')):return 'raw'
    if text.startswith(('千分','‰')):return 'permille'
    return 'percent'


def _declaration(text):
    q=re.sub(r'^(?:[-*]|\d+[.、)])','',_norm(text)).strip('。；;')
    # A comparison, exception or example alone is not authority for a unit.
    if re.match(r'例如|示例|举例|舉例|旧规则|舊規則|草案|废止|假设|假設',q):return None
    if re.match(r'不得|禁止|不再|如果|若|仅当|僅當|仅在|僅在',q):return None
    if m:=_DEFAULT.fullmatch(q):return {'target':m['table'],'unit':_unit(m['unit']),'mode':'default'}
    if m:=_EXPLICIT.fullmatch(q):return {'target':m['table'] or m['table2'],'unit':_unit(m['unit'] or m['unit2']),'mode':'explicit'}
    return None


def role_unit_policy_spans(raw):
    """Keep a declaration, its equivalent-value example and precedence as
    one actual source span. Independently meaningful residual clauses survive.

    A contradictory example is retained as evidence, never silently changed.
    Decimal comparison uses the written numbers, not a particular sample.
    """
    parts=list(re.finditer(r'[^。；;\n]+(?:[。；;]|\n|$)',raw));i=0;out=[]
    while i<len(parts):
        first=parts[i];policy=_declaration(first.group())
        if policy is None:i+=1;continue
        start,end=first.span();i+=1
        while i<len(parts):
            text=_norm(parts[i].group()).strip('。；;')
            if 'example' not in policy and (m:=_EXAMPLE.fullmatch(text)):
                bare,percent,ratio=(Decimal(m[x]) for x in ('bare','explicit','ratio'))
                adopted=scale_decimal(bare,policy['unit'],quotient_representation=True)
                explicit=scale_decimal(percent,UNIT_SUFFIX[m['mark']],quotient_representation=True)
                policy['example']={'bare':m['bare'],('explicit_percent' if m['mark']=='%' else 'explicit_permille'):m['explicit']+m['mark'],
                    'declared_ratio':m['ratio'],'converted_bare':str(adopted),'converted_explicit':str(explicit),
                    'consistent':adopted==explicit==ratio}
            elif not policy.get('explicit_precedence') and _PRECEDENCE.fullmatch(text):policy['explicit_precedence']=True
            else:break
            end=parts[i].end();i+=1
        out.append((start,end,policy))
    return out


def role_unit_policy(quote):
    spans=role_unit_policy_spans(quote)
    if len(spans)!=1:return None
    a,b,policy=spans[0]
    if quote[:a].strip(' \t\r\n。；;') or quote[b:].strip(' \t\r\n。；;'):return None
    return policy


def role_product_policy(quote):
    """Complete role/personal share multiplication rule with optional example.

    A bare role value and a separately expressed individual share are two
    different unit domains. The paired wording and the explicit non-current
    example disclaimer are required; an example alone is never authority.
    No original number is a production amount.
    """
    from bonus_agent.adaptive_rules import normalized
    from bonus_core.data.numeric import normalize_number
    from fractions import Fraction
    q=normalized(quote).rstrip('。.;；')
    q=re.sub(r'^(?:[-*+•]|\d{1,3}[.、)])','',q)
    role=r'(?:制度(?:表)?(?:中)?(?:的)?)?(?:角色|岗位|崗位)(?:分成比例|分配比例|份额|比例|权重)?'
    share=r'(?:名单|名册|名單)(?:中)?(?:的)?个人(?:份额|比例|分配比例)'
    lead=role+r'(?:裸数|未标(?:明|注)?单位|未注明单位)(?:时)?(?:默认)?(?:按|以)(?P<unit>'+_UNIT+r')(?:解释|换算|计算|读取|处理),'+share+r'(?:按|以)(?:其)?原文(?:明示)?单位(?:解释|换算|计算|读取|处理),(?:两者|二者)相乘(?:计算)?'
    m=re.fullmatch(lead,q)
    example=None
    if not m:
        labeled=r'(?:(?:财务)?(?:已确认的)?(?:通用)?(?:例子|示例|举例)|例如)[:：]?'
        sample=r'(?:项目|订单|合同|主对象|交易)(?:正常)?可分配(?:金额|奖金|提成)(?P<base>'+_NUM+r')(?:元)?,'
        sample+=r'(?:制度)?(?:角色|岗位)(?:值|裸数|比例|份额)(?P<bare>'+_NUM+r')[、,]'+share+r'(?P<share>'+_NUM+r'[%‰]),'
        sample+=r'(?:该人|该员工|个人)(?:原始|原值)(?:金额|提成|奖金)=(?P<formula>(?P<fbase>'+_NUM+r')\*(?P<frole>'+_NUM+r'[%‰])\*(?P<fshare>'+_NUM+r'[%‰])=(?P<stated>'+_NUM+r'))(?:元)?'
        disclaimer=r'(?:该例|本例|此例|该示例|本示例)(?:是|仅为|仅用于|用作)?(?:计算口径|核算口径|分配口径|计算|公式|算式)?(?:示意|说明|演示|参考),(?:不是|不代表|不作为|不用于|不得作为)(?:本期|本批|实际)(?:核算)?金额'
        m=re.fullmatch(lead+r'[。；;]'+labeled+sample+r'[。；;]'+disclaimer,q)
        if not m:return None
        base=Decimal(m['base']);bare=Decimal(m['bare']);person=normalize_number(m['share'],kind='ratio').value
        role_rate=scale_decimal(bare,_unit(m['unit']),quotient_representation=True)
        fbase=Decimal(m['fbase']);frole=normalize_number(m['frole'],kind='ratio').value;fshare=normalize_number(m['fshare'],kind='ratio').value
        stated=Decimal(m['stated']);calculated=Fraction(base)*Fraction(role_rate)*Fraction(person)
        example={'base':str(base),'role_rate':str(role_rate),'person_share':str(person),'calculated':str(stated),
                 'actual_formula':m['formula'],'actual_calculated_fraction':str(calculated),
                 'consistent':base==fbase and role_rate==frole and person==fshare and 0<=role_rate<=1 and 0<=person<=1 and calculated==Fraction(stated)}
    return {'target':None,'unit':_unit(m['unit']),'mode':'default','actual_product_policy':True,'individual_unit':'actual_source_unit',
            **({'worked_product_example':example} if example is not None else {})}


def role_rule_policy(rule):
    """The new compound recognizer is invoked only by its versioned effect."""
    if rule.get('source_effect')=='recipient_role_product_policy':
        return role_product_policy(rule.get('quote',''))
    return role_unit_policy(rule.get('quote','')) if not rule.get('formula') else None


def role_table_context(table):
    """For an unnamed generic declaration, require an actual role-allocation
    table label. A table merely containing the word 比例 or values summing to
    100 is not sufficient provenance.
    """
    context=_norm(str(table.title)+' '+str(table.rows[0] if table.rows else ''))
    allocation=re.search(r'分成比例|分配比例|歸屬比例|归属比例|角色(?:份额|份額|分成|分配|比例|权重)|岗位(?:份额|分成|分配|比例)|role(?:share|allocation)|allocation(?:rate|share|ratio)',context,re.I)
    if not allocation:return False
    # A project/budget table can also be named "分配比例". Require an
    # actual role/position subject or actual role labels for generic scope.
    if re.search(r'角色|岗位|崗位|人员|人員|员工|員工|role|recipient|personnel',context,re.I):return True
    labels=' '.join(str(row[0]) for row in table.rows[1:] if row)
    return bool(re.search(r'负责人|負責人|执行人|執行人|经理|經理|主管|代表|专员|專員|顾问|顧問|工程师|工程師|人员|人員|员工|員工|岗位|崗位|[组組岗崗部](?:\s|$)|role|manager|owner|agent|rep',labels,re.I))


def _named_table_matches(title,target):
    # A title can be prefixed with an actual organizational scope, e.g.
    # "某事业部 奖金分配比例". Do not apply a short table name to a
    # longer unrelated name or a prose sentence that merely references it.
    wanted=_norm(target)
    for part in re.split(r'\s*\|\s*|\n',str(title)):
        if re.search(r'参照|參照|参考|參考|不同于|不适用|不適用',part):continue
        label=_norm(part).removesuffix('表')
        if label==wanted:return True
        if label.endswith(wanted):
            prefix=label[:-len(wanted)]
            if re.search(r'(?:事[业業]部|部[门門]|区域|區域|地[区區]|[区區]|团队|團隊|分公司)$',prefix):return True
            # Actual whitespace separates a title from its organizational prefix.
            words=part.strip().split()
            if any(_norm(' '.join(words[i:])).removesuffix('表')==wanted for i in range(1,len(words))):return True
    return False


def _descriptor_cells(raw):
    """Only a complete physical Markdown row, never prose mentioning a table."""
    q=str(raw).strip()
    if '\n' in q or not q.startswith('|') or not q.endswith('|') or '\\|' in q:return None
    cells=[c.strip() for c in q[1:-1].split('|')]
    return cells if len(cells)==4 and all(cells) else None


def _descriptor_table_digest(table):
    return fingerprint({'table':table.id,'file':table.file,'title':table.title,'rows':table.rows})


def category_column_label(value):
    """A physical/declared column identity. In particular, retain footnotes."""
    return _norm(heading_label(value)).casefold()


def _explicit_column_alias(answer):
    """A completed same-column decision, not a suggested or conditional one.

    Require a full affirmative directive and exact quoted labels. Never
    infer equality from similar labels, percentages, or equal money.
    """
    q=_norm(answer).translate(str.maketrans('“”「」『』','""""""')).rstrip('。.')
    label=r'"([^"]+)"'
    m=re.fullmatch(r'(?:以(?:原生表|实际表)(?:实际)?列头为准,)?将'+label+r'(?:视为|等同于|作为)'+label+r'同一列(?:读取|取值|使用)',q)
    if m:return m[1],m[2],None
    m=re.fullmatch(label+r'(?:就是|等同于)'+label+r',按'+label+r'列(?:读取|取值|使用)(?:,候选适用范围合并为'+label+r')?',q)
    if m and category_column_label(m[2])==category_column_label(m[3]):
        return m[1],m[2],m[4]
    return None


def _confirmed_descriptor_aliases(units,source,table,declared,physical):
    """Bind answers only to the exact cited native descriptor and column.

    A decision about one table cannot supply the alias of another table.
    All unmatched or contradictory columns must remain unresolved.
    """
    declared_keys=[category_column_label(x) for x in declared]
    physical_keys=[category_column_label(x) for x in physical]
    if len(set(declared_keys))!=len(declared_keys) or len(set(physical_keys))!=len(physical_keys):return {}
    results={};aliases={}
    for aid,u in units.items():
        auth=u.get('authority') or {}
        if auth.get('kind')!='question_answer' or not auth.get('decision_key') or auth.get('value')!=u.get('text'):continue
        evidence=auth.get('evidence') or []
        exact=[e for e in evidence if e.get('ok') and e.get('kind')=='original_quote'
             and e.get('file')==source['file']+' / '+source['where'] and _norm(e.get('quote',''))==_norm(source['text'])]
        if not exact:continue
        # Do not partially complete a multi-source decision using a single
        # physical row, or ignore a separate operative instruction.
        if len(evidence)!=1 or not (decision:=_explicit_column_alias(u['text'])):return {}
        alias,target,scope=decision
        a,t=category_column_label(alias),category_column_label(target)
        if a not in declared_keys or a in physical_keys or t not in physical_keys:return {}
        if scope is not None:
            effective=[category_column_label(x) for x in re.split(r'[,、;]',scope) if x]
            if len(set(effective))!=len(effective) or set(effective)!=set(physical_keys):return {}
        if a in aliases and aliases[a]!=t:return {}
        aliases[a]=t
        column=physical_keys.index(t)+2
        results[aid]={'kind':'verified_native_role_category_alias','question_id':auth['id'],
             'decision_key':auth['decision_key'],'answer_digest':fingerprint(u['text']),
             'quote_digest':fingerprint(u['text'].strip().rstrip('。；;，,').rstrip()),
             'descriptor':{'unit':source['id'],'file':source['file'],'where':source['where'],'quote':source['text']},
             'table':table.id,'table_title':table.title,'table_file':table.file,'table_digest':_descriptor_table_digest(table),
             'alias':declared[declared_keys.index(a)],'target':physical[column-2],'column':column,
             'declared_categories':declared,'physical_categories':physical,
             'execution_owner':'roster','asking_owner':auth.get('owner')}
    if not results or {aliases.get(k,k) for k in declared_keys}!=set(physical_keys):return {}
    return results


def proven_category_answer(unit):
    proof=unit.get('role_category_alias_authority')
    auth=unit.get('authority') or {}
    if (isinstance(proof,dict) and proof.get('kind')=='verified_native_role_category_alias'
            and proof.get('execution_owner')=='roster' and auth.get('kind')=='question_answer'
            and proof.get('question_id')==auth.get('id') and proof.get('decision_key')==auth.get('decision_key')
            and proof.get('asking_owner')==auth.get('owner')
            and auth.get('value')==unit.get('text') and proof.get('answer_digest')==fingerprint(unit.get('text'))):
        return proof
    return None


def annotate_role_table_unit_descriptors(catalog,units,*,confirm_category_aliases=True):
    """Bind actual schema/default-unit metadata to one actual role table.

    A Markdown descriptor identifies the institutional table, row labels,
    category labels and default scale. The actual rates are in a different
    physical table. Require the original adjacent header and separator, an
    exact unique title, and the complete actual label domains. Never interpret
    a value row, budget ratio, or arbitrary percent as recipient-unit metadata.
    """
    from bonus_agent.adaptive_role_matrix import semantic_label
    from collections import defaultdict
    headers={'title':{'制度表标题','制度表標題','参数表标题','參數表標題','表标题','表標題','tabletitle','tablename'},
             'rows':{'适用行','適用行','适用角色','適用角色','角色行','applicablerows','roles'},
             'columns':{'适用列','適用列','适用类别','適用類別','applicablecolumns','categories'},
             'unit':{'裸数默认单位','裸數默認單位','裸数默認單位','默认单位','默認單位','barevaluedefaultunit','defaultunit'}}
    by_file=defaultdict(dict);duplicates=set()
    for uid,u in units.items():
        u.pop('role_table_unit_descriptor',None)
        u.pop('role_category_alias_authority',None)
        if any(u.get(k) for k in ('authority','superseded_entirely','active_text','report_declaration','report_field_list','table')):continue
        loc=re.fullmatch(r'第(\d+)行',str(u.get('where','')))
        if not loc or not u.get('file'):continue
        key=(u['file'],int(loc[1]))
        if key[1] in by_file[key[0]]:duplicates.add(key)
        by_file[key[0]][key[1]]=(uid,u)
    result={}
    for file,lines in by_file.items():
        for n,(header_id,h) in sorted(lines.items()):
            if (file,n) in duplicates or (file,n+1) in duplicates:continue
            cells=_descriptor_cells(h['text']);separator=lines.get(n+1)
            if not cells or not separator:continue
            names={}
            for i,cell in enumerate(cells):
                fields=[field for field,options in headers.items() if _norm(cell).casefold() in options]
                if len(fields)==1:names[fields[0]]=i
            separators=_descriptor_cells(separator[1]['text'])
            if set(names)!=set(headers) or not separators or not all(re.fullmatch(r':?-{3,}:?',x) for x in separators):continue
            j=n+2
            while j in lines and (file,j) not in duplicates:
                uid,u=lines[j];j+=1;row=_descriptor_cells(u['text'])
                if not row:break
                if any(u.get(k) for k in ('structural_header','administrative_preamble')):continue
                title,role_scope,column_scope,unit=(row[names[k]] for k in ('title','rows','columns','unit'))
                if not re.fullmatch(_UNIT,_norm(unit)):continue
                matches=[t for t in catalog.tables.values() if t.rows and len(t.rows)>=3 and role_table_context(t)
                         and _named_table_matches(t.title,_norm(title).removesuffix('表'))]
                if len(matches)!=1:continue
                table=matches[0]
                raw_roles=[x.strip() for x in re.split(r'[,，、;；]',role_scope) if x.strip()]
                raw_categories=[x.strip() for x in re.split(r'[,，、;；]',column_scope) if x.strip()]
                roles=[semantic_label(heading_label(r[0])) for r in table.rows[1:] if len(r)==len(table.rows[0])]
                categories=[semantic_label(heading_label(x)) for x in table.rows[0][1:]]
                stated_roles=[semantic_label(x) for x in raw_roles];stated_categories=[semantic_label(heading_label(x)) for x in raw_categories]
                if (not roles or len(roles)!=len(table.rows)-1 or len(set(roles))!=len(roles) or not all(roles+categories)
                        or len(set(stated_roles))!=len(stated_roles) or set(stated_roles)!=set(roles)):continue
                alias_proofs=_confirmed_descriptor_aliases(units,{**u,'id':uid},table,raw_categories,
                    [str(x) for x in table.rows[0][1:]]) if confirm_category_aliases else {}
                if not alias_proofs and set(stated_categories)!=set(categories):continue
                proof={'kind':'role_table_default_unit_descriptor','source_digest':fingerprint(u['text']),'quote_digest':fingerprint(u['text'].strip()),
                       'file':file,'where':u['where'],'header_source':{'unit':header_id,'file':file,'where':h['where'],'quote':h['text']},
                       'separator_source':{'unit':separator[0],'where':separator[1]['where'],'quote':separator[1]['text']},
                       'table':table.id,'table_title':table.title,'table_file':table.file,'table_digest':_descriptor_table_digest(table),
                       'target':title,'declared_role_names':raw_roles,'declared_category_names':raw_categories,
                       'physical_role_headers':[str(r[0]) for r in table.rows[1:]],'physical_category_headers':[str(x) for x in table.rows[0][1:]],
                       'unit':_unit(_norm(unit)),'mode':'default','actual_rate_values_not_in_descriptor':True,
                       'review_route':{'phase':'reference_mapping','level':'source','operation':'binding','kind':'table'},
                       'execution_route':{'phase':'roster','level':'person','operation':'parameter','kind':'table'}}
                if alias_proofs:
                    proof['confirmed_category_aliases']={aid:v for aid,v in alias_proofs.items()}
                    for aid,v in alias_proofs.items():units[aid]['role_category_alias_authority']=v
                u['role_table_unit_descriptor']=proof;result[uid]=proof
    return result


def role_category_alias_proofs(table,rules):
    """Revalidate the actual column before linking a scoped answer to rates."""
    proofs={}
    actual=[str(x) for x in table.rows[0][1:]]
    for rid,r in rules.items():
        p=r.get('role_category_alias_authority')
        if r.get('source_effect')!='role_category_alias_answer' or not p or p.get('table')!=table.id:continue
        column=p.get('column')
        if (p.get('quote_digest')!=fingerprint(r['quote']) or p.get('table_digest')!=_descriptor_table_digest(table)
                or p.get('physical_categories')!=actual or type(column) is not int or not 2<=column<=len(actual)+1
                or p.get('target')!=actual[column-2] or category_column_label(p.get('alias')) in {category_column_label(x) for x in actual}):
            raise ProgramError('角色类别列答复与当前制度原件不一致，必须重新绑定实际列',owner='roster',kind='coverage',
                rules=[rid],details={'failure_code':'role_category_alias_changed','actual_proof':p,'actual_columns':actual})
        proofs[rid]=p
    return proofs


def _descriptor_policy(table,rule):
    proof=rule.get('role_table_unit_descriptor')
    if not isinstance(proof,dict) or rule.get('source_effect')!='role_table_unit_descriptor' or proof.get('table')!=table.id:return None
    if (proof.get('quote_digest')!=fingerprint(rule.get('quote','')) or proof.get('table_digest')!=_descriptor_table_digest(table)
            or proof.get('unit') not in ('raw','percent','permille') or proof.get('mode')!='default'):
        raise ProgramError('实际制度表标题、行列或裸数单位证明与当前原件不一致，需重新绑定实际表',owner='roster',kind='coverage',location=table.location(1,1),
                           rules=[rule.get('id')] if rule.get('id') else (),details={'failure_code':'role_table_unit_descriptor_changed','actual_descriptor':proof})
    return {'target':proof['target'],'unit':proof['unit'],'mode':'default','descriptor_proof':proof}


def table_policies(table, rules):
    """Resolve only applicable active declarations. Do not borrow an unrelated
    rate, a budget-achievement rule, or a numeric example from another table.
    """
    selected={}
    for rid,r in rules.items():
        if not r.get('formula') and (p:=_descriptor_policy(table,r)):
            selected[rid]={**p,'quote':r['quote'],'source':r.get('source',{})};continue
        p=role_rule_policy(r)
        if not p:continue
        if p['target']:
            # Named scope is literal. Titles can have a regional prefix and
            # slide context, but never use value similarity to select a table.
            if not _named_table_matches(table.title,p['target']):continue
        elif not role_table_context(table):continue
        selected[rid]={**p,'quote':r['quote'],'source':r.get('source',{})}
    return selected


def heading_unit(value):
    """A written unit label, not a search for any '%' anywhere in a heading.
    E.g. '达成率<50%' describes a category, not the table's value unit.
    """
    q=_norm(value)
    m=re.search(r'\(('+_UNIT+r')\)$',q) or re.search(r'(?:单位|單位)[:：]('+_UNIT+r')$',q)
    if m:return _unit(m[1])
    if re.fullmatch(_UNIT,q):return _unit(q)
    if m:=re.search(r'(?:比例|份额|份額|费率|費率|权重|權重|系数|係数|系數|达成率|達成率|提成率)([%‰])$',q):return _unit(m[1])
    return None


def heading_label(value):
    """Remove only a proved terminal unit from a role/category label."""
    q=unicodedata.normalize('NFKC',str(value)).strip()
    if not heading_unit(q):return q
    q=re.sub(r'\s*\(('+_UNIT+r')\)$','',q)
    q=re.sub(r'\s*(?:单位|單位)[:：]\s*('+_UNIT+r')$','',q)
    if q.endswith(('%','‰')) and not re.fullmatch(_UNIT,q):q=q[:-1]
    return q.strip()


def _conflict(table,row,column,reason,policies,**facts):
    raise ProgramError(reason,owner='roster',kind='material',location=table.location(row,column),rules=list(policies),
        details={'failure_code':'role_unit_conflict','actual_material_conflict':True,'table':table.id,'title':table.title,
            'cell':{'row':row,'column':column,'raw':table.cell(row,column)},'actual_policies':policies,**facts})


def resolve_role_unit(table,row,column,part,policies):
    """Return the original unit and its actual source, before any conversion.

    Explicit cell % (including Excel's displayed % handled by the catalog)
    wins over a default. Conflicting row and column unit labels for a bare
    cell are evidence of real ambiguity, not permission to choose by closure.
    """
    for p in policies.values():
        if p.get('example',{}).get('consistent') is False:
            _conflict(table,row,column,'角色份额单位约定与同一原文换算示例相矛盾，需确认采用哪一口径',policies)
    if part['explicit_percent']:return 'percent','cell'
    if part.get('explicit_permille'):return 'permille','cell'
    row_unit=heading_unit(table.rows[row-1][0]);column_unit=heading_unit(table.rows[0][column-1])
    if row_unit and column_unit and row_unit!=column_unit:
        _conflict(table,row,column,'同一角色份额的行、列表头明示了不同单位，裸数不能据金额猜测',policies,
                  row_header=table.rows[row-1][0],column_header=table.rows[0][column-1],row_unit=row_unit,column_unit=column_unit)
    if row_unit or column_unit:
        header_unit=row_unit or column_unit
        explicit=[p for p in policies.values() if p['mode']=='explicit']
        if explicit:
            specific=max(bool(p['target']) for p in explicit)
            if any(p['unit']!=header_unit for p in explicit if bool(p['target'])==specific):
                _conflict(table,row,column,'实际表头明示单位与有效制度的明示单位不一致',policies,
                          row_header=table.rows[row-1][0],column_header=table.rows[0][column-1],row_unit=row_unit,column_unit=column_unit)
        return header_unit,'row_header' if row_unit else 'column_header'
    if not policies:return None,None
    # Explicit current table policy overrides an unmarked default. More
    # specific named scope overrides a general declaration of the same kind.
    priority=lambda p:(p['mode']=='explicit',bool(p['target']))
    top=max(priority(p) for p in policies.values())
    active={p['unit'] for p in policies.values() if priority(p)==top}
    if len(active)!=1:
        _conflict(table,row,column,'同一角色制度表存在互相冲突的有效单位口径，不能自行选择',policies)
    return active.pop(),'policy'


def is_nonrole_value_suffix(branch):
    """A physical currency/quantity/multiplier suffix is not a role branch."""
    return bool(re.match(r'^(?:万元|亿元|元|万|亿|个|件|人|倍|‰)(?:$|\s|\()',branch))


def verify_role_unit_consumers(catalog,rules,roster,matrix=None):
    """A citation alone is not execution of a unit declaration.

    Native matrices prove all actual cells. The general compiler may also
    bind a rate to a real table cell, but it must preserve that cell's
    normalized value and must not apply a second implicit scale factor.
    Unknown layouts remain explicit missing proofs, not guessed numbers.
    """
    needed={rid:r for rid,r in rules.items() if r.get('phase')=='roster' and (role_rule_policy(r) or (not r.get('formula') and r.get('source_effect')=='role_table_unit_descriptor'))}
    if not needed:return {}
    evidence={};used=set()
    if matrix is not None:
        evidence=matrix.get('unit_evidence',{})
        used={rid for v in evidence.values() for rid in v['policy_rules']}
    else:
        from bonus_agent.adaptive_role_matrix import numeric_rate_line
        from bonus_agent.adaptive_sources import read_literal,convert_value
        def references(expr):
            if isinstance(expr,dict):
                if isinstance(expr.get('param'),str):return {expr['param']}
                return set().union(*(references(v) for v in expr.values()))
            if isinstance(expr,list):return set().union(*(references(v) for v in expr))
            return set()
        def selection_only(expr,name):
            if name not in references(expr):return True
            if expr=={'param':name}:return True
            if isinstance(expr,dict) and expr.get('op')=='if' and isinstance(expr.get('args'),list) and len(expr['args'])==3:
                cond,a,b=expr['args']
                return name not in references(cond) and selection_only(a,name) and selection_only(b,name)
            return False
        active=set().union(*(references(r.get('rate')) for r in roster.get('roles',{}).values()))
        for name,p in roster.get('parameters',{}).items():
            src=p.get('source',{})
            if name not in active or not isinstance(src,dict):continue
            table_id=src.get('table');r,c=src.get('row'),src.get('column')
            if table_id in catalog.tables:t=catalog.tables[table_id]
            elif src.get('sheet') in catalog.sheets:
                from openpyxl.utils import column_index_from_string
                sheet=catalog.sheets[src['sheet']];c=column_index_from_string(c) if isinstance(c,str) else c
                matches=[t for t in catalog.tables.values() if t.file==sheet.file and t.sheet_name==sheet.name and type(r) is int and type(c) is int and
                    t.row_offset<r<=t.row_offset+len(t.rows) and t.col_offset<c<=t.col_offset+len(t.rows[r-t.row_offset-1])]
                if len(matches)!=1:continue
                t=matches[0];r-=t.row_offset;c-=t.col_offset
            else:continue
            if not (type(r) is int and type(c) is int and r>=2 and c>=2):continue
            policies=table_policies(t,needed)
            if not policies:continue
            raw=t.cell(r,c);line=src.get('line')
            if line is not None:
                lines=str(raw).splitlines()
                if type(line) is not int or not 1<=line<=len(lines):continue
                raw=lines[line-1]
            part=numeric_rate_line(raw)
            if not part or is_nonrole_value_suffix(part['branch']):continue
            unit,authority=resolve_role_unit(t,r,c,part,policies)
            if unit is None:continue
            expected=scale_decimal(part['value'],unit,quotient_representation=True)
            raw_value,where=read_literal(catalog,src)
            actual=convert_value(raw_value,{'kind':p.get('kind'),'unit':p.get('unit'),'nullable':False},location=where)
            if p.get('kind')!='ratio' or actual!=expected:
                raise ProgramError('实际制度角色份额单位未落实到被引用的参数；须读取原格并按其明示单位或适用默认值转换一次',owner='roster',kind='binding',metric=name,location=where,rules=list(policies),
                    details={'failure_code':'role_unit_binding','actual_raw':str(raw),'actual_unit':p.get('unit'),'required_unit':unit,'actual_value':str(actual),'required_value':str(expected),'actual_policies':policies})
            for rid,role in roster.get('roles',{}).items():
                expr=role.get('rate')
                if name not in references(expr):continue
                literal=any(rules.get(rule,{}).get('formula') and binding.get('target')=='role:'+rid and not binding.get('path') for rule,binding in roster.get('formula_bindings',{}).items() if isinstance(binding,dict))
                if not literal and not selection_only(expr,name):
                    raise ProgramError('角色率已经按制度单位转换为比例，不能再凭空乘除一个单位折算系数；若另有计奖公式必须有真实公式绑定',owner='roster',kind='coverage',metric=name,location=where,rules=list(policies),
                        details={'failure_code':'role_unit_binding','actual_rate_expression':expr,'required_value':str(expected),'actual_policies':policies})
            evidence[name]={'source':where,'raw':str(raw),'unit':unit,'unit_source':authority,'normalized_value':str(expected),'policy_rules':sorted(policies)}
            used.update(policies)
    missing=set(needed)-used
    if missing:
        raise ProgramError('真实角色份额单位规则尚未连接到实际制度费率来源；只登记条款ID不能证明已按该单位分配',owner='roster',kind='coverage',rules=sorted(missing),
            details={'failure_code':'role_unit_binding','missing':sorted(missing),'actual_policies':{rid:needed[rid]['quote'] for rid in missing},
                     'required':'绑定适用的制度表真实费率格，按原单位一次转换并在实际角色率表达式中使用。'})
    return evidence
