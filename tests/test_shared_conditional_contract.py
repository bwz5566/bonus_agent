from copy import deepcopy
from decimal import Decimal as D

import pytest
from bonus_agent.adaptive_rules import literal_branch_pair,verify_paired_literal,parse_literal_formula,validate_clause_chunk
from bonus_core.engine.adaptive import ProgramError


def fixture():
    quote='奖励冻结部分 | 改善事项存在未验收，冻结金额=本期奖励总额；改善事项全部已验收，冻结金额=奖励总额*(1-验收系数)'
    d=literal_branch_pair(quote);assert d
    conditions={'U:1':{'quote':quote},'V:1':{'quote':'按本期验收清单标记冻结，包括未验收的记录'}}
    metrics={'not_accepted':{'type':'bool','expr':{'query':{'aggregate':'exists','dataset':'actual_status'}},'rules':['V:1']},
             'gross':{'type':'number','expr':100,'rules':[]},'factor':{'type':'number','expr':D('0.9'),'rules':[]},
             'partial':{'type':'number','expr':{'op':'mul','args':[{'ref':'gross'},{'op':'sub','args':[1,{'ref':'factor'}]}]},'rules':[]}}
    binding={'target':'frozen','symbols':{'本期奖励总额':{'ref':'gross'},'奖励总额':{'ref':'gross'},'验收系数':{'ref':'factor'}},'path':['args',1]}
    actual={'op':'if','args':[{'ref':'not_accepted'},{'ref':'gross'},{'ref':'partial'}]}
    return quote,d,conditions,metrics,binding,actual


def test_complementary_formula_can_reuse_actual_indicator_and_validate_both_branches():
    q,d,o,m,b,a=fixture()
    assert verify_paired_literal(d,b,a,m,o,{},rule_id='U:1')==a
    assert b['path']==[] and b['paired_condition']['source_rules']==['V:1']
    # Same name/sample money is insufficient. The actual partial calculation
    # must be structurally identical to the second written branch.
    bad=deepcopy(m);bad['partial']['expr']={'ref':'gross'}
    with pytest.raises(ProgramError):verify_paired_literal(d,deepcopy(b),a,bad,o,{},rule_id='U:1')
    bad=deepcopy(a);bad['args'][1:]=list(reversed(bad['args'][1:]))
    with pytest.raises(ProgramError):verify_paired_literal(d,{'target':'frozen','symbols':b['symbols']},bad,m,o,{},rule_id='U:1')
    with pytest.raises(ProgramError):verify_paired_literal(d,deepcopy(b),{'ref':'partial'},m,o,{},rule_id='U:1')
    with pytest.raises(ProgramError):parse_literal_formula('实际金额*调整金额',{'实际金额':{'ref':'gross'},'调整金额':{'ref':'gross'}})


def test_explicit_original_condition_symbols_must_be_the_actual_predicate_and_complement():
    _,d,o,m,b,a=fixture()
    m['accepted']={'type':'bool','expr':{'op':'not','args':[{'ref':'not_accepted'}]},'rules':['V:1']}
    m['unrelated']={'type':'bool','expr':True,'rules':['V:1']}
    b['symbols'].update({d['conditions'][0]:{'ref':'not_accepted'},d['conditions'][1]:{'ref':'accepted'}})
    assert verify_paired_literal(d,b,a,m,o,{},rule_id='U:1')==a
    assert set(b['paired_condition']['explicit_condition_symbols'])==set(d['conditions'])
    for badref in ('not_accepted','unrelated'):
        bad=deepcopy(b);bad.pop('paired_condition');bad['symbols'][d['conditions'][1]]={'ref':badref}
        with pytest.raises(ProgramError,match='条件符号'):verify_paired_literal(d,bad,a,m,o,{},rule_id='U:1')
    bad=deepcopy(b);bad.pop('paired_condition');bad['symbols']['额外条件']={'ref':'accepted'}
    with pytest.raises(ProgramError,match='未出现在'):verify_paired_literal(d,bad,a,m,o,{},rule_id='U:1')


