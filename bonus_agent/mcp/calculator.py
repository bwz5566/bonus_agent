"""Content-addressed calculation snapshots. No jobs, approval state or model routing."""

import base64
import hashlib
import json
import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile

from bonus_core.calculator.program import compute, distribute
from bonus_core.calculator.tables import column_spec, read_tables, require, source_columns


def wire(x):
    if isinstance(x, date):
        return x.isoformat()
    if isinstance(x, Decimal):
        return format(x, "f")
    raise TypeError("无法表达该数据类型。")


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, default=wire, separators=(",", ":")).encode()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def page(rows, offset, limit):
    require(
        type(offset) is int and offset >= 0 and type(limit) is int and 1 <= limit <= 100,
        "offset 从 0 开始，每次读取 1 至 100 项。",
    )
    data = rows[offset : offset + limit]
    while len(data) > 1 and len(encode(data)) > 49000:
        data = data[: len(data) // 2]
    end = offset + len(data)
    return {"items": data, "count": len(rows), "next_offset": end if end < len(rows) else None}


class Snapshots:
    """The caller supplies only hashes. Private paths are selected by the server."""

    def __init__(self, root, account):
        self.root = Path(root) / "calculator" / digest(account.encode())
        self._paged = None
        self.last_trial = None

    def _save(self, kind, data):
        key = digest(data)
        path = self.root / kind / key
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not path.exists():
            with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
                tmp = Path(stream.name)
                stream.write(data)
            try:
                os.replace(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
        require(digest(path.read_bytes()) == key, "存储摘要不一致，请检查文件。")
        return key

    def _load(self, kind, key):
        require(isinstance(key, str) and re.fullmatch("[a-f0-9]{64}", key), "请传入完整的 64 位摘要。")
        path = self.root / kind / key
        require(not path.is_symlink() and path.is_file(), "当前账号找不到该版本，请核对编号。")
        data = path.read_bytes()
        require(digest(data) == key, "文件摘要不一致，已拒绝使用该版本。")
        return data

    def import_bytes(self, name, raw):
        if Path(name).suffix.lower() in (".docx",".pptx",".txt",".md"):
            from .workpaper import document
            source = document(name,raw)
        else:
            source = read_tables(name, raw)
        source["sha256"] = digest(raw)
        key = self._save("tables", encode(source))
        return dict(
            source_id=key,
            sha256=source["sha256"],
            name=name,
            sheets={sheet: len(rows) for sheet, rows in source["sheets"].items()},
            **(dict(blocks=len(source["blocks"]), images=source["images"]) if "blocks" in source else {}),
        )

    def upload(self, name, content_base64, part=None):
        raw = base64.b64decode(content_base64, validate=True)
        if part is not None:
            from .incoming import receive
            return receive(self, name, raw, part)
        return self.import_bytes(name, raw)

    def source(self, key):
        return json.loads(self._load("tables", key))

    def inspect(self, source_id, sheet, offset, limit, columns, group_by):
        source = self.source(source_id)
        table = source["sheets"].get(sheet)
        require(table is not None, "请指定实际工作表名。")
        require(not (columns and group_by), "请分别使用 columns 选列或 group_by 分组。")
        cols = columns or group_by or []
        require(
            len(cols) == len(set(cols))
            and len(cols) <= 60
            and all(type(i) is int and 1 <= i <= 16384 for i in cols),
            "列号从 1 开始，不能重复。",
        )
        width = max(map(len, table), default=0)
        require(all(i <= width for i in cols), "指定列超出实际表宽。")

        def values(row):
            return [row[i - 1] if i <= len(row) else None for i in cols] if cols else row

        if group_by:
            groups = {}
            for i, row in enumerate(table, 1):
                items = values(row)
                group = groups.setdefault(encode(items), dict(values=items, count=0, examples=[]))
                group["count"] += 1
                if len(group["examples"]) < 5:
                    group["examples"].append(i)
            p = page(list(groups.values()), offset, limit)
        else:
            p = page(table, offset, limit)
            p["items"] = [dict(row=i, values=values(row)) for i, row in enumerate(p["items"], offset + 1)]
        return dict(source_id=source_id, sheet=sheet, columns=cols, source_rows=len(table), **p)

    def _inputs(self):
        cache = {}

        def fetch(sid, view=None):
            if view is not None:
                from .evidence import ready
                state, root = self._plan_pair(sid)
                ready(root)
                if view == "objects":
                    return (
                        {"key." + k: v for k, v in row["key_values"].items()}
                        | {"metric." + k: v for k, v in row["metrics"].items()}
                        | {k: row[k] for k in ("total", "payable", "alloc", "round_delta")}
                        for row in root["basis"]["projects"].values()
                    )
                require(
                    "settlement" in state and view in ("people", "records"),
                    "计算结果只能引用 objects，分配结果另可引用 people 或 records。",
                )
                return state["settlement"]["people" if view == "people" else "rows"]
            if sid not in cache:
                cache[sid] = self.source(sid)
            return cache[sid]

        return fetch

    def _snapshot(self, result_id):
        return json.loads(self._load("results", result_id))

    def _record(self, snapshot):
        key = self._save("results", encode(snapshot))
        return dict(snapshot["summary"], result_id=key)

    def calculate(self, plan, resolutions=None, *, paper=None):
        from .evidence import inspect_relations

        program, basis = compute(plan, self._inputs())
        checks = basis["checks"]
        summary = dict(
            status="calculated",
            stage="basis",
            reviewed=False,
            period=plan["period"],
            effective_population=program.population,
            total=format(basis["totals"]["可分配"], f".{plan['digits']}f"),
            totals=basis["totals"],
            sums=basis["sums"],
            checks={**checks, "excluded": len(checks["excluded"])},
        )
        extra = {"scope_checked": True}
        if paper is not None:
            extra["aliases"] = {k: v[0] for k, v in paper["draft"]["metrics"].items()}
        review = inspect_relations(self, program, basis, plan, paper, resolutions=resolutions)
        if review:
            summary["review"] = review
        return self._record(
            dict(
                summary=summary,
                plan=plan,
                basis=basis,
                dependencies={k: sorted(v) for k, v in program.deps.items()},
                **extra,
            )
        )

    def _replay_basis(self, state):
        """Recover original scalar types lost when Decimal is serialized as text."""
        fetch = self._inputs()
        program, basis = compute(state["plan"], fetch)
        require(
            json.loads(encode(basis)) == state["basis"],
            "本版计算与已保存的原始结果不同。请交给 Agent 核对版本。",
        )
        return program, basis, fetch

    def allocate(self, basis_id, allocation):
        from .evidence import ready, resolve_allocation
        state = self._snapshot(basis_id)
        require(state["summary"]["stage"] == "basis", "请使用 bonus_calculate 的原始总额编号。")
        ready(state)
        allocation = resolve_allocation(state, allocation)
        program, basis, fetch = self._replay_basis(state)
        settlement = distribute(program, basis, allocation, fetch)
        rounding = settlement["rounding"]
        if rounding["when"] != "none":
            for person in settlement["people"]:
                person["amount"] = format(person["amount"], f".{rounding['digits']}f")
        summary = dict(
            state["summary"],
            stage="allocation",
            basis_id=basis_id,
            distribution={k: settlement[k] for k in ("allocated", "pending", "residual", "checks", "rounding")},
        )
        return self._record(dict(summary=summary, allocation=allocation, settlement=settlement))

    def _pair(self, result_id):
        obj = self._snapshot(result_id)
        return obj, (self._snapshot(obj["summary"]["basis_id"]) if "allocation" in obj else obj)

    def _plan_pair(self, result_id):
        state, root = self._pair(result_id)
        require("python_report" not in root,
                "该编号是 Python 核算结果，不能套用表达式方案。用 bonus_read 查明细或公式，用 bonus_python 从原件复算。")
        return state, root

    def _bindings(self, root, state):
        """Expose selected file columns only. Read from the same immutable inputs as compute."""
        fetch = self._inputs()
        for stage, plan in (("basis", root["plan"]), ("allocation", state.get("allocation", {}))):
            for name, spec in plan.get("tables", {}).items():
                for i, part in enumerate(spec.get("parts", [spec]), 1):
                    if "source_id" not in part:
                        continue
                    source = fetch(part["source_id"])
                    sheet = part["sheet"]
                    rows = source["sheets"][sheet]
                    fields = {k: column_spec(f) for k, f in part["fields"].items()}
                    start, end, positions = source_columns(name, part, fields, rows)
                    header = part.get("header", 1)
                    titles = rows[header - 1] if header else []
                    for field, index in positions.items():
                        yield dict(
                            stage=stage, table=name, part=i, source_id=part["source_id"], file=source["name"],
                            sheet=sheet, header_row=header, start=start, end=end, field=field,
                            column=index + 1, title=titles[index] if index < len(titles) else None,
                            kind=fields[field]["kind"], unit=fields[field].get("unit", "raw"),
                        )

    def read(self, result_id, view, offset, limit):
        from copy import deepcopy

        cached = self._paged
        if cached and cached[:2] == (result_id, view):
            # Recheck both content addresses on every access, including cache hits.
            # Keep only the last projection, never the much larger query evidence.
            for version in cached[2]:
                self._load("results", version)
            return dict(
                result_id=result_id, view=view, reviewed=False, **deepcopy(page(cached[3], offset, limit))
            )
        state, root = self._pair(result_id)
        if "python_report" in state:
            from .python_report import read_report
            return read_report(state, result_id, view, offset, limit)
        if view == "summary":
            return dict(state["summary"], result_id=result_id)
        if view == "bindings":
            # Do not reuse a cached projection if an original file has disappeared.
            return dict(result_id=result_id, view=view, reviewed=False,
                        **page(list(self._bindings(root, state)), offset, limit))
        basis = root["basis"]
        if view == "objects":
            rows = [
                {
                    k: r[k]
                    for k in (
                        "key",
                        "key_values",
                        "metrics",
                        "total",
                        "alloc",
                        "payable",
                        "destinations",
                        "round_delta",
                    )
                }
                for r in basis["projects"].values()
            ]
            for item, project in zip(rows, basis["projects"].values()):
                if len(project.get("sources", ())) == 1:
                    item["source"] = project["sources"][0]
        elif view == "excluded":
            rows = basis["checks"]["excluded"]
        elif view == "formulas":
            rows = [
                dict(
                    metric=k,
                    expression=v,
                    dependencies=root["dependencies"][k],
                    evidence=root["plan"].get("evidence", {}).get(k, []),
                )
                for k, v in root["plan"]["metrics"].items()
            ]
        elif view == "plan":
            raw = encode({"plan": root["plan"], "allocation": state.get("allocation")}).decode()
            rows = [raw[i : i + 8000] for i in range(0, len(raw), 8000)]
        else:
            require(
                "settlement" in state and view in ("people", "records", "rates"),
                "请先完成分配，再用本版分配编号查询人员或角色明细。",
            )
            rows = state["settlement"][
                {"people": "people", "records": "rows", "rates": "parameter_evidence"}[view]
            ]
        if view in ("objects", "excluded", "records", "people"):
            ids = (result_id,) if state is root else (result_id, state["summary"]["basis_id"])
            self._paged = (result_id, view, ids, rows)
        return dict(result_id=result_id, view=view, reviewed=False, **deepcopy(page(rows, offset, limit)))

    def trace(self, result_id, key, metric, offset, limit):
        from .evidence import resolve_name
        _, root = self._plan_pair(result_id)
        metric = resolve_name(root, metric)
        basis = root["basis"]
        row = basis["projects"].get(key)
        require(row is not None and metric in row["metrics"], "请使用 objects 页的完整 key 和指标名。")
        visited = set()
        sources = []

        def visit(mid):
            if mid in visited:
                return
            visited.add(mid)
            sources.append(
                {
                    "metric": mid,
                    "value": row["metrics"][mid],
                    "expr": root["plan"]["metrics"][mid],
                    "evidence": root["plan"].get("evidence", {}).get(mid, []),
                }
            )
            for entry in row["traces"][mid]:
                if entry["kind"] == "query_ref":
                    query = basis["trace_pool"][entry["id"]]
                    sources.append({k: query[k] for k in ("dataset", "aggregate", "selected", "result")})
                    sources.extend(query["items"])
                else:
                    sources.append(entry)
            for dep in root["dependencies"][mid]:
                visit(dep)

        visit(metric)
        return dict(
            result_id=result_id,
            key=key,
            metric=metric,
            value=row["metrics"][metric],
            reviewed=False,
            **page(sources, offset, limit),
        )

    def workbook(self, result_id):
        from .evidence import ready
        from bonus_agent.infra.atomic import write_text
        from bonus_core.calculator.report import workbook

        require(isinstance(result_id, str) and re.fullmatch("[a-f0-9]{64}", result_id), "需要有效的计算编号。")
        state, root = self._pair(result_id)
        if "python_report" in state:
            from .python_report import workbook as python_workbook
            pointer = self.root / "export-v8" / result_id
            if pointer.is_file():
                sha = pointer.read_text("ascii")
                return sha, self._load("reports", sha)
            data = python_workbook(self, state, result_id)
            sha = self._save("reports", data)
            write_text(pointer, sha)
            return sha, data
        ready(root)
        pointer = self.root / "export-v7" / result_id
        if pointer.is_file():
            sha = pointer.read_text("ascii")
            return sha, self._load("reports", sha)
        program, basis, fetch = self._replay_basis(root)
        if "settlement" in state:
            actual = distribute(program,basis,state["allocation"],fetch)
            rule = actual["rounding"]
            if rule["when"] != "none":
                for person in actual["people"]:
                    person["amount"] = format(person["amount"], f".{rule['digits']}f")
            require(json.loads(encode(actual))==state["settlement"],"分配复算与已存版本不同，未导出。")
        data = workbook(result_id, root, state, typed_projects=basis["projects"])
        from .delivery import verify_workbook
        verify_workbook(data, result_id, root, state)
        sha = self._save("reports", data)
        write_text(pointer, sha)
        return sha, data

    def download(self, result_id, sha256):
        require(isinstance(result_id, str) and re.fullmatch("[a-f0-9]{64}", result_id), "需要有效的计算编号。")
        pointers = [self.root / f"export-v{rev}" / result_id for rev in range(8, 0, -1)]
        require(any(p.is_file() and p.read_text("ascii") == sha256 for p in pointers), "文件与计算编号不匹配。")
        return self._load("reports", sha256)

    def export(self, result_id, offset, origin=None):
        sha, data = self.workbook(result_id)
        out = dict(
            result_id=result_id, reviewed=False, sha256=sha, bytes=len(data), name="bonus-calculation.xlsx"
        )
        if origin is not None:
            out["download_path"] = f"/calculations/{result_id}/{sha}.xlsx"
            if origin:
                from bonus_agent.web_links import public_origin
                out["download_link"] = out["download_url"] = public_origin(origin) + out["download_path"]
            elif offset is None:
                out["download_hint"] = ("奖金网页未配置 BONUS_PUBLIC_WEB_URL。请从 offset=0 开始分页取文件，"
                                        "核对 sha256 后作为聊天附件交付。请勿把 download_path 当作聊天链接。")
        if offset is not None:
            require(0 <= offset < len(data), "文件偏移量越界。")
            chunk = data[offset : offset + 36000]
            out["content_base64"] = base64.b64encode(chunk).decode()
            out["next_offset"] = offset + len(chunk) if offset + len(chunk) < len(data) else None
        return out
