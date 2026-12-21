import pytest

from tools import verify_archived_bonus as audit


def test_aggregate_does_not_hide_an_unchecked_archive(monkeypatch, capsys):
    def check(out):
        if out.name == "changed":
            raise ValueError("人员结果不同")
        return dict(calculation="MATCH", delivery="MATCH" if out.name == "good" else "UNVERIFIED")
    monkeypatch.setattr(audit, "verify", check)
    assert audit.main(["changed", "good"]) == 1
    rows = capsys.readouterr().out.splitlines()
    assert len(rows) == 2 and "人员结果不同" in rows[0] and "good" in rows[1]
    assert audit.main(["unreadable", "good"]) == 1
    assert audit.main(["good"]) == 0


def test_incomplete_archive_is_not_a_result(tmp_path):
    with pytest.raises(ValueError, match="没有当前完整案卷"):
        audit.verify(tmp_path)
    (tmp_path / "case.json").write_text('{"rounds":[{"status":"AWAITING_TOTAL_CONFIRMATION"}]}', encoding="utf8")
    with pytest.raises(ValueError, match="没有已确认总额"):
        audit.verify(tmp_path)
