"""No model or network. Verify that a case has just one current author receipt."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json

import pytest

from bonus_agent.author_meter import read_meter, update_meter, view_meter


FIRST = dict(ledger_id="b" * 32, sequence=1, stage="reserve", used=70, reserved=30,
             run_id="a" * 16, node_id="c" * 32)
SYNC = dict(FIRST, stage="sync", sequence=0, reserved=0, run_id="", node_id="")
SETTLED = dict(FIRST, stage="settle", reserved=0, used=83)
NEXT = dict(FIRST, sequence=2, used=83, run_id="run-2", node_id="node_2")


@pytest.fixture
def meter(tmp_path):
    return tmp_path / ".model_budget" / "author.json"


def put(path, entry=FIRST, *, remaining=None, **changes):
    return update_meter(path, remaining=remaining, **dict(entry, **changes))


def test_first_reserve_and_cumulative_overrun_are_durable(meter):
    assert read_meter(meter) is None and not meter.parent.exists()
    with pytest.raises(ValueError):
        put(meter, remaining=99)
    assert read_meter(meter) is None
    assert put(meter, remaining=100) == read_meter(meter) == FIRST
    assert put(meter, remaining=0) == FIRST  # an acknowledgement, not another charge
    overrun = dict(SETTLED, used=110)
    assert put(meter, overrun, remaining=100) == overrun
    assert put(meter, overrun, remaining=0) == read_meter(meter) == overrun
    with pytest.raises(ValueError):
        put(meter, NEXT, used=110, remaining=120)
    assert read_meter(meter) == overrun
    assert not (meter.parent / "usage.json").exists()


def test_migration_resume_exact_replay_and_public_snapshot(meter):
    assert put(meter, SYNC, remaining=15) == SYNC
    assert put(meter, SYNC) == SYNC
    for change in ({"used": 71}, {"ledger_id": "f" * 32}):
        with pytest.raises(ValueError):
            put(meter, SYNC, **change)
    for used in (69, 71):
        with pytest.raises(ValueError):
            put(meter, used=used)
    for entry in (FIRST, SETTLED, NEXT):
        assert put(meter, entry) == entry
        assert put(meter, entry) == read_meter(meter) == entry
        expected = {k: entry[k] for k in ("sequence", "stage", "used", "reserved")}
        expected["ledger_fingerprint"] = sha256(FIRST["ledger_id"].encode("ascii")).hexdigest()
        assert view_meter(entry) == expected
    for stale in (SYNC, FIRST, SETTLED):
        with pytest.raises(ValueError):
            put(meter, stale)
    assert read_meter(meter) == NEXT


def test_no_charge_on_proven_non_dispatch_and_no_reopening_settled_call(meter):
    put(meter)
    no_charge = dict(SETTLED, used=70)
    assert put(meter, no_charge) == no_charge
    for stale in (FIRST, SETTLED, SYNC, dict(NEXT, sequence=3), dict(NEXT, used=69), dict(NEXT, used=71)):
        with pytest.raises(ValueError):
            put(meter, stale)
    assert read_meter(meter) == no_charge


@pytest.mark.parametrize("bad", [
    SETTLED, NEXT, dict(SYNC, sequence=1), dict(SYNC, node_id="a"), dict(SYNC, reserved=2),
    dict(FIRST, sequence=0), dict(FIRST, reserved=0), dict(FIRST, stage="refunded"),
    dict(FIRST, stage=[]), dict(FIRST, ledger_id="X" * 32), dict(FIRST, ledger_id="a" * 31),
    dict(FIRST, ledger_id=None), dict(FIRST, run_id=""), dict(FIRST, node_id="../../f"),
    dict(FIRST, run_id=False), dict(FIRST, node_id="x\n"),
])
def test_reject_inconsistent_initial_and_invalid_identity(meter, bad):
    with pytest.raises(ValueError):
        put(meter, bad)
    assert read_meter(meter) is None


@pytest.mark.parametrize("key", ["sequence", "reserved", "used", "remaining"])
@pytest.mark.parametrize("value", [True, False, -1, 1.0, "1", float("nan"), {}, []])
def test_only_nonnegative_integers(meter, key, value):
    with pytest.raises(ValueError):
        put(meter, **{key: value})
    assert read_meter(meter) is None


@pytest.mark.parametrize("bad", [
    dict(SETTLED, run_id="elsewhere"), dict(SETTLED, node_id="elsewhere"),
    dict(SETTLED, ledger_id="e" * 32), dict(SETTLED, reserved=1),
    dict(SETTLED, used=69), dict(SETTLED, sequence=2), NEXT, SYNC,
    dict(FIRST, reserved=31), dict(FIRST, ledger_id="d" * 32),
])
def test_only_the_current_call_can_close_its_reservation(meter, bad):
    put(meter)
    with pytest.raises(ValueError):
        put(meter, bad)
    assert read_meter(meter) == FIRST


@pytest.mark.parametrize("raw", [
    b"", b"\xff", b"{", b"[]", b"null", b"{}", json.dumps(dict(FIRST, used=False)).encode(),
    json.dumps(dict(FIRST, reserved=0)).encode(), json.dumps(dict(FIRST, extra=1)).encode(),
    json.dumps(FIRST).replace('"used": 70', '"used": 0, "used": 70').encode(),
])
def test_damaged_file_cannot_be_silently_reset(meter, raw):
    meter.parent.mkdir()
    meter.write_bytes(raw)
    with pytest.raises(ValueError):
        read_meter(meter)
    with pytest.raises(ValueError):
        put(meter)
    assert meter.read_bytes() == raw


def test_protected_paths_and_nonfiles_are_rejected(meter):
    meter.parent.mkdir()
    meter.mkdir()
    for path in (meter, meter.with_name("usage.json"), meter.with_name("USAGE.JSON"),
                 meter.parent / ".." / "another.json", meter.with_suffix(".json:stream"),
                 meter.with_name("NUL.json"), meter.with_name("con.backup.json")):
        with pytest.raises(ValueError):
            put(path)
        with pytest.raises(ValueError):
            read_meter(path)


def test_symlinks_cannot_redirect_the_meter(meter, tmp_path, monkeypatch):
    meter.parent.mkdir()
    target = tmp_path / "usage.json"
    target.write_text(json.dumps(FIRST), encoding="utf8")
    try:
        meter.symlink_to(target)
    except (OSError, NotImplementedError):
        # Windows may require a separate privilege to create real links.
        from types import SimpleNamespace
        import stat
        original = type(meter).lstat

        def fake_link(path):
            return SimpleNamespace(st_mode=stat.S_IFLNK) if path == meter else original(path)

        monkeypatch.setattr(type(meter), "lstat", fake_link)
    with pytest.raises(ValueError):
        read_meter(meter)
    with pytest.raises(ValueError):
        put(meter, SETTLED)
    assert json.loads(target.read_text(encoding="utf8")) == FIRST


def test_atomic_replace_failure_leaves_last_known_reservation(meter, monkeypatch):
    put(meter)

    def fail(*_):
        raise OSError("mock write failure")

    monkeypatch.setattr("bonus_agent.infra.atomic._replace", fail)
    with pytest.raises(ValueError):
        put(meter, SETTLED)
    assert read_meter(meter) == FIRST
    assert list(meter.parent.iterdir()) == [meter]


def test_concurrent_duplicate_claims_and_conflicting_settlements(meter):
    def settle(total):
        try:
            return put(meter, SETTLED, used=total)
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=6) as pool:
        assert list(pool.map(put, [meter] * 8)) == [FIRST] * 8
        accepted = [v for v in pool.map(settle, range(80, 96)) if v is not None]
    assert accepted == [read_meter(meter)]
