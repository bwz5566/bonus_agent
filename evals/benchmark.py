"""Local archive benchmark. No model calls, no approval and no publication.

Run from the repository root with python -m evals.benchmark MANIFEST REPORT.
The manifest and the locked references must stay on the private machine.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re
import socket
import subprocess
import time
import unicodedata
from unittest.mock import patch


def read_locked(path, digest):
    raw = Path(path).read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Reference file changed")
    return raw


def _money(value):
    try:
        raw = Decimal(str(value))
        if not raw.is_finite() or raw != raw.quantize(Decimal(".01")):
            raise ValueError("Expected an amount already rounded to cents")
        return int(raw * 100)
    except InvalidOperation as exc:
        raise ValueError("Invalid amount") from exc


def _text(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing key")
    return unicodedata.normalize("NFKC", value).strip()


def _key(value):
    if isinstance(value, str):
        value = json.loads(value) if value.startswith("[") else value.split("|")
    if not isinstance(value, list) or not value:
        raise ValueError("Missing project key")
    return tuple(map(_text, value))


def _index(items):
    results = {}
    for key, amount in items:
        if key in results:
            raise ValueError("Duplicate normalized key")
        results[key] = _money(amount)
    return results


def _normalize(data):
    total = _money(data["pool"])
    if "packages" in data:
        if {"projects", "people", "residual"} & data.keys():
            raise ValueError("Mixed delivery scopes")
        amounts = _index((_text(k), v) for k, v in data["packages"])
        people = pending = None
    else:
        amounts = _index((_key(k), v) for k, v in data["projects"])
        assignment = _index(((_text(r["destination"]), _text(r["name"])), r["amount"])
                            for r in data["people"])
        if not assignment or any(d not in ("person", "pending") for d, _ in assignment):
            raise ValueError("Missing or invalid recipient")
        if sum(assignment.values()) + _money(data["residual"]) != total:
            raise ValueError("Allocation does not balance")
        people = {k: v for (d, k), v in assignment.items() if d == "person"}
        pending = {k: v for (d, k), v in assignment.items() if d == "pending"}
    if not amounts or sum(amounts.values()) != total:
        raise ValueError("Amounts do not balance")
    return amounts, people, pending


def _matches(left, right):
    if left is None and right is None:
        return None
    if left is None or right is None:
        raise ValueError("Scope changed")
    keys = left.keys() | right.keys()
    if not keys:
        return None
    return dict(matched=sum(left.get(k) == right.get(k) for k in keys), total=len(keys))


def score(actual, expected):
    for field in ("period", "file_signature"):
        if not expected[field] or actual[field] != expected[field]:
            raise ValueError("Wrong period or input set")
    a, b = _normalize(actual), _normalize(expected)
    result = {k: _matches(left, right) for k, left, right in
              zip(("money", "people", "pending"), a, b, strict=True)}
    result["match"] = a == b and _money(actual.get("residual", 0)) == _money(expected.get("residual", 0))
    return result


def snapshot(state, basis, settlement):
    from bonus_agent.award_report import reconcile_summary
    from bonus_agent.recovery import fingerprint

    facts = dict(file_signature=fingerprint(state["files"]), pool=str(basis["pool"]),
                 period=state["period"])
    if settlement.get("summary_only"):
        verified = reconcile_summary(state, basis, settlement)["verified_totals"]
        facts["packages"] = [[k, str(verified[k])] for k in basis["components"]]
        if _money(verified["奖金合计"]) != _money(facts["pool"]):
            raise ValueError("Wrong package total")
    else:
        facts["projects"] = [[k, str(v["alloc"])] for k, v in basis["projects"].items()]
        facts["people"] = [{k: str(p[k]) for k in ("name", "amount", "destination")}
                           for p in settlement["people"]]
        facts["residual"] = str(settlement["residual"])
    return facts


def replay_case(spec):
    from tools.verify_archived_bonus import verify

    data = {}
    out = Path(spec["out"])

    def observe(state, basis, settlement):
        data.update(snapshot(state, basis, settlement))

    proof = verify(out, observe=observe)
    # Never introduce a standard answer into the calculator or model context.
    read_locked(spec["workbook"], spec["workbook_sha256"])
    expected = json.loads(read_locked(spec["reference"], spec["reference_sha256"]))
    if expected["workbook_sha256"] != spec["workbook_sha256"]:
        raise ValueError("Workbook and normalized answer are not paired")
    result = score(data, expected)
    result.update(delivery=proof["delivery"], input_digest=data["file_signature"],
                  calculation=proof["calculation"], reference_kind=expected["kind"])
    result["historical"] = historical(out)
    return result


def historical(out):
    ledger = json.loads((out.parent / ".model_budget" / "usage.json").read_bytes())
    case = json.loads((out / "case.json").read_bytes())
    vals = [ledger[k] for k in ("actual_used_tokens", "unconfirmed_reserved_tokens",
                                 "inflight_reserved_tokens")]
    secs = [r["usage"]["secs"] for r in case["rounds"]]
    if any(type(v) is not int or v < 0 for v in vals) or any(
            type(v) not in (int, float) or not 0 <= v < float("inf") for v in secs):
        raise ValueError("Invalid historical meter")
    return dict(confirmed_tokens=vals[0], reserved_tokens=vals[1] + vals[2], round_seconds=sum(secs))


def validate_manifest(items):
    if not isinstance(items, list) or not 5 <= len(items) <= 10:
        raise ValueError("Expected 5 to 10 cases")
    aliases = {item["name"] for item in items}
    paths = {Path(item["out"]).resolve() for item in items}
    if (len(aliases) != len(items) or len(paths) != len(items)
            or any(not re.fullmatch(r"[a-zA-Z0-9_-]{1,32}", name) for name in aliases)):
        raise ValueError("Expected unique case paths and safe aliases")


def _offline(*args, **kwargs):
    raise RuntimeError("Network disabled for archived calculations")


def run_suite(items):
    validate_manifest(items)
    rows = []
    start = time.perf_counter()
    with patch.object(socket.socket, "connect", _offline), patch.object(socket, "create_connection", _offline):
        for spec in items:
            t = time.perf_counter()
            try:
                row = replay_case(spec)
            except Exception as exc:
                row = dict(error=type(exc).__name__, delivery="UNVERIFIED", match=False)
            row.update(name=spec["name"], tokens=0, seconds=round(time.perf_counter() - t, 3))
            rows.append(row)
            print(row["name"], row.get("error", row["delivery"]), row["seconds"], flush=True)
    passed = all(row["match"] and row["delivery"] == "MATCH" for row in rows)
    return dict(mode="archive", cases=rows, passed=passed, release_eligible=False,
                input_sets=len({r["input_digest"] for r in rows if "input_digest" in r}),
                seconds=round(time.perf_counter() - start, 3), tokens=0)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("report", type=Path)
    args = parser.parse_args(argv)
    if args.report.exists():
        parser.error("Use a new report file")
    raw = args.manifest.read_bytes()
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    from bonus_agent.commission_chain import source_release
    digest = source_release()
    report = run_suite(json.loads(raw))
    if source_release() != digest or subprocess.check_output(
            ["git", "rev-parse", "HEAD"], text=True).strip() != head:
        raise RuntimeError("Code changed during benchmark")
    report.update(revision=head, source=digest, manifest_sha256=hashlib.sha256(raw).hexdigest(),
                  dirty=bool(subprocess.check_output(["git", "status", "--porcelain"])))
    with args.report.open("x", encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, allow_nan=False)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
