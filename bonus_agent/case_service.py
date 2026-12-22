"""One application service for the local financial UI and the optional Agent gateway.

The runner owns job slots, budget admission and cancellation. No second worker
or separate copy of an approved case is created by a transport.
"""

from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path

import yaml

from bonus_agent import case as cs, commission_revision as cr, review as rv
from bonus_agent.infra.atomic import write_text
from bonus_agent.parsing.docs import PARSERS
from bonus_agent.recovery import fingerprint
from bonus_agent.scenarios import releases as rl

WEB_CASE_SCENARIOS = ("sales_commission", "other_bonus")


def safe_name(name: str) -> str:
    """上传文件名只取文件名部分，拒绝隐藏文件、临时文件和不支持的格式。"""
    n = Path(str(name).replace("\\", "/")).name.strip()
    if not n or n.startswith((".", "~$")) or n in ("..",):
        raise ValueError(f"文件名不合法：{name}")
    if Path(n).suffix.lower() not in PARSERS:
        formats = {".doc": ".docx", ".xls": ".xlsx", ".ppt": ".pptx"}
        if Path(n).suffix.lower() in formats:
            raise ValueError(
                f"《{n}》是旧版Office文件。请在Word、Excel、PowerPoint或WPS中打开后另存为 {formats[Path(n).suffix.lower()]}，不要只改文件扩展名；保留原件以便核对。"
            )
        raise ValueError(f"不支持的格式：{n}（支持 {' '.join(sorted(PARSERS))}）")
    return n


def load_questions(out: Path) -> list[dict]:
    p = out / "questions.yaml"
    return (yaml.safe_load(p.read_text(encoding="utf-8")) or []) if p.exists() else []


def inactive_question(q, workflow, last, period):
    effect = workflow.get("batch_question_effects", {}).get(q["id"], {})
    scope = workflow.get("applicability_questions", {}).get(q["id"], {})
    pending = [p.get("id") if isinstance(p, dict) else p for p in (last.get("pending") or ())]
    return bool(
        effect.get("version")
        and effect["version"] == workflow.get("view_basis_version")
        and effect.get("question") == scope.get("question")
        and effect.get("scheme") == scope.get("scheme")
        and last.get("period") == period
        and q["id"] not in pending
        and not q.get("answer")
        and not q.get("withdrawn")
    )


def _waiting_questions(questions, case, period):
    workflow = (case or {}).get("workspace", {}).get("workflow", {})
    last = ((case or {}).get("rounds") or [{}])[-1]
    return [
        q
        for q in questions
        if q.get("blocking", True)
        and not q.get("withdrawn")
        and not q.get("answer")
        and not inactive_question(q, workflow, last, period)
    ]


def norm_period(text) -> str | None:
    """表单里的核算期间 -> 规范写法（如 2026-09、2026Q3）；空返回 None，看不懂抛 ValueError。"""
    from bonus_core.data.period import Period

    p = Period.parse(str(text or ""))
    return p.label if p else None


def effective_settings(meta):
    if meta.get("award_target") or meta.get("scenario") == "other_bonus":
        return dict(meta, memory=False)
    return meta


def _receipt_path(store, cid):
    return store.dir(cid) / "task.json"


def approval_request_id(cid, run_id, by, scheme, token):
    """Correlate an interrupted job with a request. Never evidence of a decision."""
    return fingerprint([cid, run_id, by, scheme, token])


def job_state(job):
    return dict(
        run_id=job.run_id,
        status=job.status,
        phase=job.phase,
        result=job.result,
        started=job.started,
        updated_at=job.updated_at,
        tokens=job.tokens,
        review_tokens=job.review_tokens,
        steps=len(job.steps),
        cancelled=job.cancel,
        **({"approval_request_id": job.approval_request_id} if getattr(job, "approval_request_id", "") else {}),
    )


def save_job(store, job):
    write_text(_receipt_path(store, job.cid), json.dumps(job_state(job), ensure_ascii=False))


def read_job(store, cid):
    path = _receipt_path(store, cid)
    if not path.is_file():
        return {}
    saved = json.loads(path.read_text(encoding="utf8"))
    if saved.get("status") == "running":
        return dict(saved, status="interrupted")
    return saved


