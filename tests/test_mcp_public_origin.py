"""In-process MCP tests, including the split proxy and browser origin case."""

from __future__ import annotations

import secrets
from contextlib import contextmanager

import pytest

from bonus_agent.web_links import add_case_links, public_origin


@pytest.mark.parametrize(
    "raw",
    [
        "//web.invalid",
        "ftp://web.invalid",
        "http://user:password@web.invalid",
        "https://web.invalid/path",
        "https://web.invalid//",
        "https://web.invalid?",
        "https://web.invalid#",
        "https://web.invalid?token=private",
        "https://web.invalid\\@else.invalid",
        "https://web.invalid%2f",
        "https://web.invalid\n",
        " ",
        " https://web.invalid",
        "http://web.invalid:0",
        "http://web.invalid:65536",
        "http://web.invalid:",
        "http://.invalid",
        "http://web..invalid",
        "http://-web.invalid",
        "http://web-.invalid",
        "http://127.1",
        "http://999.999.1.1",
        "http://0x7f000001",
        "http://[bad]",
        "http://[::1]evil.invalid",
        "http://[::1%25eth0]",
    ],
)
def test_reject_bad_origin_without_echoing_value(raw):
    with pytest.raises(ValueError, match="BONUS_PUBLIC_WEB_URL") as caught:
        public_origin(raw)
    assert "password" not in str(caught.value) and "private" not in str(caught.value)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("", ""),
        ("HTTPS://WEB.INVALID/", "https://web.invalid"),
        ("http://192.0.2.8:18081/", "http://192.0.2.8:18081"),
        ("https://[2001:db8::4]:443", "https://[2001:db8::4]:443"),
    ],
)
def test_valid_origin(raw, expected):
    assert public_origin(raw) == expected


CID = "123456789abc"
VERSION = "f" * 64
DIGEST = "a" * 64
ORIGIN = "https://web.invalid:18081"
CASE_PATH = f"/cases/{CID}"
DOWNLOAD_PATH = f"{CASE_PATH}/exports/{VERSION}/{DIGEST}/result.xlsx"


def test_review_link_has_its_own_pinned_same_case_route():
    route = f"{CASE_PATH}/archives/{VERSION}/3/{DIGEST}/result.xlsx"
    def payload(url=route, reason="missing", **changes):
        archive = dict(round=3,sha256=DIGEST,review_url=url)
        data = dict(case_id=CID, status="OK", version=VERSION, round=3,
                    delivery=dict(status="UNVERIFIED",reason=reason,archive=archive))
        data.update(changes)
        add_case_links(data, ORIGIN, CID)
        assert "download_link" not in data
        return archive
    assert payload()["review_link"] == ORIGIN + route
    assert payload(reason="in_use")["review_link"] == ORIGIN + route
    assert "review_link" not in payload(reason="changed")
    for url in (route+'?x=1',route.replace('/3/', '/4/'),route.replace(CID,'0'*12),
                route.replace(VERSION,'a'*64),route.replace(DIGEST,'0'*64),'//outside.invalid'):
        assert 'review_link' not in payload(url)
    assert 'review_link' not in payload(status='FAILED')
    assert 'review_link' not in payload(round=5)
    assert 'review_link' not in payload(case_id='0'*12)
    inconsistent = export_data() | {"delivery":{"status":"UNVERIFIED"}}
    add_case_links(inconsistent, ORIGIN, CID, VERSION)
    assert "download_link" not in inconsistent


def export_data():
    return dict(
        status="OK",
        case_id=CID,
        version=VERSION,
        sha256=DIGEST,
        web_url=CASE_PATH,
        download_url=DOWNLOAD_PATH,
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"case_id": "000000000000"},
        {"status": "NEEDS_RECHECK"},
        {"version": "b" * 64},
        {"sha256": "c" * 64},
        {"sha256": DIGEST.upper(), "download_url": DOWNLOAD_PATH.replace(DIGEST, DIGEST.upper())},
        {"download_url": "//web.invalid" + DOWNLOAD_PATH},
        {"download_url": DOWNLOAD_PATH + "?x=1"},
        {"download_url": DOWNLOAD_PATH.replace(CID, "0" * 12)},
        {"download_url": CASE_PATH + "/dl/out/result.xlsx"},
    ],
)
def test_never_project_wrong_export(changes):
    data = export_data() | changes
    add_case_links(data, ORIGIN, CID, VERSION)
    assert "download_link" not in data


