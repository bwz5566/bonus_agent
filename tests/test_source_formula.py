"""Source formula caches cannot silently become commission inputs."""
import zipfile
from pathlib import Path
import re

import pytest
from openpyxl import Workbook,load_workbook

from bonus_agent.commission_sources import Catalog
from bonus_core.engine.adaptive import ProgramError


def with_cached_value(path,formula,cache):
    wb=Workbook();ws=wb.active;ws.append(['Order','Amount']);ws.append(['fictional',formula]);wb.save(path)
    replacement=path.with_name('fixture-cached.xlsx')
    with zipfile.ZipFile(path) as src,zipfile.ZipFile(replacement,'w') as dest:
        for item in src.infolist():
            data=src.read(item.filename)
            if item.filename=='xl/worksheets/sheet1.xml':
                data,n=re.subn(rb'(<f>.*?</f>)<v></v>',rb'\g<1><v>'+str(cache).encode()+b'</v>',data)
                assert n==1
            dest.writestr(item,data)
    return replacement


def test_stale_formula_cache_is_recomputed_from_original_instead_of_read_as_amount(tmp_path):
    path=with_cached_value(tmp_path/'source.xlsx','=100+20',1)
    book=load_workbook(path,data_only=True);assert book.active['B2'].value==1;book.close()
    cat=Catalog([path]);sheet=next(iter(cat.sheets.values()))
    assert sheet.literal(2,2)==120
    proof=cat.formula_evidence[0];assert proof['cached']==1 and proof['recomputed']==120 and proof['status']=='RECOMPUTED_FROM_ORIGINAL_FORMULA'


def test_unsupported_formula_reports_exact_cell_and_never_uses_cached_money(tmp_path):
    path=with_cached_value(tmp_path/'source.xlsx','=SUMIFS(A1:A2,A1:A2,1)',500)
    # The unsupported formula is not an inventory error. It is a blocker
    # only when the actual calculation reads that physical dependency.
    cat=Catalog([path]);sheet=next(iter(cat.sheets.values()))
    assert not cat.formula_evidence
    assert '待核验' in str(sheet.preview_cell(2,2)) and '500' not in str(sheet.preview_cell(2,2))
    with pytest.raises(ProgramError) as caught:sheet.literal(2,2)
    assert caught.value.location.endswith('Sheet!B2') and caught.value.details['failure_code']=='unverified_excel_formula'
    assert 'SUMIFS' in str(caught.value)


def test_local_input_reference_and_rounding_recalculated_without_cache(tmp_path):
    p=tmp_path/'inputs.xlsx';w=Workbook();s=w.active;s.append(['Count','Unit price','Amount']);s.append([3,1.005,'=ROUND(A2*B2,2)']);w.save(p)
    cat=Catalog([p]);assert next(iter(cat.sheets.values())).literal(2,3)==3.02
    assert cat.formula_evidence[0]['cached'] is None


def test_unrelated_formula_and_excel_error_do_not_block_real_binding(tmp_path):
    from bonus_agent.adaptive_sources import read_datasets
    from bonus_agent.adaptive_rules import source_index
    from decimal import Decimal
    p=tmp_path/'source.xlsx';w=Workbook();s=w.active
    s.append(['Order','Amount','External audit','Unused error','Dependent'])
    s.append(['A',120,'=VLOOKUP(A:A,[1]Sheet2!$A:$G,7,0)','#N/A','=C2+1'])
    w.save(p);w.close();cat=Catalog([p]);sheet=cat.sheets['S1']
    index=source_index(cat)
    assert '待核验' in str(index) and not cat.formula_evidence
    ds={'label':'orders','fields':{'id':{'kind':'id','nullable':False},'amount':{'kind':'money','nullable':False}},
        'sources':[{'sheet':'S1','header_row':1,'columns':{'id':'A','amount':'B'}}],
        'grain':{'kind':'unique','keys':['id'],'duplicates':'error'},'rules':[]}
    a,_=read_datasets(cat,{'orders':ds},period='2026-09')
    assert a['orders'].rows[0].values['amount']==Decimal(120) and not cat.formula_evidence
    for col in (3,4,5):
        with pytest.raises(ProgramError) as caught:sheet.literal(2,col)
        assert caught.value.kind=='material'
    ds['sources'][0]['skip']=[{'column':'C','values':['unused'],'reason':'Explicit source filter','rules':[]}]
    with pytest.raises(ProgramError):read_datasets(cat,{'orders':ds},period='2026-09')


def test_actual_formula_dependency_values_recomputed_and_recorded(tmp_path):
    p=tmp_path/'source.xlsx';w=Workbook();s=w.active
    s.append(['Literal','First','Second','Unrelated'])
    s.append([10,'=A2*2','=B2+3','=INDIRECT("A2")'])
    w.save(p);w.close();cat=Catalog([p]);sheet=cat.sheets['S1']
    assert not cat.formula_evidence
    assert sheet.literal(2,3)==23
    assert {x['location'].rsplit('!',1)[1]:x['recomputed'] for x in cat.formula_evidence}=={'B2':20,'C2':23}
    assert sheet.literal(2,2)==20 and len(cat.formula_evidence)==2
    # A physical parameter-table read works through the same verification gate.
    table=next(t for t in cat.tables.values() if t.sheet_name=='Sheet')
    assert table.cell(2,3)=='23'
    with pytest.raises(ProgramError):table.cell(2,4)


def test_legacy_record_does_not_resolve_nonselected_formula(tmp_path):
    p=tmp_path/'source.xlsx';w=Workbook();s=w.active
    s.append(['Month','Amount']);s.append(['202608','=INDIRECT("A2")']);s.append(['202609',25]);w.save(p);w.close()
    cat=Catalog([p]);sheet=cat.sheets['S1'];sp={'sheet':'S1','header_row':1,'columns':{'month':'A','amount':'B'}}
    assert [r['amount'] for r,_,_ in sheet.records(sp,('month','amount')) if r['month']=='202609']==[25]
    assert not cat.formula_evidence
