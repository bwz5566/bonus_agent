"""Real packet admission and complete physical-source subdivision."""
import pytest
from openpyxl import Workbook

from bonus_agent.adaptive_compiler import reviewed_inventory, reviewed_rule_batches
from bonus_agent.adaptive_rules import segment_long_rule_units, source_index
from bonus_agent.commission_sources import Catalog
from bonus_agent.context import ContextBudgetError, guard_packet
from bonus_agent.llm import FakeLLM, LLM
from bonus_core.engine.adaptive import ProgramError


def test_transport_rejects_actual_packet_before_client_or_budget(monkeypatch):
    model=LLM('model','model','https://fictional.invalid','')
    model.max_input_tokens=30
    monkeypatch.setattr(model,'_client',lambda *_:pytest.fail('No transport may be opened'))
    with pytest.raises(ContextBudgetError) as caught:
        model.chat([{'role':'user','content':'真实来源字段'*100}])
    assert caught.value.details['estimated_input_tokens']>30
    assert caught.value.details['request_not_sent']
    assert model.last_call['status']=='context_blocked'


def too_large():
    return ProgramError('context local admission',owner='scope_mapping',kind='contract',
        details={'failure_code':'context_budget','local_attempts_exhausted':True,'request_not_sent':True})


def test_inventory_shards_cover_every_real_sheet_once(tmp_path):
    wb=Workbook();wb.remove(wb.active)
    for n in range(7):
        ws=wb.create_sheet(f'Data {n}');ws.append(['Order','Amount']);ws.append([n,n*100])
    path=tmp_path/'source.xlsx';wb.save(path);cat=Catalog([path]);accepted=[];events=[]
    def request(name,owner,data,prompt,validator):
        ids=[s['id'] for s in data['sheets']]
        if len(ids)>2:raise too_large()
        candidate={'sheets':{i:{'kind':'data','reason':'actual ledger','rule_ranges':[]} for i in ids},'unreadable':{}}
        validator(candidate);accepted.extend(ids);return candidate
    result=reviewed_inventory(cat,source_index(cat),request,lambda *args:events.append(args),'2026-09','classify actual tables')
    assert set(result['sheets'])==set(cat.sheets)
    assert len(accepted)==len(set(accepted))==7
    assert events and all(e[0]=='adaptive/source_inventory_split' for e in events)


def test_source_segmentation_retains_all_original_characters_and_bounded_subdivision():
    raw=''.join(f'第{i}项：按实际订单核对关联关系。' for i in range(45))
    units=segment_long_rule_units({'R0':{'file':'rules.txt','where':'1','text':raw}},target=200)
    assert len(units)>1
    assert ''.join(v['text'] for v in units.values())==raw
    for v in units.values():
        span=v['source_segment'];assert raw[span['start']:span['end']]==v['text']
    def compile_chunk(chunk):
        if len(chunk)>1:raise too_large()
        return tuple(chunk)
    batches=list(reviewed_rule_batches(units,compile_chunk,lambda *_:None))
    assert [key for chunk,_ in batches for key in chunk]==list(units)


def test_packet_gate_uses_known_window_and_does_not_discover_provider():
    model=FakeLLM([]);model.ctx=8300
    model.context_window=lambda:pytest.fail('Scoped admission must not discover via network')
    with pytest.raises(ContextBudgetError):
        guard_packet({'messages':[{'role':'user','content':'计算'*100}]},model,output_tokens=8192)
