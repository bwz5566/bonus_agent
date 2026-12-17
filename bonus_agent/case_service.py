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


class CaseService:
    def __init__(self, store, runner, scenarios=WEB_CASE_SCENARIOS):
        self.scenarios = scenarios
        self.store, self.runner = store, runner
        self.registry = runner.registry
        self._create_lock = threading.Lock()

    def create(self, u, f, *, request_id=None):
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
        with self._create_lock:
            if key:
                for path in (store.root / "cases").glob("*/meta.json"):
                    existing = json.loads(path.read_text(encoding="utf8"))
                    if existing.get("creation_key") == key:
                        if existing.get("creation_digest") != fingerprint(payload):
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
        # Read only. RunBudget.for_case performs recovery writes and belongs to the runner.
        path = self.store.dir(cid) / ".model_budget" / "usage.json"
        limit = self.runner.token_limit(cid)
        report = dict(limit=limit)
        if path.is_file():
            values = json.loads(path.read_text(encoding="utf8"))
            keys = ("actual_used_tokens", "unconfirmed_reserved_tokens", "inflight_reserved_tokens")
            if values.get("version") != 1 or any(
                type(values.get(k)) is not int or values[k] < 0 for k in keys
            ):
                raise ValueError("用量账本异常，暂不能自动重试。")
            report.update({k: values[k] for k in keys})
            if limit is not None:
                report["remaining"] = max(0, limit - sum(values[k] for k in keys))
        return report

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
            *sorted((d / "materials").glob("*")),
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