def test_two_arithmetic_branches_are_one_actual_output_not_two_inconsistent_formulas():
    q='员工不符合资格，应发=基数*0；员工符合资格，应发=基数*系数'
    unit={'U':{'file':'policy.md','where':'第1行','text':q}}
    proposal={'units':{'U':{'disposition':'operative','reason':'真实两分支','clauses':[{'quote':q,'meaning':q,'kind':'formula','level':'primary','operation':'funding'}]}}}
    rules,_=validate_clause_chunk(unit,proposal)
    assert literal_branch_pair(rules['U:1']['quote'])['expressions']==['基数*0','基数*系数']
    assert literal_branch_pair(q.replace('员工符合资格','员工在岗')) is None


def test_actual_complete_category_source_accepts_guarded_two_branch_and_rejects_unseen_values():
    from bonus_agent.adaptive_paired_category import actual_paired_category_contracts
    from types import SimpleNamespace
    q,d,o,m,b,_=fixture()
    # Concrete current source metadata and the complete, distinct objects.
    # The formula names and its payment/acceptance values are not built in.
    src={'sheet':'S','header_row':1,'columns':{'status':'A'}}
    scope={'population':{'dataset':'details','keys':['id']},'datasets':{'details':{'fields':{'status':{'kind':'text','nullable':True}},'sources':[src]}}}
    class SourceSheet:
        file='source.xlsx';name='actual'
        def header_values(self,source):return ['验收状态']
    cat=SimpleNamespace(sheet=lambda source:SourceSheet())
    mid='source:details:status';query={'dataset':'$project','aggregate':'unique','match':{},'value':{'field':'status'},'empty':'null','nulls':'ignore','duplicates':'identical'}
    m[mid]={'type':'text','expr':{'query':query},'owner':'scope_mapping','rules':[]}
    def evidence(values):
        groups={(str(i),):[SimpleNamespace(values={'status':v},source=f'actual!A{i+2}')] for i,v in enumerate(values)}
        p=SimpleNamespace(prepare_population=lambda:(groups,{}))
        return actual_paired_category_contracts(cat,scope,m,{'U:1':d},p)['U:1']
    proof=evidence(['未验收','已验收','已验收'])
    assert proof['actual_objects']==3 and proof['exhaustive'] and proof['metric']==mid
    cond={'op':'eq','args':[{'ref':mid},'未验收']};other={'op':'eq','args':[{'ref':mid},'已验收']}
    simple={'op':'if','args':[cond,{'ref':'gross'},{'ref':'partial'}]}
    guarded={'op':'if','args':[cond,{'ref':'gross'},{'op':'if','args':[other,{'ref':'partial'},None]}]}
    for actual in (simple,guarded):
        binding=deepcopy(b)
        assert verify_paired_literal(d,binding,actual,m,o,{},rule_id='U:1',physical_condition=proof)==actual
        assert binding['paired_condition']['mode']=='physical_exhaustive_categories' and binding['path']==[]
        assert binding['paired_condition']['true_source_condition']==d['conditions'][0]
        assert verify_paired_literal(d,binding,actual,m,o,{},rule_id='U:1',physical_condition=proof)==actual
    for values in (['未验收',None],['已验收','待核对']):
        pp=evidence(values);assert not pp['exhaustive']
        with pytest.raises(ProgramError,match='实际.*状态|当前.*类别|未覆盖'):
            verify_paired_literal(d,deepcopy(b),simple,m,o,{},rule_id='U:1',physical_condition=pp)
    bad=deepcopy(guarded);bad['args'][2]['args'][0]=cond
    with pytest.raises(ProgramError):verify_paired_literal(d,deepcopy(b),bad,m,o,{},rule_id='U:1',physical_condition=proof)
    swapped=deepcopy(simple);swapped['args'][1:]=list(reversed(swapped['args'][1:]))
    with pytest.raises(ProgramError):verify_paired_literal(d,deepcopy(b),swapped,m,o,{},rule_id='U:1',physical_condition=proof)
    damaged=deepcopy(m);damaged[mid]['expr']['query']['match']={'status':'已验收'}
    with pytest.raises(ProgramError):verify_paired_literal(d,deepcopy(b),simple,damaged,o,{},rule_id='U:1',physical_condition=proof)
