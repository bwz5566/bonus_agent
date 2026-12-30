"""Reproducible, revision-scoped views of original materials, independent of chat history."""

import json
from ..calculation_session import SessionStop

# Character budgets for the standing reference, never a limit on the originals in Python.
DOCUMENT = 15000
TABLE = 10500


def _show(value):
    if isinstance(value, dict) and "excel_ratio" in value:
        value = value["excel_ratio"]
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _clip(text, limit):
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 12)] + "…[原文未完]"


def _sheet(items, count):
    rows = [i["values"] for i in items]
    if not rows:
        return ""
    # Small narrow sheets often contain an entire dictionary or reference schedule.
    if len(rows) == count and max(map(len, rows)) <= 6:
        whole = "\n".join(f"{i} {_show([_display(v) for v in row])}" for i, row in enumerate(rows))
        if len(whole) <= 1800:
            return "全部行(下标从0起)\n" + whole
    header = "行0列下标 " + " ".join(f"{j}={_clip(_show(v), 64)}" for j, v in enumerate(rows[0]))
    sample = ""
    if len(rows) > 1:
        sample = "\n行1样本 " + _clip(_show([_display(v) for v in rows[1]]), 520)
    return _clip(header, 2600) + sample


def _display(v):
    return v["excel_ratio"] if isinstance(v, dict) and "excel_ratio" in v else v


def _pack(cards, budget):
    # Allocate to short sources first so a long annex cannot hide all the others.
    slots = {}
    for i, (label, text) in enumerate(sorted(cards, key=lambda p: len(p[1]))):
        available = budget // (len(cards) - i)
        if available < 24:
            continue
        shown = _clip(text, available)
        slots[label] = shown
        budget -= len(shown)
    return {k: slots[k] for k, _ in cards if k in slots}


async def collect(client, inputs):
    """Read the catalogue once through the same authorized source API as the notebook."""
    revision = inputs["revision"]
    docs, tabs = [], []
    for sid, f in inputs["files"].items():

        async def fetch(view, sheet, offset, limit):
            data = await client.call(
                "bonus_source",
                revision=revision,
                source=sid,
                view=view,
                sheet=sheet,
                offset=offset,
                limit=limit,
            )
            if (
                data.get("source") != sid
                or data.get("name") != f["name"]
                or data.get("sha256") != inputs["hashes"][f["name"]]
                or data.get("sheet") != sheet
                or not isinstance(data.get("items"), list)
            ):
                raise SessionStop(f"{sid} 原件索引与本案不符，尚未请求模型。")
            return data

        if f.get("blocks"):
            total = f["blocks"]
            lines = []
            offset = size = 0
            while offset < total and size < DOCUMENT:
                page = await fetch("text", None, offset, 100)
                if page.get("count") != total or not page["items"]:
                    raise SessionStop(f"{sid} 文档索引不完整。")
                for loc, kind, body in page["items"]:
                    if body:
                        text = body if isinstance(body, str) else _show(body)
                        line = f"[{offset} {loc}] {text}"
                        lines.append(line)
                        size += len(line) + 1
                    offset += 1
            if offset < total:
                lines.append(f"…[后续请按 docs 下标 {offset} 起查原件]")
            docs.append((sid, "\n".join(lines)))
        for sheet, count in f["sheets"].items():
            if count:
                data = await fetch("rows", sheet, 0, count if count <= 30 else 2)
                if data.get("count") != count:
                    raise SessionStop(f"{sid} 工作表行数不符。")
                tabs.append((f"{sid} / {sheet}", _sheet(data["items"], count)))
    return dict(revision=revision, documents=_pack(docs, DOCUMENT), tables=_pack(tabs, TABLE))


def reference(state, compact):
    pack = state.get("reference")
    if not pack:
        return {}
    if pack["revision"] != state["inputs"]["revision"]:
        raise SessionStop("原件版本变化，不能向模型传入旧证据。")
    if not compact:
        return {"documents": pack["documents"], "tables": pack["tables"]}
    return {
        "documents": _pack(list(pack["documents"].items()), 5200),
        "tables": _pack(list(pack["tables"].items()), 3200),
    }
