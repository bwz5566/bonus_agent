"""Bounded, offline PR checks. No case records, hashes of materials or model credentials in CI."""
from __future__ import annotations

import argparse
import ast
import builtins
import symtable
import json
from pathlib import Path
import re
import subprocess

# Allow only pre-existing files to exceed the limit. The comparison against
# the PR base keeps the limit non-increasing as the modules are extracted.
LEGACY = {
    "bonus_agent/adaptive_compiler.py": 8396,
    "bonus_agent/agent.py": 7854,
    "bonus_agent/commission_chain.py": 4986,
}
SPECIAL = re.compile(
    r"(?<![A-Za-z0-9])T[1-9][0-9](?:-\d+)?(?![A-Za-z0-9])"
    r"|[D-Z]:[\\/](?:hy_project|bonus_data)|^[0-9a-f]{12}$"
)
MODULE = re.compile(r"(?:^|_)(?:t\d{2,}|20\d{4}|[a-f0-9]{12})(?:_|$)", re.I)


def undefined_globals(path, text):
    """Catch missing names in rarely executed diagnostics, including callbacks.

    Use Python's scope analysis so closures, imports and builtins do not
    require a hand-maintained list of application identifiers.
    """
    table = symtable.symtable(text, path, "exec")
    known = set(vars(builtins)) | {
        "__file__", "__name__", "__loader__", "__spec__", "__package__",
        "__cached__", "__builtins__", "__path__", "__annotations__",
    }
    known.update(s.get_name() for s in table.get_symbols()
                 if s.is_imported() or s.is_assigned() or s.is_namespace())
    pending = [table]
    while pending:
        scope = pending.pop()
        pending.extend(scope.get_children())
        for symbol in scope.get_symbols():
            name = symbol.get_name()
            if not symbol.is_global() or not symbol.is_referenced() or name in known:
                continue
            # Some Python versions synthesize annotation helper variables.
            if name.startswith("__") and name not in text:
                continue
            yield f"{path}:{max(scope.get_lineno(), 1)} {scope.get_name()} uses undefined global {name}"


def audit_file(path, text, previous=None):
    yield from undefined_globals(path, text)
    count = len(text.splitlines())
    limit = LEGACY.get(path, 2000)
    if previous is not None:
        limit = max(2000, min(limit, len(previous.splitlines())))
    if count > limit:
        yield f"{path} exceeds {limit} lines ({count})"
    if MODULE.search(Path(path).stem):
        yield f"{path} case-shaped filename"
    for item in ast.walk(ast.parse(text, path)):
        if isinstance(item, ast.Constant) and isinstance(item.value, str) and SPECIAL.search(item.value):
            yield f"{path}:{item.lineno} review case-specific literal"


def inspect(base=None):
    if base and not re.fullmatch("[0-9a-f]{40}", base):
        raise ValueError("Expected base SHA")
    issues = []
    for directory in ("bonus_agent", "bonus_core", "integrations"):
        for path in sorted(Path(directory).rglob("*.py")):
            name = path.as_posix()
            previous = None
            if base and name in LEGACY:
                previous = subprocess.check_output(["git", "show", f"{base}:{name}"]).decode()
            source = path.read_text(encoding="utf-8-sig")
            issues.extend(audit_file(name, source, previous))
            if name in LEGACY:
                print(name, len(source.splitlines()))
    return issues


def compact_report(report, sha):
    """Export only aggregate counts for review. Refuse failed or uncommitted archives."""
    rows = report["cases"]
    if (not 5 <= len(rows) <= 10 or report["revision"] != sha or report["dirty"] is not False
            or not report["passed"] or report["mode"] != "archive" or report["tokens"] != 0
            or not report.get("source") or not report.get("execution_profile") or not all(
                r["match"] and r["delivery"] == r["calculation"] == "MATCH" for r in rows)):
        raise ValueError("Need a complete matching report for a clean revision")
    def counts(key):
        return [sum(row[key][name] for row in rows if row[key]) for name in ("matched", "total")]
    return dict(sha=sha, mode="archive", cases=len(rows), inputs=report["input_sets"],
                money=counts("money"), people=counts("people"), pending=counts("pending"),
                tokens=report["tokens"], seconds=report["seconds"])


def verify_note(note, sha):
    """A PR declaration is review information, never a live release approval."""
    rows = re.findall(r"^bonus-metrics (\{[^\r\n]*\})\r?$", note, re.MULTILINE)
    if len(rows) != 1:
        raise ValueError("Expected one cost and accuracy declaration in this PR")
    data = json.loads(rows[0])
    if not re.fullmatch("[0-9a-f]{40}", sha) or data["sha"] != sha or data["mode"] != "archive":
        raise ValueError("Stale or wrong metric set")
    if (type(data["cases"]) is not int or not 5 <= data["cases"] <= 10 or type(data["inputs"]) is not int
            or not 1 <= data["inputs"] <= data["cases"] or type(data["tokens"]) is not int
            or data["tokens"] != 0 or type(data["seconds"]) not in (int, float)
            or not 0 < data["seconds"] < float("inf")):
        raise ValueError("Invalid coverage, cost or elapsed time")
    for key in ("money", "people", "pending"):
        ok, total = data[key]
        if type(ok) is not int or type(total) is not int or ok != total or total < (0 if key=="pending" else 1):
            raise ValueError("Incomplete or mismatched amount/recipient coverage")


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--base")
    group.add_argument("--export", type=Path)
    group.add_argument("--pr", type=Path)
    args = parser.parse_args()
    if args.export:
        sha = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
        line = "bonus-metrics " + json.dumps(compact_report(json.loads(args.export.read_bytes()), sha))
        verify_note(line, sha)
        print(line)
        return 0
    if args.pr:
        pr = json.loads(args.pr.read_bytes())["pull_request"]
        verify_note(pr.get("body") or "", pr["head"]["sha"])
        return 0
    findings = inspect(args.base)
    for f in findings:
        print(f)
    return int(bool(findings))


if __name__ == "__main__":
    raise SystemExit(main())
