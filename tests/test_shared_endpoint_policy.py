from copy import deepcopy
from decimal import Decimal as D

from hypothesis import given,settings,strategies as st
import pytest

from bonus_agent.adaptive_compiler import AdaptiveCompiler,native_interval_layouts
from bonus_agent.commission_sources import Catalog,ParameterTable
from bonus_agent.endpoint_policy import endpoint_contracts,verify_endpoint_usage,declared_endpoint_policy
from bonus_core.engine.adaptive import ProgramError
from bonus_core.engine.intervals import Interval,resolve_inclusions
from bonus_core.engine.commission import bracket,tier_amount


@settings(max_examples=70,deadline=None)
@given(st.integers(1,100000),st.integers(1,30),st.integers(1,30),st.booleans())
def test_shared_endpoint_default_is_rate_semantics_not_a_change_to_progressive_amount(bound,r1,r2,left_closed):
    intervals=[Interval('first',None,D(bound)),Interval('second',D(bound),None)]
    includes=resolve_inclusions(intervals,[True,True],default_shared=left_closed,continuous_amount=True)
    assert includes==[True,left_closed]
    first,second=D(r1)/100,D(r2)/100
    s=[(D(0),first,True),(D(bound),second,includes[1])];other=[s[0],(D(bound),second,not includes[1])]
    assert bracket(D(bound),s)[1]==(second if left_closed else first)
    assert tier_amount(D(bound),s,'progressive','signed')==tier_amount(D(bound),other,'progressive','signed')==D(bound)*first
    explicit=[Interval('first',None,D(bound),include_upper=True),Interval('second',D(bound),None)]
    assert resolve_inclusions(explicit,[True,True],default_shared=True,continuous_amount=True)[1] is False


def test_native_schedule_covers_confirmed_endpoint_scope_and_linked_rules_without_extra_metrics():
    cat=Catalog([]);cat.tables['T1']=ParameterTable('T1','fictional.pptx',1,1,'节约金额奖励表',[
        ['节约金额阶梯','奖金率'],['100元以下','5%'],['100-300元','8%'],['300元以上','10%']])
    cat.tables['T2']=ParameterTable('T2','fictional.pptx',2,1,'其他金额奖励表',[
        ['其他金额阶梯','奖金率'],['100元以下','4%'],['100元以上','7%']])
    units={};rules={}
    def put(uid,quote,table=None,rid=None):
        units.setdefault(uid,{'table':table} if table else {})
        rules[rid or uid+':1']={'unit':uid,'quote':quote,'meaning':quote,'phase':'project_policy','kind':'policy'}
    put('T1R2','5%',table='T1');put('T2R2','4%',table='T2')
    put('A','金额采用超额累进，负基数照算')
    put('B','对本批制度阶梯表中未注明比较符号的相邻节约金额档位，区间为左开右闭：等于上界归本档。')
    put('B','原文已经明确比较符号或边界的，以该条原文为准。',rid='B:2')
    put('B','这里仅确认含糊的档位端点，不改变分段累进计算规则。',rid='B:3')
    c=AdaptiveCompiler(cat,'2027-01',lambda *args,**kw:pytest.fail('明确来源不需要再次调用模型'),lambda *args:None,{})
    f,covered=c._compile_native_schedules('project_policy',rules,units)
    a=f['schedules']['interval_T1_c2'];b=f['schedules']['interval_T2_c2']
    assert a['includes']==[True,False,False] and b['includes']==[True,True]
    assert {'B:1','B:2','B:3'}<=covered and {'B:1','B:2','B:3'}<=set(a['rules'])
    assert not {'B:1','B:2','B:3'}&set(b['rules']) and not f['metrics'] and not f['checks']
    verify_endpoint_usage(rules,units,native_interval_layouts(cat),f['schedules'],owner='project_policy')
    damaged=deepcopy(f['schedules']);damaged['interval_T1_c2']['includes'][1]=True
    with pytest.raises(ProgramError):verify_endpoint_usage(rules,units,native_interval_layouts(cat),damaged,owner='project_policy')
    assert not declared_endpoint_policy('例如未明确的相邻节约金额档位左开右闭')
