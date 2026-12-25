"""No paid services. Execute the real transport on a local ephemeral port."""

import asyncio
from decimal import Decimal
import hashlib
import io
import secrets

import pytest

pytest.importorskip("mcp.server")
from openpyxl import load_workbook
from bonus_agent.agent_transport import MCPTransport
from bonus_agent.calculation_agent import CalculationAgent
from bonus_agent.mcp.server import create_app
from tests import test_agent_transport
from tests.test_calculator_protocol import lab_plan, split

serve = test_agent_transport.serve


def test_agent_authors_repairs_reviews_and_holds_the_confirmation_boundary(tmp_path, monkeypatch, serve):
    token = secrets.token_urlsafe(40)
    url = serve(create_app(tmp_path, token))
    monkeypatch.setenv("BONUS_MCP_TOKEN", token)
    decisions = []
    tools = []

    class Logged:
        def __init__(self, client):
            self.client = client

        async def call(self, tool, **params):
            tools.append(tool)
            return await self.client.call(tool, **params)

    async def author(prompt, p):
        decisions.append(("draft", p["stage"]))
        if p["stage"] == "basis":
            plan = lab_plan()
            if not p["feedback"]:
                plan["population"]["where"] = True
            else:
                assert p["feedback"]["observed"]["data"]["items"][1]["metrics"]["pay"] == "130"
            return {"plan": plan}
        a = split() if p["feedback"] else split("80%")
        if p["feedback"]:
            assert p["feedback"]["basis_id"] == p["basis"]["result_id"]
        return {"allocation": a}

    async def reviewer(prompt, p):
        decisions.append(("review", p["stage"]))
        result = p["result"]
        assert "独立核对" in prompt and not result["reviewed"]
        obs = p["observations"][-1]
        if result["total"] != "98.00":
            return dict(
                verdict="revise",
                owner="untrusted/fragment/1",
                result_id=result["result_id"],
                reason="包含第三季度工时",
                evidence="第4行超出季度",
                observation=obs["observation"],
            )
        return dict(
            verdict="pass", result_id=result["result_id"], evidence="核对工时、费率、季度及分配清单"
        )

    async def run():
        async with MCPTransport(url) as transport:
            client = Logged(transport)
            confirmations = []
            async def confirm(card):
                confirmations.append(card)
                return dict(issue_id=card["issue_id"], action="accept")
            agent = CalculationAgent(client, author, reviewer, ask_user=confirm)
            first = await agent.basis("试验室二季度工时")
            assert first["status"] == "agent_reviewed"
            rid = first["result"]["result_id"]
            with pytest.raises(ValueError):
                await agent.allocate("按名单", confirmed_basis_id="wrong")
            assert "bonus_allocate" not in tools
            final = await agent.allocate("按名单", confirmed_basis_id=rid)
            assert final["status"] == "agent_reviewed" and final["result"]["basis_id"] == rid
            assert tools.count("bonus_calculate") == 2 and tools.count("bonus_allocate") == 2
            assert [x["stage"] for x in confirmations] == ["basis", "allocation"]
            assert decisions.count(("review", "allocation")) == 1
            report = await agent.export(final["result"]["result_id"])
            assert "download_url" not in report
            offset = 0
            buf = bytearray()
            import base64

            while offset is not None:
                chunk = await transport.call("bonus_export", result_id=report["result_id"], offset=offset)
                buf.extend(base64.b64decode(chunk["content_base64"]))
                offset = chunk["next_offset"]
            assert hashlib.sha256(buf).hexdigest() == report["sha256"]
            book = load_workbook(io.BytesIO(buf), data_only=True)
            assert book["汇总"]["B8"].value == 98
            assert sum(Decimal(str(r[4])) for r in list(book["人员汇总"].values)[1:]) == Decimal("98")
            book.close()

    asyncio.run(run())
    assert not (tmp_path / "cases").exists()


def test_reviewer_cannot_redirect_to_another_stage_or_trigger_unverified_rework(
    tmp_path, monkeypatch, serve
):
    token = secrets.token_urlsafe(40)
    monkeypatch.setenv("BONUS_MCP_TOKEN", token)
    url = serve(create_app(tmp_path, token))

    async def author(prompt, p):
        return {"plan": lab_plan()} if p["stage"] == "basis" else {"allocation": split()}

    async def review(prompt, p):
        if p["stage"] == "basis":
            return dict(
                verdict="pass", result_id=p["result"]["result_id"], evidence="全量单价和跨季行已核查"
            )
        return dict(
            verdict="revise",
            owner="facet/bogus",
            reason="推测有未提供的记录",
            evidence="假设",
            result_id=p["result"]["result_id"],
        )

    async def run():
        async with MCPTransport(url) as client:
            agent = CalculationAgent(client, author, review)
            basis = await agent.basis("按完成日")
            rid = basis["result"]["result_id"]
            output = await agent.allocate("分配", confirmed_basis_id=rid)
            assert output["status"] == "needs_input" and output["basis_id"] == rid
            assert "反例" in output["reason"] and list(agent.reviews) == [rid]
            with pytest.raises(ValueError):
                await agent.export(output["result_id"])

    asyncio.run(run())
