"""Host-side workflow. Tools consume typed data, never prompts or reference answers."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import tempfile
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


def journal_path(root):
    """Keep the same physical directory, including on Windows with long nested keys."""
    path = Path(root)
    if os.name != "nt":
        return path
    absolute = os.path.abspath(path)
    if absolute.startswith(("\\\\?\\", "\\\\.\\")):
        return Path(absolute)
    if absolute.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + absolute[2:])
    return Path("\\\\?\\" + absolute)


def store_bytes(path, raw):
    """Publish only complete bytes. A temporary name must not copy the business key."""
    path = Path(path)
    fd, name = tempfile.mkstemp(prefix=".b-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise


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
        raw = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=1).encode("utf8")
        store_bytes(path, raw)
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
    from .calculation_run import TechnicalStop
    target = Path(target)
    buf = bytearray()
    offset = 0
    sha = None
    size = None
    while offset is not None:
        page = await client.call("bonus_export", result_id=version, offset=offset)
        if (not isinstance(page,dict) or page.get("result_id") != version
                or type(page.get("bytes")) is not int or page["bytes"] <= 0
                or not isinstance(page.get("sha256"), str) or "next_offset" not in page
                or not isinstance(page.get("content_base64"), str)):
            raise TechnicalStop("导出凭证不完整或不属于本版结果，原报表未改动。")
        if size is not None and (page["sha256"] != sha or page["bytes"] != size):
            raise TechnicalStop("下载过程中报表版本或大小发生变化，原报表未改动。")
        sha = page["sha256"]
        size = page["bytes"]
        try:
            data = base64.b64decode(page["content_base64"], validate=True)
        except ValueError as exc:
            raise TechnicalStop("报表分块编码损坏，原报表未改动。") from exc
        buf.extend(data)
        offset = page["next_offset"]
        if (not data or len(buf) > size or (offset is None) != (len(buf) == size)
                or offset is not None and (type(offset) is not int or offset != len(buf))):
            raise TechnicalStop("导出文件分块不连续或长度不符，原报表未改动。")
    if not sha or sha != hashlib.sha256(buf).hexdigest():
        raise TechnicalStop("导出文件校验未通过，原报表未改动。")
    store_bytes(target, buf)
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
            from .calculation_materials import group_conflict, pending_groups
            pending = pending_groups(b,reports) if getattr(model,"agent_led",False) and mission.get("route") else []
            problem=group_conflict([r for r in reports if r["test"] not in pending])
            if problem:
                raise NeedEvidence(problem)
            if pending and model.dialogue:
                model.dialogue.announce("核算范围核对","原表同组存在不同值。试算后按实际计入的原始行重新核对，仍有冲突则暂停。")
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
        self.effective_scope = self.scope
        self.distribution_root = self.j.root
        self.dependencies = []

    def identify(self):
        j = self.j
        spec = dict(
            scope=self.scope, sha256={p.name: digest(p) for p in self.files}, decorative=self.decorative
        )
        if not spec["sha256"] or len(spec["sha256"]) != len(self.files):
            raise NeedEvidence("需要原件且文件名必须唯一。")
        if j.has("originals") and spec != j.read("originals"):
            raise NeedEvidence("答复、期间、图片分类或原件已改变，需要新建版本。")
        if self.dependencies:
            self.check_basis_dependency()
        self.model.journal=Journal(self.distribution_root) if self.dependencies else j
        self.model.dialogue = Dialogue(self.model.journal,
            [spec,self.dependencies,self.effective_scope] if self.dependencies else spec,
            getattr(self.model.model, "on_tick", None))
        if hasattr(self.model.model, "interactive"):
            self.model.model.interactive = True
        return j.put("originals", spec)

    def verify_sources(self):
        spec = self.identify()
        if (not self.model.checking_form() and not self.model.checking_probe()
                and not self.model.checking_rates() and self.model.dialogue.pending()):
            raise NeedEvidence("已补充口径。本版不能继续，请从更正后的材料重新核算。")
        return spec

    def check_basis_dependency(self):
        p=Journal(self.j.root/"basis")
        if not all(self.j.has(k) for k in ("awaiting-confirmation","local-confirmation")):
            raise NeedEvidence("尚无已确认项目版本，不能只改人员分配。")
        pending=self.j.read("awaiting-confirmation")
        original=self.j.read("local-confirmation")
        version=p.read("basis")["result_id"]
        if (not p.has("verified") or not (p.root/"preview.xlsx").is_file() or
                not (version==original["basis_id"]==pending["basis_id"]==p.read("verified")["result_id"]) or
                not (original["sha256"]==pending["sha256"]==p.read("verified").get("workbook_sha256")
                     ==digest(p.root/"preview.xlsx")) or p.read("verified").get("status")!="agent_reviewed"):
            raise NeedEvidence("项目核验、预核算表或确认版本已变化，不能复用。")
        signature=fingerprint([self.j.read("originals"),pending,original,p.read("verified")])
        if any(v["basis"]!=signature for v in self.dependencies):
            raise NeedEvidence("人员修订所对应的原始版本已改变。")
        return signature

    def distribution_version(self, revision, scope):
        dependency=dict(basis=self.check_basis_dependency(),reply=revision)
        self.dependencies.append(dependency)
        self.distribution_root=self.j.root/"allocations"/fingerprint(self.dependencies)
        self.effective_scope=scope
        self.identify()
        self.model.journal.put("dependencies",self.dependencies)

    def personnel_inventory(self):
        inv=self.j.checked("inventory",self.j.read("originals"))
        if self.dependencies:
            inv=dict(inv,scope=self.effective_scope)
            self.index_documents(inv)
            self.model.finding_source=self.j
        return inv

    def recheck_report(self,ident):
        """Re-open a disputed calculation for a fresh report read, without recording a reply."""
        from .calculation_feedback import describe
        from .calculation_challenge import objections
        dialog=self.model.dialogue
        card=dialog._read()
        if (not card or card["issue_id"]!=ident or dialog._reply(card) or "accept" in card["choices"]
                or not self.model.agent_led or card["stage"] not in
                (describe("review_probe"),describe("independent_allocation"),"人员归属复核")):
            raise NeedEvidence("需要尚未答复、确有本版人员报表的审核问题。")
        version=self.check_basis_dependency()
        p=Journal(self.j.root/"basis")
        t=Journal(self.distribution_root/"basis"/"personnel")
        if (t.has("verified") or t.has("report-recheck") or self.model.journal.has("delivery")
                or not t.has("independent-allocation-0") or not t.has("export")):
            raise NeedEvidence("仅可复查已有实测报表、尚未放行的原审核异议。")
        rid=p.read("basis")["result_id"]
        rec=t.checked("submitted",[rid,p.read("current"),"physical-dimensions-v2"])
        issue=t.read("independent-allocation-0")
        if (rec!=t.read("distribution") or rec["basis_id"]!=rid or issue.get("verdict")!="revise"
                or issue.get("version")!=rec["result_id"][:16] or not issue.get("issues") or
                t.read("export")!=dict(result_id=rec["result_id"],sha256=digest(t.root/"result.xlsx"))):
            raise NeedEvidence("原审核、分配版本或文件指纹不一致，不能重新核对。")
        if (card["stage"]==describe("review_probe") and card["details"].get("original")
                not in objections(issue["issues"], agent_led=getattr(self.model,"agent_led",False))):
            raise NeedEvidence("该问题没有对应当前人员复核意见。")
        if dialog._read()!=card or dialog._reply(card):
            raise NeedEvidence("当前问题已变化。")
        t.put("report-recheck",dict(card=card,review=issue,basis=version,result=rec["result_id"]))
        (dialog.j.root/"interaction.json").replace(dialog.j.root/("archived-"+ident+".json"))

    def recheck_sources(self, ident, *, recheck_layout=False):
        """Reopen an incomplete legacy preview for a new independent decision.

        This is a request for evidence, not an answer. Preserve the original
        question, reject unrelated or answered cards and never grant approval.
        """
        from .calculation_director import review_bindings
        from .calculation_feedback import describe
        from .calculation_inquiry import form_evidence, saved_delegated_question
        import re

        spec = self.identify()
        dialogue = self.model.dialogue
        card = dialogue._read()
        if (card and card["issue_id"]==ident and self.model.agent_led and not dialogue._reply(card)
                and not recheck_layout and "accept" not in card["choices"] and not self.dependencies
                and not any(self.j.has(k) for k in ("release-check","awaiting-confirmation",
                    "local-confirmation","delivery","basis-snapshot","draft"))
                and card["problem"]=="同一证据下重复了相同方案，已停止。缺少判断依据。"):
            self.j.checked("inventory",spec)
            for path in self.j.root.glob("inquiry-input-*.json"):
                token = path.stem.removeprefix("inquiry-input-")
                if re.fullmatch("[a-f0-9]{64}",token) and fingerprint(token)==card["subject"]:
                    original=self.j.checked(path.stem,token)
                    if isinstance(original,dict) and set(original)=={"evidence_request"}:
                        # No paid call and no dismissal here. Only the identical,
                        # now successful read may retire this technical stop.
                        self.model.probe_retry=card
                        return
            raise NeedEvidence("原查证请求或其检查点不完整，未重新请求模型。")
        if (card and card["issue_id"]==ident and self.model.agent_led and not dialogue._reply(card)
                and "accept" not in card["choices"] and not self.dependencies
                and not any(self.j.has(k) for k in ("release-check","awaiting-confirmation",
                    "local-confirmation","delivery","basis-snapshot","draft"))
                and (card["problem"].startswith(f"「{card['stage']}」需要业务确认。")
                     or saved_delegated_question(self.j,card)
                     or (not recheck_layout and card["stage"]==describe("line_rate")
                         and self.j.has("classified") and self.j.has("line_sources")))):
            from .calculation_director import evidence_index
            inv=self.j.checked("inventory",spec)
            if not recheck_layout and card["stage"] == describe("line_axes") and self.j.has("classified"):
                from .calculation_tariffs import confirmed_percentages
                if confirmed_percentages(inv) and (self.j.has("line_sources") or any(
                        self.j.read(p.stem).get("missing") for p in self.j.root.glob("rate-coverage-*.json")
                        if re.fullmatch(r"rate-coverage-\d+",p.stem))):
                    # No answer, approval or model call here. Reconstruct the original
                    # question's exact input and verify the uncovered rows first.
                    self.model.rate_retry=card
                    return
            refs=evidence_index(dict(documents=inv["documents"],sheets={},scope={}))
            if not form_evidence(refs,card["problem"]):
                raise NeedEvidence("原件没有与当前问题明确关联的单一填答记录，仍须本人答复。")
            # Keep the card live until the exact requesting stage has validated
            # its new candidate. This permission exists only on this Workflow.
            self.model.form_retry=card
            self.model.recheck_layout=recheck_layout
            self.model.form_status="已找到填写记录，尚未恢复到原提问节点。"
            return
        if recheck_layout:
            raise NeedEvidence("当前问题不能复查 Word 结构，请核实问题编号和待答状态。")
        if (card and card["stage"]==describe("review_probe") and card["issue_id"]==ident
                and self.model.agent_led and getattr(self.model.model,"verify_membership",False)
                and not dialogue._reply(card) and "accept" not in card["choices"]):
            # Only reopen an unapproved, pre-calculation review whose original
            # objection is still present. A recheck is never a business answer.
            issue=card.get("details",{}).get("original")
            if (not issue or any(self.j.has(k) for k in ("operator_scope","scope-recheck",
                    "release-check","awaiting-confirmation","local-confirmation","delivery","basis-snapshot"))
                    or not all(self.j.has(k) for k in ("project_sources","applicability"))):
                raise NeedEvidence("该问题不属于计算前待查的原始范围异议。")
            self.j.checked("inventory",spec)
            self.j.checked("sources",spec)
            notices=[self.j.read(p.stem) for p in self.j.root.glob("challenge-*-notice.json")
                     if re.fullmatch("challenge-[a-f0-9]{64}-notice",p.stem)]
            if (not any(n.get("issue")==issue for n in notices)
                    or dialogue._read()!=card or dialogue._reply(card)):
                raise NeedEvidence("未找到本版原始审核问题，已保留待确认状态。")
            self.j.put("scope-recheck",dict(context=dialogue.context,original=issue,issue_id=ident))
            (self.j.root/"interaction.json").replace(self.j.root/("archived-"+ident+".json"))
            return
        if (card and card["issue_id"]==ident and self.model.agent_led and not dialogue._reply(card)
                and card["stage"]=="核算依据核对" and "accept" not in card["choices"]
                and self.j.has("source-checks") and not any(self.j.has(x) for x in
                ("binding","local-confirmation","awaiting-confirmation","delivery"))):
            from .calculation_materials import inspect_checks, group_conflict, pending_groups
            inv=self.j.checked("inventory",spec)
            reports=self.j.read("source-checks")
            candidates=[self.j.read(path.stem) for path in self.j.root.glob("bind-[0-9]*.json")
                        if re.fullmatch("bind-[0-9]+",path.stem)]
            matched=[b for b in candidates if b.get("checks")==[r["test"] for r in reports]]
            if (len(matched)==1 and card["problem"]==group_conflict(reports) and
                    card["subject"]==fingerprint([card["stage"],card["problem"]]) and
                    len(pending_groups(matched[0],reports))==sum(bool(r["hits"]) for r in reports)
                    and inspect_checks(self.files,inv,matched[0])==reports
                    and dialogue._read()==card and not dialogue._reply(card)):
                self.j.put("population-recheck",dict(issue_id=ident,reports=fingerprint(reports)))
                (self.j.root/"interaction.json").replace(self.j.root/("archived-"+ident+".json"))
                return
        if (card and card["issue_id"] == ident and not dialogue._reply(card)
                and card["stage"] == describe("bind") and "accept" not in card["choices"]):
            from .calculation_inquiry import verify_retry
            self.j.checked("inventory", spec)
            replay = verify_retry(self.j, card, agent_led=self.model.agent_led)
            if dialogue._read() != card or dialogue._reply(card):
                raise NeedEvidence("待复查问题已变化。")
            self.j.put("source-query-replay", replay)
            (self.j.root/"interaction.json").replace(self.j.root/("archived-"+ident+".json"))
            return
        if (not card or card["issue_id"] != ident or dialogue._reply(card)
                or card["stage"] not in (describe("independent_basis"), describe("independent_allocation"))
                or "accept" in card["choices"] or "有待解决的问题" not in card["problem"]):
            raise NeedEvidence("只能复查当前尚未答复、涉及不完整原表摘要的独立复核问题。")
        p = Journal(self.j.root / "basis")
        allocation = card["stage"] == describe("independent_allocation")
        t = Journal(self.distribution_root / "basis" / "personnel") if allocation else p
        if t.has("verified") or t.has("review-source-request") or self.j.has("delivery"):
            raise NeedEvidence("该版本已经处理过，不能重复发出原件复查请求。")
        inv = self.j.checked("inventory", spec)
        state = p.read("current")
        rid = p.read("basis")["result_id"]
        if allocation:
            if (not self.j.has("local-confirmation") or self.j.read("local-confirmation")["basis_id"] != rid
                    or self.j.read("awaiting-confirmation")["basis_id"] != rid):
                raise NeedEvidence("人员复查必须已有同版总额确认。")
            submitted = t.checked("submitted", [rid, state, "physical-dimensions-v2"])
            if submitted["basis_id"] != rid or t.read("distribution") != submitted:
                raise NeedEvidence("原人员分配版本或总额已变化。")
            rid = submitted["result_id"]
        elif self.j.has("local-confirmation") or self.j.has("awaiting-confirmation"):
            raise NeedEvidence("已完成的总额不能用待查问题重新打开。")
        refs = set(re.findall(r"(?<![A-Za-z0-9_])(T\d+)\s*第\s*(\d+)\s*列", card["problem"]))
        fields = {}
        for alias, parts in review_bindings(inv, state["bindings"]).items():
            for part_no, part in enumerate(parts,1):
                code = part["source"]
                for key, (col, *_) in part["columns"].items():
                    ref = (code, str(col))
                    if ref not in refs:
                        continue
                    for idx, _, _, count, examples in inv["sheets"][code].get("columns", []):
                        if idx == col and len(examples) < count:
                            fields.setdefault(ref, []).append(dict(table=alias, part=part_no, field=key))
        if not refs or set(fields) != refs or any(len(v) != 1 for v in fields.values()) or len(refs) > 8:
            raise NeedEvidence("无法从原审核问题唯一定位被截短的列，请核对原问题。")
        request = dict(issue_id=ident, context=dialogue.context, result_id=rid, version=rid[:16],
                       issues=[card["problem"]], lookups=[v[0] for v in fields.values()])
        if dialogue._read() != card or dialogue._reply(card):
            raise NeedEvidence("待复查问题已变化。")
        t.put("review-source-request", request)
        # Only retire the obsolete prompt after the replay request was persisted.
        (self.j.root/"interaction.json").replace(self.j.root/("archived-"+ident+".json"))

    def index_documents(self, inv):
        from .calculation_director import evidence_index
        from .calculation_materials import word_reader
        self.model.inventory = inv
        self.model.original_files = tuple(self.files)
        self.model.documents = evidence_index(dict(documents=inv["documents"], sheets={}, scope={}))
        self.model.word = word_reader(self.files,self.model.documents,
                                      self.j.read("originals")["sha256"] if self.j.has("originals") else {})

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
        self.model.binding = raw
        if route == "fixed":
            from .calculation_project import project_program

            b, d = await project_program(self.model, inv, raw, j)
            return inv, src, b, d
        b = await j.step(
            "tables", [raw, inv, "physical-markers"], lambda: harmonize(self.model, inv, raw, j.capture)
        )
        b.pop("locked", None)
        self.model.binding = b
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
            self.model.binding = b
            b.pop("locked", None)
            if inputs_only:
                from .calculation_row_rules import executable_inputs
                return inv, src, b, executable_inputs(data)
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
        if m.form_retry or m.probe_retry or m.rate_retry:
            m.dialogue.pending()
            raise NeedEvidence("没有到达原提问步骤，不能继续计算。")
        m.binding = b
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
        if m.agent_led and m.memory["route"]=="rows" and "intake_history" in inv["scope"]:
            from .calculation_tariffs import verify_rounding
            verify_rounding(m,j,inv,d,rows)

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
        self.model.binding = final.get("bindings")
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
        if self.model.agent_led and j.has("binding"):
            from .calculation_materials import audit_population
            raw=j.checked("binding",[spec,j.checked("sources",spec),self.model.memory])
            if raw.get("checks"):
                reports=j.read("source-checks")
                if raw["checks"]!=[r["test"] for r in reports]:
                    raise NeedEvidence("分组检查与取数时的原始问题不一致。")
                audit=audit_population(self.files,j.checked("inventory",spec),raw,final["bindings"],
                                       reports,rec,t.read("excluded"))
                if audit:
                    j.capture("population-audit",audit)
                    fact["population"]=fingerprint(audit)
        if j.has("investigations"):
            from .calculation_research import agenda
            fact["investigations"] = fingerprint(agenda(j))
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
        self.model.binding = t.read("current").get("bindings")
        if "population" in gate and (not self.j.has("population-audit") or
                gate["population"]!=fingerprint(self.j.read("population-audit"))):
            raise NeedEvidence("按实际核算范围复查的结果已经改变。")
        if "investigations" in gate or self.j.has("investigations"):
            from .calculation_research import agenda
            findings = agenda(self.j)
            if not findings or gate.get("investigations") != fingerprint(findings):
                raise NeedEvidence("原件查证记录已改变，请重新核对本版总额。")
            self.model.findings = [item for batch in findings.values() for item in batch.values()]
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
        t = Journal(self.distribution_root / "basis" / "personnel") if allocation else p
        state = p.read("current")
        rec = t.read("distribution" if allocation else "basis")
        recheck = None
        if t.has("review-source-request"):
            recheck = t.read("review-source-request")
            if recheck["result_id"] != rec["result_id"] or recheck["context"] != self.model.dialogue.context:
                raise NeedEvidence("原件复查请求不属于本次核算版本。")
            self.index_documents(self.j.checked("inventory", self.j.read("originals")))
        objects = p.read("objects")
        plan = p.read("plan")
        extra = dict(worksheet=self.report_evidence(t, rec, objects, plan["digits"], plan))
        inv=self.personnel_inventory() if allocation else self.j.read("inventory")
        if allocation:
            from .calculation_research import settle
            self.model.settled = await settle(self.model, state["bindings"], p.read("basis")["result_id"])
            extra.update(allocation=t.read("roster"), people=t.read("people"), records=t.read("records"))
            if t.has("display"):
                from .calculation_report import read_people
                extra["worksheet"]["pending"]=read_people((t.root/"result.xlsx").read_bytes(),
                    extra["people"],extra["records"],t.read("display"),plan=plan,objects=objects)
                t.capture("worksheet",extra["worksheet"])
        active = await self.client.call("bonus_read", result_id=rec["result_id"])
        if active["result_id"] != rec["result_id"] or active["total"] != rec["total"]:
            raise NeedEvidence("复核对象版本已变化。")

        async def evaluate():
            label = "independent-" + rec["stage"] + "-0"
            previous = t.read(label) if t.has(label) else {}
            concerns = (previous.get("issues") if previous.get("version") == rec["result_id"][:16]
                        and previous.get("verdict") == "revise" else None)
            if t.has("report-recheck"):
                prior=t.read("report-recheck")
                if prior["basis"]!=self.check_basis_dependency() or prior["result"]!=rec["result_id"]:
                    raise NeedEvidence("复查请求与当前结果不一致。")
                concerns=prior["review"]["issues"]
            return await independent(
                self.model,
                inv,
                state["bindings"],
                state["draft"],
                rec,
                objects,
                t.capture,
                earlier_issues=concerns,
                source_recheck=recheck,
                **extra,
            )

        try:
            if self.model.agent_led:
                from .calculation_report import Evidence
                self.model.report=Evidence((t.root/("result.xlsx" if allocation else "preview.xlsx")).read_bytes(),
                    extra["worksheet"],objects,extra.get("records"),extra.get("people"))
            if self.model.agent_led and getattr(self.model.model,"verify_membership",False):
                from .calculation_membership import verify_selection
                self.model.selection=await verify_selection(self.model,inv,plan,
                    result_id=rec["result_id"],receipt=active,objects=objects)
                prior=self.j.read("membership-preview") if self.j.has("membership-preview") else {}
                if prior and prior["plan_digest"]==self.model.selection.receipt["plan_digest"] and (
                        self.model.selection.receipt!=dict(prior,result_id=rec["result_id"])):
                    from .calculation_run import TechnicalStop
                    raise TechnicalStop("实际入选范围和审核时的同一方案不一致。")
                extra["worksheet"]["membership"]=self.model.selection.receipt
            return await t.step("verified", [rec, state, extra], evaluate)
        finally:
            self.model.report=None
            self.model.selection=None

    @interactive_stage("人员分配")
    async def allocate(self, approved_id):
        self.recall()
        p = Journal(self.j.root / "basis")
        t = Journal(self.distribution_root / "basis" / "personnel")
        rec = p.read("basis")
        state = p.read("current")
        plan = p.read("plan")
        proof = self.report_evidence(p, rec, p.read("objects"), plan["digits"], plan)
        if p.has("verified") and p.read("verified").get("membership"):
            proof["membership"]=p.read("verified")["membership"]
        verified = p.checked("verified", [rec, state, dict(worksheet=proof)])
        if (
            not approved_id
            or approved_id != rec["result_id"]
            or verified.get("result_id") != approved_id
            or verified.get("status") != "agent_reviewed"
            or verified.get("workbook_sha256") != proof["sha256"]
        ):
            raise NeedEvidence("确认版本必须与已复核的总额一致。")

        from .calculation_research import settle
        inv=self.personnel_inventory()
        self.model.settled = await settle(self.model, state["bindings"], approved_id)

        async def submit():
            result, roster, plan = await run_distribution(
                self.client,
                self.model,
                inv,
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
        project_display=self.model.agent_led and "distribution" in result
        target=t.root/("source.xlsx" if project_display else "result.xlsx")
        sha = await export(self.client, result["result_id"], target)
        if project_display:
            from .calculation_report import prepare_display
            content,trace=await prepare_display(self.model,inv,t,result,t.read("roster"),t.read("people"),
                                                t.read("records"),target.read_bytes())
            store_bytes(t.root/"result.xlsx",content)
            sha=trace["sha256"]
        t.capture("export", dict(result_id=result["result_id"], sha256=sha))
        return dict(receipt=result, workbook=sha)
