"""Independent oracle for two transport policies under changing input column order."""

from bonus_agent.mcp.calculator import Snapshots
from bonus_agent.mcp.workpaper import workpaper
from decimal import Decimal as D, ROUND_HALF_UP
from openpyxl import load_workbook
from io import BytesIO
import random


def test_twenty_four_changed_sheets_and_two_different_grains(tmp_path):
    rng = random.Random(20261229)
    cases = 0
    store = Snapshots(tmp_path, "local-check")
    for number in range(24):
        order = ["run", "factor", "day", "region"]
        rng.shuffle(order)
        values = [
            dict(
                run=rng.randint(-100, 300),
                factor=str(D(rng.randint(1, 99)) / 1000),
                day=f"2030-{month:02}-01",
                region=region,
            )
            for month in [9, 10, 11, 12]
            for region in ["east", "north", "west"]
        ]
        raw = "\n".join([",".join(order)] + [",".join(str(item[k]) for k in order) for item in values])
        sid = store.import_bytes("transport_" + str(number) + ".csv", raw.encode())["source_id"]
        start = workpaper(store, None, {"data": sid}, {}, False, None)
        table = dict(
            source="data",
            fields={
                k: [order.index(k) + 1, t]
                for k, t in dict(run="number", day="date", factor="number", region="text").items()
            },
        )
        grouped = number % 2
        expr = "q('$project','sum',F.run * F.factor)"
        rawtotal = "round(M.raw,2)" if not grouped else "round(max(0,M.raw),2)"
        patch = dict(
            period="2030Q4",
            primary="ship",
            keys=["region"] if grouped else ["$row"],
            where="in_period(F.day)",
            tables={"ship": table},
            metrics={"raw": ["费用原值", expr, "费率表"], "fee": ["合同结算", rawtotal, "实际计价条款"]},
            target="fee",
            amount="fee",
            digits=2,
        )
        data = workpaper(store, start["revision"], None, patch, True, None)
        assert data["status"] == "calculated", data.get("error")
        invoices = {}
        for i, row in enumerate(values):
            if row["day"] < "2030-10-01":
                continue
            entry = row["region"] if grouped else str(i)
            invoices[entry] = invoices.get(entry, 0) + D(row["run"]) * D(row["factor"])
        expected = sum(
            (max(D(0), v) if grouped else v).quantize(D(".01"), rounding=ROUND_HALF_UP)
            for v in invoices.values()
        )
        assert expected == D(data["total"])
        _, book = store.workbook(data["result_id"])
        excel = load_workbook(BytesIO(book), read_only=True, data_only=True)
        assert D(str(excel["汇总"]["B8"].value)) == expected
        assert excel["对象明细"].max_row == len(invoices) + 1
        cases += 1
    assert cases == 24
