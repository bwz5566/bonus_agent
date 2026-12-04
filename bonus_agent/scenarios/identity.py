"""Public author route and historical scheme identity.

The storage protocol names are retained for old case replay. They do not
select any financial rule, and a new author case does not select the legacy
engine just because its scene is not called sales commission.
"""
ADAPTIVE_EXECUTIONS=frozenset(('adaptive','sales_commission_v1','sales_commission_v2'))
LEGACY_SCHEME='提成奖'


def is_adaptive_execution(execution):
    return execution in ADAPTIVE_EXECUTIONS


def scheme_name(state):
    return state.get('scheme') or LEGACY_SCHEME


def scheme_for_run(scenario,previous=None,*,resume=True):
    if previous and resume:return scheme_name(previous)
    return getattr(scenario,'award_scheme','') or LEGACY_SCHEME


def scheme_workpaper(state):
    return '提成奖核算底稿' if scheme_name(state)==LEGACY_SCHEME else '奖金核算底稿'
