"""Only locally controlled advice can reach worker logs."""
import asyncio

import pytest

from bonus_agent import agent_worker as worker
from bonus_agent.llm import LLMError
from test_node_author import NODE, make_author, no_read


@pytest.mark.parametrize("detail", ["bad_request", "format", "provider"])
def test_agent_fault_reports_local_reason_without_disclosing_messages(monkeypatch, capsys, detail):
    private_marker = "sensitive-provider-response"

    async def session(*_):
        if detail == "provider":
            raise LLMError(private_marker)
        text = '{"read_source":{"source":"not-valid!"}}' if detail == "bad_request" else private_marker
        author, *_ = make_author(monkeypatch, *[text] * 3)
        await author(NODE, no_read)

    monkeypatch.setattr(worker, "client_session", session)
    assert asyncio.run(worker.safe_session(None, "abc")) == "PAUSED"
    out = capsys.readouterr().out
    assert private_marker not in out and "not-valid!" not in out
    if detail == "bad_request":
        assert "原件目录" in out
    elif detail == "format":
        assert "JSON" in out
