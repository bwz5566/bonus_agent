"""Physical table format counterexamples for the formal source compiler."""
from decimal import Decimal as D
from datetime import date
from pathlib import Path

import pytest
from hypothesis import given, strategies as st
from openpyxl import Workbook

from bonus_agent.adaptive_sources import convert_value, read_datasets
from bonus_agent.commission_sources import Catalog
from bonus_agent.source_months import month_heading
from bonus_core.data.table import to_date, ConvertError
from bonus_core.engine.adaptive import ProgramError
from bonus_core.engine.intervals import parse_interval


def workbook(tmp_path, rows, edit=None):
    path=tmp_path/'input.xlsx';w=Workbook();s=w.active
    for row in rows:s.append(row)
    if edit:edit(s)
    w.save(path);w.close()
    return Catalog([path])


def dataset(fields, sources, keys=(), grain='detail'):
    return {'label':'Test source','fields':{k:{'kind':v,'nullable':False} for k,v in fields.items()},
            'sources':sources,'grain':{'kind':grain,'keys':list(keys),'duplicates':'error'},'rules':[]}


def read(cat, spec, period='2026-09'):
    return read_datasets(cat,{'data':spec},period=period)


@given(year=st.integers(2000,2099), month=st.integers(1,12),
       prefix=st.sampled_from(['','求和项:','合计：','Sum of ']),suffix=st.sampled_from(['','预算','收入','销售额']))
def test_actual_month_titles_are_not_tied_to_specific_year_or_prefix(year,month,prefix,suffix):
    label=f'{prefix}{year}年{month}月{suffix}'
    assert month_heading(label).value(f'{year}-01~{year}-12')==f'{year:04d}{month:02d}'
    assert month_heading(f'{prefix}{month}月{suffix}').value(f'{year}-09')==f'{year:04d}{month:02d}'


@pytest.mark.parametrize('text',['2026-09~2026-10','2026年9月到10月','1-9月','截至9月累计','2025年9月同期'])
def test_multi_month_heading_cannot_be_relabeled_single_month(text):
    parsed=month_heading(text)
    assert parsed is not None and parsed.ambiguous
    with pytest.raises(ValueError):parsed.value('2026-09')


def test_pivot_header_month_guard_rejects_wrong_actual_column(tmp_path):
    cat=workbook(tmp_path,[['Region','求和项:8月收入','求和项:9月收入'],['A',100,900]])
    spec=dataset({'region':'id','month':'month','target':'money'},[
        {'sheet':'S1','header_row':1,'columns':{'region':'A','target':'B'},'constants':{'month':{'period':'month'}}}],('region','month'),'unique')
    with pytest.raises(ProgramError) as caught:read(cat,spec)
    assert caught.value.details['actual_month']=='202608'
    spec['sources'][0]['columns']['target']='C'
    actual,_=read(cat,spec)
    assert actual['data'].rows[0].values=={'region':'A','month':'202609','target':D(900)}


@pytest.mark.parametrize('text,expected',[('202609',date(2026,9,1)),('2026年9月份',date(2026,9,1)),
    ('２０２６年９月２日',date(2026,9,2)),('2026-09-23 12:34:56',date(2026,9,23))])
def test_actual_date_scalar_formats_preserved(text,expected):
    assert to_date(text)==expected


@pytest.mark.parametrize('text',['2026-09~2026-10','2026-09预算','2026年9月到10月','2026-09-31'])
def test_date_parser_never_uses_a_valid_prefix_of_invalid_scalar(text):
    with pytest.raises(ConvertError):to_date(text)


@given(n=st.integers(-100000,100000))
def test_explicit_ratio_units_scale_exactly_once_and_not_money(n):
    ratio={'kind':'ratio','nullable':False}
    assert convert_value(f'{n}‰',ratio,unit='percent')==D(n)/1000
    assert convert_value(n,ratio,unit='permille')==D(n)/1000
    assert convert_value(n,{'kind':'money','nullable':False})==D(n)
    with pytest.raises(ProgramError):convert_value(f'{n}‰',{'kind':'money','nullable':False})


