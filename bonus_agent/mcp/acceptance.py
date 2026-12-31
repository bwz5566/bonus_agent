"""Local acceptance only. This module has no provider or model entry point.

Read the immutable verified snapshot and compare with a separately supplied
private baseline. Do not expose baselines or differences as an MCP tool.
"""

import argparse
from collections import Counter
from io import BytesIO
import json
from pathlib import Path
import re
from time import monotonic

from openpyxl import load_workbook
from bonus_core.calculator.tables import require
from ..calculation_session import Meter, strict_object
from .calculator import Snapshots, digest, encode
from .python_book import number, reconcile
from .python_client import decision_id
from .python_report import workbook, verify
from .python_review import POLICY, controls, plan
from .workpaper import load


def compare(actual, expected, personnel):
    """Compare complete key sets, exact decimal values and multiplicities, including zeros."""
    outcomes = []
    for data in (actual, expected):
        result = reconcile(data, personnel)
        controls(data, result)
        outcomes.append(result)

    def metric(left, right, identity):
        a = Counter(map(identity, left))
        b = Counter(map(identity, right))
        matched = sum((a & b).values())
        return dict(
            matched=matched,
            actual=len(left),
            expected=len(right),
            exact=a == b,
            rate=round(matched / max(len(left), len(right)), 6) if a or b else None,
        )

    stats = dict(
        amounts=metric(actual["projects"], expected["projects"], lambda p: (p["key"], number(p["amount"]))),
        shares=metric(
            actual.get("shares", []),
            expected.get("shares", []),
            lambda s: (s["key"], s["role"], s["name"], s.get("pending", False), number(s["amount"])),
        ),
        people=metric(
            outcomes[0]["people"],
            outcomes[1]["people"],
            lambda p: (p["name"], p["pending"], number(p["raw"]), number(p["amount"])),
        ),
    )
    stats["exact"] = (
        all(m["exact"] for m in stats.values())
        and all(outcomes[0].get(k) == outcomes[1].get(k) for k in ("total", "named", "pending", "residual"))
        and (
            actual.get("digits", 2) == expected.get("digits", 2)
            and actual.get("rounding") == expected.get("rounding")
        )
    )
    return stats


def inspect_case(work, baseline, *, replay=None):
    start = monotonic()
    chat = strict_object((work / "chat.json").read_text("utf8"))
    require(
        chat.get("engine") == "python"
        and chat.get("status") == "exported"
        and not chat.get("pending")
        and not chat.get("loopback_mcp"),
        "只支持已导出的本地独立案卷。",
    )
    usage = Meter.inspect(work / "usage.sqlite")
    require(usage["reserved"] == 0 and usage["used"] <= usage["limit"], "本案存在未结算用量或已超限。")
    verified = chat["verified"]
    artifact = chat["artifact"]
    rid = verified["result_id"]
    require(artifact["result_id"] == rid and re.fullmatch("[a-f0-9]{64}", rid), "导出版本不符。")
    roots = list((work / "server").rglob("results/" + rid))
    require(len(roots) == 1, "未找到唯一的本机核算快照。")
    store = Snapshots(work, "offline")
    store.root = roots[0].parents[1]
    require(store.root.resolve().is_relative_to(work.resolve()), "案卷快照目录异常。")
    snap = json.loads(store._load("results", rid))
    data = snap["python_report"]
    preview = json.loads(store._load("python_previews", snap["preview_id"]))
    nb = json.loads(store._load("notebooks", snap["notebook_id"]))
    require(
        data.get("excel")
        and preview["report"] == data
        and preview["decision_id"] == decision_id(chat)
        and preview["people_required"] == chat["allocation"]
        and preview["notebook_id"] == snap["notebook_id"] == chat["notebook_id"]
        and snap["preview_id"] == verified["preview_id"]
        and nb["revision"] == chat["inputs"]["revision"],
        "原件、答复版本或计算程序与导出不匹配。",
    )
    paper = load(store, nb["revision"])
    hashes = {
        info["name"]: store.source(paper["sources"][key])["sha256"] for key, info in paper["files"].items()
    }
    require(
        len(hashes) == len(paper["files"])
        and hashes == chat["inputs"]["hashes"] == baseline["inputs"]
        and baseline["decision_id"] == preview["decision_id"],
        "核对基准与本案原件或答复不同。",
    )
    totals = reconcile(data, chat["allocation"])
    require(
        encode(controls(data, totals)) == encode(snap["controls"])
        and snap["review_policy"] == POLICY
        and verified["passed"] == plan(bool(data.get("shares")))
        and [c["section"] for c in snap["checks"]] == verified["passed"]
        and {c["section"]: c["validation"] for c in snap["checks"]} == verified["validation"],
        "本案核对记录不完整。",
    )
    name = artifact["saved_attachment"]
    require(
        re.fullmatch(r"[a-zA-Z0-9_-]+\.xlsx", name) and not (work / name).is_symlink(),
        "不接受异常的附件路径。",
    )
    original = (work / name).read_bytes()
    require(digest(original) == artifact["sha256"], "原附件被替换或损坏。")
    binary = original if replay is None else replay.read_bytes()
    require(
        digest(binary) == digest(workbook(store, snap, rid)),
        "Excel 公式、缓存、字段或模板版本与当前导出不一致。",
    )
    verify(binary, totals, data, rid)
    book = load_workbook(BytesIO(binary), read_only=True, data_only=False)
    try:
        count = sum(c.data_type == "f" for sheet in book for row in sheet for c in row)
        require(count > 0, "报表中未找到公式。")
    finally:
        book.close()
    results = compare(data, baseline["report"], chat["allocation"])
    return dict(
        mode="local_reprojection" if replay else "original_export",
        version=rid,
        excel_sha256=digest(binary),
        formula_count=count,
        **results,
        original_usage=usage,
        offline_seconds=round(monotonic() - start, 3),
    )


def main():
    parser = argparse.ArgumentParser(description="只读比较本地私有基准，原案及底稿均不发给模型。")
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--expected", required=True, type=Path)
    parser.add_argument("--replay", type=Path, help="另行验证新版离线回放报表，保留原附件。")
    args = parser.parse_args()
    result = inspect_case(
        args.work, strict_object(args.expected.read_text("utf-8-sig")), replay=args.replay
    )
    print(json.dumps(result, ensure_ascii=False))
    if not result["exact"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
