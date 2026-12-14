from datetime import datetime
from types import SimpleNamespace
from copy import deepcopy

import pytest
from hypothesis import given, strategies as st

from bonus_agent.adaptive_rules import validate_clause_chunk
from bonus_agent.scope_evidence import ScopeEvidence
from bonus_agent.source_review import (date_bindings, link_review_sources, missing_rate_evidence,
                                       answer_needs_detail, verify_local_bindings)
from bonus_core.engine.adaptive import ProgramError


def ref(text, where, file='清单.docx'):
    return dict(text=text, file=file, where=str(where))


def rates(key='BRZ'):
    sheet='费率.xlsx'
    rows=['分组 | 产品 | 销售比例 | 技术比例', f'{key} | 甲 | 3% | 0%', f'{key} | 乙 | 2.5% | 1%']
    units={str(i):ref(r, '分页!'+str(i), sheet) for i,r in enumerate(rows,1)}
    units.update(P=ref(f'{key}没有对应比例，请补充费率。',9),U=ref('其他说明',30),
                 H=ref('请确认：',10),D=ref('按0%，无需另发。',11),N=ref('另定费率：……',12))
    def q(uid,kind,answer):
        u=units[uid]
        return dict(id='q'+uid, scope_fingerprint='current', decision_type=kind, decision_key='key'+uid,
                    options=[answer], answer=answer, related='scope_mapping', decision_owner='scope_mapping',
                    text=u['text'], evidence=[dict(ok=True,kind='original_quote',
                    file=u['file']+' / '+u['where'],quote=u['text'])])
    return units,q('2','binding','本表用于本次核算'),q('P','policy',f'提供{key}单独销售、技术费率')


@given(st.dates(), st.booleans(), st.integers(1,9999999))
def test_physical_date_not_shifted_across_empty_column(day, first, code):
    stamp=datetime.combine(day,datetime.min.time())
    positions=[stamp,None] if first else [None,stamp]
    rows=[['机构编号','机构名称','成立日期','登记日期'],[code,'甲公司',*positions]]
    c=SimpleNamespace(sheets={'X':SimpleNamespace(file='机构.xlsx',name='名单',rows=rows,merges=[])})
    u={'H':ref(' | '.join(rows[0]),'名单!1','机构.xlsx'),
       'B':ref(f'{code} | 甲公司 | {stamp}','名单!2','机构.xlsx')}
    inv={'sheets':{'X':{'kind':'data'}}}
    local=date_bindings(c,inv,u,{'B':u['B']})
    assert set(local)=={'B'}
    binding=local['B']
    assert ('C2 成立日期' if first else 'D2 登记日期')+'='+day.isoformat() in binding['clauses'][0]['meaning']
    assert ('D2 登记日期' if first else 'C2 成立日期')+'=空白' in binding['clauses'][0]['meaning']
    ob,_=validate_clause_chunk({'B':u['B']},{'units':deepcopy(local)})
    assert ob['B:1']['operation']=='binding' and ob['B:1']['quote']==u['B']['text']
    verify_local_bindings(local,local)
    with pytest.raises(ProgramError):
        verify_local_bindings(local,{'B':dict(binding,clauses=[])})
    assert not date_bindings(c,{'sheets':{'X':{'kind':'rule'}}},u,u)
    assert not date_bindings(c,inv,u,{})
    rows[1][2]='=A2/10'
    assert not date_bindings(c,inv,u,u)


def test_policy_locality_needs_verified_category_and_keeps_all_dependents():
    units, binding, choice=rates()
    groups={i:dict(members={i:u['text']},spreadsheet=i.isdigit()) for i,u in units.items()}
    idx=ScopeEvidence(groups,units,[binding,choice],'current')
    for key in ('1','2','3','P'):
        assert choice['id'] in idx.answer_ids({key:groups[key]},[choice])
    assert idx.answer_ids({'U':groups['U']},[choice])==set()
    for edit in ({'answer':'所有部门不再发奖'}, {'evidence':[]}, {'scope_fingerprint':'old'},
                 {'options':['所有客户使用BRZ费率'],'answer':'所有客户使用BRZ费率'}):
        other={**choice,**edit}
        assert ScopeEvidence(groups,units,[other],'current').answer_ids({'U':groups['U']},[other])=={choice['id']}


