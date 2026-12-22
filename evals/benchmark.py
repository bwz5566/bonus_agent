"""Local archive benchmark. No model calls, no approval and no publication.

Run from the repository root with python -m evals.benchmark MANIFEST REPORT.
The manifest and the locked references must stay on the private machine.
"""
from __future__ import annotations

import argparse
from decimal import Decimal, InvalidOperation, localcontext, ROUND_HALF_UP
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


def _components(data, projects, aliases):
    """Compare each amount to cents, then independently sum unrounded inputs."""
    reserved = {"total", "payable"}
    if not isinstance(aliases, dict) or any(
        _text(k) in reserved or _text(v) in reserved for k, v in aliases.items()
    ):
        raise ValueError("Invalid funding alias")
    items, totals, seen = {}, {}, set()
    schema = None
    with localcontext() as ctx:
        ctx.prec = 64
        for key, fields in data.get("funding", []):
            k = _key(key)
            if k in seen or not isinstance(fields, dict) or not reserved <= fields.keys():
                raise ValueError("Duplicate project or missing funding amounts")
            seen.add(k)
            names = set()
            for label, amount in fields.items():
                column = _text(aliases.get(_text(label), label))
                if column in names:
                    raise ValueError("Funding aliases would combine distinct columns")
                names.add(column)
                value = Decimal(str(amount))
                if not value.is_finite():
                    raise ValueError("Invalid funding amount")
                items[k, column] = value.quantize(Decimal(".01"), rounding=ROUND_HALF_UP)
                totals[column] = totals.get(column, Decimal(0)) + value
            if schema is not None and names != schema:
                raise ValueError("Inconsistent funding columns")
            schema = names
        if not seen or seen != projects.keys():
            raise ValueError("Missing or extra funding rows")
        return items, {k: v.quantize(Decimal(".01"), rounding=ROUND_HALF_UP) for k, v in totals.items()}


def _project_funding(project, labels):
    # Grid plans publish hold/debt as direct fields. Adaptive plans can
    # declare any number of named destinations in their own funding contract.
    row = {key: str(project[key]) for key in ("total", "payable")}
    destinations = project.get("destinations")
    if destinations is None:
        destinations = {key: project[key] for key in ("hold", "debt") if key in project}
    for key, value in destinations.items():
        label = _text(labels.get(key, key))
        if label in row:
            raise ValueError("Funding labels must be distinct")
        row[label] = str(value)
    return row


def score(actual, expected):
    for field in ("period", "file_signature"):
        if not expected[field] or actual[field] != expected[field]:
            raise ValueError("Wrong period or input set")
    a, b = _normalize(actual), _normalize(expected)
    result = {k: _matches(left, right) for k, left, right in
              zip(("money", "people", "pending"), a, b, strict=True)}
    result["match"] = a == b and _money(actual.get("residual", 0)) == _money(expected.get("residual", 0))
    if "funding" in expected:
        if "packages" in expected:
            raise ValueError("Project funding not applicable to packages")
        left = _components(actual, a[0], expected.get("funding_aliases", {}))
        right = _components(expected, b[0], {})
        result.update(funding=_matches(left[0], right[0]), funding_totals=_matches(left[1], right[1]))
        result["match"] &= left == right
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
        labels = basis.get("funding", {}).get("destinations", {})
        facts["funding"] = [[k, _project_funding(v, labels)] for k, v in basis["projects"].items()]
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
    result.update(archive=proof["archive"], archive_files=proof["archive_files"])
    if proof.get("delivery_issue"):
        result["delivery_issue"] = proof["delivery_issue"]
        if proof.get("file_issues"):
            result["file_issues"] = proof["file_issues"]
    result["historical"] = historical(out)
    return result


def historical(out):
    """Use the same cumulative receipts as MCP, without modifying either ledger."""
    from bonus_agent.case_service import read_case_budget

    ledger = read_case_budget(out.parent, limit=None)
    if "actual_used_tokens" not in ledger:
        raise ValueError("Missing historical service meter")
    case = json.loads((out / "case.json").read_bytes())
    author = ledger.get("author_meter")
    seconds = 0
    for row in case["rounds"]:
        usage = row["usage"]
        elapsed = usage["secs"]
        if type(elapsed) not in (int, float) or not 0 <= elapsed < float("inf"):
            raise ValueError("Invalid historical duration")
        seconds += elapsed
        # Round snapshots are cumulative. A later settlement may increase usage
        # or clear a reservation. Never add snapshots or infer a missing receipt.
        budget = usage.get("budget") or {}
        if "author_used_tokens" in budget or "author_reserved_tokens" in budget:
            seen = budget.get("author_used_tokens")
            if not author or type(seen) is not int or not 0 <= seen <= author["used"]:
                raise ValueError("Cannot reconcile historical author usage")
    if author:
        total = ledger["combined"]
        return dict(confirmed_tokens=total["actual_used_tokens"], reserved_tokens=total["reserved_tokens"],
                    round_seconds=seconds,
                    author=dict(confirmed_tokens=author["used"], reserved_tokens=author["reserved"]))
    return dict(confirmed_tokens=ledger["actual_used_tokens"], round_seconds=seconds,
                reserved_tokens=ledger["unconfirmed_reserved_tokens"] + ledger["inflight_reserved_tokens"])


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
    from bonus_agent.commission_chain import ADAPTIVE_MODE, execution_profile, source_release
    digest = source_release()
    if not digest:
        raise RuntimeError("Cannot verify source files before the benchmark")
    profile = execution_profile(ADAPTIVE_MODE)
    report = run_suite(json.loads(raw))
    if (source_release() != digest or execution_profile(ADAPTIVE_MODE) != profile
            or subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip() != head):
        raise RuntimeError("Code or runtime changed during benchmark")
    report.update(revision=head, source=digest, execution_profile=profile,
                  manifest_sha256=hashlib.sha256(raw).hexdigest(),
                  dirty=bool(subprocess.check_output(["git", "status", "--porcelain"])))
    with args.report.open("x", encoding="utf8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2, allow_nan=False)
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
