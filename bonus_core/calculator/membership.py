"""Read-only witnesses for a plan's actual row selection. No metric evaluation or approval."""
from __future__ import annotations

import hashlib
import json
from decimal import localcontext

from .program import compile_plan
from .tables import require

PROTOCOL = "population/1"


def signature(value):
    data = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      default=str, allow_nan=False).encode()
    return hashlib.sha256(data).hexdigest()


def group_id(key):
    return json.dumps(list(key), ensure_ascii=False, default=str, separators=(",", ":"))


class Selection:
    """Capture the same prepared records used by basis(), preserving physical duplicates."""

    def __init__(self, plan, fetch):
        program = compile_plan(plan, fetch)
        with localcontext() as ctx:
            ctx.prec = 40
            groups, excluded = program.prepare_population()
        self.program = program
        self.excluded = excluded
        self.groups = {group_id(k): [x.source for x in rr] for k, rr in groups.items()}
        require(len(self.groups) == len(groups), "存在不同分组共用一个序列化标识，无法核实对象。")
        self.members = {id(r): gid for k, rr in groups.items() for gid in [group_id(k)] for r in rr}
        require(len(self.members) == len(program._population_rows)
                and len(self.members) + len(excluded) == len(program.sales.rows),
                "入选、分组和排除行未完整覆盖主表。")
        h = hashlib.sha256()
        for row in program.sales.rows:
            # Each record contributes exactly one fixed-length digest, also for duplicate values.
            h.update(signature([row.source, row.values, self.members.get(id(row))]).encode())
        self.proof = dict(protocol=PROTOCOL, plan_digest=signature(plan), status="observed", reviewed=False,
                          result_id=None, input_rows=len(program.sales.rows), included=len(self.members),
                          excluded=len(excluded), groups=len(groups), membership=h.hexdigest(),
                          effective=signature(program.population))

    def check_saved(self, basis):
        require(self.groups == {k:v["sources"] for k,v in basis["projects"].items()}
                and self.excluded == basis["checks"]["excluded"]
                and self.proof["included"] == basis["checks"]["population_rows"]
                and self.proof["groups"] == basis["checks"]["projects"],
                "复算入选范围与已保存项目或排除明细不一致。")