def test_permille_interval_and_role_unit_are_distinct_from_percent():
    from bonus_agent.adaptive_role_units import role_unit_policy, heading_unit
    from bonus_agent.adaptive_role_matrix import numeric_rate_line
    band=parse_interval('2‰-5‰',percent=True,unit='‰')
    assert (band.lower,band.upper)==(D('.002'),D('.005'))
    assert heading_unit('角色份额（‰）')=='permille'
    assert numeric_rate_line('250‰')['explicit_permille']
    assert not numeric_rate_line('250‰')['explicit_percent']
    rule=role_unit_policy('角色分配比例裸数默认按千分比计算。填250与填250‰均按0.25参与分配。')
    assert rule['unit']=='permille' and rule['example']['consistent']


def test_wide_monthly_values_become_distinct_actual_cell_records(tmp_path):
    cat=workbook(tmp_path,[['Region','求和项:1月收入','求和项:2月收入'],['A',1000,2000]])
    fields={'region':'id','month':'month','target':'money'}
    source={'sheet':'S1','header_row':1,'columns':{'region':'A'},'unpivot':{'columns':['B','C'],'label':'month','value':'target'}}
    spec=dataset(fields,[source],('region','month'),'unique')
    data,proof=read(cat,spec,'2026-01~2026-02')
    rows=data['data'].rows
    assert [r.values for r in rows]==[{'region':'A','month':'202601','target':D(1000)},{'region':'A','month':'202602','target':D(2000)}]
    assert [r.source.rsplit('!',1)[1] for r in rows]==['B2','C2']
    assert [r.cells['month'].rsplit('!',1)[1] for r in rows]==['B1','C1']
    assert proof['data']['sources'][0]['physical_rows']==1 and proof['data']['included']==2
    # The equivalent explicit repeated-month source contract is supported
    # only because each month is proved by its own actual value header.
    spec['sources']=[{'sheet':'S1','header_row':1,'columns':{'region':'A','target':col},
                      'constants':{'month':{'sheet':'S1','row':1,'column':col}}} for col in ('B','C')]
    assert [r.values for r in read(cat,spec,'2026-01~2026-02')[0]['data'].rows]==[r.values for r in rows]
    spec['sources'].append(spec['sources'][0])
    with pytest.raises(ProgramError,match='被多次导入'):read(cat,spec,'2026-01~2026-02')


def test_multilevel_merged_header_uses_actual_anchor_and_child_title(tmp_path):
    def edit(s):s.merge_cells('A1:A2');s.merge_cells('B1:C1')
    cat=workbook(tmp_path,[['Region','Budget',None],[None,'2026-01','2026-02'],['A',100,200]],edit)
    spec=dataset({'region':'id','month':'month','target':'money'},[
        {'sheet':'S1','header_row':2,'header_rows':[1,2],'columns':{'region':'A'},'start_row':3,
         'unpivot':{'columns':['B','C'],'label':'month','value':'target','label_row':2}}],('region','month'),'unique')
    data,proof=read(cat,spec,'2026-01~2026-02')
    assert [r.values['target'] for r in data['data'].rows]==[D(100),D(200)]
    assert cat.sheets['S1'].header_values(spec['sources'][0])==['Region','Budget_2026-01','Budget_2026-02']
    assert proof['data']['sources'][0]['header_rows']==[1,2]
    assert cat.sheets['S1'].profile()['merged_ranges']==['A1:A2','B1:C1'] or set(cat.sheets['S1'].profile()['merged_ranges'])=={'A1:A2','B1:C1'}