def test_do_not_derive_links_from_arbitrary_data():
    data = export_data()
    data["web_url"] += "#arbitrary"
    data["labels"] = export_data()
    add_case_links(data, ORIGIN, CID)
    assert "web_link" not in data and "download_link" not in data
    assert data["labels"] == export_data()


@contextmanager
def peer_for(tmp_path):
    pytest.importorskip("mcp.server.mcpserver")
    from fastapi.testclient import TestClient

    from bonus_agent.web import Store, create_app
    from tests.test_mcp_service import PW, Peer

    def forbidden():
        raise AssertionError("No model calls")

    Store(tmp_path).users.add("ops", PW, ["editor", "approver"])
    token = secrets.token_urlsafe(40)
    app = create_app(tmp_path, forbidden, mcp_user="ops", mcp_token=token+"-calc", legacy_case_token=token)
    with TestClient(app, base_url="http://127.0.0.1:8080") as client:
        peer = Peer(client, token)
        peer.headers["X-Forwarded-Host"] = "other.invalid"
        peer.headers["X-Forwarded-Proto"] = "http"
        yield peer, app.state


def test_invalid_origin_blocks_mcp_startup(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_PUBLIC_WEB_URL", "https://hidden@web.invalid")
    with pytest.raises(ValueError, match="BONUS_PUBLIC_WEB_URL") as caught:
        with peer_for(tmp_path):
            pytest.fail("Invalid public origin accepted")
    assert "hidden" not in str(caught.value)


def test_unconfigured_does_not_trust_proxy_headers(tmp_path, monkeypatch):
    monkeypatch.delenv("BONUS_PUBLIC_WEB_URL", raising=False)
    with peer_for(tmp_path) as (peer, _):
        from tests.test_mcp_service import new

        st = new(peer)
        assert st["web_url"] == f"/cases/{st['case_id']}"
        assert "web_link" not in st


def test_case_status_question_and_dynamic_names(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_PUBLIC_WEB_URL", ORIGIN + "/")
    with peer_for(tmp_path) as (peer, state):
        from bonus_agent import case as cs
        from tests.test_mcp_service import attach, new

        monkeypatch.setenv("BONUS_PUBLIC_WEB_URL", "https://changed.invalid")
        created = new(peer)
        cid = created["case_id"]
        attached = attach(peer, created)
        for st in (created, attached, peer.call("bonus_status", case_id=cid)):
            assert st["web_url"] == f"/cases/{cid}"
            assert st["web_link"] == ORIGIN + st["web_url"]
            assert "download_link" not in st

        out = state.store.dir(cid) / "out"
        cs.save_case(out, {"rounds": [{"status": "NEEDS_CONFIRMATION", "n": 1}]})
        (out / "questions.yaml").write_text(
            '[{"id":"q1","text":"请确认口径","options":["按月","按年"]}]', encoding="utf8"
        )
        waiting = peer.call("bonus_questions", case_id=cid)
        answer = peer.call(
            "bonus_answer", case_id=cid, version=waiting["version"], question_id="q1", suggestion="按月"
        )
        assert answer["web_url"] == f"/cases/{cid}#questions"
        assert answer["web_link"] == ORIGIN + answer["web_url"]
        rates = dict(web_url="10%", web_link="30%", download_url="25%", download_link="35%")
        trial = peer.call("bonus_simulate", amount="100", rates=rates, digits=2)
        assert trial["scenarios"].keys() == rates.keys()
        assert trial["scenarios"]["web_link"]["amount"] == "30.00"
        assert "web_link" not in trial and "download_link" not in trial


def test_verified_export_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("BONUS_PUBLIC_WEB_URL", ORIGIN)
    with peer_for(tmp_path) as (peer, _):
        from bonus_agent.agent_cases import AgentCases

        def verified_fixture(self, cid, operation, version):
            assert (cid, operation, version) == (CID, "export", VERSION)
            status = dict(status="OK", case_id=cid, version=version, web_url=CASE_PATH)
            return self._result(operation, {}, status, None, None, {"excel": ("result.xlsx", DIGEST)})

        monkeypatch.setattr(AgentCases, "operate", verified_fixture)
        result = peer.call("bonus_export", case_id=CID, version=VERSION)
        assert result["web_link"] == ORIGIN + CASE_PATH
        assert result["download_link"] == ORIGIN + DOWNLOAD_PATH
        assert result["requires_web_login"] is True
        assert result["download_url"] == DOWNLOAD_PATH