def stopped_round(last, fixed, task):
    """Recognize a recorded stop, including pre-STOPPED external runs.

    For an old run, require both the runner receipt and the saved execution
    identity. Neither a stale cancellation flag nor untrusted text suffices.
    """
    if last.get("status") == "STOPPED":
        return True
    return bool(
        fixed and last.get("status") == fixed.get("status") == task.get("result") == "FAILED"
        and task.get("status") == "done" and task.get("phase") == "calculation"
        and task.get("cancelled") is True and task.get("run_id")
        and fixed.get("attempt_run_id") == task["run_id"]
        and last.get("n") and fixed.get("attempt_round") == last["n"]
        and last.get("error") == fixed.get("error")
        and last.get("error") in (
            "已停止等待外部 Agent，保留已验收的节点。", "已手动停止，保存已验收节点",
        )
    )


def pending_author_notice(meter):
    reserved = (meter or {}).get("reserved")
    if not reserved:
        return ""
    return (f"上次编制仍有 {reserved:,} tokens 预留未结算，未启动新任务。"
            "请等原编制进程回传用量。若一直没有回执，请先核对账单。")


def pending_launch_notice(budget, *, external):
    """Check an idle case only. A live job owns its outstanding model calls."""
    notice = pending_author_notice(budget.get("author_meter"))
    if notice or not external:
        return notice
    # An external author cannot reserve against an unsettled service call.
    # Refuse before replacing task.json, not after paying for another review.
    held = budget.get("inflight_reserved_tokens", 0) + budget.get("unconfirmed_reserved_tokens", 0)
    if not held:
        return ""
    return (f"核算服务上次请求还有 {held:,} tokens 预留未结算。"
            "这是预估用量，实际扣费还不清楚。请核对服务商账单和本案用量，结清后再继续。"
            "已保存的计算进度不变，未启动新任务。")


def read_case_budget(directory: Path, limit):
    # Read only. RunBudget.for_case performs recovery writes and belongs to the runner.
    path = directory / ".model_budget" / "usage.json"
    report = dict(limit=limit)
    if path.is_file():
        values = json.loads(path.read_text(encoding="utf8"))
        keys = ("actual_used_tokens", "unconfirmed_reserved_tokens", "inflight_reserved_tokens")
        if not isinstance(values, dict) or type(values.get("version")) is not int or values["version"] != 1 or any(
            type(values.get(k)) is not int or values[k] < 0 for k in keys
        ):
            raise ValueError("用量账本异常，暂不能自动重试。")
        report.update({k: values[k] for k in keys})
        if limit is not None:
            report["remaining"] = max(0, limit - sum(values[k] for k in keys))
    from bonus_agent.author_meter import read_meter, view_meter
    record = read_meter(path.with_name("author.json"))
    if record:
        if not path.is_file():
            raise ValueError("缺少核算服务用量记录，无法核对编制与复核合计。")
        # Keep remaining server-only for earlier workers. It is not an
        # allowance on top of the author's usage.
        report["author_meter"] = view_meter(record)
        report["combined"] = dict(
            actual_used_tokens=report["actual_used_tokens"] + record["used"],
            reserved_tokens=report["unconfirmed_reserved_tokens"] + report["inflight_reserved_tokens"] + record["reserved"],
            remaining=None if limit is None else max(0, report["remaining"] - record["used"] - record["reserved"]),
            includes_chat=False,
        )
    return report


def material_inventory(directory: Path) -> list[dict]:
    """The same active inputs as the runner, without isolated reference answers."""
    from bonus_agent.material_roles import active_material_paths

    return [
        dict(
            name=p.relative_to((directory / "materials").resolve()).as_posix(),
            bytes=p.stat().st_size,
            sha256=cs.sha256(p),
        )
        for p in active_material_paths(directory)
    ]


def initial_agent_upload(directory: Path, meta: dict) -> bool:
    # Existing rounds follow their own revision and approval workflow.
    if not (meta.get("agent_user") or meta.get("creation_key")):
        return False
    case = cs.load_case(directory / "out", lightweight=True) or {}
    return not case.get("rounds")


def pending_materials(directory: Path, meta: dict) -> list[dict] | None:
    """None means no confirmation is due. An empty list means no active input."""
    if not initial_agent_upload(directory, meta):
        return None
    files = material_inventory(directory)
    if files and meta.get("agent_material_digest") == fingerprint(files):
        return None
    return files