def test_actual_merged_identity_inherits_but_money_is_never_forward_filled(tmp_path):
    cat=workbook(tmp_path,[['Department','Month','Amount'],['A','2026-01',100],[None,'2026-02',200]],lambda s:s.merge_cells('A2:A3'))
    spec=dataset({'group':'id','month':'month','amount':'money'},[{'sheet':'S1','header_row':1,'columns':{'group':'A','month':'B','amount':'C'}}])
    data,proof=read(cat,spec,'2026-01~2026-02')
    assert [r.values['group'] for r in data['data'].rows]==['A','A']
    assert data['data'].rows[1].cells['group'].endswith('!A2')
    assert proof['data']['sources'][0]['merged_group_inheritance'][0]['to'].endswith('!A3')
    cat=workbook(tmp_path,[['Department','Month','Amount'],['A','2026-01',100],['B','2026-02',None]],lambda s:s.merge_cells('C2:C3'))
    with pytest.raises(ProgramError,match='C3 必需字段为空'):read(cat,spec,'2026-01~2026-02')


def test_actual_rule_scope_validates_dates_before_irrelevant_amounts(tmp_path):
    from bonus_agent.adaptive_sources import validate_row_scope_authority
    cat=workbook(tmp_path,[['Month','ID','Amount'],['2026-08','old','not recorded'],['2026-09','new',125]])
    spec=dataset({'month':'month','id':'id','amount':'money'},[{'sheet':'S1','header_row':1,'columns':{'month':'A','id':'B','amount':'C'}}],('id',),'unique')
    with pytest.raises(ProgramError,match='C2 原值'):read(cat,spec)
    spec['sources'][0]['row_scope']={'field':'month','window':'period','rules':['R:1']};spec['rules']=['R:1']
    with pytest.raises(ProgramError):validate_row_scope_authority({'data':spec},{})
    validate_row_scope_authority({'data':spec},{'R:1':{'quote':'独立计奖仅取本期交易。','kind':'validation'}})
    data,proof=read(cat,spec)
    assert [r.values['amount'] for r in data['data'].rows]==[D(125)]
    assert proof['data']['excluded'][0]['actual_period']=='202608'


def test_side_note_outside_table_does_not_hide_real_uncovered_row(tmp_path):
    source={'sheet':'S1','header_row':1,'columns':{'id':'A','amount':'B'},'end_row':3}
    spec=dataset({'id':'id','amount':'money'},[source],('id',),'unique')
    cat=workbook(tmp_path,[['Order','Amount',None,'Note'],['O1',100],['O2',200],[None,None,None,'printing note']])
    data,proof=read(cat,spec)
    assert len(data['data'].rows)==2 and proof['data']['outside_projection_rows'][0]['where'].endswith('!4')
    cat=workbook(tmp_path,[['Order','Amount',None,'Note'],['O1',100],['O2',200],['O3',300,None,'note']])
    with pytest.raises(ProgramError,match='未交代实际数据范围之外的非空行'):read(cat,spec)


def test_formatting_only_tail_does_not_materialize_empty_rows(tmp_path):
    from openpyxl.styles import Font
    cat=workbook(tmp_path,[['Order','Amount'],['O1',100]],lambda s:setattr(s['A20000'],'font',Font(bold=True)))
    assert len(cat.sheets['S1'].rows)==2


def test_wrong_period_row_self_repair_requires_explicit_current_only_source_rule(tmp_path):
    from bonus_agent.adaptive_sources import repair_authorized_source_window
    cat=workbook(tmp_path,[['Month','Code','Amount'],['2026-08','old','bad amount'],['2026-09','new',125]])
    spec=dataset({'month':'month','id':'id','amount':'money'},[{'sheet':'S1','header_row':1,'columns':{'month':'A','id':'B','amount':'C'}}],('id',),'unique')
    spec['rules']=['R1:1'];candidate={'datasets':{'data':spec}}
    with pytest.raises(ProgramError) as ex:read(cat,spec)
    assert ex.value.details['physical_row']==2 and ex.value.details['actual_header']=='Amount'
    rules={'R1:1':{'quote':'仅取本期交易记录，其他期间不参与本批核算。','kind':'policy'}}
    corrected,proof=repair_authorized_source_window(cat,candidate,ex.value,rules,period='2026-09')
    assert proof['actual_period']=='202608' and proof['selected_rows']==1
    assert read(cat,corrected['datasets']['data'])[0]['data'].rows[0].values['amount']==D(125)
    assert 'row_scope' not in spec['sources'][0]  # candidate is not mutated before actual review
    assert repair_authorized_source_window(cat,candidate,ex.value,{'R1:1':{'quote':'计算本期交易金额。'}},period='2026-09') is None
    assert repair_authorized_source_window(cat,candidate,ex.value,{**rules,'R2:1':{'quote':'取历史出货记录计算累计平均出货。'}},period='2026-09') is None


