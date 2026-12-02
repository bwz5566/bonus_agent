import json

from bonus_agent import case as cs
from bonus_agent.recovery import RunBudget


def test_cumulative_and_new_window_use_same_durable_unconfirmed_ledger(tmp_path):
    ledger=tmp_path/'budget'/'usage.json';ledger.parent.mkdir()
    ledger.write_text(json.dumps({'version':1,'actual_used_tokens':1100,'unconfirmed_reserved_tokens':300,'inflight_reserved_tokens':100}),encoding='utf8')
    out=tmp_path/'out';out.mkdir()
    case_limit=RunBudget.for_case(ledger,out,0,2000)
    assert case_limit.snapshot()['remaining_tokens']==500
    window=RunBudget.for_case(ledger,out,0,2000,limit_scope='window',max_seconds=60)
    assert window.snapshot()['remaining_tokens']==2000 and window.max_tokens==3500
    assert window.snapshot()['unconfirmed_reserved_tokens']==400
    assert window.snapshot()['limit_scope']=='window'


def test_reconstruction_uses_cumulative_reservations_once(tmp_path):
    out=tmp_path/'out';out.mkdir()
    rounds=[{'n':i,'usage':{'prompt_tokens':100,'completion_tokens':0,'budget':{'scope':'case','actual_used_tokens':i*100,'unconfirmed_reserved_tokens':10,'inflight_reserved_tokens':0}}} for i in (1,2,3)]
    cs.save_case(out,{'rounds':rounds})
    budget=RunBudget.for_case(tmp_path/'usage.json',out,0,1000)
    assert budget.snapshot()['actual_used_tokens']==300 and budget.snapshot()['unconfirmed_reserved_tokens']==10