def check_material_manifest(files: list[dict], requested: list[dict]):
    if not files or not requested:
        raise ValueError("材料清单为空。请先上传本期需要参与核算的原件。")
    expected = {f["name"]: f for f in requested}
    if len(requested) != len(expected):
        raise ValueError("清单内有重复文件名，请每份原件只列一次。")
    actual = {f["name"]: f for f in files}
    missing = expected.keys() - actual.keys()
    extra = actual.keys() - expected.keys()
    changed = {
        name
        for name in expected.keys() & actual.keys()
        if expected[name]["sha256"].lower() != actual[name]["sha256"]
        or expected[name].get("bytes") not in (None, actual[name]["bytes"])
    }
    problems = []
    for label, names in [("还缺", missing), ("清单未列出", extra), ("内容或大小不符", changed)]:
        if names:
            problems.append(f"{label}《{'》《'.join(sorted(names)[:5])}》")
    if problems:
        raise ValueError("材料清单不一致。" + "。".join(problems) + "。请核对原件后重新提交完整清单。")
    if any(f["bytes"] == 0 for f in files):
        raise ValueError("材料含空文件，请在网页补正原件后重新核对清单。")


class CaseService:
    def __init__(self, store, runner, scenarios=WEB_CASE_SCENARIOS):
        self.scenarios = scenarios
        self.store, self.runner = store, runner
        self.registry = runner.registry
        self._create_lock = threading.Lock()

    def create(self, u, f, *, request_id=None, default_controller="internal"):
        if "editor" not in u["roles"]:
            raise ValueError("需要核算权限。")
        store, registry = self.store, self.registry
        name = str(f.get("name", "")).strip()[:100]
        if not name:
            raise ValueError("请填写名称")
        sid, mode = str(f.get("scenario", "")).strip() or None, str(f.get("mode", "author"))
        if sid not in self.scenarios:
            raise ValueError(
                "该场景已停止新建或尚未选择。请返回首页刷新后重新选择场景。已有案卷可从列表打开。"
            )
        from bonus_agent.award_scope import normalize_target
        from bonus_agent.scenarios.scope import normalize_organization

        target = normalize_target(f.get("award_target"))
        organization = normalize_organization(f.get("organization_scope"))
        if mode == "author" and sid == "other_bonus" and not target:
            raise ValueError(
                "其他奖请填写本次要核算的一个具体奖项名称，避免把整份制度中的多个奖金重复计算。"
            )
        if target and (sid != "other_bonus" or mode != "author"):
            raise ValueError(
                "已填写“本次奖项”。请选“其他奖金计算（自适应）”和“编制”。若要核算第三事业群提成奖，请清空“本次奖项”。"
            )
        period = norm_period(f.get("period"))
        scene = None
        if sid:
            scene = registry.get(sid)
            if scene.business_scope and organization and organization != scene.organization_scope:
                raise ValueError(
                    f"所选场景仅适用「{scene.organization_scope}」。其他部门请选择“其他奖金计算（自适应）”和“编制”，并填写本次奖项。"
                )
            if scene.business_scope:
                organization = scene.organization_scope
            if (
                organization
                and not scene.business_scope
                and not scene.independent_scope
                and sid != "other_bonus"
            ):
                raise ValueError("所选共享场景未配置实际组织范围，请选择独立部门核算或正确的专用场景。")
            if scene.independent_scope and mode == "compute":
                raise ValueError("独立部门核算只能按本案原件编制，不能选择其他部门已发布的规则。")
            if mode == "compute":
                rl.get_release(registry, sid)
        key = fingerprint([u["name"], request_id]) if request_id else None
        payload = dict(
            name=name,
            scenario=sid,
            mode=mode,
            memory=f.get("memory") == "1" and not target and not (scene and scene.independent_scope),
            period=period,
            execution="adaptive" if mode == "author" else None,
            award_target=target,
            organization_scope=organization,
        )
        allowed_digests = set()
        if key:
            controller = f.get("controller", default_controller)
            if controller not in ("internal", "external"):
                raise ValueError("编制方须为 internal 或 external。")
            if "controller" not in f:
                # An idempotent retry across deployment settings must return
                # the original case without changing who may compile it.
                allowed_digests.update((fingerprint(payload), fingerprint(dict(payload, controller="external"))))
            if controller == "external":
                payload["controller"] = controller
            allowed_digests.add(fingerprint(payload))
        with self._create_lock:
            if key:
                for path in (store.root / "cases").glob("*/meta.json"):
                    existing = json.loads(path.read_text(encoding="utf8"))
                    if existing.get("creation_key") == key:
                        if existing.get("creation_digest") not in allowed_digests:
                            raise ValueError("该请求编号已用于不同材料范围，请更换请求编号。")
                        if existing.get("agent_user") != u["name"]:
                            raise ValueError("该案卷未向当前 Agent 开放。")
                        return path.parent.name
            return store.create(
                by=u["display"],
                **payload,
                owner_id=u["name"],
                agent_user=u["name"] if key else "",
                creation_key=key,
                creation_digest=fingerprint(payload) if key else None,
            )

    def gate(self, cid):
        # Serialize mutations from both transports until the runner has reserved
        # the task, including the interval before it takes the OS writer lock.
        return self.runner.gate(cid)

    def idle(self, cid):
        if self.runner.running(cid):
            raise RuntimeError("本案正在核算，请查看当前任务进度。")

    def finalize_materials(self, cid, user, version, *, expected_files=None, displayed_digest=None):
        """Acknowledge the input batch only. Never schedule a job or approve a total."""
        from bonus_agent.material_roles import material_role_report

        with self.gate(cid):
            self.idle(cid)
            d = self.store.dir(cid)
            with cs.case_lock(d / "out"):
                if not version or version != self.version(cid):
                    raise ValueError("材料或案卷已变化，请刷新并重新核对清单。")
                meta = self.store.meta(cid)
                if not initial_agent_upload(d, meta):
                    raise ValueError("本案无需确认初始上传。已有核算记录时请在网页登记修订。")
                roles = material_role_report(d)
                if roles["reports"] or roles["stale"] or roles["errors"]:
                    raise ValueError("请先在网页核对本批材料用途。")
                files = material_inventory(d)
                digest = fingerprint(files)
                if expected_files is None:
                    if not displayed_digest or displayed_digest != digest:
                        raise ValueError("网页显示的清单已变化，请刷新并核对本批材料。")
                    expected_files = files
                check_material_manifest(files, expected_files)
                if meta.get("agent_material_digest") != digest:
                    meta["agent_material_digest"] = digest
                    self.store.save_meta(cid, meta)
                    self.store.audit(cid, user, "核对初始材料清单", file_count=len(files), digest=digest)

    def start(self, cid, user, *, new=False, expected=None):
        with self.gate(cid):
            self.idle(cid)
            d = self.store.dir(cid)
            if expected is not None and self.version(cid) != expected:
                raise RuntimeError("核算任务或材料已改变，请刷新进度后再继续。")
            if not any((d / "materials").iterdir()):
                raise RuntimeError("请先上传核算材料。")
            fix = rv.instruction(d / "out") if not new else ""
            if fix:
                job = self.runner.start(cid, user, message=fix)
                rv.mark_sent(d / "out")
                return job
            return self.runner.start(cid, user, new=new)

    def stop(self, cid, user, run_id):
        with self.gate(cid):
            job = self.runner.jobs.get(cid)
            if job and run_id and run_id != job.run_id:
                raise RuntimeError("上一轮已经结束，请查看当前进度后再决定是否停止新一轮")
            if job and job.status == "running" and not job.cancel:
                job.cancel = True
                self.store.audit(cid, user, "停止运行")
                return True
            return False

    def task(self, cid):
        job = self.runner.jobs.get(cid)
        return job_state(job) if job else read_job(self.store, cid)

    def budget(self, cid):
        return read_case_budget(self.store.dir(cid), self.runner.token_limit(cid))

    def delivery(self, cid, case, *, version=None):
        """Web and MCP must distinguish live release from optional historical review."""
        from bonus_agent.commission_artifacts import ArtifactIntegrityError, ArtifactReadError, read_with_verified_evidence

        out = self.store.dir(cid) / "out"
        # The full project evidence is stored outside the list of published files.
        # Without it, even a valid workbook cannot be delivered or used for review.
        try:
            result = read_with_verified_evidence(out, cr.state_of(case),
                lambda: cs.delivery_status(out, case["rounds"][-1].get("outputs")))
        except ArtifactIntegrityError as exc:
            reason = "evidence_unavailable" if isinstance(exc, ArtifactReadError) else "evidence_changed"
            return dict(status="UNVERIFIED", reason=reason,
                        message=f"{exc} 原审批保留。恢复文件后刷新即可，无需重新核算。")
        if result["status"] == "UNVERIFIED":
            review = cs.review_copy_info(out, case, result)
            if review:
                version = version or self.version(cid)
                n, digest = review["round"], review["sha256"]
                review["review_url"] = f"/cases/{cid}/archives/{version}/{n}/{digest}/result.xlsx"
                result["archive"] = review
                result["message"] += f"可登录查看第 {n} 轮留档。下载前会核对这轮的全部登记文件，留档仅供核对。"
        return result

    def version(self, cid):
        d = self.store.dir(cid)
        out = d / "out"
        # Include the task id even when the last attempt failed before writing
        # case.json. A retry of the same command must not incur new model fees.
        files = [
            d / "meta.json",
            out / cs.CASE_FILE,
            out / "questions.yaml",
            out / "commission_checkpoint.json",
            *sorted((d / "materials").rglob("*")),
        ]
        return fingerprint(
            [
                self.task(cid).get("run_id"),
                cr.active_id(cr.load(out)),
                [(x.relative_to(d).as_posix(), cs.sha256(x)) for x in files if x.is_file()],
            ]
        )

    def upload(self, cid, user, area, got, single=False, description="", *, add_only=False):
        with self.gate(cid):
            self.idle(cid)
            store = self.store
            d = store.dir(cid)
            if add_only:
                if (d / "out" / cs.CASE_FILE).exists() or (
                    d / "out" / "commission_checkpoint.json"
                ).exists():
                    raise ValueError("已有核算记录。请在网页补充或修订原件。")
                existing = {p.name.casefold(): p for p in (d / area).iterdir()}
                for name, data in got:
                    prior = existing.get(name.casefold())
                    if prior and cs.sha256(prior) != hashlib.sha256(data).hexdigest():
                        raise ValueError("存在同名不同内容的原件，不能自动覆盖。")
            # A browser directory upload may contain a.xlsx from two folders.
            # Preserve both distinct payloads rather than letting the second
            # overwrite the first before the source inventory sees either.
            if area == "materials" and not single:
                unique = []
                allocated = {}
                existing = {p.name.casefold(): p for p in (d / area).iterdir() if p.is_file()}
                alias_originals = {}
                for name, data in got:
                    digest = hashlib.sha256(data).hexdigest()
                    original = name
                    if name.casefold() in allocated:
                        if allocated[name.casefold()] == digest:
                            continue
                        stem = Path(name).stem
                        suffix = Path(name).suffix
                        for width in (12, 24, 64):
                            name = f"{stem}-{digest[:width]}{suffix}"
                            key = name.casefold()
                            if key in allocated and allocated[key] == digest:
                                break
                            if key not in allocated and (
                                key not in existing or cs.sha256(existing[key]) == digest
                            ):
                                break
                        else:
                            raise ValueError(
                                f"《{original}》同名材料冲突，不能覆盖其他文件；请为不同原件指定不同文件名。"
                            )
                    key = name.casefold()
                    if key in allocated and allocated[key] == digest:
                        continue
                    if key in existing:
                        name = existing[key].name
                    if name != original:
                        alias_originals[name] = original
                    allocated[key] = digest
                    unique.append((name, data))
                got = unique
            else:
                alias_originals = {}
            saved = []
            try:
                with cs.case_lock(d / "out"):
                    obj = cs.load_case(d / "out")
                    if area == "materials" and cr.state_of(obj):
                        changed = [
                            d / area / name
                            for name, data in got
                            if not (d / area / name).is_file()
                            or cs.sha256(d / area / name) != hashlib.sha256(data).hexdigest()
                        ]
                        if changed or description:
                            cr.submit_locked(
                                d / "out",
                                obj,
                                by=user,
                                kind="material_correction" if changed else "discrepancy",
                                description="上传材料："
                                + "、".join(name for name, _ in got)
                                + (f"；{description}" if description else ""),
                                source_changes=changed,
                            )
                    if single:
                        for old in (d / area).glob("*"):
                            old.unlink()
                    for name, data in got:
                        (d / area / name).write_bytes(data)
                        saved.append(name)
                        store.audit(
                            cid,
                            user,
                            "上传" + ("期望结果" if area == "expected" else "材料"),
                            file=name,
                            sha256=hashlib.sha256(data).hexdigest(),
                            size=len(data),
                            **(
                                {"original_name": alias_originals[name]}
                                if name in alias_originals
                                else {}
                            ),
                        )
            except (cr.RevisionError, cs.CaseBusyError) as err:
                raise RuntimeError(str(err)) from None
            return saved