def test_authorized_scope_and_wide_exclusions_do_not_force_unused_formula_reads(tmp_path):
    from bonus_agent.adaptive_sources import compile_inputs
    from bonus_agent.adaptive_record_detail import _physical_exclusions
    from bonus_core.engine.adaptive import CalculationProgram
    cat=workbook(tmp_path,[['部门','人员','1月收入','2月收入'],['A','甲',100,250],['B','乙',200,50],
        ['合计',None,'=UNSUPPORTED(1)','=UNSUPPORTED(2)']])
    fields={'region':'id','name':'text','month':'month','target':'money'}
    spec=dataset(fields,[{'sheet':'S1','header_row':1,'columns':{'region':'A','name':'B'},'unpivot':{'columns':['C','D'],'label':'month','value':'target'},
        'skip':[{'column':'A','values':['合计'],'reason':'实际汇总行不属于业务记录','rules':[]}]}],('region','month'),'unique')
    inputs=compile_inputs(cat,{'data':spec},{},{},period='2026-01~2026-02')
    plan={'population':{'dataset':'data','keys':['region','month'],'where':True,'rules':[]},
        'metrics':{'gross':{'label':'金额','type':'number','expr':{'query':{'dataset':'$project','aggregate':'sum','match':{},'nulls':'error','empty':'error','value':{'field':'target'}}},'rules':[]}},
        'funding':{'total':'gross','payable':'gross','alloc':'gross','destinations':{},'labels':{'total':'总额','alloc':'可分配'},'summary_digits':2,'rules':[]}}
    program=CalculationProgram(inputs,plan,'2026-01~2026-02')
    basis=program.basis()
    assert basis['pool']==D(600) and len(basis['projects'])==4
    records=_physical_exclusions(cat,program,'data')
    assert [r['source'].rsplit('!',1)[1] for r in records]==['C4','D4']
    assert [r['fields']['month'] for r in records]==['202601','202602']
    assert all('公式值待核验' in r['fields']['target'] for r in records)
    assert not cat.formula_evidence


def test_real_distant_nonempty_cell_is_not_silently_truncated_or_materialized(tmp_path):
    with pytest.raises(ProgramError) as ex:
        workbook(tmp_path,[['ID','Amount'],['A',100]],lambda s:setattr(s['XFD1048576'],'value','actual distant content'))
    assert ex.value.details['failure_code']=='source_rectangle_limit'
    assert ex.value.details['rows']==1048576 and ex.value.details['columns']==16384


@pytest.mark.parametrize('encoding',['utf-8','gb18030','utf-16','utf-32'])
def test_text_rule_encoding_preserves_original_characters(tmp_path,encoding):
    path=tmp_path/'rule.txt';path.write_bytes('每笔奖金独立核算。'.encode(encoding))
    cat=Catalog([path]);assert cat.blocks['R1']['text']=='每笔奖金独立核算。'


def test_bad_rule_bytes_are_not_replaced_with_garbled_text(tmp_path):
    path=tmp_path/'rule.txt';path.write_bytes(b'broken\x00\xff')
    with pytest.raises(ProgramError) as ex:Catalog([path])
    assert ex.value.details['failure_code']=='source_file_read' and ex.value.location==path.name
