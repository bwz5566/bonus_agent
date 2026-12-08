from bonus_agent.commission_chain import model_route_profile,execution_profile,ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from bonus_agent.recovery import fingerprint


def test_actual_route_identity_changes_for_behavior_not_api_key():
    primary=FakeLLM([],name='flash');checker=FakeLLM([],name='pro');primary.checker_llm=checker
    first=fingerprint(model_route_profile(primary));primary.api_key='fictional-secret-one';checker.api_key='fictional-secret-two'
    assert fingerprint(model_route_profile(primary))==first
    checker.max_input_tokens+=1
    assert fingerprint(model_route_profile(primary))!=first
    assert len(execution_profile(ADAPTIVE_MODE))==64


def test_new_common_runtime_module_is_automatically_part_of_calculation_profile(tmp_path):
    from bonus_agent.commission_chain import _adaptive_profile_sources
    files=['bonus_agent/adaptive_compiler.py','bonus_agent/config/models.yaml',
           'bonus_agent/scenarios/packs/other_bonus/scenario.yaml','bonus_core/data/numeric.py',
           'config/secrets.yaml','analysis/reference_answer.xlsx']
    for name in files:
        p=tmp_path/name;p.parent.mkdir(parents=True,exist_ok=True);p.write_text('fixture',encoding='utf8')
    before={p.relative_to(tmp_path).as_posix() for p in _adaptive_profile_sources(tmp_path)}
    assert before==set(files[:4])
    new=tmp_path/'bonus_agent'/'common_future_module.py';new.write_text('fixture',encoding='utf8')
    after={p.relative_to(tmp_path).as_posix() for p in _adaptive_profile_sources(tmp_path)}
    assert after-before=={'bonus_agent/common_future_module.py'}


def test_hot_checkpoint_requires_actual_same_financial_and_model_scope():
    from bonus_agent.commission_chain import checkpoint_matches_source,SCHEME
    args={'mode':ADAPTIVE_MODE,'files':{'a.xlsx':'sha'},'source_order':['a.xlsx'],
          'period':'202701','parent_period':None,'scheme':SCHEME,'route':'model-route',
          'revision_id':'r1','active_rules':[{'version':'actual'}]}
    cp={'mode':args['mode'],'files':args['files'],'source_order':args['source_order'],'period':args['period'],
        'model_route_fingerprint':args['route'],'revision_id':args['revision_id'],'active_rules':args['active_rules'],
        'profile':'old-code','identity':'old-identity'}
    assert checkpoint_matches_source(cp,**args)
    for field,value in [('period','202702'),('route','different'),('revision_id','r2'),
                        ('active_rules',[]),('scheme','other'),('files',{'a.xlsx':'changed'}),
                        ('source_order',['other.xlsx']),('parent_period','2027-01..2027-02')]:
        assert not checkpoint_matches_source(cp,**{**args,field:value})
    scope={'organization':'第三事业群','award':'提成奖','mode':'configured'}
    assert checkpoint_matches_source({**cp,'business_scope':scope},**args,business_scope=scope)
    assert not checkpoint_matches_source(cp,**args,business_scope=scope)
    assert not checkpoint_matches_source({**cp,'business_scope':scope},**args,business_scope={**scope,'organization':'其他部门'})
    assert not checkpoint_matches_source({**cp,'award_target':'奖项甲'},**args,award_target='奖项乙')
