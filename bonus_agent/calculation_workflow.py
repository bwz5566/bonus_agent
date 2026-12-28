"""Host-side workflow. Tools consume typed data, never prompts or reference answers."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import uuid
from functools import wraps
from pathlib import Path

from bonus_core.calculator.tables import read_tables

from . import calculation_author as author
from .calculation_attestation import independent, worksheet_summary
from .calculation_columns import check_layout, complete_columns, map_columns
from .calculation_distribution import run_distribution
from .calculation_dialog import Dialogue
from .calculation_director import apply_revision, direct, supervise, route_history
from .calculation_feedback import CONTRACT_VERSION, CheckedModel
from .calculation_grain import check_calculations, check_grain, harmonize
from .calculation_materials import import_sheets, inventory
from .calculation_obligations import check_outputs, check_references, grounded
from .calculation_planner import (
    BIND,
    binding_facts,
    data_bindings,
    packet,
    period_context,
    repair_binding,
)
from .calculation_run import (
    NeedEvidence,
    TrialFailure,
    fingerprint,
    page_all,
    require_answer,
    run_basis,
)


def digest(file):
    return hashlib.sha256(file.read_bytes()).hexdigest()


class Journal:
    """One local history per run. Only exact inputs can resume a completed step."""

    def __init__(self, root):
        self.revisions = {}
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o777 if os.name == "nt" else 0o700)

    def read(self, name):
        return json.loads((self.root / (name + ".json")).read_bytes())

    def has(self, name):
        return (self.root / (name + ".json")).is_file()

    def put(self, name, value):
        path = self.root / (name + ".json")
        tmp = path.with_suffix(".tmp-" + uuid.uuid4().hex)
        tmp.write_text(json.dumps(value, ensure_ascii=False, allow_nan=False, indent=1), encoding="utf8")
        os.replace(tmp, path)
        return value

    def capture(self, label, value):
        if self.has(label) and self.read(label) != value:
            self.put(label + "-previous-" + uuid.uuid4().hex, self.read(label))
        self.put(label, value)

    def checked(self, name, context):
        context = self.context(name, context)
        token = name + "-checkpoint"
        if self.has(token) and self.has(name):
            meta, result = self.read(token), self.read(name)
            if (meta.get("input") == fingerprint(context) and meta.get("output") == fingerprint(result)
                    and meta.get("contract") == self.contract(name)):
                return result
        raise NeedEvidence(f"「{name}」的输入、审核或校验版本已变化，请重新核对此步骤。")

    def context(self, name, context):
        edits = [v for k, v in self.revisions.items() if k == name or (k.endswith("-") and name.startswith(k))]
        return [context, edits] if edits else context

    @staticmethod
    def contract(name):
        return "source" if name in {"inventory", "sources", "measured"} else CONTRACT_VERSION

    async def step(self, name, context, func):
        context = self.context(name, context)
        tag = fingerprint(context)
        token = name + "-checkpoint"
        contract = self.contract(name)
        if self.has(token):
            meta = self.read(token)
            if meta.get("input") == tag and self.has(name):
                x = self.read(name)
                if meta.get("output") != fingerprint(x):
                    raise NeedEvidence(f"{name} 检查点内容变化，不能自动复用。")
                if meta.get("contract") == contract or (contract == "source" and "contract" not in meta):
                    return x
        value = await func()
        self.capture(name, value)
        self.put(token, dict(input=tag, output=fingerprint(value), contract=contract))
        return value


async def export(client, version, target):
    target = Path(target)
    buf = bytearray()
    offset = 0
    sha = None
    while offset is not None:
        page = await client.call("bonus_export", result_id=version, offset=offset)
        if sha and page.get("sha256") != sha:
            raise NeedEvidence("导出文件版本已变化。")
        sha = page["sha256"]
        data = base64.b64decode(page["content_base64"], validate=True)
        buf.extend(data)
        offset = page["next_offset"]
        if offset is not None and (offset != len(buf) or not data):
            raise NeedEvidence("导出文件分块不连续。")
    if not sha or sha != hashlib.sha256(buf).hexdigest():
        raise NeedEvidence("导出文件校验未通过。")
    tmp = target.with_suffix(".tmp-" + uuid.uuid4().hex)
    tmp.write_bytes(buf)
    os.replace(tmp, target)
    return sha


async def bind(model, inv, sources, save, *, files=()):
    info = packet(inv["scope"], inv)
    mission = getattr(model, "memory", {})
    info.update(goal=mission.get("purpose"), route=mission.get("route"),
                observed_periods=period_context(inv))
    for i in range(3):
        prompt = BIND + """