def test_rate_reference_is_read_only_and_conflicts_are_never_answers():
    units,binding,choice=rates()
    link_review_sources(units,[binding,choice],'current')
    key='related_rate_sources'
    assert key not in units['U'] and units['P'][key][0]['examples'][0]['quote'].endswith('3% | 0%')
    assert units['P']['nearby_form_reply']['quote']=='按0%，无需另发。'
    q={'text':'BRZ没有费率，请提供销售和技术比例','decision_type':'policy','missing':'BRZ未提供单独费率'}
    evidence=choice['evidence']
    proof=missing_rate_evidence(units,q,evidence)
    assert proof['file']=='费率.xlsx' and proof['rows']==2 and proof['confirmed_by']==binding['id']
    assert not missing_rate_evidence(units,{**q,'missing':'BRZ 缺少第三档，存在冲突'},evidence)
    assert not missing_rate_evidence(units,q,[])
    assert not missing_rate_evidence(units,{**q,'text':'BRZX 缺少比例','missing':'BRZX未提供费率'},evidence)
    link_review_sources(units,[dict(binding,withdrawn=True)],'current')
    assert not missing_rate_evidence(units,q,evidence)
    for i in ['1','2','3']:
        units['X'+i]=dict(units[i],file='第二张.xlsx')
    link_review_sources(units,[binding],'current')
    assert not missing_rate_evidence(units,q,evidence)


def test_no_rate_override_from_incomplete_empty_or_unrelated_sources():
    for wrong in ('BRZ | 乙 | 2.5% | ', 'BRZ | 甲 | 4% | 0%', 'BRZ | 乙 | 待确认 | 1%'):
        u, b, choice=rates()
        u['3']['text']=wrong
        link_review_sources(u,[b],'current')
        assert not missing_rate_evidence(u,{'text':'BRZ缺费率','decision_type':'policy','missing':'未提供比例'},choice['evidence'])


def test_promise_needs_details_not_a_calculation_rule():
    assert answer_needs_detail('提供专项销售、研发费率')
    assert answer_needs_detail('另定费率，见下方说明')
    for answer in ('按5%计算','按现行A档','使用已提供的费率表','提供的参考数据不参与分配','按附件《分档明细.xlsx》计算'):
        assert not answer_needs_detail(answer)


def test_blank_prompts_require_reviewed_context_and_resolved_alternative():
    from bonus_agent.source_review import empty_form_prompts
    u,b,q=rates()
    u['X']=ref('BRZ补充口径：在此填写或附费率表',14)
    u['Y']=ref('其他日期口径：在此填写（如无可留空）',15)
    u['Z']=ref('另定费率／说明：甲档＝……；乙档＝……',16)
    calc={k:v for k,v in u.items() if k not in ('X','Y','Z')}
    link_review_sources(calc,[b],'current',form_units=u)
    assert empty_form_prompts(u,calc)=={'X','Y','Z'}
    assert not empty_form_prompts(u,u)
    link_review_sources(calc,[],'current',form_units=u)
    assert 'X' not in empty_form_prompts(u,calc)
    for value in ('其他日期口径：在此填写。按实际发货日期','另定费率／说明：甲档＝0%；乙档＝……',
                  '其他日期口径：必须在此填写','其他日期口径：在此填写或附名单','业务比例：在此填写'):
        u['Y']['text']=value
        assert 'Y' not in empty_form_prompts(u,calc)


def test_bound_data_row_does_not_become_a_population_after_answer():
    from bonus_agent.source_review import physical_answer_links
    row=ref('711 | 某公司 | 2031-10-03 00:00:00','登记!7','单位.xlsx')
    cells={'r':{'clauses':[{'meaning':'C7 进入时间=空白，D7 复核日期=2031-10-03'}]}}
    q=dict(id='a',decision_type='binding',decision_key='d1',scope_fingerprint='v',
           options=['适用，本表为本批参考数据','不适用'],answer='适用，本表为本批参考数据',
           evidence=[dict(ok=True,file='单位.xlsx / 登记!7',kind='original_quote',quote=row['text'])])
    auth=ref(q['answer'],'a','本批答复')
    auth['authority']={'id':'a','kind':'question_answer','decision_key':'d1','scope':'v'}
    src={'r':row,'ans':auth}
    assert physical_answer_links(src,cells,{'r':{'a'}},[q],'v')=={'r'}
    assert 'D7 复核日期' in src['ans']['physical_cells']
    assert src['ans']['text']==q['answer']
    assert not physical_answer_links({'r':row},cells,{'r':{'a'}},[q],'v')
    for change in ({'answer':'不适用'}, {'scope_fingerprint':'old'}, {'decision_type':'policy'},
                   {'answer':'本表全部按7%计算'}, {'answer':'仅纳入这一行'}, {'withdrawn':'撤回'}):
        assert not physical_answer_links(src,cells,{'r':{'a'}},[{**q,**change}],'v')


