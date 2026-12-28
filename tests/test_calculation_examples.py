import asyncio
from decimal import Decimal

import pytest

from bonus_agent.calculation_contracts import InvalidReply
from bonus_agent.calculation_examples import protect_examples, quantity, validate_examples
from bonus_agent.calculation_semantics import example_errors
from bonus_agent.calculation_workflow import Workflow


def task(*lines):
    return dict(evidence={f"R{i}": dict(source="工时手册", row=i, text=line)
                          for i, line in enumerate(lines, 1)}, example_columns={"hours": 3, "reward": 5},
                metrics={"hours": "工时", "reward": "奖励"}, outputs={}, example_rows=[12])


def item(value, ref="R1", metric="hours", row=12):
    return dict(value=value, row=row, metric=metric, ref=ref)


@pytest.mark.parametrize("s,v", [("−3天", "-3"), ("12.5%", "0.125"), ("2‰", ".002"),
                                  ("3,400件/月", "3400"), ("25美元", "25"), ("+22.50元", "22.50")])
def test_keep_source_scale_and_sign(s, v):
    assert quantity(s) == Decimal(v)


def test_cell_must_match_column_and_quoted_unit():
    p = task("工单 $C$12＝12小时，E12＝5.00美元")
    validate_examples([item("12小时"), item("5.00美元", metric="reward")], p)
    for invalid in (item("12小时", row=1), item("5.00美元"), item("12"), item("5.00元", metric="reward"),
                    item("12小时", metric="reward")):
        with pytest.raises(InvalidReply):
            validate_examples([invalid], p)


def test_legacy_numeric_payout_requires_a_single_unscaled_currency():
    for line in ("第12行 36元和36美元", "第12行 36%", "第12行 36万元", "第12行 36天"):
        p = dict(task(line), outputs={"reward": "奖励"})
        with pytest.raises(InvalidReply):
            validate_examples([item("36", metric="reward")], p)
    validate_examples([item("36", metric="reward")], dict(task("第12行 36 元"), outputs={"reward":"奖励"}))


@pytest.mark.parametrize("line", ["假设第12行 8小时", "表!C12＝8小时", "C12＝8小时，C13＝9小时",
                                  "C12＝8万小时", "型号AC12＝8小时", "第12行和第13行 8小时"])
def test_ambiguous_or_wrong_source_never_matched(line):
    with pytest.raises(InvalidReply):
        validate_examples([item("8小时")], task(line))


def test_contiguous_examples_need_independent_corroboration():
    p = task("C12＝2小时，E12＝3元", "示例：2×3＝6元")
    validate_examples([item("6元", "R2", "reward")], p)
    p["evidence"]["R2"]["source"] = "另一份材料"
    with pytest.raises(InvalidReply):
        validate_examples([item("6元", "R2", "reward")], p)
    p = task("下表各项日期差均为−2天", "| 明细 | 天数 |", "| 第12行 | 晚2天 |")
    validate_examples([item("−2天")], p)
    for change in ("| 第12行 | 晚3天 |", "| 第12行 | 早2天 |", "| 第10行 | 晚2天 |"):
        p["evidence"]["R3"]["text"] = change
        with pytest.raises(InvalidReply):
            validate_examples([item("−2天")], p)


def test_all_mistakes_reported_and_no_erasure():
    p = task("第12行 5.00元", "第12行 8小时")
    samples = [item("8小时", "R2"), item("5.00元", "R2", "reward")]
    with pytest.raises(InvalidReply, match="第1项.*第2项"):
        validate_examples([item("12小时"), samples[1]], p)
    for patch in [[], samples[:1], [item("8小时"), samples[1]], [samples[0], item("7元", metric="reward")]]:
        with pytest.raises(InvalidReply):
            protect_examples(samples, patch, p)


def test_actuals_still_checked_after_recognizing_units():
    tests = dict(examples=[item("−2天")])
    draft = dict(metrics={"hours": ["日期差", "0"]})
    objects = [dict(source="工时表!12", metrics={"日期差": "2"})]
    assert example_errors(tests, draft, objects)
    objects[0]["metrics"]["日期差"] = "-2"
    assert not example_errors(tests, draft, objects)


def test_once_only_repair_preserves_other_fields(tmp_path):
    class Model:
        calls = 0

        async def request(self, node, prompt, data, **opts):
            self.calls += 1
            if self.calls == 1:
                return dict(groups=[], axes=[], units=[], examples=[item("8小时", "R2")])
            assert data["correction"]["received"][0]["ref"] == "R2"
            return dict(examples=[item("8小时")])

    actor = Model()
    f = tmp_path / "file.txt"
    f.write_text("test")
    host = Workflow(None, actor, tmp_path / "work", [f], {})
    host.identify()
    packet = task("第12行 8小时", "第12行 其他字段")
    got = asyncio.run(host.model.request("semantic_checks", "", packet))
    assert got["examples"] == [item("8小时")] and actor.calls == 2
    assert not host.j.has("interaction")
