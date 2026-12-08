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


def normalize_organization(value):
    if value is None:return ''
    if not isinstance(value,str):raise ValueError('所属事业群/部门必须填写实际名称。')
    label=re.sub(r'\s+',' ',unicodedata.normalize('NFKC',value)).strip()
    label=label.translate(str.maketrans('業門團','业门团'))
    if len(label)>100 or any(unicodedata.category(c).startswith('C') for c in label):raise ValueError('所属事业群/部门名称无效，请填写实际组织名称。')
    return label


_GROUP=re.compile(r'第[零〇一二两三四五六七八九十百0-9]+事[业業]群')
_POLICY=re.compile(r'制度|提成|奖金|計獎|计奖|激励|獎勵|奖励|适用范围|適用範圍')


def group_names(value):
    return {normalize_organization(x) for x in _GROUP.findall(str(value))}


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
                key=(path.name,group)
                if key not in seen:claims.append({'file':path.name,'where':where,'quote':quote[:400],'organization':group});seen.add(key)
    return claims


def validate_organization_materials(organization,materials):
    expected=group_names(organization)
    if not expected:return []
    claims=actual_organization_claims(materials)
    conflict=[c for c in claims if c['organization'] not in expected]
    if conflict:
        item=conflict[0]
        raise ValueError(f'本次选择的是「{organization}」，但《{item["file"]}》的{item["where"]}写有「{item["organization"]}」（{item["quote"]}）。'
                         '可能选择了错误的事业群/部门或上传了不同制度。请核对实际适用范围：如果本次属于其他事业群/部门，请新建独立核算案卷；不要把不同组织的提成规则合并。本轮未开始模型计算。')
    return claims


def scope_record(organization,award,mode):
    return {'organization':normalize_organization(organization),'award':str(award).strip(),'mode':mode}


def scope_note(scope):
    if not scope:return ''
    return (f'当前核算组织范围：{scope["organization"]}；奖项：{scope["award"]}。这是本案适用边界，不是费率、金额或新增制度。'
            '规则、数据映射、公式和历史答复只在实际原件明确适用该组织/部门/奖项时使用。'
            '同一事业群内不同部门、区域或产品的制度可能不同，必须保留原文中的实际适用条件并逐对象绑定；不得把一个部门的规则默认扩展给其他部门。'
            '若当前原件有不同组织或部门的适用冲突，指出实际文件和条款、缺少的依据及影响，按当前材料核对或向财务提出具体问题。')
