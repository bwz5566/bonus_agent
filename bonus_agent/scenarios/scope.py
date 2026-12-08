"""Organization applicability is case metadata, never a financial formula.

Known scene packs and independent department cases use separate namespaces.
The preflight only recognizes explicit numbered business-group descriptions
in actual document titles or scope statements. It does not infer units,
departments, rates or applicability from a similar employee/data table.
"""
from pathlib import Path
import re
import unicodedata
import zipfile
from xml.etree import ElementTree

_GROUP=re.compile(r'第\s*([零〇一二两三四五六七八九十百0-9]+)\s*事[业業]群')
_POLICY=re.compile(r'制度|提成|奖金|計獎|计奖|激励|獎勵|奖励|适用范围|適用範圍')
_NUMERAL='零一二三四五六七八九'


def _canonical_group(match):
    number=match[1].replace('两','二').replace('〇','零')
    if number.isdecimal() and len(number)<=2 and 0<int(number)<100:
        n=int(number);number=_NUMERAL[n] if n<10 else ('' if n//10==1 else _NUMERAL[n//10])+'十'+(_NUMERAL[n%10] if n%10 else '')
    return '第'+number+'事业群'


def normalize_organization(value):
    if value is None:return ''
    if not isinstance(value,str):raise ValueError('所属事业群/部门必须填写实际名称。')
    label=re.sub(r'\s+',' ',unicodedata.normalize('NFKC',value)).strip()
    label=label.translate(str.maketrans('業門團','业门团'))
    label=re.sub(r'\s*/\s*','/',_GROUP.sub(_canonical_group,label))
    if len(label)>100 or any(unicodedata.category(c).startswith('C') for c in label):raise ValueError('所属事业群/部门名称无效，请填写实际组织名称。')
    return label


def group_names(value):
    return {_canonical_group(x) for x in _GROUP.finditer(unicodedata.normalize('NFKC',str(value)))}


def _title_observations(path):
    """Read the actual front title/explicit applicability, not body mentions."""
    yield ('文件名称',path.stem)
    try:
        if path.suffix.lower() in ('.md','.txt'):
            text=path.read_text(encoding='utf-8-sig')
            lines=[x.strip() for x in text.splitlines()[:30] if x.strip()]
            if lines:yield ('文档首行',lines[0])
            for line in lines[:12]:
                if line.startswith('#') or re.search(r'^(?:本制度|本规则|本文件|适用范围|適用範圍).{0,12}(?:适用|適用|仅限|僅限|[:：])',line):
                    yield ('文档标题/适用范围',line)
        elif path.suffix.lower() in ('.pptx','.docx'):
            member='ppt/slides/slide1.xml' if path.suffix.lower()=='.pptx' else 'word/document.xml'
            with zipfile.ZipFile(path) as z:
                # This is a bounded title observation, not document execution.
                info=z.getinfo(member)
                if info.file_size>2_000_000:return
                root=ElementTree.fromstring(z.read(info))
            if path.suffix.lower()=='.pptx':
                values=[el.text for el in root.iter() if el.tag.endswith('}t') and el.text]
                for value in values[:8]:yield ('首页标题',value)
                if values:yield ('首页标题文字',' '.join(values[:8]))
            else:
                values=[''.join(t.text or '' for t in el.iter() if t.tag.endswith('}t')) for el in root.iter() if el.tag.endswith('}p')]
                values=[x.strip() for x in values if x.strip()]
                if values:yield ('文档首段',values[0])
                for value in values[:8]:
                    if re.search(r'^(?:本制度|本规则|本文件|适用范围|適用範圍).{0,12}(?:适用|適用|仅限|僅限|[:：])',value):yield ('适用范围',value)
    except (OSError,UnicodeError,KeyError,ValueError,zipfile.BadZipFile,ElementTree.ParseError):
        # Ordinary physical material validation still handles unreadable
        # documents. An inconclusive title cannot prove a different group.
        return


def actual_organization_claims(materials):
    from bonus_agent.auto import collect_files
    claims=[];seen=set()
    if not materials:return claims
    try:paths=collect_files(materials)
    except FileNotFoundError:return claims   # ordinary loader still reports missing inputs
    for path in paths:
        if path.suffix.lower() not in ('.md','.txt','.pptx','.docx','.xlsx','.xlsm','.pdf'):continue
        for where,quote in _title_observations(path):
            if not _POLICY.search(quote):continue
            for group in sorted(group_names(quote)):
                key=(path.name,group,quote)
                if key not in seen:claims.append({'file':path.name,'where':where,'quote':quote[:400],'organization':group});seen.add(key)
    return claims


def validate_organization_materials(organization,materials):
    expected=group_names(organization)
    claims=actual_organization_claims(materials) if expected else []
    # A single source title explicitly containing both organizations may be
    # a joint policy; do not assume it excludes the selected group. Its
    # individual clauses must still pass the current organization scope.
    conflict=[c for c in claims if c['organization'] not in expected and not group_names(c['quote']).intersection(expected)]
    if conflict:
        item=conflict[0]
        raise ValueError(f'本次选择的是「{organization}」，但《{item["file"]}》的{item["where"]}写有「{item["organization"]}」（{item["quote"]}）。'
                         '可能选择了错误的事业群/部门或上传了不同制度。请核对实际适用范围：如果本次属于其他事业群/部门，请新建独立核算案卷；不要把不同组织的提成规则合并。本轮未开始模型计算。')
    # A precise department declaration is also a scope boundary. Only
    # compare explicit single-organization declarations, never guess a
    # department from a random data header or a policy mentioning it.
    if materials and (selected:=_department_name(organization)):
        from bonus_agent.auto import collect_files
        try:paths=collect_files(materials)
        except FileNotFoundError:paths=[]
        for path in paths:
            for where,quote in _title_observations(path):
                declaration=re.fullmatch(r'\s*[#*\-]*\s*(?:适用范围|適用範圍|(?:本制度|本规则|本文件)(?:仅|僅)?(?:适用|適用)(?:于|於)?)\s*[:：]?\s*([^，,、。；;\n]+)[。；;]?\s*',quote)
                if not declaration or len(declaration[1])>100:continue
                try:observed=normalize_organization(declaration[1])
                except ValueError:continue  # not a single readable organization name
                dept=_department_name(observed)
                if dept and dept!=selected:
                    raise ValueError(f'本案填写的部门是「{organization}」，但《{path.name}》{where}明确写「{quote}」。两个部门的制度不一定相同；请更正所属部门或上传对应部门制度。本轮未开始模型计算。')
    return claims


def _department_name(organization):
    if not organization:return ''
    name=normalize_organization(organization).split('/')[-1]
    if re.fullmatch(r'[\w\-]{2,40}(?:事业部|部门|中心|部)',name) and not group_names(name) and not re.search(r'(?:部|中心|部门)(?:和|与|及|或)|各部门|所有部门|全部部门',name):return name
    return ''


def scope_record(organization,award,mode):
    return {'organization':normalize_organization(organization),'award':str(award).strip(),'mode':mode}


def scope_note(scope):
    if not scope:return ''
    return (f'当前核算组织范围：{scope["organization"]}；奖项：{scope["award"]}。这是本案适用边界，不是费率、金额或新增制度。'
            '用户为本案选择和上传的文件是当前候选资料，配套数据表和说明不必每条重复书写组织名称；没有组织标注不等于另一组织的制度，不能据此漏掉本批真实规则或数据绑定。'
            '结合本案实际引用、表格、奖项及适用条件核对各材料职责；原件明确属于不适用范围时才排除，实际适用关系缺失或冲突且影响金额时才提问。规则、数据映射、公式及历史答复跨案复用必须核对同一实际组织/部门/奖项和原件适用范围。'
            '同一事业群内不同部门、区域或产品的制度可能不同，必须保留原文中的实际适用条件并逐对象绑定；不得把一个部门的规则默认扩展给其他部门。'
            '合并制度中仅使用本组织规则及原件明确的共同条款；其他组织专属条款不参与本案。'
            '若当前原件有不同组织或部门的适用冲突，指出实际文件和条款、缺少的依据及影响，按当前材料核对或向财务提出具体问题。')
