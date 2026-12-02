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
    with pytest.raises(ProgramError) as caught:Catalog([path])
    assert caught.value.location.endswith('Sheet!B2') and caught.value.details['failure_code']=='unverified_excel_formula'
    assert 'SUMIFS' in str(caught.value)


def test_local_input_reference_and_rounding_recalculated_without_cache(tmp_path):
    p=tmp_path/'inputs.xlsx';w=Workbook();s=w.active;s.append(['Count','Unit price','Amount']);s.append([3,1.005,'=ROUND(A2*B2,2)']);w.save(p)
    cat=Catalog([p]);assert next(iter(cat.sheets.values())).literal(2,3)==3.02
    assert cat.formula_evidence[0]['cached'] is None
