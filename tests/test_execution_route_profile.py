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


def test_stamp_matches_full_discovery_after_new_deleted_renamed_and_rewritten_sources(tmp_path, monkeypatch):
    """Exercise a fresh scan each time, independently enumerating the old file set."""
    import os
    from bonus_agent import commission_chain as chain

    agent, core = tmp_path / "bonus_agent", tmp_path / "bonus_core"
    packs = agent / "scenarios" / "packs"
    models = agent / "config" / "models.yaml"
    for p in (models, agent / "chain.py", core / "data" / "numeric.py",
              packs / "custom" / "rule.yaml", packs / "custom" / "nested.py",
              core / "sub" / ".private.py", core / "ignored.yaml", agent / "config" / "secrets.yaml"):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"first")
    monkeypatch.setattr(chain, "__file__", str(agent / "chain.py"))

    def compare():
        wanted = {p for root in (agent, core) for p in root.rglob("*.py") if p.is_file()}
        wanted.update(p for p in packs.rglob("*.yaml") if p.is_file())
        wanted.add(models)
        assert chain._adaptive_profile_sources(tmp_path) == sorted(wanted)
        expected = tuple((str(p), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
                         for p in sorted(wanted) for stat in (p.stat(),))
        assert chain.execution_stamp(ADAPTIVE_MODE) == expected
        return expected

    initial = compare()
    (agent / "config" / "secrets.yaml").write_bytes(b"unrelated test data")
    assert compare() == initial
    new = core / "data" / "exact.py"
    new.write_bytes(b"third")
    added = compare()
    assert added != initial
    new = new.rename(new.with_name("money.py"))
    renamed = compare()
    assert renamed != added
    new.unlink()
    assert compare() == initial
    ts = models.stat().st_mtime_ns
    models.write_bytes(b"other")
    os.utime(models, ns=(ts, ts + 2_000_000_000))
    assert compare() != initial


def test_same_metadata_cannot_substitute_for_full_publication_version(tmp_path, monkeypatch):
    import pytest
    from bonus_agent import commission_chain as chain
    from bonus_core.engine.adaptive import ProgramError

    agent = tmp_path / "bonus_agent"
    (agent / "config").mkdir(parents=True)
    (agent / "config" / "models.yaml").write_text("models: {}", encoding="utf8")
    code = agent / "chain.py"
    code.write_bytes(b"X=1")
    monkeypatch.setattr(chain, "__file__", str(code))
    primary = FakeLLM([], name="flash")
    route = fingerprint(model_route_profile(primary))
    profile = chain.execution_profile(ADAPTIVE_MODE)
    stamp = chain.execution_stamp(ADAPTIVE_MODE)
    monkeypatch.setattr(chain, "execution_stamp", lambda _: stamp)
    code.write_bytes(b"X=2")
    with pytest.raises(ProgramError) as exc:
        chain.require_execution_version(ADAPTIVE_MODE, primary, profile, route, "正式结果")
    assert exc.value.details["failure_code"] == "execution_version_changed"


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