@pytest.mark.parametrize('native',[True,False])
def test_rate_column_move_and_context_only_response(native):
    from bonus_agent.source_review import question_source_note
    u,b,q=rates('VXN')
    for k in '123':
        a,bucket,c,d=u[k]['text'].split(' | ')
        u[k]['text']=' | '.join([d,bucket,a,c])
        if native:
            u[k].update(table='T8',row=int(k),where='表格第'+k+'行',file='政策.docx')
    b['evidence'][0].update(file=u['2']['file']+' / '+u['2']['where'],quote=u['2']['text'])
    active={k:x for k,x in u.items() if k not in ('H','D','N')}
    link_review_sources(active,[b],'current',form_units=u)
    assert active['P']['nearby_form_reply']['context_only']
    note=question_source_note(active,q['evidence'])
    assert u['2']['file'] in note and '按0%' in note and '未作为计算依据' in note
    assert question_source_note(active,[{**q['evidence'][0],'ok':False}])==''
    assert active['P']['related_rate_sources'][0]['confirmed_by']=='q2'


@pytest.mark.parametrize('company, expected_rows', [('南区',0),('南区质量检测中心第一分公司',4)])
def test_real_entry_finds_confirmed_rate_and_still_surfaces_unresolved_issue(tmp_path, company, expected_rows):
    """Exercise the web backend through two rounds with unrelated synthetic inputs."""
    import json
    from docx import Document
    from openpyxl import Workbook
    from bonus_agent.agent import run_agent
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.llm import FakeLLM

    policy, prices, entities = [tmp_path/k for k in ('巡检.docx','专项.xlsx','机构.xlsx')]
    doc = Document()
    doc.add_paragraph('季度巡检奖按机构和服务分组计算。本季度VXN没有对应比例，请补充费率。')
    doc.save(policy)
    wb = Workbook()
    wb.active.append(['组别','服务类型','巡检比例'])
    for kind, amount in [('驻点',.03), ('出差',.02)]:
        wb.active.append(['VXN',kind,amount])
        wb.active.cell(wb.active.max_row,3).number_format='0.00%'
    wb.save(prices)
    wb = Workbook()
    wb.active.append(['机构编号','单位名称','首次登记日期','复核日期'])
    for i in range(4):
        # Catalog also exposes a short worksheet with long text cells as
        # potential rule prose. Ordinary short names stay in the data sheet.
        wb.active.append([100+i,company+str(i),None,datetime(2030,1,1+i)])
    wb.save(entities)
    boundary=dict(organization='本地测试部',award='巡检奖',mode='independent')
    sc=SimpleNamespace(id='other_bonus',execution=ADAPTIVE_MODE,files=[],rule_store=None,award_target='巡检奖',business_scope=boundary)
    seen=[]
    plans=[]
    def model(msg,review):
        p=json.loads(msg[-1]['content'])
        node=p['current_node']
        data=p['input']
        if node=='adaptive/source_inventory' and not review:
            return {'sheets':{x['id']:{'kind':'rule' if x['file']==prices.name else 'data',
                    'reason':'实际来源','rule_ranges':[]} for x in data['sheets']},'unreadable':{}}
        if node.startswith('adaptive/award_scope/'):
            if not review:
                return {'groups':{gid:{'relation':'target','award':'巡检奖','quote_unit':next(iter(g['members'])),
                    'reason':'本次巡检奖使用的分档和本期登记机构'} for gid,g in data['groups'].items()}}
            if not p['financial_answers']:
                for g in data['groups'].values():
                    for uid, quote in g['members'].items():
                        if g['file']==prices.name and '驻点' in quote:
                            return {'questions':[{'text':'该比例表用于本次巡检奖吗？','decision_type':'binding',
                                'identified':'表中包含驻点比例','missing':'适用奖项','impact':'基数100元相差3元',
                                'options':['本表用于本次巡检奖','用于其他奖项'],'source':[{'id':uid,'quote':quote}]}]}
        if node.startswith('adaptive/source_obligation_audit/'):
            assert data['business_scope']==boundary and data['award_target']=='巡检奖'
            for uid,u in data['units'].items():
                if '请补充费率' not in u['text']:
                    continue
                assert u['related_rate_sources'][0]['rows']==2
                seen.append('actual_parameter_table' in str(p))
                return {'questions':[{'text':'VXN没有费率，巡检比例是多少？','decision_type':'policy',
                    'identified':'需要区分分组','missing':'VXN未提供巡检比例','impact':'每100元可能相差3元',
                    'options':['采用1%','提供VXN单独费率'],'source':[{'id':uid,'quote':u['text']}]}]}
        if review:
            return {'status':'PASS','reason':'核对本轮实际材料'}
        raise AssertionError(node)
    def step(n,st):
        if st.tool=='adaptive/rules/plan':
            plans.append(json.loads(st.result))
    def run(answers=None):
        llm=FakeLLM(lambda m:json.dumps(model(m,False),ensure_ascii=False),name='test-author')
        llm.checker_llm=FakeLLM(lambda m:json.dumps(model(m,True),ensure_ascii=False),name='test-checker')
        return run_agent(llm,[policy,prices,entities],tmp_path/'out',scenario=sc,period='2030Q1',
                         answers=answers,max_steps=60,on_step=step)
    first=run()
    assert first.status=='NEEDS_CONFIRMATION', first.error
    q=first.pending[0]
    second=run([{'id':q['id'],'answer':q['options'][0]}])
    assert second.status=='NEEDS_CONFIRMATION', second.error
    assert seen==[False,True]
    assert plans[-1]['local_rows']==expected_rows
    assert prices.name in second.pending[0]['diagnosis']['related_material']
    assert second.pending[0]['diagnosis']['rate_reference']=='按《专项.xlsx》的“Sheet”表'
    assert not second.pending[0].get('answer')


