import json

import pytest

from tools.quality_gate import audit_file, verify_note, compact_report
from tools.audit_failure_history import mechanism


def test_ratchet_and_suspect_case_literals():
    assert not list(audit_file("bonus_agent/common.py", "# ok\n" * 2000))
    assert list(audit_file("bonus_agent/common.py", "# ok\n" * 2001))
    assert list(audit_file("bonus_agent/agent.py", "# ok\n" * 2050, "# ok\n" * 2030))
    assert list(audit_file("bonus_agent/fix_t69.py", "pass"))
    assert list(audit_file("bonus_agent/rules.py", "if title == 'T60-1': pass"))


def test_unbound_global_in_error_path_is_detected_before_a_live_request():
    snippet = """import math
def build(owner):
    def verify(foreign):
        if foreign:
            return dict(owner=owner, rules=missing_ownership)
        return math.floor(2.5)
    return verify
"""
    errors = list(audit_file("bonus_agent/verify.py", snippet))
    assert len(errors) == 1 and "verify uses undefined global missing_ownership" in errors[0]
    assert not list(audit_file("bonus_agent/verify.py", "missing_ownership = {}\n" + snippet))


def test_report_is_aggregate_only_and_bound_to_a_revision():
    sha = "a"*40
    metric = {"matched": 1, "total": 1}
    row = dict(name="private", money=metric, people=metric, pending=None,
               match=True, delivery="MATCH", calculation="MATCH")
    report = dict(mode="archive", revision=sha, passed=True, dirty=False, cases=[row]*5,
                  source="s", execution_profile="p", tokens=0, seconds=12.3, input_sets=3)
    line = "bonus-metrics " + json.dumps(compact_report(report, sha))
    verify_note(line, sha)
    assert "private" not in line
    for note in ["", line.replace(sha, "b"*40), line + "\n" + line, line.replace("[5, 5]", "[4, 5]")]:
        with pytest.raises(ValueError):
            verify_note(note, sha)
    for field, value in (("passed",False), ("dirty",True), ("source",None), ("execution_profile", None)):
        with pytest.raises(ValueError):
            compact_report({**report,field:value},sha)


@pytest.mark.parametrize("msg,group", [
    ("lookup_duplicate，查询项目关联值", "跨表关联"), ("月份过滤不符", "期间"),
    ("先按人取整还是四舍五入", "舍入"), ("缺少参数绑定", "取数绑定"),
    ("阶梯上下界口径不明", "口径"), ("没有进展", "待定位"),
])
def test_failure_mechanism_is_distinct_from_stop_reason(msg,group):
    assert mechanism(msg) == group