区分已发生的业务冲突与尚未验证的数据假设。对需要同组唯一、或同一行多个候选列只能有一个不同非空值的要求，
用 checks 交给本机程序逐行验证，不要仅因摘要未展示全部行就提出假设题。只有真实疑义或无法验证的必要条件才写 issues。
可选 checks 示例 [{"table":"表别名","group":["分组字段别名"],"values":["要检查的字段别名"],"reason":"若出现多个不同值对哪项计算有影响"}]。
group 填 ["$row"] 可逐行核对多个 values 列。可选 blank 和 nonzero 均填同表字段别名数组，分别限制全部为空、全部非零。
可选 equals 为字段别名到原始取值的映射，按字段类型精确筛选，例如限定期间。多期表查当期时必须限定范围。
仅在制度确实要求唯一且本次需要该检查时填写。超出这些检查能力的实质疑义请明确提出。
若疑问涉及原表数据是否存在，仍请给出完整取数草案，包括核查必需的键、人员、日期与筛选字段。
程序会用这份草案核查，不能按样例推断本批情况，不能因存在未决问题自行填入假设规则。"""
        b = require_answer(await model.request("bind", prompt, info, maximum=9000))
        save("bind-" + str(i), b)
        try:
            tables = data_bindings(b, sources)
            if b["primary"] not in tables or not isinstance(b["keys"], list):
                raise ValueError("需要给出主表和分组字段列表。")
        except (ValueError, KeyError, TypeError) as e:
            info.update(rejected=b, correct=str(e))
            continue
        err = binding_facts(inv, b)
        save("binding-observations", dict(defects=err, periods=info["observed_periods"]))
        if b.get("checks"):
            from .calculation_materials import inspect_checks
            try:
                reports = inspect_checks(files, inv, b)
            except NeedEvidence:
                raise
            except (KeyError, ValueError, ArithmeticError) as exc:
                raise NeedEvidence(f"无法完整核实取数条件：{exc}") from exc
            save("source-checks", reports)
            issues = []
            for report in reports:
                if not report["hits"]:
                    continue
                sample = "，".join(f"{v['location']}第{v['column']}列为「{v['value'][:60]}」"
                                   for v in report["examples"][0])
                issues.append(f"{report['test']['reason']}。共 {report['hits']} 组，例如{sample}。")
            if issues:
                raise NeedEvidence("原表实际存在多个不同值，请确认这些记录如何处理。\n" + "\n".join(issues))
        # Tools that rebuild their own physical column contract should not
        # repair a disposable sketch. The actual binding is checked in that tool.
        if err and mission.get("route") != "fixed":
            b = await repair_binding(model, inv, b, sources, err, save=save)
        return require_answer(b)
    raise TrialFailure([dict(problem=info["correct"])], {}, owners=("inputs",))


async def author_draft(model, inv, b, j):
    inputs = await j.step("inputs", b, lambda: author.primitives(model, inv, b))
    require_answer(inputs)
    checked = await j.step("relationships", [b, inputs], lambda: author.relationships(model, inv, b, inputs))
    require_answer(checked)
    checked = await j.step("scoped", [b, checked], lambda: check_grain(model, inv, b, checked, j.capture))
    sch = await j.step("ladders", b, lambda: author.ladders(model, inv, b))
    require_answer(sch)
    for i in range(3):
        x = await j.step(
            "compute-" + str(i),
            [b, checked, sch],
            lambda checked=checked: author.finish_metrics(model, inv, b, checked, sch),
        )
        if not x.get("missing") or i == 2:
            break
        checked = await j.step(
            "extended-" + str(i),
            [b, checked, x],
            lambda checked=checked, x=x: author.complete_inputs(model, inv, b, checked, x["missing"]),
        )
        require_answer(checked)
    amounts = copy.deepcopy(require_answer(x))
    if amounts.get("schedules") and amounts["schedules"] != sch["schedules"]:
        raise NeedEvidence("计算与制度分档不一致。")
    amounts["schedules"] = sch["schedules"]
    if any(
        checked["metrics"][k] != amounts["metrics"][k]
        for k in set(amounts["metrics"]) & set(checked["metrics"])
    ):
        raise NeedEvidence("派生指标覆盖了原始数据。")
    d = author.merge(checked, amounts)
    return await j.step("group_totals", [b, d], lambda: check_calculations(model, inv, b, d, j.capture))


def interactive_stage(stage):
    """Surface a remaining evidence gap even when the host does not use our CLI."""
    def decorate(func):
        @wraps(func)
        async def invoke(self, *args, **kwargs):
            try:
                return await func(self, *args, **kwargs)
            except NeedEvidence as exc:
                dialogue = self.model.dialogue
                if dialogue is not None and not dialogue.pending():
                    dialogue.ask(stage, str(exc), subject=[stage, str(exc)],
                                 details=dict(impact="当前步骤尚未通过核验。补充依据后须重新核对，不能直接放行。"))
                raise
        return invoke
    return decorate


class Workflow:
    """The caller owns credentials and explicit confirmations, not the model."""

    def __init__(self, client, model, folder, files, scope, *, decorative=()):
        self.client = client
        self.j = Journal(folder)
        self.model = CheckedModel(model, self.j)
        self.model.client = client
        self.files = [Path(f) for f in files]
        self.scope = copy.deepcopy(scope)
        self.decorative = sorted(decorative)

    def identify(self):
        j = self.j
        spec = dict(
            scope=self.scope, sha256={p.name: digest(p) for p in self.files}, decorative=self.decorative
        )
        if not spec["sha256"] or len(spec["sha256"]) != len(self.files):
            raise NeedEvidence("需要原件且文件名必须唯一。")
        if j.has("originals") and spec != j.read("originals"):
            raise NeedEvidence("答复、期间、图片分类或原件已改变，需要新建版本。")
        self.model.dialogue = Dialogue(j, spec, getattr(self.model.model, "on_tick", None))
        if hasattr(self.model.model, "interactive"):
            self.model.model.interactive = True
        return j.put("originals", spec)

    def verify_sources(self):
        spec = self.identify()
        if self.model.dialogue.pending():
            raise NeedEvidence("已补充口径。本版不能继续，请从更正后的材料重新核算。")
        return spec

    def index_documents(self, inv):
        from .calculation_director import evidence_index
        self.model.inventory = inv
        self.model.original_files = tuple(self.files)
        self.model.documents = evidence_index(dict(documents=inv["documents"], sheets={}, scope={}))

    async def prepare(self, *, inputs_only=False):
        j = self.j
        spec = self.verify_sources()

        async def scan():
            return dict(scope=self.scope, **inventory(self.files, decorative=self.decorative))

        inv = await j.step("inventory", spec, scan)
        if not j.has("complete_inventory") and any(
            len(c) == 65 for sh in inv["sheets"].values() for row in sh.get("rows", []) for c in row
        ):
            inv = await scan()
            j.capture("inventory", inv)
            j.put("inventory-checkpoint", dict(input=fingerprint(spec), output=fingerprint(inv), contract="source"))
            j.put("complete_inventory", True)
        src = await j.step("sources", spec, lambda: import_sheets(self.client, self.files, inv))
        self.verify_sources()
        self.index_documents(inv)
        from .calculation_sources import layout_source
        from .calculation_row_rules import grids, line_pairs, row_inputs

        paths = []
        if layout_source(inv):
            paths.append("fixed")
        if grids(inv):
            paths.append("rows")
        paths.append("general")
        paths = [route for route in paths if route not in self.model.departed]
        if not paths:
            raise NeedEvidence("已核对所有可用的核算方式，请补充未能覆盖的规则。")
        self.model.memory = await j.step("mission", spec, lambda: direct(self.model, j, inv, None, paths))
        route = self.model.memory["route"]
        if route not in paths:
            raise NeedEvidence("当前数据粒度与核算计划不一致，请核对主表。")
        raw = await j.step("binding", [spec, src, self.model.memory],
                           lambda: bind(self.model, inv, src, j.capture, files=self.files))
        if route == "fixed":
            from .calculation_project import project_program

            b, d = await project_program(self.model, inv, raw, j)
            return inv, src, b, d
        b = await j.step(
            "tables", [raw, inv, "physical-markers"], lambda: harmonize(self.model, inv, raw, j.capture)
        )
        b.pop("locked", None)
        if route == "rows":
            if b["keys"] != ["$row"]:
                raise TrialFailure([dict(problem="逐笔费率工具需要每行核算，当前绑定已按组取数。")],
                                   dict(keys=b["keys"]), owners=("inputs", "plan"))

            async def rows():
                pairs = line_pairs(self.files, inv, b)
                j.put("pair_candidates", pairs)
                return await row_inputs(self.model, inv, b, pairs, j.capture)

            data = await j.step("line_sources", [b, inv], rows)
            b = data["binding"]
            b.pop("locked", None)
            if inputs_only:
                return inv, src, b, data["inputs"]
            from .calculation_tariffs import price_rows

            d = await j.step(
                "draft", [data, inv, "checked-labels-v1"],
                lambda: price_rows(self.model, inv, data, j, files=self.files),
            )
            return inv, src, b, d
        d = await j.step("draft", [b, "group_scope", inv], lambda: author_draft(self.model, inv, b, j))
        if b["tables"][b["primary"]].get("parts"):
            from .calculation_grain import audit_relations

            d = await j.step("resolved", [d, b], lambda: audit_relations(self.model, inv, b, d, j.capture))
            from .calculation_domains import bind_dimensions, domain_info

            async def measure():
                return domain_info(self.files, inv, b)

            profile = await j.step("measured", [b, inv], measure)
            d = await j.step(
                "linked",
                [b, d, profile, "dimensions"],
                lambda: bind_dimensions(self.model, inv, b, d, profile, j.capture),
            )
        return inv, src, b, d

    @interactive_stage("核算依据核对")
    async def calculate(self):
        from .calculation_semantics import recover_examples, recover_group_check
        await recover_examples(self)
        await recover_group_check(self)
        return await supervise(self)

    async def _calculate(self):
        j = self.j
        inv, src, b, d = await self.prepare()
        m = self.model
        if m.memory["route"] == "general" and b["keys"] == ["$row"]:
            from .calculation_semantics import ordinary_checks
            d = await ordinary_checks(m, j, inv, b, d)

        async def compute(name, b, d):
            stage = Journal(j.root / name)

            async def execute():
                rec, plan, b2, d2 = await run_basis(
                    self.client,
                    m,
                    inv,
                    b,
                    src,
                    d,
                    stage.capture,
                    protected=m.memory["route"] == "rows" or b.get("locked", False),
                    supervised=True,
                )
                rows = await page_all(self.client, rec["result_id"], "objects")
                stage.put("objects", rows)
                stage.put("excluded", await page_all(self.client, rec["result_id"], "excluded"))
                return dict(receipt=rec, plan=plan, bindings=b2, draft=d2, objects=rows)

            return await j.step(name + "-snapshot", [b, d, src], execute)

        if b.get("locked"):
            final = await compute("basis", b, d)
            return await self._publish(final)
        pre = await compute("preflight", b, d)
        b = pre["bindings"]
        d = pre["draft"]
        rows = pre["objects"]

        async def inspect():
            raw = {}
            for file in self.files:
                for code, table in inv["sheets"].items():
                    if file.name == table["name"]:
                        raw[src[code]["source_id"]] = read_tables(file.name, file.read_bytes())
                        break
            return await grounded(m, inv, b, d, pre["plan"], rows, raw, j.capture)

        if m.memory["route"] != "rows":
            d = await j.step("grounded", pre["receipt"], inspect)
            d = await j.step("endpoints", [b, d], lambda: check_outputs(m, inv, b, d, rows, j.capture))
        d = await j.step("completed", [b, d], lambda: complete_columns(m, inv, b, d, j.capture))

        async def layout():
            await map_columns(m, inv, b, d, j.capture)
            if not j.has("layout"):
                return d
            return await check_layout(m, inv, b, d, j.read("layout"), j.capture)

        d = await j.step("projected", [b, d], layout)
        d, changes = check_references(d, b, rows, inv)
        j.put("projection-edits", changes)
        t = Journal(j.root / "basis")
        if b == pre["bindings"] and d == pre["draft"]:
            final = pre
            provisional = Journal(j.root / "preflight")
            for label in ("basis", "current", "plan", "objects", "excluded"):
                t.capture(label, provisional.read(label))
        else:
            final = await compute("basis", b, d)
        return await self._publish(final)

    async def _publish(self, final):
        from .calculation_semantics import verify_final_checks, Mismatch, reconcile_objects
        j = self.j
        t = Journal(j.root / "basis")
        spec = self.verify_sources()
        rec = final["receipt"]
        identity = reconcile_objects(rec, final["draft"], final["objects"])
        tests = {}
        check_rows = self.model.memory["route"] == "rows" or (
            self.model.memory["route"] == "general" and final["bindings"]["keys"] == ["$row"]
        )
        if j.has("semantic-checks") and not check_rows:
            raise NeedEvidence("本版已有逐行算例，不允许通过更换粒度跳过算例核验。")
        if check_rows:
            tests = j.read("semantic-checks")
            checkpoint = j.read("semantic-checks-checkpoint")
            if checkpoint["output"] != fingerprint(tests) or checkpoint["contract"] != CONTRACT_VERSION:
                raise NeedEvidence("算例版本发生变化，未发布结果。")
            errors = verify_final_checks(tests, final["draft"], final["objects"])
            j.capture("example-audit", dict(result=rec["result_id"], count=len(tests["examples"]), errors=errors))
            if errors:
                metrics = final["draft"]["metrics"]
                local = {e["metric"]: metrics.get(e["metric"]) for e in errors}
                raise Mismatch(errors, local)
        fact = dict(route=self.model.memory["route"], result=rec["result_id"], identity=identity,
                    tests=fingerprint(tests), revisions=len(route_history(j, spec)))
        if fact["route"] == "fixed":
            from .calculation_conditions import audit_records
            from .calculation_project import parameters
            policy = parameters(j.read("inventory"))
            audit = audit_records(final["draft"], policy["exceptions"], final["objects"])
            audit.update(result=rec["result_id"], rules=policy["exceptions"])
            j.capture("classification-audit", audit)
            fact["classification"] = fingerprint(audit)
        j.capture("release-check", fact)
        j.put("release-check-checkpoint", dict(contract=CONTRACT_VERSION,
              input=fingerprint([spec, rec, t.read("current"), self.model.memory]), output=fingerprint(fact)))
        sha = await export(self.client, rec["result_id"], t.root / "preview.xlsx")
        t.capture("export", dict(result_id=rec["result_id"], sha256=sha))
        return dict(receipt=rec, preview=sha)

    def recall(self):
        spec = self.verify_sources()
        apply_revision(self.model, self.j, route_history(self.j, spec))
        self.model.memory = self.j.checked("mission", spec)
        self.model.documents = {}
        if "evidence_hash" in self.model.memory:
            from .calculation_director import evidence_index
            inv = self.j.checked("inventory", spec)
            if self.model.memory["evidence_hash"] != fingerprint(evidence_index(inv)):
                raise NeedEvidence("计划中的规则原文与本次材料不一致，请重新核对取数依据。")
            self.index_documents(inv)
        t = Journal(self.j.root / "basis")
        rec = t.read("basis")
        gate = self.j.checked("release-check", [spec, rec, t.read("current"), self.model.memory])
        if self.model.memory["route"] == "fixed" and (
            not self.j.has("classification-audit")
            or gate.get("classification") != fingerprint(self.j.read("classification-audit"))
        ):
            raise NeedEvidence("归类核对记录缺失或变化，需重新核对本版项目。")
        checks = self.j.read("semantic-checks") if gate["tests"] != fingerprint({}) else {}
        if (gate["result"] != rec["result_id"] or gate["tests"] != fingerprint(checks) or
                gate["revisions"] != len(route_history(self.j, spec))):
            raise NeedEvidence("算例校验和本次总额版本不一致。")

    @staticmethod
    def report_evidence(t, rec, objects, digits, plan=None):
        target = t.root / ("preview.xlsx" if rec["stage"] == "basis" else "result.xlsx")
        if not t.has("export") or not target.exists():
            raise NeedEvidence("缺少本版报表或导出回执，请从当前计算快照重新导出。")
        content = target.read_bytes()
        if t.read("export") != dict(result_id=rec["result_id"], sha256=hashlib.sha256(content).hexdigest()):
            raise NeedEvidence("报表文件与本版导出回执不一致，请重新导出。")
        proof = worksheet_summary(content, rec, objects, digits, plan)
        t.capture("worksheet", proof)
        return proof

    @interactive_stage("独立复核")
    async def review(self, *, allocation=False):
        self.recall()
        p = Journal(self.j.root / "basis")
        t = Journal(p.root / "personnel") if allocation else p
        state = p.read("current")
        rec = t.read("distribution" if allocation else "basis")
        objects = p.read("objects")
        plan = p.read("plan")
        extra = dict(worksheet=self.report_evidence(t, rec, objects, plan["digits"], plan))
        if allocation:
            extra.update(allocation=t.read("roster"), people=t.read("people"), records=t.read("records"))
        active = await self.client.call("bonus_read", result_id=rec["result_id"])
        if active["result_id"] != rec["result_id"] or active["total"] != rec["total"]:
            raise NeedEvidence("复核对象版本已变化。")

        async def evaluate():
            label = "independent-" + rec["stage"] + "-0"
            previous = t.read(label) if t.has(label) else {}
            concerns = (previous.get("issues") if previous.get("version") == rec["result_id"][:16]
                        and previous.get("verdict") == "revise" else None)
            return await independent(
                self.model,
                self.j.read("inventory"),
                state["bindings"],
                state["draft"],
                rec,
                objects,
                t.capture,
                earlier_issues=concerns,
                **extra,
            )

        return await t.step("verified", [rec, state, extra], evaluate)

    @interactive_stage("人员分配")
    async def allocate(self, approved_id):
        self.recall()
        p = Journal(self.j.root / "basis")
        t = Journal(p.root / "personnel")
        rec = p.read("basis")
        state = p.read("current")
        plan = p.read("plan")
        proof = self.report_evidence(p, rec, p.read("objects"), plan["digits"], plan)
        verified = p.checked("verified", [rec, state, dict(worksheet=proof)])
        if (
            not approved_id
            or approved_id != rec["result_id"]
            or verified.get("result_id") != approved_id
            or verified.get("status") != "agent_reviewed"
            or verified.get("workbook_sha256") != proof["sha256"]
        ):
            raise NeedEvidence("确认版本必须与已复核的总额一致。")

        async def submit():
            result, roster, plan = await run_distribution(
                self.client,
                self.model,
                self.j.read("inventory"),
                state["bindings"],
                self.j.read("sources"),
                state["draft"],
                approved_id,
                p.read("objects"),
                t.capture,
            )
            t.put("roster", roster)
            return result

        result = await t.step("submitted", [approved_id, state, "physical-dimensions-v2"], submit)
        for view in ("people", "records"):
            t.put(view, await page_all(self.client, result["result_id"], view))
        sha = await export(self.client, result["result_id"], t.root / "result.xlsx")
        t.capture("export", dict(result_id=result["result_id"], sha256=sha))
        return dict(receipt=result, workbook=sha)