def test_web_rate_reference_is_local_only_for_exact_file_sheet_and_no_extra_rule():
    units,binding,choice=rates('S2')
    groups={i:dict(members={i:u['text']},spreadsheet=i.isdigit()) for i,u in units.items()}
    def global_scope(text):
        q=dict(choice,answer=choice['answer']+'；补充说明：'+text)
        idx=ScopeEvidence(groups,units,[binding,q],'current')
        return q['id'] in idx.answer_ids({'U':groups['U']},[q])
    assert not global_scope('按《费率.xlsx》的“分页”表')
    assert not global_scope('按附件《费率.xlsx》')
    for extra in ('按《费率.xlsx》的“另一表”表','按《其他.xlsx》的“分页”表','按《费率.xlsx》的“分页”表，所有人都按这个表'):
        assert global_scope(extra)


def test_category_code_and_upload_promises_do_not_count_as_rates():
    from bonus_agent.source_review import detail_supplied
    option='提供S2单独销售、技术费率'
    assert answer_needs_detail(option)
    assert answer_needs_detail('提供技术费率，稍后上传附件')
    assert not answer_needs_detail('提供3%的费率')
    assert not answer_needs_detail('提供金额为100元')
    for text in ('S2','附件','稍后提供附件','明天再提供费率表','对照工作表','按附件','稍后再上传'):
        assert not detail_supplied(option,text)
    for text in ('按《费率.xlsx》的“分页”表','按S2费率表','销售0，技术0.1%','本次为0','0','按A档','参见专项.xlsx'):
        assert detail_supplied(option,text)


def test_word_rendering_requires_complete_unchanged_native_rows_and_unbroken_segments(tmp_path):
    from docx import Document
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.adaptive_rules import rule_units
    from bonus_agent.award_scope import group_manifest
    from bonus_agent.source_review import native_renderings
    doc=Document()
    doc.add_paragraph('本次只核算维护奖。')
    table=doc.add_table(rows=3,cols=3)
    for i,row in enumerate((('版本','修订内容','生效日期'),('初版','异地拓展奖。','2028-01-01'),
                           ('新版','维护奖与绩效挂钩。'*650,'2028-03-01'))):
        for j,value in enumerate(row):table.cell(i,j).text=value
    path=tmp_path/'合并制度.docx'
    doc.save(path)
    cat=Catalog([path])
    units=rule_units(cat,{'sheets':{},'unreadable':{}})
    tid=next(iter(cat.tables))
    group=group_manifest(cat,units)[tid]
    scope={'groups':{tid:{'relation':'shared'}},'locations':{tid:{'units':list(group['members'])}}}
    segments={i for i,u in units.items() if u.get('source_segment')}
    assert len(segments)>=2
    proof=native_renderings(cat,units,scope)
    assert set(proof)==segments
    assert not native_renderings(cat,units,scope,blocked=segments)
    for key in [next(iter(segments)),tid+'R3']:
        changed=deepcopy(units)
        changed[key]['text']+='另附一条真实规则。'
        assert not native_renderings(cat,changed,scope)
        changed.pop(key)
        assert not native_renderings(cat,changed,scope)
    changed=deepcopy(units)
    changed[tid+'R3']['active_text']='替换修订内容'
    assert not native_renderings(cat,changed,scope)
    scope['groups'][tid]['relation']='context'
    assert not native_renderings(cat,units,scope)
