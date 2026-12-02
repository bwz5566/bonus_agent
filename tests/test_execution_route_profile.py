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
