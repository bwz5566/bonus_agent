"""内网网页服务：财务在网页上看问题、填答复、传补充材料，提交后自动跑下一轮；确认结果、按模板计算、下载结果。

私有化部署在内网，默认只监听本机（127.0.0.1），对外请放在 HTTPS 反向代理后面。

数据目录：
  users.yaml                      用户（口令只存 PBKDF2 哈希）和角色
  secret.key                      表单防伪的密钥（首次启动自动生成）
  scenarios/<场景>/               本机场景包（scenario.yaml、guide.md 场景说明、输入模板、验收用例），
                                  以及发布的规则版本 releases/v1…、场景记忆 memory.yaml
  cases/<编号>/meta.json          案卷名称、创建人、场景和模式（编制 / 计算）
  cases/<编号>/materials/         本笔奖金的材料（规则文档、Excel 数据）
  cases/<编号>/expected/          期望结果（可选，只用来事后核对，不交给智能体）
  cases/<编号>/out/               案卷：case.json、questions.yaml、每轮结果和 history/、确认后的 template/
  cases/<编号>/runs/<时间>/        按模板计算的数据和结果
  cases/<编号>/audit.jsonl        操作记录：谁、什么时候、做了什么（含下载）

角色：editor 传材料、答复问题、运行下一轮、按模板计算；approver 确认结果、发布规则版本。所有登录用户都能查看。

场景的三种用法：编制（智能体起草规则，财务答复、确认后发布成场景的规则版本）、计算（选已发布的规则版本，换本期数据直接算，
不调用大模型）、对话（对结果提问）。没有场景的老案卷按通用流程照常使用。
"""

# 不写 from __future__ import annotations：FastAPI 要在运行时解析 create_app 里局部导入的 Request 等类型
import hashlib
import hmac
import html
import json
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote

import yaml

from bonus_agent import case as cs
from bonus_agent.agent_cases import EXTERNAL_BUDGET_NOTE
from bonus_agent import review as rv
from bonus_agent import commission_revision as cr
from bonus_agent.failure import diagnosis_items, explain as explain_failure, retryable, to_text
from bonus_agent.case_service import (
    CaseService, effective_settings, save_job, WEB_CASE_SCENARIOS,
    safe_name, norm_period, load_questions, _waiting_questions, inactive_question, pending_materials,
)
from bonus_agent.case_preflight import check_period_files, settings_explanation
from bonus_agent.material_roles import (active_material_paths, material_role_report, reference_explanation,
    isolate_reference_material, confirm_changed_input, reference_file_report, role_source_digest)
from bonus_agent.recovery import fingerprint as evidence_hash
from bonus_agent.adaptive_limits import DEFAULT_MODEL_STEPS, MAX_STEP_CONTINUATIONS, DEFAULT_JOB_SECONDS
from bonus_agent.source_review import answer_needs_detail, detail_supplied

ROLES = {"editor": "传材料、答复问题、运行、按模板计算", "approver": "确认结果、发布规则版本"}
MODES = {"author": "编制", "compute": "计算"}
# Restrict new Web cases only. Existing cases still resolve their own packs,
# versions and memory through the complete registry.
PH = "如 2026-09；季度 2026Q3；年 2026；起止 2026-07~2026-09"     # 核算期间的写法提示
COOKIE = "bonus_session"
SESSION_SECONDS = 8 * 3600       # 登录 8 小时后要重新登录
MAX_FAILURES, LOCK_SECONDS = 5, 300   # 同一用户名 5 分钟内输错 5 次，暂停登录
# A browser status/list refresh is not a calculation readback. Large cases
# include full per-object traces; never decode all of them for the case list.
MAX_BROWSE_SNAPSHOT_BYTES = 8 * 1024 * 1024
ROLE_NAMES = {"editor": "经办", "approver": "审批"}
DETAIL_NAMES = {"name": "名称", "file": "文件", "new": "从头开始", "round": "轮次", "status": "状态", "error": "错误",
                "question": "问题", "answer": "答复", "note": "说明", "reason": "原因", "run": "批次", "pools": "奖金池",
                "data": "数据", "sha256": "sha256", "size": "字节", "template": "模板",
                "scenario": "场景", "mode": "模式", "version": "规则版本", "removed": "删除条数", "period": "核算期间"}
MAX_UPLOAD = 50 * 1024 * 1024
CID = re.compile(r"^[0-9a-f]{12}$")
OTHER = "__other__"
QUESTIONS_HEAD = ("# 财务答复：在 answer 里填选项序号（从 0 开始）或直接写文字；有补充材料放进材料文件夹，\n"
                  "# 然后用同一个输出目录再运行一次，智能体会从这一轮接着做（不用 --answers）\n")


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


# ---------------- 用户 ----------------
def hash_password(pw: str, iterations: int = 240_000) -> str:
    salt = secrets.token_bytes(16)
    h = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${h.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        algo, it, salt, h = stored.split("$")
    except ValueError:
        return False
    if algo != "pbkdf2_sha256":
        return False
    got = hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), int(it))
    return hmac.compare_digest(got.hex(), h)


class Users:
    def __init__(self, path: Path):
        self.path = Path(path)

    def load(self) -> dict:
        return (yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}) if self.path.exists() else {}

    def _save(self, users: dict) -> None:
        from bonus_agent.infra.atomic import write_text
        write_text(self.path, yaml.safe_dump(users, allow_unicode=True, sort_keys=True))
        self.path.chmod(0o600)

    def add(self, name: str, password: str, roles: list[str], display: str = "") -> None:
        bad = [r for r in roles if r not in ROLES]
        if bad:
            raise ValueError(f"没有角色 {bad}，可选：{list(ROLES)}")
        if not re.fullmatch(r"[\w.\-@]{1,64}", name):
            raise ValueError("用户名只能用字母（含中文）、数字、下划线、点、减号、@")
        if len(password) < 8:
            raise ValueError("口令至少 8 位")
        with cs.case_lock(self.path.parent / '.account-admin'):
            users = self.load()
            users[name] = {"password": hash_password(password), "roles": roles, "display": display or name}
            self._save(users)

    def single(self, name: str) -> Path | None:
        """Keep one existing login, preserving its password and audit identity.

        Server requests reload the active file, so removed accounts' sessions
        cease to work immediately. The backup is not an active account store.
        """
        with cs.case_lock(self.path.parent / '.account-admin'):
            users=self.load()
            if name not in users or not isinstance(users[name],dict) or not users[name].get('password'):
                raise ValueError(f'要保留的现有账号不存在：{name}')
            retained={**users[name], 'roles': list(ROLES)}
            target={name:retained}
            if users==target:return None
            backup=self.path.with_name(f'.users-before-single-{datetime.now().strftime("%Y%m%d-%H%M%S")}-{secrets.token_hex(3)}.yaml')
            shutil.copy2(self.path,backup);backup.chmod(0o600)
            self._save(target)
            if self.load()!=target:
                from bonus_agent.infra.atomic import write_text
                write_text(self.path,backup.read_text(encoding='utf8'))
                raise ValueError('单账号配置回读失败，已恢复原配置。')
            return backup

    def check(self, name: str, password: str) -> dict | None:
        u = self.load().get(name)
        if not u or not check_password(password, u.get("password", "")):
            return None
        return {"name": name, "display": u.get("display") or name, "roles": list(u.get("roles") or [])}


# ---------------- 案卷存储 ----------------
class Store:
    def __init__(self, root: Path):
        self.root = Path(root)
        (self.root / "cases").mkdir(parents=True, exist_ok=True)
        key = self.root / "secret.key"
        if not key.exists():
            key.write_text(secrets.token_hex(32), encoding="utf-8")
            key.chmod(0o600)
        self.secret = key.read_text(encoding="utf-8").strip().encode()
        self.users = Users(self.root / "users.yaml")

    def dir(self, cid: str) -> Path:
        d = self.root / "cases" / cid
        if not CID.match(cid) or not d.is_dir():
            raise KeyError(cid)
        return d

    def create(self, name: str, by: str, scenario: str | None = None, mode: str = "author", memory: bool = True,
               period: str | None = None, execution: str | None = None, award_target: str = '', organization_scope: str = '', *,
               owner_id='', agent_user='', creation_key=None, creation_digest=None, controller='internal') -> str:
        """scenario 为空：通用流程（不分场景）。mode：author 编制（智能体起草规则）/ compute 计算（按已发布的规则版本）。"""
        if mode not in MODES or (mode == "compute" and not scenario):
            raise ValueError("计算模式要选场景")
        cid = secrets.token_hex(6)
        d = self.root / "cases" / cid
        for sub in ("materials", "expected", "out", "runs"):
            (d / sub).mkdir(parents=True)
        meta = {"name": name, "created": now(), "created_by": by,
                **({"scenario": scenario, "mode": mode, "memory": memory} if scenario else {}),
                **({'execution':execution} if execution and mode=='author' else {}),
                **({'award_target':award_target} if award_target else {}),
                **({'organization_scope':organization_scope} if organization_scope else {}),
                **({'owner_id':owner_id} if owner_id else {}),
                **({'controller':controller} if controller=='external' else {}),
                **({'agent_user':agent_user, 'creation_key':creation_key, 'creation_digest':creation_digest} if agent_user else {}),
                **({"period": period} if period else {})}
        (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        self.audit(cid, by, "新建案卷", name=name, **({"scenario": scenario, "mode": MODES[mode]} if scenario else {}))
        return cid

    def save_meta(self, cid: str, meta: dict) -> None:
        from bonus_agent.infra.atomic import write_text
        write_text(self.dir(cid)/"meta.json",json.dumps(meta,ensure_ascii=False))

    def meta(self, cid: str) -> dict:
        return effective_settings(json.loads((self.dir(cid)/"meta.json").read_text(encoding="utf-8")))

    def _case_overview(self, d: Path) -> dict | None:
        """Display-only status, never used for approval or a calculation."""
        path = d / 'out' / cs.CASE_FILE
        if path.is_file() and path.stat().st_size > MAX_BROWSE_SNAPSHOT_BYTES:
            # Legacy large snapshots need no migration or full JSON load to
            # open the list. Label the actual audit entry as a historical hint.
            last = None
            try:
                for event in self.audit_log(d.name):
                    if event.get('action') == '本轮结束' and isinstance(event.get('round'), int):
                        last = {'n': event['round'], 'status': event.get('status')}
                    elif last and event.get('action') == '确认核算总额' and last.get('status') == 'AWAITING_TOTAL_CONFIRMATION':
                        last['status'] = 'APPROVED'
                    elif last and event.get('action') == '确认结果' and event.get('round') == last['n'] and last.get('status') == 'OK':
                        last['confirmed'] = True
            except (OSError, ValueError):
                last = None
            return {'_overview_only': True, 'rounds': [last] if last else []}
        try:
            saved = cs.load_case(d / 'out',lightweight=True)
        except (OSError, ValueError):
            return {'_overview_only': True, 'rounds': []}
        live = _display_checkpoint(d / 'out', newer_than=path)
        if live and (progress := _newer_progress(live, saved, cr.active_id(cr.load(d / 'out')))):
            return {'rounds': [progress]}
        if not saved or not saved.get('rounds'):
            return None
        last = saved['rounds'][-1]
        status = (cr.state_of(saved) or {}).get('status') or last.get('status')
        # Do not retain every case's full parsed calculation state in memory.
        return {'rounds': [{'n': last['n'], 'status': status, 'confirmed': last.get('confirmed')}]}

    def cases(self, *, running: Iterable[str] = ()) -> list[tuple[str, dict, dict | None]]:
        skip = set(running)
        out = []
        for d in sorted((self.root / "cases").iterdir(), key=lambda p: p.stat().st_mtime, reverse=True):
            if CID.match(d.name) and (d / "meta.json").exists():
                out.append((d.name, self.meta(d.name), None if d.name in skip else self._case_overview(d)))
        return out

    def audit(self, cid: str, user: str, action: str, **detail) -> None:
        with (self.root / "cases" / cid / "audit.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now(), "user": user, "action": action, **detail}, ensure_ascii=False) + "\n")

    def audit_log(self, cid: str) -> list[dict]:
        p = self.dir(cid) / "audit.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x] if p.exists() else []

    def chat(self, cid: str) -> list[dict]:
        p = self.dir(cid) / "chat.jsonl"
        return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x] if p.exists() else []

    def chat_add(self, cid: str, role: str, user: str, text: str) -> None:
        with (self.root / "cases" / cid / "chat.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps({"at": now(), "role": role, "user": user, "text": text}, ensure_ascii=False) + "\n")

    def csrf(self, user: str) -> str:
        return hmac.new(self.secret, f"csrf:{user}".encode(), hashlib.sha256).hexdigest()[:32]


def _unfinished(out: Path) -> bool:
    """还没有完成过的案卷，或最近一轮失败 / 中断：财务发的文字应当作为说明接着处理，而不是只回答问题。"""
    case = cs.load_case(out)
    rounds = (case or {}).get("rounds") or []
    return not rounds or rounds[-1].get("status") in (None, "FAILED")




def inside(base: Path, rel: str) -> Path:
    p = (base / rel).resolve()
    if not p.is_relative_to(base.resolve()) or not p.is_file():
        raise KeyError(rel)
    return p


# ---------------- 后台运行 ----------------
@dataclass
class Job:
    cid: str
    by: str
    started: str = field(default_factory=now)
    status: str = "running"         # running / done / failed
    result: str = ""                # 本轮状态：OK / NEEDS_CONFIRMATION / FAILED
    message: str = ""
    steps: list[str] = field(default_factory=list)
    thread: threading.Thread | None = None
    cancel: bool = False            # 页面上点了「停止」：下一步开始前停下
    phase: str = "calculation"     # approval / calculation; local work also has visible progress
    updated_at: str = field(default_factory=now)
    tokens: int = 0
    review_tokens: int = 0
    scope_total: int = 0
    scope_done: set = field(default_factory=set)
    scope_reused: set = field(default_factory=set)
    rule_total: int | None = None
    rule_done: set = field(default_factory=set)
    local_rows: int = 0
    retained: int = 0
    revisions: int = 0
    run_id: str = field(default_factory=lambda: secrets.token_hex(8))
    external: object | None = None


def record_review_progress(job, step):
    """Only completed receipts count. A successful API call may request changes."""
    amount=(getattr(step,'tokens_in',0) or 0)+(getattr(step,'tokens_out',0) or 0)
    job.tokens+=amount
    name=step.tool
    if '/独立复核' in name:
        job.review_tokens+=amount
    if name.endswith('/范围与公式冲突'):
        return '同一条公式的适用范围有分歧，正在核对对应制度、原文和已答复内容。'
    if not step.ok or not (name.startswith('adaptive/') or name.endswith('/独立复核')):
        return ''
    try:
        result=json.loads(step.result)
    except (ValueError,TypeError):
        return ''
    if not isinstance(result,dict):
        return ''
    if name=='adaptive/award_scope/plan':
        job.scope_total=result['batches']
        job.scope_done.clear()
        job.scope_reused.clear()
        job.rule_total=None
    elif name=='adaptive/rules/plan':
        job.rule_total=result['batches']
        job.rule_done.clear()
        job.local_rows=result['local_rows']
        job.retained=result['retained']
    elif name=='adaptive/rules/source_batch_split' and job.rule_total is not None:
        job.rule_total+=max(0,len(result.get('new_batches',[]))-1)
    elif name.endswith('/独立复核') and result.get('status')=='REVISE':
        job.revisions+=1
        return '复核发现需要修改的内容，正在核对原文。'+str(result.get('reason') or '')[:200]
    elif (isinstance(result.get('receipt'),dict) and result['receipt'].get('status')=='PASS') or result.get('reused') is True:
        if re.fullmatch(r'adaptive/award_scope/\d+',name):
            job.scope_done.add(name)
            if result.get('reused') or result.get('recovered'):
                job.scope_reused.add(name)
        elif re.fullmatch(r'adaptive/rules/[a-f0-9]+',name):
            job.rule_done.add(name)
    return ''


class Runner:
    """每个案卷同时只跑一轮；全局最多同时跑 max_parallel 轮（大模型调用量大）。"""

    def __init__(self, store: Store, llm_factory: Callable[[], object], max_parallel: int = 2, max_steps: int = DEFAULT_MODEL_STEPS,
                 max_tokens: int = 4_000_000, auto_continue: int = MAX_STEP_CONTINUATIONS, registry=None, *,
                 unlimited_case_tokens: Iterable[str] = (), case_token_limits: Iterable[str] = (),
                 auto_timeout_recovery: bool=True,max_seconds: float=DEFAULT_JOB_SECONDS):
        from bonus_agent.scenarios import Registry
        self.store, self.llm_factory = store, llm_factory
        self.registry = registry or Registry([store.root / "scenarios"])
        self.auto_continue = auto_continue      # 步数用完时的接续上限；卡住不接续，tokens/时间按整个作业累计
        self.jobs: dict[str, Job] = {}
        self.lock = threading.RLock()
        self._gates = {}
        self.slots = threading.Semaphore(max_parallel)
        self.max_steps, self.max_tokens = max_steps, max_tokens
        self.auto_timeout_recovery=auto_timeout_recovery
        import math
        if not isinstance(max_seconds,(int,float)) or isinstance(max_seconds,bool) or not math.isfinite(max_seconds) or max_seconds<0:
            raise ValueError('作业秒数须为非负有限值；0表示不设整案墙时')
        self.max_seconds=max_seconds
        self.unlimited_case_tokens = frozenset(unlimited_case_tokens)
        if any(not CID.fullmatch(cid) for cid in self.unlimited_case_tokens):
            raise ValueError("--unlimited-case-tokens 须填写 12 位案卷编号")

        self.case_token_limits: dict[str, int] = {}
        for entry in case_token_limits:
            spec = re.fullmatch(r"([0-9a-f]{12})=([1-9][0-9]*)", entry.strip()) if isinstance(entry, str) else None
            if not spec:
                raise ValueError("单案额度请填写 12 位案卷编号=正整数，单位为 tokens。")
            cid, limit = spec.groups()
            if cid in self.case_token_limits or cid in self.unlimited_case_tokens:
                raise ValueError(f"案卷 {cid} 有重复或冲突的额度设置，请只保留一个上限。")
            self.case_token_limits[cid] = int(limit)

    def token_limit(self, cid: str) -> int | None:
        if cid in self.unlimited_case_tokens:
            return None
        return self.case_token_limits.get(cid, self.max_tokens)

    def period_report(self, cid: str, meta: dict) -> dict | None:
        from bonus_agent.scenarios import ScenarioError
        from bonus_agent.scenarios.identity import is_adaptive_execution
        required = meta.get('execution')=='adaptive'
        if meta.get('scenario'):
            try:
                required = required or is_adaptive_execution(self.registry.get(meta['scenario']).execution)
            except ScenarioError:
                pass  # The normal scenario loader reports the actual configuration error.
        if required and not meta.get('period') and (self.store.dir(cid)/'out'/cs.CASE_FILE).is_file():
            # A migrated/imported historical workflow retains its actual
            # old approval contract, even if its surrounding case metadata
            # was created by the new author UI. No new adaptive calculation
            # is initiated without an explicit period.
            old=cs.load_case(self.store.dir(cid)/'out',lightweight=True) or {}
            workspace=old.get('workspace') or {}
            if workspace and not workspace.get('workflow',{}).get('fixed_commission'):required=False
        return check_period_files(active_material_paths(self.store.dir(cid)), effective_settings(meta), require_period=required)

    def gate(self, cid):
        with self.lock:
            return self._gates.setdefault(cid, threading.RLock())

    def running(self, cid: str) -> bool:
        j = self.jobs.get(cid)
        return j is not None and (j.status == "running" or bool(j.thread and j.thread.is_alive()))

    def _tracked(self, job, operation, *args):
        try:
            operation(job, *args)
        finally:
            if job.status == 'running':
                job.status = 'failed'
            save_job(self.store, job)

    def _reserve(self, cid: str, user: str, *, phase: str = 'calculation', message: str = '') -> Job:
        if self.store.meta(cid).get("mode") == "compute":
            raise RuntimeError("计算模式的案卷按已发布的规则版本计算，不运行智能体")
        with self.gate(cid):
            if self.running(cid):
                raise RuntimeError("这个案卷正在运行，请等本轮结束")
            if phase == 'calculation' and pending_materials(self.store.dir(cid), self.store.meta(cid)) is not None:
                raise RuntimeError("请先核对本批材料清单并确认已传齐。未启动核算。")
            job = Job(cid, user, phase=phase, message=message)
            if self.store.meta(cid).get('controller') == 'external':
                from bonus_agent.external_author import NodeChannel
                if not getattr(self, 'agent', None):
                    raise RuntimeError('未启用 MCP，请先切换到网页编制。')
                self.agent._access(cid)
                job.external = NodeChannel(self, job)
            save_job(self.store, job)
            with self.lock:
                self.jobs[cid] = job
            return job

    @staticmethod
    def _progress(job: Job, message: str, *, phase: str | None = None) -> None:
        if phase is not None:
            job.phase = phase
        job.message = message
        job.updated_at = now()

    def start(self, cid: str, user: str, new: bool = False, message: str | None = None,
              instruction: str | None = None) -> Job:
        """message：对话（提问或修改）；instruction：随上传材料附的说明，按正常一轮处理。"""
        job = self._reserve(cid, user, message='已收到运行请求，正在准备核算')
        try:
            if message:
                self.store.chat_add(cid, "user", user, message)
                self.store.audit(cid, user, "对话", text=message[:200])
            else:
                self.store.audit(cid, user, "运行下一轮", new=new)
            job.thread = threading.Thread(target=self._tracked, args=(job, self._run, new, message, instruction), daemon=True)
            job.thread.start()
        except Exception as err:
            self._progress(job, f'后台任务启动失败：{err}')
            job.status = 'failed'
            save_job(self.store, job)
            raise RuntimeError(job.message) from err
        return job

    def start_confirmation(self, cid: str, user: str, scheme: str, digest: str) -> Job:
        """Accept the actual human approval request immediately. The original
        complete, locked confirmation/recalculation still runs in a worker.
        Reserve one job across approval and personnel calculation so a repeated
        browser submit cannot create another run in between.
        """
        job = self._reserve(cid, user, phase='approval', message='已收到总额确认请求，等待后台复算')
        try:
            self.store.audit(cid, user, '提交总额确认', scheme=scheme, digest=digest)
            job.thread = threading.Thread(target=self._tracked, args=(job, self._confirm_and_run, scheme, digest), daemon=True)
            job.thread.start()
        except Exception as err:
            self._progress(job, f'后台确认任务启动失败：{err}')
            job.status = 'failed'
            save_job(self.store, job)
            raise RuntimeError(job.message) from err
        return job

    def _confirm_and_run(self, job: Job, scheme: str, digest: str) -> None:
        try:
            d = self.store.dir(job.cid)
            with self.slots:
                if job.cancel:
                    self._progress(job, '已停止，尚未执行本次总额确认')
                    job.status = 'done'
                    return
                self._progress(job, '正在本地逐项复算并核验你确认的金额版本；这一阶段不发送模型请求')
                meta = self.store.meta(job.cid)
                check = self.period_report(job.cid, meta)
                if check and meta.get('period_confirmation') != check['signature']:
                    raise cs.ConfirmError('当前核算期间与材料说明不同，请先确认本次核算设置')
                result = cs.confirm_totals(d / 'out', scheme, digest, job.by)
            if result.get('already_confirmed'):
                self._progress(job, '本版总额此前已确认，没有重复启动后续核算')
                job.result, job.status = 'APPROVED', 'done'
                return
            self.store.audit(job.cid, job.by, '确认核算总额', scheme=result['scheme'], digest=result['digest'])
            if job.cancel:
                self._progress(job, '本版总额已确认，按你的要求暂停，稍后可以继续')
                job.result, job.status = 'APPROVED', 'done'
                return
            self._progress(job, '总额已确认，正在复核归属和生成报表', phase='calculation')
            self.store.audit(job.cid, job.by, '运行下一轮', new=False)
            self._run(job, False)
        except Exception as err:
            self._progress(job, f'总额确认未完成：{err}')
            job.result, job.status = 'FAILED', 'failed'
            self.store.audit(job.cid, job.by, '总额确认被拒绝' if isinstance(err, cs.ConfirmError) else '总额确认任务中断', reason=str(err))

    @staticmethod
    def _step(job: Job, out: Path, n: int, s) -> None:
        cost = (f" | {getattr(s, 'at', '')} 模型 {getattr(s, 'model_secs', 0):.0f}s 工具 {getattr(s, 'secs', 0):.1f}s "
                f"tokens {getattr(s, 'tokens_in', 0)}/{getattr(s, 'tokens_out', 0)}" + (" 深度思考" if getattr(s, "deep", False) else "")
                if getattr(s, "at", "") else "")
        revision=record_review_progress(job,s)
        mark='待修正' if revision else ('✓' if s.ok else '✗')
        line = f"[{n:02d}] {s.tool} {mark}{cost} {(s.result.splitlines() or [''])[0][:160]}"
        job.steps.append(line)
        progress='正在执行核算节点，最近的已完成步骤见下方'
        if request_progress:=getattr(s,'args',{}).get('model_request_progress'):
            name=s.tool
            phase=('材料清单与真实来源盘点' if name.startswith('adaptive/source_inventory') else
                   '核对各份材料适用于哪个奖项' if name.startswith('adaptive/award_scope/') else
                   '独立核对原文是否漏读' if name.startswith('adaptive/source_obligation_audit') else
                   '逐批提取并复核本批规则' if name.startswith('adaptive/rules/') else
                   '确定主对象、业务键及实际参与记录' if name.startswith('scope_mapping') else
                   '补充材料与关联完整性核验' if name.startswith('reference_mapping') else
                   '按实际指标依赖核算及独立复核')
            progress=f"{phase}；本轮模型请求 {request_progress['used']}/{request_progress['limit']} 次，已记录 {n} 条处理记录（日志与本地校验不占请求额度）"
        if not s.ok:
            try:record=json.loads(s.result)
            except (TypeError,ValueError):record={}
            if isinstance(record,dict):
                diagnostic=record.get('diagnostic')
                if isinstance(diagnostic,dict) and diagnostic.get('identified'):
                    from bonus_agent.adaptive_diagnostics import describe_adaptive_failure
                    guide=describe_adaptive_failure(diagnostic)
                    progress='发现具体核算问题：'+guide['cause']+(' 已保存反例，当前有限纠错结束。' if (diagnostic.get('details') or {}).get('local_attempts_exhausted') else
                        ' 程序将按该反例核对并修复责任节点；若无新的有效证据，不会反复尝试。')
                    if guide.get('recommendation'):progress+=' 修改建议：'+guide['recommendation']
                elif s.tool=='stop' and record.get('cause'):
                    progress='已保存本轮停止原因：'+str(record['cause'])
        elif s.tool.endswith(('/审核修复方案','/修复待深度复核','/修复已深度核验')):
            try:record=json.loads(s.result)
            except (TypeError,ValueError):record={}
            plan=record.get('plan',{}) if isinstance(record,dict) else {}
            if plan.get('recommendation'):
                stage='修改后的合同已通过独立深度复核' if s.tool.endswith('/修复已深度核验') else '已完成局部校验，正在重新深度审核' if s.tool.endswith('/修复待深度复核') else '深度审核已给出具体修改建议'
                progress=stage+'：'+plan['recommendation']
        update=revision or progress
        if review:=getattr(s,'args',{}).get('mapping_review_progress'):
            source={'scope_mapping':'核算范围','reference_mapping':'辅助表关联','adaptive/roster/mapping':'人员名单'}.get(
                s.tool.split('/review_facets/')[0],'数据绑定')
            part={'fields':'列和取值','structure':'表结构和关联','small_table':'单表字段与关联','source':'取数范围','global':'跨表一致性'}.get(
                review['kind'],'数据依据')
            if s.ok and not revision and s.tool.endswith('/重验'):
                update='本组材料和依据未变，已复用通过的审核记录。'
            elif s.ok and not revision and s.tool.endswith('/独立复核'):
                update='已收到本组复核意见，继续核对。'
            update=f"{source}，第 {review['position']} / {review['total']} 组（{part}）。{update}"
        Runner._progress(job,update)
        try:     # 逐步落盘：强制关掉服务时也留下过程，便于排查
            with open(out / "running_steps.txt", "a" if n > 1 else "w", encoding="utf-8") as f:
                f.write(f"{line}\n    思考：{(getattr(s, 'thought', '') or '（没写）')[:600]}\n"
                        f"    行动：{s.tool} {json.dumps(s.args, ensure_ascii=False)[:600]}\n    观察：{s.result[:600]}\n")
        except OSError:
            pass

    def _run(self, job: Job, new: bool, message: str | None = None, instruction: str | None = None) -> None:
        from bonus_agent.agent import run_agent
        from bonus_agent.recovery import RunBudget

        d = self.store.dir(job.cid)
        try:
            self._progress(job, '正在检查本次核算期间与材料')
            meta = self.store.meta(job.cid)
            # Check an explicitly declared material period before constructing
            # a model client or spending any model budget. Keep the original
            # instructions if the user changes only the case settings.
            from bonus_agent.infra.atomic import write_text
            role_file=d/'material_preflight.json'
            role_pending=json.loads(role_file.read_text(encoding='utf-8')) if role_file.is_file() else {}
            roles=material_role_report(d)
            materials=active_material_paths(d)
            role_wait=bool(roles['reports'] or roles['stale'] or roles['errors'] or not materials)
            original_digest=role_source_digest(d,roles) if role_wait or role_pending.get('waiting') else None
            if role_pending.get('waiting') and role_pending.get('original_digest')==original_digest and not new and not instruction and not message:
                instruction=role_pending.get('instruction');message=role_pending.get('message')
            if role_wait:
                lines=[reference_explanation(r) for r in roles['reports']]
                lines += [f'《{r["source_file"]}》原件、归档或输入视图已变化，旧的材料用途确认不能继续使用。' for r in roles['stale']]
                lines += [r['message'] for r in roles['errors']]
                if not materials:lines.append('当前没有可用于本次核算的业务材料。')
                said='\n'.join(lines)
                write_text(role_file,json.dumps({'waiting':True,'instruction':instruction,'message':message,'original_digest':original_digest},ensure_ascii=False))
                if not self.store.chat(job.cid) or self.store.chat(job.cid)[-1].get('text')!=said:
                    self.store.chat_add(job.cid,'agent','智能体',said)
                self.store.audit(job.cid,job.by,'材料用途待确认或文件待补正',files=[r['file'] for r in roles['reports']],
                    stale=[r['source_file'] for r in roles['stale']],errors=[r['file'] for r in roles['errors']],model_requests=0)
                job.result,job.message,job.status='NEEDS_MATERIALS','先处理实际材料用途或文件问题；未调用模型','done'
                return
            if role_pending.get('waiting'):write_text(role_file,json.dumps({'waiting':False}))
            settings_file = d / 'settings_preflight.json'
            pending = json.loads(settings_file.read_text(encoding='utf-8')) if settings_file.is_file() else {}
            settings = self.period_report(job.cid, meta)
            if pending.get('waiting') and pending.get('materials_digest') == (settings['materials_digest'] if settings else evidence_hash(cs.fingerprint(materials))):
                if not instruction and not message:
                    instruction = pending.get('instruction')
                    message = pending.get('message')
            if settings and meta.get('period_confirmation') != settings['signature']:
                write_text(settings_file, json.dumps({'waiting': True, 'materials_digest': settings['materials_digest'],
                    'instruction': instruction, 'message': message, 'signature': settings['signature']}, ensure_ascii=False))
                said = settings_explanation(settings)
                if not self.store.chat(job.cid) or self.store.chat(job.cid)[-1].get('text') != said:
                    self.store.chat_add(job.cid, 'agent', '智能体', said)
                self.store.audit(job.cid, job.by, '核算设置待确认', period=settings['selected'], material_periods=settings['declared'],
                                 sources=settings['sources'], model_requests=0)
                job.result, job.message, job.status = 'NEEDS_SETTINGS', '核算期间与材料说明不同，等待确认设置', 'done'
                return
            if pending.get('waiting'):
                write_text(settings_file, json.dumps({'waiting': False}, ensure_ascii=False))
            scenario = None
            if meta.get('execution')=='adaptive' or meta.get('scenario') or new:
                from bonus_agent.scenarios.context import prepare_author_case
                scenario = prepare_author_case(self.registry,meta.get('scenario'),materials,d/'out',use_memory=meta.get('memory',True),
                    period=meta.get('period'),resume=not new,award_target=meta.get('award_target'),organization_scope=meta.get('organization_scope'))
            if scenario:
                scenario.period_confirmation=meta.get('period_confirmation','')
                if getattr(scenario,'business_scope',None) and not meta.get('organization_scope'):
                    meta['organization_scope']=scenario.business_scope['organization']
                    self.store.save_meta(job.cid,meta)
            budget_dir = d / ".model_budget"
            self._progress(job, '等待后台执行资源')
            with self.slots, cs.case_lock(budget_dir):
                self._progress(job, '正在加载材料与已保存的计算合同，重验本版核算依赖；本地复算可能需要一些时间')
                llm = self.llm_factory()
                if job.external:
                    from bonus_agent.external_author import ExternalAuthor
                    llm = ExternalAuthor(llm, job.external)
                max_tokens = self.token_limit(job.cid)
                budget = RunBudget.for_case(budget_dir / "usage.json", d / "out",
                                            llm.usage.prompt_tokens + llm.usage.completion_tokens, max_tokens,
                                            auto_timeout_recovery=self.auto_timeout_recovery,max_seconds=self.max_seconds)
                if error := budget.check(llm):
                    raise RuntimeError(error)
                ar = run_agent(llm, materials, d / "out", resume=not new, max_steps=self.max_steps,
                               max_tokens=max_tokens, message=message, by=job.by,
                               chat=self.store.chat(job.cid)[:-1] if message else self.store.chat(job.cid),
                               on_step=lambda n, s: self._step(job, d / "out", n, s), should_stop=lambda: job.cancel,
                               instruction=instruction, scenario=scenario, period=meta.get("period"), run_budget=budget)
                auto = 0
                # 仅步数用完允许续跑；重复失败和无进展是终止条件，不能在外层清零重试。
                while not message and not instruction and self.max_steps>0 and auto < self.auto_continue and retryable(ar.error) and not job.cancel and not budget.check(llm):
                    auto += 1
                    self.store.audit(job.cid, job.by, "本轮结束", round=ar.round, status=ar.status, error=ar.error)
                    self.store.chat_add(job.cid, "agent", "智能体",
                                        f"第 {ar.round} 轮没做完（{to_text(ar.error).splitlines()[0]}），"
                                        f"程序自动接着做第 {ar.round + 1} 轮（自动接续第 {auto} 次，最多 {self.auto_continue} 次）。")
                    self.store.audit(job.cid, job.by, "自动接续", round=ar.round + 1)
                    ar = run_agent(llm, materials, d / "out", resume=True, max_steps=self.max_steps,
                                   max_tokens=max_tokens, by=job.by, chat=self.store.chat(job.cid),
                                   on_step=lambda n, s: self._step(job, d / "out", n, s), should_stop=lambda: job.cancel,
                                   scenario=scenario, period=meta.get("period"), run_budget=budget)
                budget.persist()
                expected = sorted((d / "expected").glob("*.xlsx"))
                if not expected:
                    # User-confirmed reference originals are local-only.
                    # A separately uploaded expected workbook takes priority.
                    candidates=[d/r['reference_archive'] for r in roles['active'] if r.get('reference_archive')]
                    if len(candidates)==1:expected=candidates
                if expected and ar.results:
                    from bonus_agent.compare import compare_expected, report
                    try:lines = report(compare_expected(ar.results, expected[0]))
                    except Exception as exc:
                        # This is a separate, local acceptance comparison.
                        # A malformed/ambiguous expected file cannot erase a
                        # successful formal calculation, nor certify it.
                        lines=[f'参考文件《{expected[0].name}》未能完成独立比对：{type(exc).__name__}: {exc}。本次正式金额状态未由此改变；请核对参考文件、人员/项目编号及金额列。']
                    text = "\n".join(lines) + "\n"
                    (d / "out" / "expected_check.txt").write_text(text, encoding="utf-8")
                    hist = d / "out" / "history" / f"第{ar.round}轮"     # 每轮的核对结果随该轮存档
                    if ar.outputs and hist.is_dir():
                        (hist / "expected_check.txt").write_text(text, encoding="utf-8")
            job.status, job.result = "done", ar.status
            job.message = {"OK": "已出结果，请核对", "NEEDS_CONFIRMATION": f"有 {len(ar.pending)} 个问题等答复，本轮不出结果",
                           "AWAITING_TOTAL_CONFIRMATION":"总额已独立复核，等待财务确认后继续人员分配",
                           "AWAITING_REVIEW":"独立复核未完成，已保留工作区；恢复复核后才能继续"
                           }.get(ar.status, f"未完成：{ar.error}")
            if ar.status=='AWAITING_TOTAL_CONFIRMATION' and _team_only((getattr(ar.ws,'workflow',{}) or {}).get('fixed_commission',{})):
                job.message='团队总额已复核，确认后生成汇总报表'
            if message:
                made = bool(ar.outputs)          # 对话里改了东西才会生成新的一轮
                note = (f"\n\n（已按修改生成第 {ar.round} 轮" + ("" if ar.error else f"：{job.message}") + "）" if made else "")
                self.store.chat_add(job.cid, "agent", "智能体", (ar.reply or (f"（没有完成）{to_text(ar.error, diagnosis=ar.failure_context)}" if ar.error else f"（已处理：{ar.ws.summary or job.message}）")) + note)
                if not made:
                    job.result, job.message = "", "已回复"
            else:                                # 每轮的结果都在对话里交代：没完成先说原因，再说需要什么帮助
                self.store.chat_add(job.cid, "agent", "智能体", round_text(ar, external=bool(job.external)))
            if ar.outputs or not message:
                self.store.audit(job.cid, job.by, "本轮结束", round=ar.round, status=ar.status, error=ar.error)
        except Exception as e:  # 失败要如实显示，不能当作完成
            job.status, job.message = "failed", f"运行失败：{e}"
            self.store.chat_add(job.cid, "agent", "智能体", f"这一轮（{job.started[11:16]} 开始）中断了。\n{to_text(f'{type(e).__name__}: {e}')}")
            self.store.audit(job.cid, job.by, "本轮失败", error=str(e))


OUT_GROUPS = ("给财务核对", "留档：计算口径（确认后作为模板，每期复用）", "排查用（开发看）")


def output_kind(name: str) -> tuple[str, str]:
    """输出文件属于哪一类、有什么用。"""
    if name == "总额预核算.xlsx":
        return OUT_GROUPS[0], "预核算总额、逐对象金额和公式来源"
    if name == '修订差异.xlsx':
        return OUT_GROUPS[0], '新旧总额、逐项目指标、人员、规则及财务反馈处理结论'
    if name == 'commission_revisions.json':
        return OUT_GROUPS[1], '财务反馈历史与规则、人员修订记录'
    if name == "result.xlsx":
        return OUT_GROUPS[0], "奖金结果（有多个方案时是总览）"
    if name.startswith("result_") and name.endswith(".xlsx"):
        return OUT_GROUPS[0], f"方案 {name[7:-5]} 的逐人结果和计算过程"
    if name == "口径单.json":
        return OUT_GROUPS[0], "口径单：规则逐条翻译成大白话，在本页「口径单」里逐条确认"
    if name == "口径确认.json":
        return OUT_GROUPS[1], "口径单的确认记录（谁、何时、确认或有误）"
    if name.startswith("待确认问题"):
        return OUT_GROUPS[0], "需要你答复的问题"
    if name.startswith("rules"):
        return OUT_GROUPS[1], "计算规则（参数、公式、分配层级）"
    if name == "mapping.yaml":
        return OUT_GROUPS[1], "数据表和 Excel 列的对应关系"
    if name == "questions.yaml":
        return OUT_GROUPS[1], "问题和你的答复记录"
    if name.startswith("adjust"):
        return OUT_GROUPS[1], "人工调整记录"
    return OUT_GROUPS[2], {"agent_log.json": "智能体每一步的完整记录", "running_steps.txt": "运行过程（逐步落盘）",
                           "results.json": "全部金额明细（应得、暂缓、抵扣、超发、实发），可用程序逐分核对",
                           "expected_check.txt": "和期望结果的核对"}.get(name, "")


def round_text(ar, *, external=False) -> str:
    """每轮结束时在对话里的交代。财务的说明里带了提问时，智能体的回答放在最前面（没算完也显示）。"""
    from bonus_agent.agent import ANSWER_NOTE
    answer = (getattr(getattr(ar, "ws", None), "notes", None) or {}).get(ANSWER_NOTE, "")
    text = _round_status(ar) + usage_text(getattr(ar, "usage", None), external=external)
    return f"{answer}\n\n{text}" if answer else text


def _server_usage_footer(text: str) -> str:
    """Scope only automatically generated usage lines, including legacy chat entries."""
    if EXTERNAL_BUDGET_NOTE in text:
        return text
    return (text.replace("案卷累计已报告用量 ", "核算服务累计已报告用量 ")
                .replace("。剩余额度 ", "。核算服务剩余额度 ") + "\n" + EXTERNAL_BUDGET_NOTE)


def usage_text(u: dict | None, *, external=False) -> str:
    """一轮的用时和用量，附在每轮的交代后面。"""
    if not u:
        return ""
    budget = u.get("budget") or {}
    case_usage = ""
    if budget.get("scope") == "case":
        case_usage = f"\n案卷累计已报告用量 {budget['actual_used_tokens']:,} tokens。"
        if budget["unconfirmed_reserved_tokens"]:
            case_usage += f"另有 {budget['unconfirmed_reserved_tokens']:,} tokens 用量待确认。"
        if budget["remaining_tokens"] is not None:
            case_usage += f"剩余额度 {budget['remaining_tokens']:,} tokens。"
    text = (f"\n（本轮用时 {u.get('secs', 0) // 60} 分 {u.get('secs', 0) % 60} 秒，{u.get('steps', 0)} 步"
            + (f"，其中深度思考 {u['deep_steps']} 步" if u.get("deep_steps") else "")
            + f"；调用模型 {u.get('calls', 0)} 次，输入 {u.get('prompt_tokens', 0):,} tokens"
            + (f"（其中命中缓存 {u['cached_tokens']:,}）" if u.get("cached_tokens") else "")
            + f"，输出 {u.get('completion_tokens', 0):,} tokens）" + case_usage)
    return _server_usage_footer(text) if external else text


def _round_status(ar) -> str:
    if ar.error:
        return f"第 {ar.round} 轮没做完。{to_text(ar.error, diagnosis=getattr(ar, 'failure_context', None))}"
    if ar.status == "NEEDS_CONFIRMATION":
        qs = [q for q in ar.pending][:8]
        def one(q):    # ar.pending 是 dict（model_dump）；原来按属性取，对话里显示成整段 dict
            get = q.get if isinstance(q, dict) else (lambda k, d=None: getattr(q, k, d))
            opts = get("options") or []
            evidence = [f"\n  《{x['file']}》：{x['quote']}" for x in get('evidence', []) if x.get('ok') and x.get('file') and x.get('quote')]
            return (f"- {get('id', '')} {get('text', q)}"
                    + ''.join(f'\n  {label} {value}' for label, value in diagnosis_items(get('diagnosis')))
                    + ''.join(evidence)
                    + "".join(f"\n  {chr(65 + i)}. {o}" for i, o in enumerate(opts[:6])))
        return (f"第 {ar.round} 轮暂停：有 {len(ar.pending)} 个问题需要你回答，回答前不出结果。\n"
                + "\n".join(one(q) for q in qs))
    if ar.status == 'AWAITING_TOTAL_CONFIRMATION':
        return f'第 {ar.round} 轮已完成基础金额和总额独立复核，尚待本版本总额确认，未生成正式人员结果。'
    if ar.status == 'AWAITING_REVIEW':
        reason=getattr(ar.ws,'workflow',{}).get('review_error',{}).get('error','')
        return f'第 {ar.round} 轮必要独立复核未完成，已保留工作区，尚未出正式金额。\n{reason}'
    return f"第 {ar.round} 轮已出结果，请核对。" + (f"\n{ar.ws.summary}" if getattr(ar.ws, "summary", "") else "")


def display_chat_text(message, rounds, *, external=False):
    """Render old automatic status messages using current explanations.

    Do not rewrite stored messages or replace a user's own words.
    """
    text = message['text']
    if message.get('role') != 'agent':
        return text
    # Keep the original scope of newly written external messages even if
    # the user later returns control to the built-in author.
    external = external or EXTERNAL_BUDGET_NOTE in text
    if external:
        footer = re.search(r'(?m)^(?:（本轮用时 |案卷累计已报告用量 )', text)
        if footer:
            text = text[:footer.start()] + _server_usage_footer(text[footer.start():])
    if match := re.search(r'(?:^|\n\n)第 (\d+) 轮没做完。', text):
        recorded = next((r for r in rounds if r.get('n') == int(match[1]) and r.get('error')), None)
        if recorded:
            prefix = text[:match.start()].rstrip()
            summary = f"第 {recorded['n']} 轮没做完。{to_text(recorded['error'], diagnosis=recorded.get('failure_context'))}"
            usage = usage_text(recorded.get('usage'), external=external)
            if external and not usage and footer:
                usage = '\n' + text[footer.start():]
            return (prefix + '\n\n' if prefix else '') + summary + usage
    if re.match(r'第 \d+ 轮(?:暂停|没做完)|（没有完成）|这一轮', text):
        return re.sub(r'(?m)^怎么(?:继续|回答)：[^\n]*\n?', '', text).rstrip()
    return text


def _formula_scope_failure(fixed):
    """Only diagnose an actual rejected deletion of an applicable formula."""
    from bonus_agent.rule_scope import scope_dispute,recipient_equation
    from bonus_agent.commission_chain import execution_profile, ADAPTIVE_MODE
    details=fixed['adaptive_diagnostic'].get('details') or {}
    if (details.get('failure_code')!='effective_repair_conflict'
            or not str(details.get('task','')).startswith('adaptive/rules/')):
        return None
    sources=fixed.get('adaptive_rule_sources',{})
    scope=fixed.get('award_scope_contract') or {}
    if not scope.get('target') or scope['target']!=fixed.get('award_target'):
        return None
    dispute=scope_dispute(scope,sources,details.get('effective_repair_conflicts',[]),'')
    if not dispute:
        return None
    first=dispute.details['scope_conflicts'][0]
    uid=first['actual_obligations'][0]['unit']
    unit=sources[uid]
    personal=recipient_equation(unit) and not fixed.get('adaptive_primary_grain')
    changed=bool(fixed.get('profile') and fixed['profile']!=execution_profile(ADAPTIVE_MODE))
    return dict(title='同一条公式，两次审核对适用范围的判断不同',category='program',
        guidance_version=1,failure_code='effective_repair_conflict',retry_blocked=True,version_changed=changed,
        item=f"《{unit['file']}》{unit['where']}",
        identified=f"原文写着“{unit['text']}”。范围审核认为它适用于“{scope['target']}”，后续审核又要求删去它。",
        cause='程序检查出原文确实有算式，不能直接删除。连续两次修改都没解决分歧，因此暂停了。',
        missing=('要分清团队奖金和个人分配。例如团队有 100 元，个人分得 20 元，团队奖金不会因此变成 120 元。'
                 if personal else '需要结合本批核算要求和相关答复，重新判断公式属于哪个奖项、在哪一步使用。'),
        impact='本轮尚未通过总额核验。已提交的答复仍保留。',source_evidence=[unit],
        advice=('程序已更新。点击“检查修复版本后续跑”，先核对相关规则和已答复内容，无需重新上传材料。'
                if changed else '已停止重复修改。请保留当前材料和答复，等待程序修复。'))


def _word_review_failure(fixed):
    """Explain a recorded pair of conflicting reviews with an actual native row."""
    from bonus_agent.source_review import compact
    from bonus_agent.commission_chain import execution_profile, ADAPTIVE_MODE
    diagnostic=fixed['adaptive_diagnostic']
    details=diagnostic.get('details') or {}
    scope=fixed.get('award_scope_contract') or {}
    target=fixed.get('award_target')
    if (details.get('failure_code')!='effective_repair_conflict' or not target or scope.get('target')!=target
            or not str(details.get('task','')).startswith('adaptive/rules/')):
        return None
    sources=fixed.get('adaptive_rule_sources',{})
    for record in fixed.get('source_obligation_reconciliations',{}).values():
        uid=record.get('unit')
        if not uid or uid not in diagnostic.get('rules',[]) or uid not in sources:
            continue
        original=sources[uid]
        if not original['file'].lower().endswith('.docx'):
            continue
        for tid,loc in scope.get('locations',{}).items():
            ids=loc.get('units',[])
            if uid not in ids or original['file']!=loc.get('file') or not re.fullmatch(r'T\d+',tid):
                continue
            for clause in (record.get('requested_source_interpretation') or {}).get('clauses',[]):
                quote=clause.get('quote','')
                if len(quote)<8 or compact(quote) not in compact(original['text']):
                    continue
                rows=[sources[k] for k in ids if k in sources and re.fullmatch(re.escape(tid)+r'R\d+',k)
                      and sources[k]['file']==original['file'] and compact(quote) in compact(sources[k]['text'])]
                if len(rows)!=1:
                    continue
                location=rows[0]['where'].removeprefix(original['file']+'/')
                if addr:=re.fullmatch(r'P\d+\.T(\d+)\.R(\d+)\.C\d+',location):
                    location=f'第{addr[1]}张表第{addr[2]}行'
                changed=bool(fixed.get('profile') and fixed['profile']!=execution_profile(ADAPTIVE_MODE))
                advice=('程序已更新。点击下方“检查修复版本后续跑”，程序会先核对原表和已保存的进度。'
                        if changed else '请保留当前材料与答复，等待程序修复后再续跑。')
                return dict(title='同一张表的两次审核结论不一致',category='program',guidance_version=1,
                    failure_code='effective_repair_conflict',retry_blocked=True,version_changed=changed,
                    item=f"《{original['file']}》的{location}，涉及“{target}”",
                    identified=f"同一张表的整表文字和逐行记录里都有“{quote[:180]}”。",
                    cause='审核时，对哪些内容应当用于本奖项，前后判断不一致。程序已停止重复修改。',
                    missing='需要按本次奖项逐行核对适用条款，避免把同一条规则算两次。当前没有要求你补填金额或费率。',
                    impact='本轮还没有通过总额核验。', source_evidence=[original,rows[0]],advice=advice)
    return None


def _answered_scope_failure(fixed):
    """Trace a recursive conflict to the customer's original decision."""
    from bonus_agent.commission_chain import execution_profile, ADAPTIVE_MODE
    from bonus_agent.scope_decisions import closed_choice, OPTIONS, SCOPE
    details=fixed['adaptive_diagnostic'].get('details') or {}
    conflicts=details.get('scope_conflicts') or []
    if (details.get('failure_code')!='award_scope_context_conflict' or len(conflicts)!=1
            or details.get('target')!=fixed.get('award_target')):
        return None
    conflict=conflicts[0]
    for q in fixed.get('questions',[]):
        if (q.get('id')!=conflict.get('where') or conflict.get('file')!='本批实际财务答复'
                or conflict.get('group')!='Rans_'+str(q.get('id'))):
            continue
        d=closed_choice(q,fixed['award_target'],fixed.get('question_scope'))
        if (not d or d['answer'] not in OPTIONS[SCOPE] or not conflict.get('actual_obligations')
                or any(r.get('quote')!=d['answer'] or r.get('unit')!=conflict['group']
                       for r in conflict['actual_obligations'])):
            return None
        file, where=d['unit_location'].rsplit(' / ',1)
        position=f'第{where}段' if where.isdecimal() else where
        changed=bool(fixed.get('profile') and fixed['profile']!=execution_profile(ADAPTIVE_MODE))
        return dict(title='程序把已经确认的范围又当成了一条新规则',category='program',
            guidance_version=1,failure_code=details['failure_code'],retry_blocked=True,version_changed=changed,
            item=f'《{file}》{position}',identified=f'原文写着“{d["quote"]}”。你已选择“{d["answer"]}”。',
            cause='程序已经记录了这条答复，又要求另一轮审核把答复本身编成计算步骤，导致两次检查互相冲突。',
            missing='这条答复已保存，无需重复回答。重新核对时，程序会把它和对应原文一起检查。',
            impact='本轮停在规则核对，还没有算出本版总额。',
            advice=('程序已更新。点击“检查修复版本后续跑”，保留原材料和已提交的答复。'
                    if changed else '请保留材料和答复，等程序更新后再继续。'))
    return None


def current_failure_context(last, fixed, *, dispatch=False):
    """Restore source locations missing from old low-level diagnostics, without
    changing any recorded calculation, approval, or chat history."""
    if last.get("status") == "FAILED" and (last.get("error") or "").startswith("常驻 Agent 暂停编制"):
        from bonus_agent.external_author import WORKER_PAUSES, worker_pause_message
        for reason, (cause, advice) in WORKER_PAUSES.items():
            if last["error"] == worker_pause_message(reason):
                return dict(
                    guidance_version=1, category="handoff", failure_code="worker_" + reason,
                    title="常驻 Agent 暂停了本步编制", cause=cause, advice=advice,
                    impact="已保留通过的步骤，本步尚未形成正式结果。",
                )
    if last.get("status") == "FAILED" and (last.get("error") or "").startswith("未及时收到外部 Agent 的节点答复"):
        return dict(
            guidance_version=1, category="handoff", failure_code="external_agent_timeout",
            title="等待外部 Agent 提交结果超时，核算已暂停",
            identified="核算服务已发出编制任务，等待期内没有收到本步答复。",
            cause="本步需要 Agent 提交编制结果后才能继续校验。仅查询进度无法完成这一步。",
            impact="已保留通过的步骤。当前没有新结果可供确认，也无需重新上传材料。",
            advice=("请检查常驻 Agent 是否运行并能连接核算服务，恢复后点「重试」继续原案。"
                    if dispatch else "确认当前编制方式可用后点「重试」。若由聊天 Agent 编制，请在原对话中让它继续处理待办。"),
        )
    if (fixed and fixed.get('status')=='FAILED' and last.get('error') and last['error']==fixed.get('error')
            and not last.get('failure_context') and '模型请求用量未确认' in last['error']):
        from bonus_agent.failure import incomplete_usage_context
        for ticket in fixed.get('repair_tickets',{}).values():
            if ticket.get('kind')!='execution_stop' or ticket.get('diagnostic',{}).get('identified')!=last['error']:
                continue
            for attempt in reversed(ticket.get('attempts',[])):
                if attempt.get('round')==last.get('n') and (view:=incomplete_usage_context(last['error'],attempt.get('evidence',{}))):
                    return view
    if fixed and fixed.get('status')=='FAILED' and last.get('error') and last['error']==fixed.get('error') and fixed.get('adaptive_diagnostic'):
        if view:=_answered_scope_failure(fixed) or _formula_scope_failure(fixed) or _word_review_failure(fixed):
            return view
        from bonus_agent.commission_chain import _adaptive_failure_context, workflow_manifest
        return _adaptive_failure_context(fixed['adaptive_diagnostic'],fixed,workflow_manifest(fixed.get('mode','sales_commission_v2')))
    return last.get('failure_context')


# ---------------- 问题答复 ----------------


def render_diagnosis(details) -> str:
    items = diagnosis_items(details)
    body=('<dl>' + ''.join(f'<dt><b>{e(label)}</b></dt><dd>{e(value)}</dd>' for label, value in items) + '</dl>') if items else ''
    evidence=(details or {}).get('source_evidence',[]) if isinstance(details,dict) else []
    if evidence:
        body+='<details><summary>查看其他相关原文和完整位置</summary><ul>'+''.join(f'<li><b>{e(x.get("file",""))} {e(x.get("where",""))}</b><div>{e(x.get("text",""))}</div></li>' for x in evidence)+'</ul></details>'
    return body


def source_quality_section(review):
    notes=[]
    for item in review.get('decisions',()):
        notes.append(f"<p><b>{e(item['answer'])}</b> · {e(item['groups'])} 组<br>{e(item['impact'])}</p>")
    dates=review.get('dates',[])
    if dates:
        rows=''.join(f"<li>{e(d['source'])} · {e(d['fields'])} · 核算金额 {e(d['amount'])}</li>" for d in dates[:10])
        notes.append(f"<p class='warn'>{len(dates)} 条核算结果的日期间隔为负，结束日期早于起始日期。"
                     "当前按已有规则计算，请核对日期定义。涉及金额不等于多发金额。</p>"
                     f"<details><summary>查看示例（最多 10 条）</summary><ul>{rows}</ul></details>")
    if not notes:return ''
    return "<section><h2>材料核对</h2>"+''.join(notes)+"</section>"


def render_business_question_details(q) -> str:
    """A finance-facing decision card, with real evidence and an example."""
    from bonus_agent.adaptive_questions import question_example
    d=q.get('diagnosis') or {};kind=q.get('decision_type','policy')
    if kind=='source_quality':
        entries=''.join(f"<li>{e(t.get('file',''))} · {e(t.get('where',''))}</li>" for t in q.get('evidence',[]))
        return ("<p class='warn'><b>对本批金额的影响</b><br>"+e(d.get('impact',''))+"</p>"
                +"<p>"+e(d.get('missing',''))+"</p>"
                +"<details><summary>查看涉及的全部原始行</summary><ol>"+entries+"</ol></details>"
                +"<p class='mut'>"+e(d.get('example',''))+"</p>")
    label={'policy':'需要确定业务口径','binding':'需要确认数据对应关系','identity':'需要确认人员或对象身份','material':'需要补充实际材料'}.get(kind,'需要确认的业务事项')
    body=f"<p class='mut'>{e(label)}（只决定业务含义，不需要你修改代码或公式）</p>"
    evidence=q.get('evidence') or [];verified=[x for x in evidence if x.get('ok')];unverified=[x for x in evidence if not x.get('ok')]
    if verified:
        body+="<p><b>哪里有问题？请对照已核对的原文</b></p><ul>"
        for x in verified:
            raw=str(x.get('quote',''));summary=raw if len(raw)<=360 else raw[:360]+'…'
            location=str(x.get('file',''));where=str(x.get('where') or '')
            if where and where not in location:location+=' / '+where
            body+=f"<li><b>{e(location)}</b><div>原文：{e(summary)}</div>"
            if len(raw)>360:body+=f"<details><summary>展开这一处完整原文</summary><div>{e(raw)}</div></details>"
            body+='</li>'
        body+='</ul>'
    elif d.get('item'):body+=f"<p><b>涉及位置：</b>{e(d['item'])}</p>"
    if unverified:body+="<p class='warn'>以下引文尚未在原件中核对成功，不作为决定依据。</p><ul>"+''.join(f"<li>{e(x.get('file',''))}：{e(x.get('quote',''))}</li>" for x in unverified)+'</ul>'
    if d.get('identified'):body+=f"<p><b>系统已经识别到：</b>{e(d['identified'])}</p>"
    if d.get('related_material'):body+=f"<p class='warn'><b>同时找到了相关材料</b><br>{e(d['related_material'])}</p>"
    if d.get('missing') and str(d['missing']).strip()!=str(q.get('text','')).strip():body+=f"<p><b>现在还不能确定：</b>{e(d['missing'])}</p>"
    impact=str(d.get('impact',''));old_example=''
    if '；示例：' in impact:impact,old_example=impact.split('；示例：',1)
    if impact:body+=f"<p><b>这会影响：</b>{e(impact)}</p>"
    example=d.get('example') or old_example or question_example(q)
    if example:body+=f"<p class='mut'><b>举个例子：</b>{e(example)}</p>"
    return body




class IncompleteAnswer(ValueError):
    pass


def _answer_updates(qs, form, user):
    done = []
    for q in qs:
        if q.get("withdrawn"):
            continue
        pick = (form.get(f"ans_{q['id']}") or "").strip()
        text = (form.get(f"text_{q['id']}") or "").strip()
        if q.get('decision_type')=='source_quality' and (text or pick==OTHER):
            raise IncompleteAnswer('请核对列出的处理方式。只有部分行有误时请更正原表重新上传，不能将文字说明自动套用到所有行。')
        if pick == OTHER or (not pick and text):
            if not detail_supplied('',text) or answer_needs_detail(text):
                raise IncompleteAnswer('选择其他时，请填写具体口径或注明对应材料和位置。本次未保存，请补充后再提交。')
            ans = text
        elif pick.isdigit() and int(pick) < len(q.get("options") or []):
            option=q["options"][int(pick)]
            if answer_needs_detail(option) and not detail_supplied(option,text):
                raise IncompleteAnswer(f'选择“{option[:70]}”后，请填写实际取值或注明已有表名和位置。例如“按附件《本季费率表》第二页分档”。本次未保存，也没有启动核算。')
            ans = option + (f"；补充说明：{text}" if text else "")
        else:
            continue
        if not ans or ans == q.get("answer"):
            continue
        q.update(answer=ans, answered_by=user, answered_at=now())
        done.append(q["id"])
    return done


def _save_form_answers(out, fixed, form, user, roles):
    """Both channels use the same withdrawal, detail and amendment rules under the case lock."""
    from bonus_agent.infra.atomic import write_text
    if not ({"editor","approver"} if fixed else {"editor"}).intersection(roles):
        raise PermissionError('需要财务经办或审批权限')
    qs = load_questions(out)
    persisted = {q['id']: q for q in (fixed or {}).get('questions', [])}
    for q in qs:
        if persisted.get(q['id'], {}).get('withdrawn'):
            q['withdrawn'] = persisted[q['id']]['withdrawn']
    before = {q['id']: q.get('answer') for q in qs}
    done = _answer_updates(qs, form, user)
    if any(before.get(qid) for qid in done) and 'approver' not in roles and fixed:
        raise PermissionError('更正已经确认过的财务答复需要审批权限')
    if done:
        write_text(out/'questions.yaml', QUESTIONS_HEAD + yaml.safe_dump(qs, allow_unicode=True, sort_keys=False))
    return done, qs


def save_answers(out: Path, form: dict[str, str], user: str) -> list[str]:
    """把网页表单的答复写进 questions.yaml（记录答复人和时间）。返回本次答复的问题编号。"""
    qs = load_questions(out)
    done = _answer_updates(qs,form,user)
    if done:
        (out / "questions.yaml").write_text(QUESTIONS_HEAD + yaml.safe_dump(qs, allow_unicode=True, sort_keys=False),
                                            encoding="utf-8")
    return done




# ---------------- 页面 ----------------
CSS = """
:root{--bg:#f6f7f9;--fg:#1d2330;--mut:#667085;--card:#fff;--line:#dfe3ea;--acc:#2554c7;--ok:#137a3e;--warn:#a15c00;--bad:#b42318}
@media (prefers-color-scheme:dark){:root{--bg:#14171c;--fg:#e6e9ef;--mut:#98a2b3;--card:#1c2027;--line:#2c323c;--acc:#7aa2ff;--ok:#5cc98a;--warn:#f0b35a;--bad:#ff8a80}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.6 system-ui,"PingFang SC","Microsoft YaHei",sans-serif}
header{padding:12px 16px;border-bottom:1px solid var(--line);background:var(--card);display:flex;justify-content:space-between;gap:12px}
header a{color:var(--fg);text-decoration:none;font-weight:600}main{max-width:1080px;margin:0 auto;padding:16px}
section{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px 16px;margin:0 0 14px}
h1{font-size:20px;margin:4px 0 12px}h2{font-size:16px;margin:0 0 10px}a{color:var(--acc)}
table{border-collapse:collapse;width:100%}td,th{border-bottom:1px solid var(--line);padding:6px 8px;text-align:left;vertical-align:top}
th{color:var(--mut);font-weight:500}td:not(:last-child),th{white-space:nowrap}.mut{color:var(--mut)}.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}
button{background:var(--acc);color:#fff;border:0;border-radius:6px;padding:6px 14px;cursor:pointer;font:inherit}
button.link{background:none;color:var(--bad);padding:0}header button.link{color:var(--acc)}input[type=text],input[type=password],textarea{width:100%;padding:6px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit}
.fail{border:1px solid var(--bad);border-radius:8px;padding:8px 12px;margin:8px 0} .q{border-top:1px solid var(--line);padding:10px 0}.q:first-of-type{border-top:0}.opt{display:block;margin:2px 0}
.download-result{display:inline-block;background:var(--acc);color:#fff;border-radius:6px;padding:9px 18px;text-decoration:none;font-weight:600}
.action-panel{border:2px solid var(--acc);padding:16px}.action-panel h2{color:var(--acc)}.action-panel button{padding:9px 18px}.action-panel p{margin:8px 0}.action-panel .secondary{margin-left:12px}dl{overflow-wrap:anywhere}dd{margin:0 0 10px 0}
.progress-title{font-weight:600}#show-latest{margin-top:8px}
pre{white-space:pre-wrap;background:var(--bg);padding:8px;border-radius:6px;max-height:320px;overflow:auto;margin:0}
.wrap{overflow-x:auto}.chat{max-height:480px;overflow-y:auto;margin-bottom:10px}
.msg{margin:8px 0;display:flex;flex-direction:column}.msg.user{align-items:flex-end}
.bubble{white-space:pre-wrap;padding:8px 12px;border-radius:10px;max-width:85%;background:var(--bg);border:1px solid var(--line)}
.msg.user .bubble{background:var(--acc);color:#fff;border-color:var(--acc)}
"""
STATUS = {"OK": ("已出结果，待财务核对", "ok"), "NEEDS_CONFIRMATION": ("等财务答复，本轮不出结果", "warn"),
          "UNFINISHED_RUN": ("有未结束的核算记录", "warn"),
          "AWAITING_TOTAL_CONFIRMATION": ("总额已独立复核，等待财务确认后继续人员分配", "warn"),
          "REVISION_PENDING": ("已登记财务异议，旧版交付停止，等待修订", "warn"),
          "APPROVED": ("本版本总额已确认，等待人员核验", "warn"),
         "FAILED": ("未完成", "bad"), "NEEDS_SETTINGS": ("核算设置等待确认", "warn"), "NEEDS_MATERIALS": ("材料用途或原件待确认", "warn")}


def e(v) -> str:
    return html.escape("" if v is None else str(v))


def detail(a: dict) -> str:
    def v(x):
        return json.dumps(x, ensure_ascii=False) if isinstance(x, (dict, list)) else "是" if x is True else "否" if x is False else str(x)
    items = [(k, x) for k, x in a.items() if k not in ("at", "user", "action", "sha256", "size") and x not in ("", None)]
    return "；".join(f"{DETAIL_NAMES.get(k, k)}：{v(x)}" for k, x in items)[:240]


def page(title: str, body: str, user: dict | None) -> str:
    who = "" if user is None else (
        f"<span class='mut'>{e(user['display'])}（{e('、'.join(ROLE_NAMES.get(r, r) for r in user['roles']) or '只读')}）"
        f" {form('/logout', '<button class=link>退出</button>', user['csrf'], inline=True)}</span>")
    return ("<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
            "<meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{e(title)}</title><style>{CSS}</style></head><body>"
            f"<header><a href='/'>奖金计算</a>{who}</header>"
            f"<main>{body}</main></body></html>")


def form(action: str, inner: str, csrf: str, upload: bool = False, inline: bool = False) -> str:
    enc = " enctype='multipart/form-data'" if upload else ""
    enc += " style='display:inline'" if inline else ""
    return f"<form method='post' action='{e(action)}'{enc}><input type='hidden' name='csrf' value='{csrf}'>{inner}</form>"


def material_roles_section(cid,d,roles,csrf,editor):
    if not (roles['reports'] or roles['errors'] or roles['stale'] or roles['active']):return ''
    action=f'/cases/{cid}/material-role';rows=[]
    for report in roles['reports']:
        body=f'<p class="warn">{e(reference_explanation(report))}</p>'
        if editor:
            hidden=f'<input type="hidden" name="name" value="{e(report["file"])}"><input type="hidden" name="signature" value="{e(report["signature"])}">'
            choices=''.join(f'<label class="opt"><input type="checkbox" name="columns" value="{e(c["id"])}"> {e(c["sheet"])}!{e(c["column"])}列「{e(c["heading"])}」</label>' for c in report['raw_candidates'])
            body+=form(action,hidden+'<p><button name="role" value="reference_only">仅作参考，不参与计算</button></p>'
                +(('<details><summary><b>本文件也含原始业务数据（选择实际原始列）</b></summary>'
                   '<p>不是全选。只勾选有独立业务依据的输入列；结果、公式、汇总表不进入模型。未选列及原件继续保留。</p>'
                   +choices+'<p><button name="role" value="raw_view">确认选中列为原始输入，创建输入视图</button></p></details>') if choices else ''),csrf)
        rows.append(body)
    reported={r['file'] for r in roles['reports']};errored={r['file'] for r in roles['errors']}
    for item in roles['stale']:
        name=item['source_file'];body=f'<p class="warn">《{e(name)}》的原件、归档或旧输入视图已变化，需要重新确定材料用途。</p>'
        if editor and name not in reported|errored:
            present=(d/'materials'/name).is_file();role='raw_original' if present else 'absent'
            label='确认当前新原件为业务输入，不再使用旧视图' if present else '确认本批不使用已缺失原件和旧视图'
            body+=form(action,f'<input type="hidden" name="name" value="{e(name)}"><input type="hidden" name="signature" value="{e(evidence_hash(item))}"><button name="role" value="{role}">{label}</button>',csrf)
        rows.append(body)
    rows.extend(f'<p class="warn">{e(r["message"])}</p>' for r in roles['errors'])
    for item in roles['active']:
        explanation={'reference_only':'只作参考，不进入计算','raw_view':f'仅使用已确认的输入视图《{item.get("derived_file")}》',
            'raw_original':'当前新原件作为输入','absent':'本批不再使用该原件和旧视图'}[item['role']]
        rows.append(f'<p class="mut">《{e(item["source_file"])}》：{e(explanation)}。已保存确认记录；系统不删除原件。</p>')
    return '<section id="material-roles"><h2>材料用途与原件核对</h2>'+''.join(rows)+'</section>'


def _display_checkpoint(out, *, newer_than=None):
    """Skip large trace files and completed snapshots when browsing the case list."""
    try:
        path = out / 'commission_checkpoint.json'
        info = path.stat()
        if info.st_size > MAX_BROWSE_SNAPSHOT_BYTES:
            return None
        if newer_than and newer_than.is_file() and info.st_mtime_ns < newer_than.stat().st_mtime_ns:
            return None
        live = json.loads(path.read_text(encoding='utf-8'))
        return live if isinstance(live, dict) else None
    except (OSError, ValueError):
        return None


def _newer_progress(live, case, revision_id):
    """Display a newer unfinished round without using it as an approval."""
    if not live or live.get('status') != 'RUNNING' or live.get('revision_id', '') != revision_id:
        return None
    saved = cr.state_of(case) or {}
    try:
        last = ((case or {}).get('rounds') or [{}])[-1]
        events = live.get('events') or []
        if not events or not isinstance(events[-1], dict):
            return None
        number = events[-1].get('round')
        stamp = live.get('checkpoint_at', 0)
        if type(number) is not int or number <= last.get('n', 0) or stamp <= saved.get('checkpoint_at', 0):
            return None
        return {'n': number, 'status': 'UNFINISHED_RUN', 'saved_at': datetime.fromtimestamp(stamp).strftime('%m-%d %H:%M')}
    except (OSError, ValueError, TypeError, OverflowError):
        return None


def status_text(case: dict | None) -> str:
    if not case or not case.get("rounds"):
        if case and case.get('_overview_only'):
            return "<span class='mut'>已有核算记录，打开案卷查看详情</span>"
        return "<span class='mut'>还没有运行</span>"
    r = case["rounds"][-1]
    status = (cr.state_of(case) or {}).get('status') or r.get('status')
    label, cls = STATUS.get(status, (status, "mut"))
    if status=='AWAITING_TOTAL_CONFIRMATION' and _team_only(cr.state_of(case) or {}):
        label='总额已独立复核，等待确认后生成汇总报表'
    conf = " · <span class='ok'>已确认</span>" if r.get("confirmed") and status=='OK' else ""
    prefix = '最近记录 · ' if case.get('_overview_only') else ''
    return f"{prefix}第 {r['n']} 轮：<span class='{cls}'>{e(label)}</span>{conf}"


def _case_usage_notice(service, cid: str) -> tuple[str, str]:
    """Render only public counts, never the ledger identity or the underlying record."""
    try:
        balance = service.budget(cid)
    except (OSError, ValueError):
        return "", "用量记录未能读取，暂时无法核对余额。请保留原记录。"
    if not (combined := balance.get("combined")):
        return "", ""
    remaining = combined["remaining"]
    left = "未设累计上限" if remaining is None else f"合计剩余 {remaining:,}"
    return (f"编制与核算合计已用 {combined['actual_used_tokens']:,} tokens",
            f"（编制 {balance['author_meter']['used']:,}，核算服务 {balance['actual_used_tokens']:,}）。"
            f"预留 {combined['reserved_tokens']:,}，{left}。不含聊天用量。")


def progress_snapshot(job: Job, u: dict, seen: str = '', *, balance: str = '') -> dict:
    """Read only the live job. Its log is append-only during one run."""
    count = len(job.steps)
    cursor = f'{job.run_id}.{count}'
    fields = {
        'title': '总额确认：后台复算与版本核验' if job.phase == 'approval' else '智能体正在处理',
        'message': job.message or '已收到请求，等待后台执行',
        'time': f"开始时间：{job.started.replace('T', ' ')} · 最近进展：{job.updated_at.replace('T', ' ')}",
        'scope': '', 'rules': '', 'tokens': '', 'balance': balance,
        'cancel': '已收到停止请求，将在当前安全步骤结束后停止。' if job.cancel else '',
        'recent': (f'本轮已记录 {count} 步，显示最近 {min(15, count)} 步，最新的在最上面。' if count else
                   '正在准备或复核本地计算。暂时没有模型执行记录。'),
    }
    if job.external:
        pending = job.external.wait_status()
        if pending is not None:
            minutes, seconds = divmod(pending["remaining_seconds"], 60)
            stage = "已领取，等待 Agent 回传结果" if pending["node_claimed"] else "尚未领取，等待 Agent 接手"
            fields["message"] = pending["progress"]
            fields["title"] = f"{stage}，本步等待还剩 {minutes} 分 {seconds:02d} 秒"
    if job.scope_total or job.scope_done:
        total = f' / {job.scope_total}' if job.scope_total else ''
        fields['scope'] = f'奖项范围已核对 {len(job.scope_done)}{total} 组，其中复用 {len(job.scope_reused)} 组。'
    if job.rule_total is not None:
        fields['rules'] = (f'本次规则复核已通过 {len(job.rule_done)} / {job.rule_total} 组（随拆分更新）。'
                           f'已保留 {job.retained} 条原有审核，按原表直接核对 {job.local_rows} 行日期数据。')
    if job.tokens:
        scope = '本轮核算服务' if balance else '本次'
        fields['tokens'] = (f'{scope}已返回的请求共 {job.tokens:,} tokens，其中独立复核 {job.review_tokens:,}。'
                            f'收到 {job.revisions} 次修改意见。模型返回修改意见时，该组仍在处理中。')
    if job.external and not balance:
        fields['tokens'] += EXTERNAL_BUDGET_NOTE
    snapshot = dict(running=True, run_id=job.run_id, cursor=cursor, fields=fields,
                    can_stop='editor' in u['roles'] and not job.cancel and job.status == 'running')
    if seen != cursor:
        snapshot['log'] = '\n'.join(reversed(job.steps[max(0, count - 15):count]))
    return snapshot


def running_case_body(cid: str, job: Job, u: dict, *, balance: str = '') -> str:
    """The initial HTML and the small authenticated progress response share one view."""
    snapshot = progress_snapshot(job, u, balance=balance)

    def line(name, css=''):
        value = snapshot['fields'][name]
        hidden = '' if value else ' hidden'
        return f"<p class='{css}' data-progress='{name}'{hidden}>{e(value)}</p>"

    hint = "离开页面后核算仍会继续，无需重复运行。"
    if job.external:
        hint = (
            "已启用常驻 Agent。它会在运行期间领取待办，遇到业务疑问或金额确认时由你决定。"
            if job.external.agent_dispatch else
            "由聊天 Agent 编制。如果任务无人领取，请在原聊天中继续。已有人接手时无需重复启动。"
        )
    stop = ''
    if snapshot['can_stop']:
        stop = form(f'/cases/{cid}/stop', f"<input type='hidden' name='run_id' value='{job.run_id}'>"
                    '<button>停止</button>', u['csrf'])
    return (f"<div id='case-live' data-run='{job.run_id}' data-cursor='{snapshot['cursor']}'>"
            "<section class='action-panel' id='next-action'><h2>下一步操作</h2>"
            f"{line('title', 'progress-title')}{line('message')}{line('time', 'mut')}"
            f"<p class='mut'>进度会自动更新。{e(hint)}本轮结束后可查看执行记录。</p>"
            f"{line('scope')}{line('rules')}{line('tokens')}{line('balance')}{line('cancel', 'warn')}{stop}</section>"
            "<section><h2>实时进度</h2><details><summary>查看最近的执行记录</summary>"
            f"{line('recent', 'mut')}<pre tabindex='0' data-progress='log'{' hidden' if not snapshot['log'] else ''}>"
            f"{e(snapshot['log'])}</pre><button id='show-latest' type='button' hidden>有新记录，查看最新</button>"
            "</details><p class='warn' role='status' id='progress-notice' hidden></p></section>"
            f"<p><a id='progress-link' href='/cases/{cid}'>刷新进度</a> · <a href='/'>返回案卷列表</a></p>"
            "</div><script defer src='/assets/case-progress.js'></script>")


def pending_basis_confirmations(case: dict, out=None):
    from bonus_agent.recovery import fingerprint

    flow = case.get('workspace', {}).get('workflow', {})
    if fixed := flow.get('fixed_commission'):
        from bonus_agent.scenarios.identity import scheme_name
        if out:
            try:cr.validate_current(out,case)
            except cs.ConfirmError:return
        from bonus_agent.commission_artifacts import REF,browse_basis,hydrate_state
        if out and REF in fixed:hydrate_state(out,fixed,lightweight=True)
        basis=browse_basis(fixed);digest=fixed.get('basis_digest')
        # Light display uses the provenance-checked summary. The approval
        # POST loads and hashes the entire artifact and replays actual sources.
        shown_current=bool(fixed.get(REF,{}).get('digest')==digest) if REF in fixed else bool(basis and fingerprint(basis)==digest)
        if (fixed.get('status')=='AWAITING_TOTAL_CONFIRMATION' and basis and digest
                and fixed.get('receipts',{}).get('basis_review',{}).get('status')=='PASS'
                and not cr.approval_matches(fixed) and shown_current):
            yield scheme_name(fixed),basis,cr.receipt_token(fixed)
        return
    if not flow.get('enabled'):
        return
    latest = (case.get('rounds') or [{}])[-1]
    view_version = flow.get('view_basis_version', flow.get('view_version'))
    saved_wait = flow.get('waiting') if latest.get('status') == 'AWAITING_TOTAL_CONFIRMATION' else None
    receipts = flow.get('receipts', {})
    for name, basis in flow.get('basis', {}).items():
        review = receipts.get('review:' + name, {})
        version = review.get('version')
        if not version or (version != view_version and name != saved_wait):
            continue
        current = receipts.get('basis:' + name, {})
        payload = review.get('payload', {})
        digest = fingerprint(basis)
        if version != view_version and 'view_basis_version' in flow:
            # Funding receipts use a scheme-scoped version. The independent opinion also binds
            # the global view and exact amounts, including for snapshots saved before this UI change.
            reference = flow.get('references', {}).get(name, {})
            opinion = reference.get('report', {})
            if (reference.get('version') != view_version or reference.get('spec_state') != 'valid'
                    or opinion.get('status') != 'PASS' or opinion.get('basis_digest') != digest):
                continue
        if (current.get('version') != version or current.get('payload', {}).get('digest') != digest
                or payload.get('status') != 'PASS' or payload.get('basis_digest') != digest):
            continue
        approved = receipts.get('approved:' + name, {})
        if approved.get('version') == version and approved.get('payload', {}).get('basis_digest') == digest:
            continue
        yield name, basis, digest


def analysis_section(cid,state,csrf):
    if not state or state.get('status') not in ('OK','AWAITING_TOTAL_CONFIRMATION') or not state.get('basis_digest'):
        return ''
    choices=['总额是多少','金额最高的明细','哪些明细为零','已确认口径']
    if state.get('award_analysis'):choices.extend(['计算公式','排除行'])
    if state.get('status')=='OK' and not _team_only(state):choices.append('人员汇总')
    examples=''.join(f'<button type="button" class="link" data-query="{e(x)}">{e(x)}</button> ' for x in choices)
    fields=(f'<input type="hidden" name="version" value="{e(state["basis_digest"])}">'
            '<input type="text" name="query" placeholder="输入对象编号、姓名或按字段汇总" maxlength="300" required>'
            '<button>查询本版结果</button>')
    return ('<section id="analysis"><h2>查金额和依据</h2>'
            '<p class="mut">只读查询，不改动金额或审批，不调用外部模型。修改口径请使用财务反馈。</p>'
            +examples+form(f'/cases/{cid}/analysis',fields,csrf)+
            '''<div role="status" aria-live="polite"></div></section>
<script>
(() => {
 const panel=document.querySelector('#analysis'), box=panel.querySelector('form'), answer=panel.querySelector('[role=status]');
 panel.querySelectorAll('[data-query]').forEach(b=>b.addEventListener('click',()=>{
    box.elements.query.value=b.dataset.query;box.requestSubmit();
 }));
 let revision=0;
 box.addEventListener('submit',async e=>{
   e.preventDefault();
   const current=++revision, data=new FormData(box);
   answer.textContent='正在核对当前版本…';
   try {
     const res=await fetch(box.action,{method:'POST',body:data});
     const body=await res.json();
     if(current!==revision)return;
     const title=document.createElement('strong'), content=document.createElement('p');
     title.textContent=data.get('query');content.style.whiteSpace='pre-wrap';content.style.overflowWrap='anywhere';
     content.textContent=body.answer||body.detail||'未取到结果，请查看当前状态。';
     answer.replaceChildren(title,content);
   } catch(err) { if(current===revision)answer.textContent='未能读取本版结果，请检查登录或案卷状态。'; }
 });
})();
</script>''')


def _team_only(state):
    parts=(state.get('adaptive_basis_contract') or {}).get('parts') or {}
    return parts.get('goal',{}).get('mode')=='summary'


def basis_confirmation_section(cid, out, case, csrf, approver, busy, current_issue='', *, pending=None):
    """Always make the next financial action and the reason for blocking visible."""
    blocks=[]
    for name,basis,digest in (pending_basis_confirmations(case or {},out) if pending is None else pending):
        amounts='<br>'.join(f'{e(k)}：{e(v)} 元' for k,v in {'奖金池':basis['pool'],**basis['totals']}.items())
        block=f'<p><b>{e(name)}</b>：{amounts}<br>核算对象 {len(basis["objects"])} 个。请同时核对逐对象底稿和金额组成。</p>'
        if approver and not busy:
            block+=form(f'/cases/{cid}/confirm-totals',f'<input type="hidden" name="scheme" value="{e(name)}">'
                        f'<input type="hidden" name="digest" value="{e(digest)}">'
                        '<button>确认本版本总额并继续人员分配</button>',csrf)
        else:
            reason='本轮仍在保存，结束后即可确认。' if busy else '当前登录账号没有审批权限，请使用具有审批权限的账号确认。经办账号无需重复运行下一轮。'
            block+='<p><button type="button" disabled>确认本版本总额并继续人员分配</button></p>'+f'<p class="warn">{e(reason)}</p>'
        blocks.append(block)
    fixed=cr.state_of(case) or {}
    if not blocks and fixed.get('status')=='AWAITING_TOTAL_CONFIRMATION':
        reason=current_issue or '本版项目复核或金额凭据尚未达到确认条件，请查看当前状态和节点回执。'
        blocks.append('<p class="warn">'+e(reason)+'</p><p><button type="button" disabled>确认本版本总额并继续人员分配</button></p>')
    if not blocks:return ''
    content=''.join(blocks)
    if _team_only(fixed):
        content=content.replace('>确认本版本总额并继续人员分配</button>','>确认本版本总额并生成汇总报表</button>')
    return '<section id="basis-confirmation"><h2>总额预核算确认：下一步操作</h2>'+content+'</section>'


def files_table(base: Path, href: str, csrf: str | None = None, delete: str | None = None) -> str:
    fs = sorted(p for p in base.rglob("*") if p.is_file()) if base.exists() else []
    if not fs:
        return "<p class='mut'>无</p>"
    rows = []
    for p in fs:
        rel = p.relative_to(base).as_posix()
        act = form(delete, f"<input type='hidden' name='name' value='{e(rel)}'><button class='link'>删除</button>", csrf) \
            if delete else ""
        rows.append(f"<tr><td><a href='{e(href)}/{e(rel)}'>{e(rel)}</a></td><td class='mut'>{p.stat().st_size:,} 字节</td>"
                    f"<td class='mut'>{datetime.fromtimestamp(p.stat().st_mtime).strftime('%Y-%m-%d %H:%M')}</td><td>{act}</td></tr>")
    return "<div class='wrap'><table>" + "".join(rows) + "</table></div>"


def commission_feedback_section(cid, out, case, csrf, editor, approver, busy):
    state=cr.state_of(case)
    if not state:return ''
    ledger=cr.load(out);rev=cr.active(ledger)
    body='<p>任何异议先登记成新版本，再按责任节点复核。历史审批和旧底稿保留；不会按期望金额反推规则。</p>'
    if rev:
        body+=f"<p><b>当前修订 {e(rev['id'])}</b> · {e(STATUS.get(rev['status'],(rev['status'],''))[0])}；原对照第 {e(rev['base_round'])} 轮；"+('项目总额需要重新确认。' if rev['basis_changed'] else '仅人员/报表范围，项目确认必须完全一致才能沿用。')+'</p>'
        for r in rev['requests']:
            body+=f"<p><b>{e(cr.KINDS.get(r['kind'],r['kind']))}</b> · {e(r['created_by'])}：{e(r['description'])}<br><span class='mut'>责任环节：{e(cr.OWNERS.get(r['owner'],r['owner']))}</span></p>"
        body+=f"<p><a href='/cases/{cid}/dl/out/revisions/{e(rev['baseline'])}/baseline.json'>修订前核算及审批快照</a></p>"
        if (out/'revision_diff.json').is_file():
            try:
                diff=json.loads((out/'revision_diff.json').read_text(encoding='utf8'))
                if diff.get('revision')==rev['id']:
                    body+=f"<p><a href='/cases/{cid}/dl/out/修订差异.xlsx'>下载本版修订差异</a> · 项目变化 {e(diff['projects']['changed'])} 个；逐条结论请查看报告。</p>"
            except (ValueError,OSError):pass
    if ledger.get('revisions') or ledger.get('scheduled'):
        records=[f"<li>{e(x['id'])} · {e(x['created_at'])} · {e(x['status'])} · 第 {e(x['base_round'])} 轮</li>" for x in reversed(ledger['revisions'])]
        records.extend(f"<li>已登记适用版本 {e(x['rule']['label'])}：{e(x['rule']['value'])}（{e(x['rule']['from'])} 起；不影响未适用期间）</li>" for x in ledger.get('scheduled',[]))
        body+='<details><summary>历次财务反馈及已登记规则</summary><ul>'+''.join(records)+'</ul></details>'
    if busy or not (editor or approver):return '<section><h2>财务反馈与版本修订</h2>'+body+'</section>'
    version=f"<input type='hidden' name='base_version' value='{e(cr.edit_token(case,ledger))}'>"
    action=f'/cases/{cid}/commission-feedback'
    buttons="<p><button name='run' value='1'>登记并开始复核</button> <button name='run' value='0'>仅登记，稍后运行</button></p>"
    options=''.join(f"<option value='{e(k)}'>{e(v)}</option>" for k,v in cr.OWNERS.items() if k!='settlement')
    dissent=version+"<input type='hidden' name='kind' value='discrepancy'>"+"<p>范围：<select name='stage'><option value='unknown'>自动定位（总额/项目）</option><option value='basis'>项目/总额</option><option value='settlement'>人员分配</option><option value='output'>报表回读</option></select></p>"+f"<p>已知环节（可不选）：<select name='owner'><option value=''>自动定位</option>{options}</select></p>"+"<p>本版项目唯一键（可不填，多个换行）：<textarea name='project_keys' rows='2'></textarea></p>"+"<textarea name='description' rows='3' required placeholder='具体金额/指标有误或疑义；说明实际看到什么、期望核对什么。'></textarea>"+"<input type='text' name='observed' placeholder='现值或反例（可选）'><input type='text' name='evidence' placeholder='材料文件、行列、条款依据（可选）'>"+buttons
    body+='<details open><summary><b>总额有误 / 撤回确认 / 人员金额有误</b></summary>'+form(action,dissent,csrf)+'</details>'
    if approver:
        available=[]
        dynamic=state.get('mode')=='sales_commission_v2'
        if dynamic:
            for key,choice in cr.adaptive_rule_fields(state).items():
                available.append(f"<option value='{e(key)}'>{e(choice['label'])}（{e(choice['old'][:220])}）</option>")
        else:
            for key,(node,path,_,label,typ) in cr.FIELDS.items():
                try:old=cr._get(state['specs'][node],path)
                except KeyError:continue
                choices='；可选 '+ '/'.join(f'{v}（{cr.VALUE_LABELS.get(v,v)}）' for v in typ) if isinstance(typ,tuple) else ''
                available.append(f"<option value='{e(key)}'>{e(label)}（当前 {e(old)}{e(choices)}）</option>")
        if available:
            new_rule=("<p>完整新规则（含条件、公式、单位和适用范围）：<textarea name='value' rows='4' required placeholder='例如：提成总额=净销售额×提成率×回款及时率系数；回款数据以合同编号关联。'></textarea></p>" if dynamic else "<p>明确新值：<input name='value' type='text' required placeholder='例如 24、multiplicative、after_sum'></p>")
            fields=version+"<input type='hidden' name='kind' value='rule_change'>"+f"<p>替代或新增规则：<select name='field'>{''.join(available)}</select></p>"+new_rule+"<p>适用范围：<select name='scope'><option value='this_case'>仅本案</option><option value='this_period'>指定月份的场景</option><option value='future_periods'>从指定月份开始</option><option value='scenario'>场景指定有效区间</option></select></p>"+"<p>生效月份（跨案必填）：<input name='effective_from' type='month'> 终止月份（可选）：<input name='effective_to' type='month'></p>"+"<textarea name='description' rows='3' required placeholder='新规则、替代原因及适用范围；此操作是正式财务确认，不是期望答案。'></textarea>"+"<input name='evidence' type='text' placeholder='制度文件/会议/财务确认依据'>"+buttons
            body+='<details><summary><b>调整业务规则及登记适用版本</b></summary>'+form(action,fields,csrf)+'</details>'
        from bonus_agent.commission_artifacts import browse_basis
        projects=browse_basis(state).get('projects',{})
        if projects and cr.roles_for_state(state):
            choices=''.join(f"<option value='{e(p)}'>{e(p)} · {e(v['alloc'])} 元</option>" for p,v in projects.items())
            roles=''.join(f"<option value='{e(k)}'>{e(v)}</option>" for k,v in cr.roles_for_state(state).items())
            example='例如 A001:张三70%，A002:李四30%' if dynamic else '例如 张三70%，李四30%'
            recipients=version+"<input type='hidden' name='kind' value='recipient_change'>"+f"<p>项目：<select name='project_keys'>{choices}</select></p><p>角色：<select name='role'>{roles}</select></p>"+f"<input type='text' name='shares' required placeholder='{example}'><textarea name='description' rows='2' required placeholder='本项目本角色实际名单变更原因；未指定的剩余份额保留待分配。'></textarea>"+buttons
            body+='<details><summary><b>仅修订指定项目角色的人员份额</b></summary>'+form(action,recipients,csrf)+'</details>'
    body+='<p class="mut">更正材料使用原上传入口，程序自动登记失效范围。新公式超出当前可复用算子时，不会擅自猜测，请提供正式材料后核对扩展需求。</p>'
    return '<section><h2>财务反馈与版本修订</h2>'+body+'</section>'


def review_section(cid: str, out: Path, csrf: str, can_mark: bool) -> str:
    """口径单：按方案、类别分组，每行可确认或标有误；可疑的行（程序检查标出的）不随整节确认。"""
    rows, marks = rv.load(out), rv.load_marks(out)
    st = rv.status(out)
    groups: dict[tuple[str, str], list[dict]] = {}
    for r in rows:
        groups.setdefault((r["scheme"], r["section"]), []).append(r)
    blocks = []
    for (scheme, section), rs in groups.items():
        items, todo = [], 0
        for r in rs:
            mk = marks.get(r["key"], {})
            state = mk.get("status")
            todo += state != rv.OK
            badge = (f"<span class='ok'>已确认（{e(mk.get('by'))}）</span>" if state == rv.OK else
                     f"<span class='bad'>有误：{e(mk.get('note'))}（{e(mk.get('by'))}）"
                     + ("，已交给智能体" if mk.get("sent") else "") + "</span>" if state == rv.WRONG else
                     "<span class='warn'>待确认</span>")
            ctl = (f"<div><label class='opt'><input type='radio' name='st_{r['key']}' value='{rv.OK}'> 确认</label>"
                   f"<label class='opt'><input type='radio' name='st_{r['key']}' value='{rv.WRONG}'> 有误</label>"
                   f"<input type='text' name='note_{r['key']}' placeholder='有误时写明哪里不对'></div>") if can_mark else ""
            items.append(f"<div class='q'><b>{e(r['id'])}</b> {e(r['item'])} {badge}"
                         + (f"<div class='bad'>需要重点看：{e(r['flag'])}</div>" if r["flag"] else "")
                         + f"<pre>{e(r['reading'])}</pre>"
                         + (f"<div class='mut'>代入示例：{e(r['example'])}</div>" if r["example"] else "")
                         + (f"<details><summary class='mut'>材料原文</summary><pre>{e(r['source'])}</pre></details>"
                            if r["source"] else "<div class='mut'>没有对应的材料原文，请核对依据</div>")
                         + ctl + "</div>")
        bulk = (f"<p><button name='bulk' value='{e(scheme)}|{e(section)}'>本节其余全部确认</button> "
                "<span class='mut'>标了“需要重点看”的行不会随整节确认</span></p>") if can_mark and todo else ""
        blocks.append(f"<details{' open' if todo else ''}><summary>{e(scheme)} · {e(section)}（{len(rs)} 行，"
                      f"{'待确认 ' + str(todo) + ' 行' if todo else '已全部确认'}）</summary>{''.join(items)}{bulk}</details>")
    head = (f"<p>规则逐条翻译成的大白话（程序按规则机械翻译，和实际计算一致）。已确认 {st['confirmed']} / {st['total']} 行"
            + (f"，<span class='bad'>{len(st['wrong'])} 行有误</span>" if st["wrong"] else "") + "。"
            "看“程序的理解”是否符合制度；有误的写明哪里不对，点“运行下一轮”交给智能体改正。规则改动后，内容变了的行要重新确认。</p>")
    body = "".join(blocks)
    if can_mark:
        body = form(f"/cases/{cid}/review", body + "<p><button>保存确认</button></p>", csrf)
    return f"<section><h2>口径单</h2>{head}{body}</section>"


def create_app(root: str | Path, llm_factory: Callable[[], object], *, max_parallel: int = 2, model_name: str = "",
               max_steps: int = DEFAULT_MODEL_STEPS, max_tokens: int = 4_000_000, scenario_dirs: list[str | Path] | None = None,
               unlimited_case_tokens: Iterable[str] = (), case_token_limits: Iterable[str] = (),
               auto_timeout_recovery: bool=True,max_seconds: float=DEFAULT_JOB_SECONDS,
               mcp_user: str | None = None, mcp_token: str | None = None,
               decision_token: str | None = None, decision_user: str | None = None):
    """scenario_dirs：另外的场景目录（如财务维护的共享目录）；数据目录下的 scenarios/ 总会用上，规则版本和记忆默认写在那里。"""
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse

    store = Store(Path(root))
    from bonus_agent.scenarios import Registry, ScenarioError
    from bonus_agent.scenarios import releases as rl
    registry = Registry([store.root / "scenarios", *(scenario_dirs or [])])
    runner = Runner(store, llm_factory, max_parallel, max_steps, max_tokens, registry=registry,
                    unlimited_case_tokens=unlimited_case_tokens, case_token_limits=case_token_limits,
                    auto_timeout_recovery=auto_timeout_recovery,max_seconds=max_seconds)
    service = CaseService(store, runner, WEB_CASE_SCENARIOS)
    app = FastAPI(title="奖金计算", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store, app.state.runner, app.state.registry = store, runner, registry
    app.state.service = service
    sessions: dict[str, tuple[str, float]] = {}            # 会话号 -> (用户名, 到期时间)；服务重启后要重新登录
    failures: dict[str, list[float]] = {}                   # 用户名 -> 最近登录失败的时间
    app.state.sessions = sessions
    agent = None
    if mcp_user is not None:
        from bonus_agent.mcp.server import install
        agent = install(app, service, mcp_user, mcp_token)
        from bonus_agent.mcp.decisions import install_decisions
        install_decisions(app, agent, decision_token, decision_user, mcp_token)
    runner.agent = agent
    app.state.agent_cases = agent

    @app.middleware("http")
    async def headers(request, call_next):
        resp = await call_next(request)
        resp.headers.update({"X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer",
                             "Cache-Control": "no-store",
                             "Content-Security-Policy": "default-src 'self'; style-src 'unsafe-inline'; form-action 'self'"})
        return resp

    def user(request: Request) -> dict:
        """登录状态放在服务端会话里，浏览器只拿到随机会话号（HttpOnly Cookie）；角色每次从 users.yaml 读，改了立即生效。"""
        sid = request.cookies.get(COOKIE, "")
        name, exp = sessions.get(sid, ("", 0.0))
        info = store.users.load().get(name) if exp > time.time() else None
        if info is None:
            sessions.pop(sid, None)
            nxt = request.url.path if request.method == "GET" else "/"
            raise HTTPException(303, "请先登录", headers={"Location": f"/login?next={quote(nxt)}"})
        return {"name": name, "display": info.get("display") or name, "roles": list(info.get("roles") or []),
                "sid": sid, "csrf": store.csrf(sid)}

    @app.get("/login", response_class=HTMLResponse)
    def login_page(request: Request):
        nxt = request.query_params.get("next", "/")
        msg = request.query_params.get("msg", "")
        body = ("<section style='max-width:360px;margin:40px auto'><h1>登录</h1>"
                + (f"<p class='bad'>{e(msg)}</p>" if msg else "")
                + f"<form method='post' action='/login'><input type='hidden' name='next' value='{e(nxt)}'>"
                "<p><input type='text' name='username' placeholder='用户名' autocomplete='username' required></p>"
                "<p><input type='password' name='password' placeholder='口令' autocomplete='current-password' required></p>"
                "<p><button>登录</button></p></form></section>")
        return page("登录", body, None)

    @app.post("/login")
    async def login(request: Request):
        f = await request.form()
        name, pw = str(f.get("username", "")).strip(), str(f.get("password", ""))
        nxt = str(f.get("next") or "/")
        nxt = nxt if nxt.startswith("/") and not nxt.startswith("//") else "/"
        recent = [t for t in failures.get(name, []) if t > time.time() - LOCK_SECONDS]
        if len(recent) >= MAX_FAILURES:
            return RedirectResponse(f"/login?next={quote(nxt)}&msg={quote('失败次数太多，请 5 分钟后再试')}", status_code=303)
        u = store.users.check(name, pw)
        if u is None:       # 具体原因只打在服务端控制台，不告诉浏览器
            failures[name] = recent + [time.time()]
            known = name in store.users.load()
            print(f"登录失败：{'口令不对' if known else '没有这个用户'}（用户名「{name}」，数据目录 {store.root.resolve()}）",
                  flush=True)
            return RedirectResponse(f"/login?next={quote(nxt)}&msg={quote('用户名或口令不对')}", status_code=303)
        failures.pop(name, None)
        sid = secrets.token_urlsafe(32)
        sessions[sid] = (name, time.time() + SESSION_SECONDS)
        resp = RedirectResponse(nxt, status_code=303)
        resp.set_cookie(COOKIE, sid, max_age=SESSION_SECONDS, httponly=True, samesite="strict",
                        secure=request.url.scheme == "https")
        return resp

    @app.post("/logout")
    async def logout(request: Request, u: dict = Depends(user)):
        await posted(request, u)
        sessions.pop(u["sid"], None)
        resp = RedirectResponse("/login?msg=" + quote("已退出"), status_code=303)
        resp.delete_cookie(COOKIE)
        return resp

    async def posted(request: Request, u: dict) -> dict:
        """读表单并核对防伪码（防止别的网页借浏览器里的登录状态提交）。"""
        f = await request.form()
        if not hmac.compare_digest(str(f.get("csrf", "")), u["csrf"]):
            raise HTTPException(403, "表单已失效，请刷新页面后重试")
        return f

    def need(u: dict, role: str):
        if role not in u["roles"]:
            raise HTTPException(403, f"需要角色 {role}（{ROLES[role]}）")

    def case_dir(cid: str) -> Path:
        try:
            return store.dir(cid)
        except KeyError:
            raise HTTPException(404, "没有这个案卷") from None

    def idle(cid: str):
        if runner.running(cid):
            raise HTTPException(409, "这个案卷正在运行，请等本轮结束")

    def back(cid: str, msg: str = "") -> RedirectResponse:
        return RedirectResponse(f"/cases/{cid}" + (f"?msg={msg}" if msg else ""), status_code=303)

    def scenarios() -> tuple[list, str]:
        available, errors = [], []
        for sid in WEB_CASE_SCENARIOS:
            try:
                available.append(registry.get(sid))
            except ScenarioError as err:
                errors.append(str(err))
        return available, "；".join(errors)

    def scenario_label(m: dict) -> str:
        sid = m.get("scenario")
        if not sid:
            return "通用"
        try:
            scene=registry.get(sid);name=scene.display_name
            if scene.independent_scope and m.get('organization_scope'):name=m['organization_scope']+'·'+(scene.award_name or scene.name)
        except ScenarioError:
            name = sid
        return f"{name} · {MODES.get(m.get('mode', 'author'), '')}"

    @app.get("/", response_class=HTMLResponse)
    def index(u: dict = Depends(user)):
        with runner.lock:
            running = {cid for cid, job in runner.jobs.items() if job.status == 'running'}
        def overview(cid, m, saved):
            if cid in running:
                return '<span class="warn">正在处理</span>'
            if m.get('mode') == 'compute':
                return '<span class=mut>计算</span>'
            return status_text(saved)
        rows = "".join(f"<tr><td><a href='/cases/{cid}'>{e(m['name'])}</a></td><td>{e(scenario_label(m))}</td>"
                       f"<td>{overview(cid,m,c)}</td>"
                       f"<td class='mut'>{e(m['created_by'])} · {e(m['created'][:16])}</td></tr>" for cid, m, c in store.cases(running=running))
        scs, bad = scenarios()
        vers = {sc.id: registry.releases(sc.id) for sc in scs}
        srows = "".join(f"<tr><td><a href='/scenarios/{e(sc.id)}'>{e(sc.display_name)}</a></td>"
                        f"<td>{e(vers[sc.id][-1].version + f'（共 {len(vers[sc.id])} 个）') if vers[sc.id] else '<span class=mut>还没有发布</span>'}</td>"
                        f"<td class='mut'>{e(sc.description)}</td></tr>" for sc in scs)
        options = "".join(f"<option value='{e(sc.id)}'>{e(sc.display_name)}</option>" for sc in scs)
        new = form("/cases", "<p><input type='text' name='name' placeholder='如 2026 年 9 月提成' required></p>"
                             "<p>场景 <select name='scenario'>" + options + "</select> "
                             "<label><input type='radio' name='mode' value='author' checked> 编制：智能体读材料起草规则</label> "
                             "<label><input type='radio' name='mode' value='compute'> 计算：按已发布的规则版本直接算</label></p>"
                             "<p>本次奖项 <input type='text' name='award_target' maxlength='100' placeholder='其他奖时填写一个具体奖项名称'> "
                             "<span class='mut'>第三事业群提成奖请留空。编制其他奖金时请填写一个具体奖项，例如“销售额业绩贡献奖”。</span></p>"
                             "<p>所属事业群/部门 <input type='text' name='organization_scope' maxlength='100' placeholder='如 第二事业群/工程部'> "
                             "<span class='mut'>其他部门请选择“其他奖金计算（自适应）”和“编制”，并填写实际部门。本次只用本案的材料和答复。</span></p>"
                             f"<p>核算期间 <input type='text' name='period' placeholder='{PH}' style='max-width:22em'> "
                             "<span class='mut'>所有新编制奖金使用同一自适应流程，必须明确本次核算期间。可先填写，也可在上传后采用材料中明确写出的期间。</span></p>"
                             "<p><label class='mut'><input type='checkbox' name='memory' value='1' checked> 编制时参考场景记忆"
                             "（以前确认过的口径；评测时可取消）</label></p>"
                             "<p><button>新建案卷</button></p>", u["csrf"]) if "editor" in u["roles"] and scs else ""
        body = (f"<h1>案卷</h1><section><div class='wrap'><table><tr><th>名称</th><th>场景</th><th>状态</th><th>创建</th></tr>{rows}</table></div>"
                + ("" if rows else "<p class='mut'>还没有案卷</p>") + "</section>"
                + f"<section><h2>场景</h2>" + (f"<p class='bad'>{e(bad)}</p>" if bad else "")
                + f"<div class='wrap'><table><tr><th>场景</th><th>最新规则版本</th><th>说明</th></tr>{srows}</table></div>"
                  "<p class='mut'>这里列出可新建的场景。历史案卷仍可从上方列表打开。</p></section>"
                + (f"<section><h2>新建</h2>{new}</section>" if new else ""))
        return page("案卷", body, u)

    def _reclaim(cid,u):
        # Standalone start after MCP was disabled. Only the original editor can revoke.
        from bonus_agent.agent_cases import AgentCases
        need(u,'editor')
        if store.meta(cid).get("agent_user") != u["name"]:
            raise HTTPException(403)
        try:
            AgentCases(service,u["name"]).share(cid,u,False)
        except PermissionError:
            raise HTTPException(403) from None
        except (RuntimeError,cs.CaseBusyError) as err:
            raise HTTPException(409,str(err)) from None

    @app.post('/cases/{cid}/agent-access')
    async def agent_access(cid: str, request: Request, u: dict = Depends(user)):
        case_dir(cid)
        f = await posted(request,u)
        if not agent:
            if f.get('grant') != '0' or 'controller' in f:
                raise HTTPException(404)
            _reclaim(cid,u)
            return back(cid)
        try:
            if 'controller' in f:
                agent.handover(cid,u,f.get('version'),f.get('controller'))
            else:
                agent.share(cid,u,f.get('grant')=='1')
        except PermissionError as exc:
            raise HTTPException(403,str(exc)) from None
        except (RuntimeError,cs.CaseBusyError) as exc:
            raise HTTPException(409,str(exc)) from None
        return back(cid)

    @app.post("/cases")
    async def create(request: Request, u: dict = Depends(user)):
        need(u, "editor")
        f = await posted(request, u)
        try:
            cid = service.create(u, f)
        except (ScenarioError, ValueError) as err:
            if "text/html" in request.headers.get("accept", ""):
                return HTMLResponse(page("请核对新建信息",
                    f"<section><h1>案卷尚未创建</h1><p class='warn'>{e(err)}</p>"
                    "<p>可以用浏览器的后退按钮修改，或<a href='/'>返回首页</a>重新填写。</p></section>", u),
                    status_code=400)
            raise HTTPException(400, str(err)) from None
        return back(cid)

    def compute_sections(cid: str, m: dict, u: dict) -> list[str]:
        """计算模式的案卷：选规则版本、传本期数据、按输入模板检查后直接算（不调用大模型），历次计算的结果。"""
        d, csrf = case_dir(cid), u["csrf"]
        sid = m["scenario"]
        try:
            sc, rels = registry.get(sid), registry.releases(sid)
        except ScenarioError as err:
            return [f"<section class='warn'>{e(err)}</section>"]
        head = (f"<p>场景：<a href='/scenarios/{e(sid)}'>{e(sc.name)}</a> · 计算模式（按已发布的规则版本直接算，不调用大模型）</p>"
                + ("" if rels else "<p class='bad'>这个场景还没有发布的规则版本，先新建“编制”案卷起草并发布</p>"))
        if rels and "editor" in u["roles"]:
            opts = "".join(f"<option value='{e(r.version)}'{' selected' if r is rels[-1] else ''}>{e(r.summary)}</option>"
                           for r in reversed(rels))
            head += form(f"/cases/{cid}/compute", f"<p>规则版本 <select name='version'>{opts}</select> "
                                                  f"核算期间 <input type='text' name='period' value='{e(m.get('period') or '')}' "
                                                  f"placeholder='{PH}' style='max-width:18em' required></p>"
                                                  "<p><input type='file' name='files' multiple required> <button>检查并计算</button></p>"
                                                  "<p class='mut'>先按输入模板检查本期数据（表、列、数字格式），有错误不计算；"
                                                  "通过后按所选版本计算，结果可下载。</p>", csrf, upload=True)
        runs = sorted((d / "runs").glob("*"), reverse=True)
        body = ""
        for r in runs:
            info = json.loads((r / "run.json").read_text(encoding="utf-8")) if (r / "run.json").exists() else {}
            check = (r / "输入检查.txt").read_text(encoding="utf-8") if (r / "输入检查.txt").exists() else ""
            err = (r / "错误.txt").read_text(encoding="utf-8") if (r / "错误.txt").exists() else ""
            state = (f"<span class='ok'>按 {e(info.get('version'))} 算完" + (f"，期间 {e(info['period'])}" if info.get("period") else "")
                     + "</span>" if info else "<span class='bad'>没有算出结果</span>")
            body += (f"<details{' open' if r == runs[0] else ''}><summary>{e(r.name)} {state}</summary>"
                     + (f"<pre>{e(err)}</pre>" if err else "") + (f"<pre>{e(check)}</pre>" if check else "")
                     + files_table(r, f"/cases/{cid}/dl/runs/{r.name}") + "</details>")
        log = store.audit_log(cid)[-30:][::-1]
        rows = "".join(f"<tr><td class='mut'>{e(a['at'][5:16].replace('T', ' '))}</td><td>{e(a['user'])}</td><td>{e(a['action'])}</td>"
                       f"<td class='mut'>{e(detail(a))}</td></tr>" for a in log)
        return [f"<section><h2>计算</h2>{head}</section>",
                f"<section><h2>计算结果</h2>{body or '<p class=mut>还没有计算</p>'}</section>",
                f"<section><h2>操作记录</h2><div class='wrap'><table>{rows}</table></div></section>"]

    @app.get("/assets/case-progress.js")
    def progress_script():
        return FileResponse(Path(__file__).with_name('case_progress.js'), media_type='application/javascript')

    def live_balance(cid: str) -> str:
        # The ledger can change without an appended step or a new log cursor.
        return " ".join(_case_usage_notice(service, cid)).strip()

    @app.get("/cases/{cid}/progress")
    def progress(cid: str, seen: str = '', u: dict = Depends(user)):
        case_dir(cid)
        job = runner.jobs.get(cid)
        # Let the worker finish writing chat and audit records before switching views.
        if job is None or (job.status != 'running' and not (job.thread and job.thread.is_alive())):
            return {'running': False}
        return progress_snapshot(job, u, seen, balance=live_balance(cid))

    @app.get("/cases/{cid}", response_class=HTMLResponse)
    def view(cid: str, request: Request, u: dict = Depends(user)):
        d = case_dir(cid)
        m, out = store.meta(cid), d / "out"
        csrf, job = u["csrf"], runner.jobs.get(cid)
        editor, approver, busy = "editor" in u["roles"], "approver" in u["roles"], runner.running(cid)
        msg = request.query_params.get("msg", "")
        parts = [f"<h1>{e(m['name'])}</h1>"]
        if m.get('organization_scope'):
            parts.append(f"<p class='mut'>本案组织范围：<strong>{e(m['organization_scope'])}</strong> · 各部门按本期实际制度独立适用，不自动共享其他组织的口径</p>")
        if m.get('award_target'):
            parts.append(f"<p class='mut'>本案卷仅核算：<strong>{e(m['award_target'])}</strong> · 不共享其他奖项的规则记忆和审批</p>")
        if msg:
            parts.append(f"<section class='warn'>{e(msg)}</section>")
        if busy and job:
            # Return before loading any heavy case state, including after a
            # successful POST that scheduled approval or a new calculation.
            parts.append(running_case_body(cid, job, u, balance=live_balance(cid)))
            return page(m['name'], ''.join(parts), u)
        if m.get("mode") == "compute":
            return page(m["name"], "".join(parts + compute_sections(cid, m, u)), u)
        from bonus_agent.commission_artifacts import ArtifactIntegrityError
        try:case = cs.load_case(out,lightweight=True)
        except ArtifactIntegrityError as exc:
            return page(m['name'],''.join(parts)+f"<section class='warn'><h2>核算证据需要恢复</h2><p>{e(str(exc))}</p><p>未改变原有审批或历史结果，请恢复完整证据或联系维护人员；重复点击运行不会修复丢失的证据。</p></section>",u)
        if m.get("scenario"):
            parts.append(f"<p class='mut'>场景：<a href='/scenarios/{e(m['scenario'])}'>{e(scenario_label(m))}</a>"
                         + ("；场景记忆：开启" if m.get("memory", True) else "；场景记忆：关闭（不参考场景记忆）") + "</p>")
        ptext = f"核算期间：{m['period']}" if m.get("period") else "核算期间：未指定（不按期间筛选）"
        if editor and not busy:
            memory = ("<input type='hidden' name='edit_memory' value='1'><label class='mut'><input type='checkbox' name='memory' value='1'"
                      + (" checked" if m.get('memory', True) else "") + "> 编制时参考场景记忆（全新独立自测请取消）</label>") if m.get('scenario') and m.get('scenario') != 'other_bonus' and not m.get('award_target') else '本案仅使用当前材料与本案答复。'
            parts.append("<div id='case-settings'>" + form(f"/cases/{cid}/period", f"<p class='mut'>{e(ptext)} <input type='text' name='period' "
                                                       f"value='{e(m.get('period') or '')}' placeholder='{PH}' style='max-width:18em'> "
                                                        f"{memory} <button>保存核算设置</button>（下一轮起生效）</p>", csrf, inline=True) + "</div>")
        else:
            parts.append(f"<p class='mut'>{e(ptext)}</p>")
        roles=material_role_report(d)
        role_wait=bool(roles['reports'] or roles['stale'] or roles['errors'])
        settings_report = None if role_wait else runner.period_report(cid, m)
        settings_wait = bool(settings_report and m.get('period_confirmation') != settings_report['signature'])
        last = (case or {}).get("rounds", [{}])[-1] if case else {}
        fixed_saved=cr.state_of(case)
        dispatch = bool(agent and agent.agent_dispatch)
        external = m.get("controller") == "external"
        saved_failure=current_failure_context(last, fixed_saved, dispatch=dispatch and external)
        revision=cr.active(cr.load(out)) if fixed_saved else None
        current_issue=''
        pending_confirmations=None
        if fixed_saved:
            pending_confirmations=[]
            try:cr.validate_current(out,case,final=last.get('status')=='OK')
            except cs.ConfirmError as err:current_issue=str(err)
            if role_wait:current_issue=current_issue or '当前有材料用途或原件尚待确认，原有状态不代表本批有效交付。'
            if not current_issue and fixed_saved.get('status')=='AWAITING_TOTAL_CONFIRMATION':
                # Avoid hashing the entire basis and validating the original
                # materials twice in one page render. The actual POST still
                # executes the full independent approval checks.
                pending_confirmations=list(pending_basis_confirmations(case))
                if not pending_confirmations:
                    current_issue='本版总额复核回执或金额凭据不完整，需要重新核验后确认。'
        live = _display_checkpoint(out)
        progress = _newer_progress(live, case, (revision or {}).get('id', ''))
        info = f"<p>{status_text({'rounds': [progress]} if progress else case)}</p>"
        if progress:
            info += (f"<p>最近一次保存进度是 {e(progress['saved_at'])}。当前网页服务没有正在执行的任务。"
                     "继续时会先核对材料、答复和已保存的步骤。</p>")
        if settings_wait and not busy:
            info += '<p class="warn">当前核算设置需确认；下一次计算不会在确认前发送模型请求。以下保留已有轮次的状态。</p>'
        if role_wait:info+='<p class="warn">当前有实际材料用途或文件待核对；确认前不发送模型请求。</p>'
        if current_issue:info+=f"<p class='warn'>{e(current_issue)} 历史文件可查看，不是当前有效交付。</p>"
        if not busy and not current_issue and fixed_saved and fixed_saved.get('status')=='FAILED':
            diagnostic=fixed_saved.get('adaptive_diagnostic') or {}
            if diagnostic.get('owner')=='export' and fixed_saved.get('receipts',{}).get('settlement_review',{}).get('status')=='PASS':
                from bonus_agent.commission_revision import approval_matches
                if approval_matches(fixed_saved):
                    info+='<p class="warn"><b>项目和人员金额已核验通过；报表待修复。</b>保留本版总额确认和人员核算，修复输出后再交付，不需要重新猜测业务口径。</p>'
        if last.get("summary"):
            info += f"<p class='mut'>方案概述：{e(last['summary'])}</p>"
        failed = (job.status == "failed" if job and not busy else False) or (last.get("status") == "FAILED" and not busy)
        failure_view = None
        if not busy and (last.get("error") or (job and job.status == "failed")):
            error = (job.message if job and job.status == "failed" else "") or last.get("error", "")
            saved = saved_failure if error == last.get('error') else None
            x = explain_failure(error, workspace=(case or {}).get('workspace'), diagnosis=saved)
            failure_view = x
            info += (f"<div class='fail'><p class='bad'><b>{e(x['title'])}</b></p>{render_diagnosis(x['diagnosis'])}"
                     + f"<details><summary class='mut'>详细信息（技术记录，需要时展开）</summary><pre>{e(x['detail'])}</pre></details></div>")
        if model_name:
            info += f"<p class='mut'>模型：{e(model_name)}</p>"
        if cid in runner.unlimited_case_tokens:
            info += ("<p class='mut'>核算服务当前不设累计 token 上限，用量继续记账。</p>" if external else
                     "<p class='mut'>本案卷当前不设累计 token 上限，用量继续记账。</p>")
        elif cid in runner.case_token_limits:
            info += f"<p class='mut'>本案卷单独设置了累计上限 {runner.token_limit(cid):,} tokens，保留历史用量。</p>"
        usage_title, usage_detail = _case_usage_notice(service, cid)
        if usage_title:
            info += f"<p><b>{e(usage_title)}</b> {e(usage_detail)}</p>"
        elif usage_detail:
            info += f"<p class='bad'>{e(usage_detail)}</p>"
        elif external:
            info += f"<p class='mut'>{EXTERNAL_BUDGET_NOTE}</p>"
        check = out / "expected_check.txt"
        if check.exists() and not busy and not current_issue:
            info += f"<p class='mut'>与期望结果核对：</p><pre>{e(check.read_text(encoding='utf-8'))}</pre>"
        if job:
            cls = "warn" if job.status == "running" else "bad" if job.status == "failed" else STATUS.get(job.result, ("", "mut"))[1]
            head = ("正在运行……" if job.status == "running" else
                    "本轮未完成（具体原因见状态说明）" if job.status == "failed" or job.result == "FAILED" else job.message)
            if job.result=='NEEDS_SETTINGS' and not settings_wait and not busy:
                head='核算设置已保存，尚未开始计算'
            info += (f"<p class='{cls}'>{e(head)}（{e(job.by)}，{e(job.started[11:16])} 开始）</p>"
                     + (f"<p class='mut'>最近 {min(len(job.steps), 15)} 步，最新的在最上面：</p>"
                        f"<pre>{e(chr(10).join(reversed(job.steps[-15:])))}</pre>" if job.steps else ""))
        chat_shared = bool(agent and getattr(agent,'chat_decisions',False) and m.get('agent_user'))
        answer_version = service.version(cid) if chat_shared and not busy else ''
        qs = load_questions(out)
        if fixed_saved:
            withdrawn={q['id']:q.get('withdrawn') for q in fixed_saved.get('questions',[]) if q.get('withdrawn')}
            for q in qs:
                if q['id'] in withdrawn:q['withdrawn']=withdrawn[q['id']]
        workflow = (case or {}).get('workspace', {}).get('workflow', {})
        waiting_questions = _waiting_questions(qs, case, m.get('period'))
        reports=[];preferred_report=None
        if fixed_saved:
            from bonus_agent.commission_report import reports_for_case
            reports=reports_for_case(out,case)
            preferred_report=next((entry for entry in reports if entry['current'] and not current_issue),None)
        upload_pending = None if role_wait or busy else pending_materials(d, m)
        action = ''
        if busy:
            action = '<p>智能体正在处理，已完成的部分会保存。</p>'
            if editor and job and job.status == 'running':
                action += form(f'/cases/{cid}/stop', '<button>停止</button>' if not job.cancel else '<p class="mut">正在停止……</p>', csrf)
        elif role_wait:
            action='<p>先在<a href="#material-roles">材料用途与原件核对</a>确认文件用途或补正实际原件。程序不会将参考答案当作计算材料。</p>'
        elif upload_pending is not None:
            if not upload_pending:
                action = "<p>还没有参与核算的材料。请上传本次要算的原件。</p>"
            else:
                items = ''.join(
                    f"<li>{e(x['name'])} · {x['bytes']:,} 字节 · SHA-256 <code>{e(x['sha256'][:12])}…</code></li>"
                    for x in upload_pending
                )
                action = (f'<p><b>请核对本批材料清单</b>，当前有 {len(upload_pending)} 份输入。</p>'
                          f'<ul>{items}</ul><p>如果还有未传的文件，请先补齐。确认清单只表示已传完，不启动核算。</p>')
                if editor:
                    action += form(f'/cases/{cid}/confirm-materials',
                        f"<input type='hidden' name='version' value='{service.version(cid)}'>"
                        f"<input type='hidden' name='digest' value='{evidence_hash(upload_pending)}'>"
                        "<button>确认本批材料已传齐</button>", csrf)
        elif settings_wait:
            declared=settings_report['declared']
            action = '<p class="warn"><b>先核对核算期间</b>：'+('材料写的是 '+e('、'.join(declared)) if declared else '材料中未找到明确的本次核算期间')+'，当前设置为 '+e(settings_report['selected'] or '未填写')+'。</p>'
            action += '<p>请明确本次实际要算的期间。系统不会擅自更改计算范围。</p>'
            if editor:
                action += '<p><a href="#case-settings">修改核算期间或场景记忆</a></p>'
                if len(declared)==1:
                    action += form(f'/cases/{cid}/period', f"<input type='hidden' name='period' value='{e(declared[0])}'><input type='hidden' name='adopt_period' value='{e(settings_report['signature'])}'><button>采用材料中的核算期间（{e(declared[0])}）</button>", csrf)
                if settings_report['selected']:
                    action += form(f'/cases/{cid}/run', f"<input type='hidden' name='confirm_period' value='{e(settings_report['signature'])}'><button>确认按当前期间核算</button>", csrf)
        elif progress and editor:
            action = form(f'/cases/{cid}/run', '<button>从已保存的进度继续核算</button>', csrf)
        elif fixed_saved and fixed_saved.get('status')=='AWAITING_TOTAL_CONFIRMATION' and not current_issue:
            next_step='生成汇总报表，本次不分配到个人' if _team_only(fixed_saved) else '计算人员金额'
            action = f'<p>本版总额已完成复核。<a href="#basis-confirmation">核对总额并确认</a>，之后{next_step}。如有异议，请登记财务修订。</p>'
        elif fixed_saved and fixed_saved.get('status')=='AWAITING_TOTAL_CONFIRMATION' and current_issue:
            if editor:action=form(f'/cases/{cid}/run','<p><button>重新核验总额（保留已核验节点）</button></p>',csrf)
        elif last.get('status')=='NEEDS_CONFIRMATION' and waiting_questions:
            from bonus_agent.scope_decisions import blank_scope_question
            if (editor and fixed_saved and all(blank_scope_question(q,fixed_saved.get('award_target'),
                    fixed_saved.get('question_scope')) for q in waiting_questions)):
                action = form(f'/cases/{cid}/run','<p>上轮询问的内容看起来是空白填写栏。可先复查原件，无需填写费率。实际填有内容或仍有疑问时会保留待办。</p>'
                              '<button>核对空白栏并继续核算</button>', csrf)
            else:
                action = f'<p>有 {len(waiting_questions)} 个待回答事项。<a href="#questions">查看问题和材料依据</a>，全部答完后可以直接继续核算。</p>'
        elif editor and failed:
            repeated=bool(failure_view and (failure_view.get('diagnosis') or {}).get('retry_blocked'))
            button='检查修复版本后续跑' if repeated else '重试'
            action = (f"<p>{e(failure_view['advice'])}</p>" if failure_view else '')
            if repeated and not failure_view['diagnosis'].get('version_changed'):action+='<p class="warn">同一问题已经反复核验。请等待程序修复，或在确有实际变化时更正材料、规则或答复；单独重复点击不会解决原问题。</p>'
            action+=form(f'/cases/{cid}/run',f'<button>{button}</button> <span class="mut">保留已完成的检查，从停点继续</span>',csrf)
        elif editor:
            button='运行下一轮' if last else '开始核算'
            action = form(f'/cases/{cid}/run', f"<p><button>{button}</button></p><details><summary class='mut'>高级操作</summary><label class='mut'><input type='checkbox' name='new' value='1'> 从头开始（不接着上一轮）</label></details>",csrf)
        if not busy and editor and waiting_questions and last.get('status')!='NEEDS_CONFIRMATION':
            action += '<p><a href="#questions">查看仍未回答的问题</a></p>'
        if (fixed_saved and not busy and not current_issue and not progress and not role_wait and not settings_wait
                and last.get('status')=='OK' and fixed_saved.get('status')=='OK'
                and (last.get('outputs',{}).get('excel') or [None])[0]=='result.xlsx'):
            path=preferred_report['relative'] if preferred_report else 'result.xlsx'
            link=f"<a class='download-result' href='/cases/{cid}/dl/out/{e(path)}'>下载正式结果（Excel）</a>"
            more=f'<details><summary>其他核算操作</summary>{action}</details>' if action else ''
            action=link+'<p class="mut">已核验完成。直接下载即可，无需重新核算或再次确认金额。</p>'+more
        if action:
            if f'/cases/{cid}/run' in action:
                tag = f"action='/cases/{cid}/run'"
                proof = f"<input type='hidden' name='run_version' value='{service.version(cid)}'>"
                action = action.replace(tag+'>', tag+'>'+proof)
            parts.append(f"<section class='action-panel' id='next-action'><h2>下一步操作</h2>{action}</section>")
        if fixed_saved and not busy and not current_issue and last.get('status') in ('AWAITING_TOTAL_CONFIRMATION','OK'):
            parts.append(source_quality_section(fixed_saved.get('source_quality') or {}))
        if not agent and editor and m.get('agent_user')==u['name'] and not busy:
            parts.append('<section><h2>当前服务未启用 MCP</h2>' +
                form(f'/cases/{cid}/agent-access',"<button name='grant' value='0'>撤回 Agent 访问并切回网页编制</button>",csrf) + '</section>')
        if agent and agent.can_share(m,u):
            shared = m.get('agent_user') == u['name']
            action_label = '撤回 Agent 访问' if shared else '允许 Agent 查看本案并启动核算'
            caption = '已开放给本机 Agent' if shared else '本案未向 Agent 开放'
            panel = form(f'/cases/{cid}/agent-access',
                f"<button name='grant' value='{int(not shared)}'>{action_label}</button>", csrf)
            if shared:
                how = "网页后台自动编制。"
                if external:
                    how = ("常驻 Agent 编制。启动核算后，常驻进程会领取本案任务，外部编制用量单独计量。"
                           if dispatch else "聊天 Agent 逐节点编制，请在原对话中继续。")
                panel += f"<p>当前由{how}两端共用本案材料、答复和结果。</p>"
                if not busy and last.get('status') not in ('OK','AWAITING_TOTAL_CONFIRMATION','APPROVED'):
                    panel += '<p>切换后保留材料和答复，下次运行可能重新复核并要求确认总额。</p>'
                    target = 'internal' if external else 'external'
                    label = '切回网页自动编制' if external else ('交给常驻 Agent 编制' if dispatch else '交给聊天 Agent 编制')
                    panel += form(f'/cases/{cid}/agent-access',
                        f"<input type='hidden' name='version' value='{service.version(cid)}'>"
                        f"<button name='controller' value='{target}'>{label}</button>", csrf)
            parts.append(f"<section><h2>{caption}</h2><p>案卷编号 <code>{e(cid)}</code></p>"
                         "<p>授权后可读取本案业务明细、追溯依据、添加初始材料并使用本案模型预算。"
                         "答复建议不会自动生效，金额仍由你确认。</p>"+panel+"</section>")
            if shared and waiting_questions and (d/'agent_suggestion.json').is_file():
                from bonus_agent.mcp.decisions import question_suggestion
                if suggestion := question_suggestion(d,service.version(cid),{q['id'] for q in waiting_questions}):
                    qid, suggestion_text = suggestion
                    parts.append(f"<section><h2>Agent 对问题 {e(qid)} 的建议</h2>"
                                 f"<p>{e(suggestion_text)}</p><p>请核对原件，在下方问题中亲自选择。尚未采纳。</p></section>")
        if not job and service.task(cid).get('status')=='interrupted' and last.get('status') not in ('OK','AWAITING_TOTAL_CONFIRMATION'):
            parts.append('<section class="warn">上次任务意外中断。可从已保存的进度继续，无需重新建案。</section>')
        roles_section=material_roles_section(cid,d,roles,csrf,editor)
        if roles_section:parts.append(roles_section)
        parts.append(f"<section><h2>状态</h2>{info}</section>")
        # Approval is the primary next action, not buried under revision forms,
        # logs and historical downloads. Viewers can see exactly why it is disabled.
        if not settings_wait and not role_wait and not progress:
            parts.append(basis_confirmation_section(cid,out,case,csrf,approver,busy,current_issue,pending=pending_confirmations))
            if not current_issue:
                parts.append(analysis_section(cid,fixed_saved,csrf))
        # Fixed-chain progress uses actual per-node receipts, not number of
        # generic tool calls. A running CLI acceptance writes the same atomic
        # checkpoint as the web worker, so it can also be inspected here.
        fixed=fixed_saved
        checkpoint=out/'commission_checkpoint.json'
        if live and (not revision or live.get('revision_id') == revision['id']):
            if not fixed or live.get('checkpoint_at', 0) >= fixed.get('checkpoint_at', 0):
                fixed = live
        elif checkpoint.is_file() and checkpoint.stat().st_size > MAX_BROWSE_SNAPSHOT_BYTES:
            parts.append('<p class="mut">完整执行检查点较大；以下展示最近保存的案卷节点，详细过程见运行日志。</p>')
        if fixed:
            names=[('inventory','来源盘点'),('scope_mapping','项目四键/首发/毛利/欠款'),('reference_mapping','历史/预算/库存/逾期数据'),
                   ('project_policy','计算基数/新老/阶梯'),('coefficient_policy','各考核系数'),('hold_policy','提成总额/暂扣/项目舍入'),
                   ('basis','项目基础金额'),('basis_review','独立项目复核'),('confirm_basis','本版总额确认'),('roster','人员名单及角色'),
                   ('settlement','逐角色与人员汇总'),('settlement_review','人员独立复核'),('export','正式输出回读')]
            from bonus_agent.commission_chain import ADAPTIVE_MODE,workflow_manifest
            adaptive_view=fixed.get('mode')==ADAPTIVE_MODE
            if adaptive_view:names=[(n['id'],n['name']) for n in workflow_manifest(ADAPTIVE_MODE)['nodes']]
            if _team_only(fixed):
                labels={'roster':'核对汇总范围','settlement':'生成奖金包汇总','settlement_review':'核对已确认金额与汇总'}
                names=[(node,labels.get(node,label)) for node,label in names]
            observed={x.get('node'):x for x in fixed.get('events',[])}
            lines=[]
            for node,label in names:
                r=fixed.get('node_receipts',{}).get(node) or ({} if revision and node in revision['affected'] else fixed.get('receipts',{}).get(node) or observed.get(node,{}))
                passed=cr.approval_matches(fixed) if node=='confirm_basis' else r.get('status')=='PASS'
                text='已核验' if passed else '有反例' if r.get('status')=='FAIL' else '等待执行/确认'
                lines.append(f"<tr><td>{e(label)}</td><td class='{'ok' if passed else 'warn'}'>{e(text)}</td><td>{e(r.get('reviewer') or r.get('model') or '程序')}</td></tr>")
            parts.append("<section><h2>"+('自适应奖金核算节点' if adaptive_view else '固定提成核算节点')+"</h2><p class='mut'>节点通过代表已保存本版本验收回执；实际财务金额仍须独立核对。</p>"
                         "<div class='wrap'><table><thead><tr><th>节点</th><th>状态</th><th>处理者</th></tr></thead><tbody>"+''.join(lines)+"</tbody></table></div>"
                         +(f"<details><summary class='mut'>本轮技术诊断</summary><pre>{e(fixed['error'])}</pre></details>" if fixed.get('status')=='FAILED' and fixed.get('error') else '')+"</section>")
        if fixed:
            if fixed.get('segment_records'):
                intervals=''.join(f"<li>{e(r['period'])}：{e({'BASIS_REVIEWED':'独立总额复核完成','OK':'人员归属完成'}.get(r.get('status'),r.get('status','待执行')))}；实际生效规则 {len(r.get('rules',[]))} 条</li>" for r in fixed['segment_records'])
                parts.append('<section><h2>制度适用区间</h2><p>按实际生效月份分段独立核算；财务只确认一次全期总额，人员原值全期累计后才按实际规则舍入。</p><ul>'+intervals+'</ul></section>')
            if memory:=fixed.get('adaptive_memory'):
                saved=memory.get('saved') or {}
                history_link=(f"<p><a href='/scenarios/{e(m.get('scenario'))}#adaptive-history'>查看并停用不正确的历史经验</a>。本批材料或财务口径有变化，请在下方财务反馈与版本修订说明正确口径；不让历史记忆覆盖本批实际原文。</p>" if m.get('scenario') else '')
                from bonus_agent.adaptive_memory import experience_summary
                recorded=experience_summary(case)
                counts=recorded['description'] if recorded else '暂无已保存的经验使用记录。'
                available=(f"<p>经验库中可参考的规则有 {e(memory.get('source_candidates',0))} 条，修复经验有 {e(memory.get('verified_lessons',0))} 条。"
                           + (f"本轮保存或更新了 {e(saved.get('sources',0))} 条规则解释。" if saved.get('status')=='saved' else '')+'</p>'
                           if memory.get('enabled') else '')
                experience_mode='本轮允许参考历史经验，金额仍用本批数据重算。' if memory.get('enabled') else '本轮未启用跨案经验。'
                parts.append(f"<section><h2>本案记忆使用</h2><p>{experience_mode}</p><p>{e(counts)}</p>"+available+history_link+
                             (f"<p class='warn'>{e(memory['warning'])}</p>" if memory.get('warning') else '')+'</section>')
            if risks:=(fixed.get('indicator_risk') or {}).get('metrics'):
                ranked=sorted(risks.items(),key=lambda kv:(kv[1].get('score') is not None,kv[1].get('score') if kv[1].get('score') is not None else -1,kv[0]))[:8]
                risk_rows=''.join(f"<li>{e(v.get('label',k))}：{e('暂无运行证据' if v.get('score') is None else str(v['score'])+' / 100')}；{e('、'.join(v.get('reasons',[])+[reason for x in v.get('examples',[])[:1] for reason in x.get('reasons',[])]))}</li>" for k,v in ranked)
                parts.append('<section><h2>实际指标证据风险</h2><p>按实际反例、依赖和证据分排序；低分不等于算错，高分也不是正确概率。详细指标见完整核算记录。</p><ul>'+risk_rows+'</ul></section>')
        if fixed_saved:parts.append(commission_feedback_section(cid,out,case,csrf,editor,approver,busy))
        rounds=(case or {}).get('rounds', [])
        if rounds and saved_failure:
            rounds=[*rounds[:-1],{**rounds[-1],'failure_context':saved_failure}]
        chat_messages=store.chat(cid)[-40:]
        msgs = "".join(f"<div class='msg {m['role']}'><div class='mut'>{e(m['user'])} · {e(m['at'][5:16].replace('T', ' '))}</div>"
                       f"<div class='bubble'>{e(display_chat_text(m, rounds, external=external))}</div></div>" for m in chat_messages)
        if settings_wait:
            notice=settings_explanation(settings_report)
            if not chat_messages or chat_messages[-1].get('text')!=notice:
                msgs+=f"<div class='msg agent'><div class='mut'>系统 · 当前核算设置检查</div><div class='bubble'>{e(notice)}</div></div>"
        if role_wait:
            notice='\n'.join([reference_explanation(r) for r in roles['reports']]+[r['message'] for r in roles['errors']]
                +[f'《{r["source_file"]}》原件或输入视图已变更，旧材料用途需重新核对。' for r in roles['stale']])
            if not chat_messages or chat_messages[-1].get('text')!=notice:
                msgs+=f"<div class='msg agent'><div class='mut'>系统 · 材料原件检查</div><div class='bubble'>{e(notice)}</div></div>"
        if busy and job and job.steps:
            msgs += "<div class='msg agent'><div class='bubble mut'>正在处理……</div></div>"
        box = form(f"/cases/{cid}/chat", "<textarea name='text' rows='3' placeholder='直接问结果（如：E001 的季度奖怎么算的？），"
                                         "让智能体修改（如：华东区域系数改为 1.05），或者附上材料并说明'></textarea>"
                                         "<p><input type='file' name='files' multiple> <label class='mut'><input type='checkbox' "
                                         "name='expected' value='1'> 附件是期望结果（只用于核对，不交给智能体）</label></p>"
                                         "<p><button>发送</button> <span class='mut'>附上材料（规则文档、Excel、PDF，同名覆盖）会按新材料处理一轮；"
                                         "上一轮没完成时，发的文字作为说明，智能体带着它接着做；已完成时，提问直接回答，"
                                         "要求修改会改完重新试算</span></p>", csrf, upload=True) \
            if editor and not busy else ""
        mats = files_table(d / "materials", f"/cases/{cid}/dl/materials", csrf, f"/cases/{cid}/materials/delete" if editor and not busy else None)
        exps = files_table(d / "expected", f"/cases/{cid}/dl/expected", csrf, f"/cases/{cid}/expected/delete" if editor and not busy else None)
        n_mat = sum(1 for p in (d / "materials").rglob("*") if p.is_file())
        files = (f"<details><summary class='mut'>已有材料 {n_mat} 个（查看、下载、删除）</summary>{mats}</details>"
                 f"<details><summary class='mut'>期望结果（只用于核对）</summary>{exps}</details>")
        chat_section=f"<section id='conversation'><h2>对话</h2><div class='chat'>{msgs or '<p class=mut>还没有对话。先附上材料发送，智能体就开始处理</p>'}</div>{box}{files}</section>"
        # 问题
        if qs:
            items = [];history_items=[]
            for q in qs:
                effect = workflow.get('batch_question_effects', {}).get(q['id'], {})
                inactive = inactive_question(q, workflow, last, m.get('period'))
                state = (f"<span class='mut'>已撤回：{e(q['withdrawn'])}</span>" if q.get("withdrawn") else
                         f"<span class='ok'>已答复：{e(q['answer'])}</span>" + (f"<span class='mut'>（{e(q.get('answered_by'))} "
                                                                             f"{e(str(q.get('answered_at', ''))[:16])}）</span>"
                                                                             if q.get("answered_by") else "")
                         if q.get("answer") not in (None, "") else
                         f"<span class='ok'>第 {e(last.get('n'))} 轮已核验，本期未触发</span>" if inactive else
                         "<span class='warn'>等待答复</span>" if q.get("blocking", True) else "<span class='mut'>提示</span>")
                opts = ""
                if (editor or (fixed_saved and approver)) and not q.get("withdrawn") and not inactive:
                    opts = "".join(f"<label class='opt'><input type='radio' name='ans_{e(q['id'])}' value='{i}'> {e(o)}"
                                   + (" <b class='warn'>（需要补充具体取值或表名和位置）</b>" if answer_needs_detail(o) else '') + '</label>'
                                   for i, o in enumerate(q.get("options") or []))
                    reference=(q.get('diagnosis') or {}).get('rate_reference')
                    source_id='ref_'+e(q['id'])
                    choices=f" list='{source_id}'" if reference else ''
                    if q.get('decision_type')!='source_quality':
                        opts += (f"<label class='opt'><input type='radio' name='ans_{e(q['id'])}' value='{OTHER}'> 其他（在下面写明）</label>"
                                 f"<input type='text' name='text_{e(q['id'])}'{choices} placeholder='补充说明或其他答复'>")
                    if reference:
                        opts += (f"<datalist id='{source_id}'><option value='{e(reference)}'></option></datalist>"
                                 f"<p class='mut'>如需引用原表，可在补充说明中选择或复制这段文字<br><code>{e(reference)}</code></p>")
                sug = q.get("suggested")
                hint = (f"<div class='mut'>系统建议（需要你明确确认才生效）：{e(q['options'][sug])}</div>"
                        if isinstance(sug, int) and 0 <= sug < len(q.get("options") or []) else "")
                if hint and not any(x.get('ok') for x in q.get('evidence',[])):
                    hint += "<div class='warn'>建议还没有已核对的原件依据，请以实际材料为准。</div>"
                if inactive:
                    hint += f"<div class='mut'>{e(effect.get('evidence', {}).get('reason', ''))}</div>"
                card=f"<div class='q'><span class='mut'>问题 {e(q['id'])} · 第 {e(q.get('round',1))} 轮</span> {state}<p><b>{e(q['text'])}</b></p>{render_business_question_details(q)}{hint}{opts}</div>"
                (history_items if q.get('withdrawn') or q.get('answer') not in (None,'') or inactive else items).append(card)
            body="".join(items) or "<p class='ok'>当前没有需要你回答的业务问题。</p>"
            if history_items:
                history_help="<p class='mut'>发现以前答复有误？在下面重新选择正确口径或填写新答复后保存。重新核算时登记更正版本，保留原答复和历史核算结果；已经确认的相关金额需要重新核验。</p>" if (editor or (fixed_saved and approver)) and not busy else ''
                body+=f"<details><summary>历史答复与撤回记录（{len(history_items)} 项）</summary>{history_help}{''.join(history_items)}</details>"
            if (editor or (fixed_saved and approver)) and not busy:
                buttons = "<button>保存本次答复</button>"
                if editor and waiting_questions and last.get('status') == 'NEEDS_CONFIRMATION' and not progress:
                    buttons += " <button name='resume' value='1'>保存答复并继续核算</button>"
                if answer_version:
                    body += f"<input type='hidden' name='answer_version' value='{answer_version}'>"
                body = form(f"/cases/{cid}/answers", body + f"<p>{buttons}</p>", csrf)
            parts.append(f"<section id='questions'><h2>待确认的业务问题与答复记录</h2>{body}</section>")
        parts.append(chat_section)
        # 口径单
        if (out / rv.FILE).exists():
            parts.append(review_section(cid, out, csrf, approver and not busy))
        # 结果
        top = [p for p in sorted(out.glob("*")) if p.is_file() and p.name != cs.CASE_FILE]
        if fixed_saved:
            last_files={v[0] for v in last.get('outputs',{}).values()} if not revision or last.get('revision_id')==revision['id'] else set()
            if current_issue:last_files-=cr.CURRENT_FINANCIAL_FILES
            top=[p for p in top if p.name in last_files or p.name==cr.FILE]
        groups: dict[str, list[str]] = {}
        for p in top:
            g, note = output_kind(p.name)
            if p.name=='result.xlsx' and preferred_report:
                groups.setdefault(g,[]).append(f"<li><b><a href='/cases/{cid}/dl/out/{e(preferred_report['relative'])}'>新版核算底稿和汇总.xlsx</a></b> "
                    f"<span class='ok'>当前已核验金额的新版报表</span> · <a href='/cases/{cid}/dl/out/result.xlsx'>原已核验报表（留档）</a></li>")
            else:
                groups.setdefault(g, []).append(f"<li><a href='/cases/{cid}/dl/out/{e(p.name)}'>{e(p.name)}</a> "
                                                f"<span class='mut'>{e(note)}</span></li>")
        res = "".join((f"<p><b>{e(g)}</b></p><ul>{''.join(groups[g])}</ul>" if g == OUT_GROUPS[0] else
                       f"<details><summary>{e(g)}（{len(groups[g])} 个）</summary><ul>{''.join(groups[g])}</ul></details>")
                      for g in OUT_GROUPS if g in groups)
        hist = sorted((out / "history").glob("*")) if (out / "history").exists() else []
        res = (res or "<p class='mut'>无</p>") + (
            "<details><summary>历次存档（每轮的全部文件）</summary>" + "".join(
                f"<details><summary>{e(h.name)}</summary>{files_table(h, f'/cases/{cid}/dl/out/history/{h.name}')}</details>"
                for h in hist) + "</details>" if hist else "")
        parts.append(f"<section><h2>本轮输出</h2>{res}</section>")
        if fixed_saved:
            report_body=''
            for entry in reports:
                r=entry['metadata'];current=entry['current'] and not current_issue
                label='当前核验金额对应的报表' if current else '历史报表（不是当前核验金额）'
                report_body+=f"<p><b>{e(label)}</b> · 第 {e(r['source_round'])} 轮<br><a href='/cases/{cid}/dl/out/{e(entry['relative'])}'>下载新版核算底稿和汇总（{e(r['format'])}）</a> · {e(r['created_at'])}<br><span class='mut'>已从原件复算并核对本次交付金额，无需再次审批。</span></p>"
            if (editor or approver) and not busy and not current_issue and last.get('status')=='OK':
                report_body+=form(f'/cases/{cid}/reexport','<p><button>按当前已核验结果重新导出（不调用大模型）</button> <span class="mut">需要新版报表时使用。程序会从原件复算并生成副本，保留原结果和审批。</span></p>',csrf)
            if report_body:parts.append('<section><h2>新版报表 / 历史导出修订</h2>'+report_body+'</section>')
        # 确认
        conf = (case or {}).get("confirmed")
        cbody = (f"<p class='{'ok' if not current_issue and conf['round']==last.get('n') else 'mut'}'>{'已确认' if not current_issue and conf['round']==last.get('n') else '历史已确认（不是本版确认）'}：第 {e(conf['round'])} 轮，{e(conf['by'])}，{e(conf['at'][:16])}"
                 + (f"，{e(conf['note'])}" if conf.get("note") else "") + "</p>") if conf else "<p class='mut'>尚未确认</p>"
        if approver and not busy and not current_issue and last.get("status") == "OK" and not last.get("confirmed"):
            opts = cs.confirm_options(out)
            ask = ("<p><b>录入模板的规则" + ("（相对已有模板的改动）" if opts["has_template"] else "") + "：</b><br>"
                   + "<br>".join(e(x) for x in opts["rule_changes"] or ["规则没有改动"]) + "</p>")
            if opts["revisions"]:
                ask += "<p><b>人工调整修订</b>（勾选的录入模板，以后每期按模板计算都会自动带上；不勾选的只在本轮结果里）：</p>"
                ask += "".join(
                    f"<p><label><input type='checkbox' name='revision' value='{e(r['key'])}'"
                    + (" checked disabled" if r["required_by"] else "") + f"> {e(r['key'])}"
                    + ("（本轮新增）" if r["new"] else "")
                    + (f"（方案 {e('、'.join(r['required_by']))} 引用了它的结果，必须录入）" if r["required_by"] else "") + "：" + e("；".join(f"{x['node']} {x['amount']}（{x['reason']}）"
                                                                    for x in r["adjustments"][:5]))
                    + ("……" if len(r["adjustments"]) > 5 else "") + "</label></p>" for r in opts["revisions"])
            proof = f"<input type='hidden' name='result_version' value='{cs.confirmation_version(last)}'>"
            fixed=(case or {}).get('workspace',{}).get('workflow',{}).get('fixed_commission')
            if fixed:
                cbody += form(f"/cases/{cid}/confirm", proof + "<p>本版奖金核算链路已逐节点验收。后续每期重新绑定当前材料和规则，不使用旧版自由编制模板。</p>"
                              "<p><input type='text' name='note' placeholder='确认说明（可选）'></p>"
                              f"<button name='save' value='result'>确认第 {e(last['n'])} 轮核算结果</button>",csrf)
            else:
                cbody += form(f"/cases/{cid}/confirm", proof + ask + "<p><input type='text' name='note' placeholder='确认说明（可选）'></p>"
                              f"<p><button name='save' value='template'>确认第 {e(last['n'])} 轮结果并录入模板</button> "
                              "<button name='save' value='result'>只确认结果，不录入模板</button></p>", csrf)
        if (out / rv.FILE).exists():
            st = rv.status(out)
            cbody += (f"<p class='{'ok' if not st['pending'] else 'warn'}'>口径单：已确认 {st['confirmed']} / {st['total']} 行"
                      + (f"，{len(st['wrong'])} 行有误" if st["wrong"] else "") + "（全部确认后才能确认结果）</p>")
        cbody += ("<p class='mut'>本版确认绑定当前奖金规则、核算对象、金额及来源。以后更换规则或材料须重新绑定并核验。</p>" if fixed_saved else "<p class='mut'>确认前会核对口径单已逐条确认、输出文件没被改过，并按模板复算、与该轮结果逐分一致。确认后每期换数据直接按模板计算，不再调用大模型。</p>")
        parts.append(f"<section><h2>确认</h2>{cbody}</section>")
        if m.get("scenario") and conf and (out / "template" / "manifest.yaml").exists():
            pub = [x for x in m.get("published") or [] if x.get("confirmed_at") == conf.get("at")]
            if pub:
                pbody = f"<p class='ok'>已发布为规则版本 {e(pub[-1]['version'])}（{e(pub[-1]['by'])}，{e(pub[-1]['at'][:16])}）</p>"
            else:
                pbody = "<p class='mut'>还没有发布。发布后，这个场景以后每期新建“计算”案卷、换数据直接按这个版本算；" \
                        "本案卷里已答复的问题会记为场景记忆，下次编制时参考。</p>"
                if approver and not busy:
                    pbody += form(f"/cases/{cid}/publish", "<p><input type='text' name='note' placeholder='版本说明（可选，如 2026 年 9 月起适用）'></p>"
                                                           "<p><button>发布为场景的新规则版本</button></p>", csrf)
            parts.append(f"<section><h2>发布规则版本</h2>{pbody}</section>")
        if (out / "template" / "manifest.yaml").exists():
            tbody = form(f"/cases/{cid}/template", "<p><input type='file' name='files' multiple> <button>按模板计算</button></p>",
                         csrf, upload=True) if editor else ""
            runs = sorted((d / "runs").glob("*"), reverse=True)
            tbody += "".join(f"<details><summary>{e(r.name)}</summary>{files_table(r, f'/cases/{cid}/dl/runs/{r.name}')}</details>"
                             for r in runs)
            parts.append(f"<section><h2>按模板计算（本期数据）</h2>{tbody}</section>")
        log = store.audit_log(cid)[-30:][::-1]
        rows = "".join(f"<tr><td class='mut'>{e(a['at'][5:16].replace('T', ' '))}</td><td>{e(a['user'])}</td><td>{e(a['action'])}</td>"
                       f"<td class='mut'>{e(detail(a))}</td></tr>" for a in log)
        parts.append(f"<section><h2>操作记录</h2><div class='wrap'><table>{rows}</table></div></section>")
        return page(m["name"], "".join(parts), u)

    async def _upload(request: Request, u: dict, cid: str, area: str, single: bool = False) -> list[str]:
        case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        return await _save(cid, u, [x for x in f.getlist("files") if getattr(x, "filename", "")], area, single)

    async def _save(cid: str, u: dict, files: list, area: str, single: bool = False, description: str = '') -> list[str]:
        case_dir(cid)
        if not files:
            raise HTTPException(400, "没有选择文件")
        if single:
            files = files[:1]
        got = []          # 先把每个文件都读完、校验过，再动磁盘：有一个被拒，原有文件和其他新文件都不变
        for x in files:
            try:
                name = safe_name(x.filename)
            except ValueError as err:
                raise HTTPException(400, str(err)) from None
            data = await x.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                raise HTTPException(413, f"{name} 超过 {MAX_UPLOAD // 1024 // 1024} MB")
            got.append((name, data))
        try:
            return service.upload(cid, u["display"], area, got, single, description)
        except (ValueError, RuntimeError) as err:
            raise HTTPException(409, str(err)) from None

    @app.post("/cases/{cid}/materials")
    async def upload(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        names = await _upload(request, u, cid, "materials")
        if pending_materials(case_dir(cid), store.meta(cid)) is not None:
            return back(cid, f"已上传 {len(names)} 个文件。传齐后请在下一步操作核对清单。")
        return back(cid, f"已上传 {len(names)} 个文件，点“运行下一轮”处理")

    @app.post('/cases/{cid}/material-role')
    async def confirm_material_role(cid: str, request: Request, u: dict = Depends(user)):
        need(u,'editor')
        d=case_dir(cid);idle(cid);f=await posted(request,u)
        name=str(f.get('name',''));signature=str(f.get('signature',''));role=str(f.get('role',''))
        try:
            if safe_name(name)!=name:raise ValueError('需选择案卷中实际材料')
            with cs.case_lock(d/'out'):
                obj=cs.load_case(d/'out')
                if role in ('raw_original','absent'):
                    record=confirm_changed_input(d,name,role,signature,by=u['display'])
                else:
                    p=inside(d/'materials',name)
                    report=reference_file_report(p)
                    if not report or not hmac.compare_digest(report['signature'],signature):raise ValueError('材料内容或候选列已变化，请重新核对。')
                    if p.resolve() not in {v.resolve() for v in active_material_paths(d)}:raise ValueError('该原件的用途已确认；没有重复修改材料。')
                    record=isolate_reference_material(d,report,role,f.getlist('columns'),by=u['display'])
                if cr.state_of(obj):
                    cr.submit_locked(d/'out',obj,by=u['display'],kind='material_correction',
                        description=f'财务核对《{name}》的实际用途：{role}。保留原件和确认历史。',source_changes=[d/'materials'/name])
        except (ValueError,KeyError,cs.CaseBusyError,cr.RevisionError) as err:
            return back(cid,'未完成本次材料用途确认：'+str(err))
        store.audit(cid,u['display'],'确认实际材料用途',file=name,role=role,derived=record.get('derived_file'))
        store.chat_add(cid,'agent','智能体',f'已保存《{name}》的实际用途确认。原件及历史保留；之后只把确认参与核算的材料交给模型。')
        return back(cid,'材料用途已保存，请在下一步操作开始或继续核算')

    @app.post("/cases/{cid}/expected")
    async def upload_expected(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        await _upload(request, u, cid, "expected", single=True)
        return back(cid)

    async def _delete(cid: str, request: Request, u: dict, area: str):
        need(u, "editor")
        d = case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        try:
            p = inside(d / area, str(f.get("name", "")))
        except KeyError:
            raise HTTPException(404, "没有这个文件") from None
        try:
            with cs.case_lock(d/'out'):
                obj=cs.load_case(d/'out')
                if area=='materials' and cr.state_of(obj):
                    cr.submit_locked(d/'out',obj,by=u['display'],kind='material_correction',description=f'删除原始材料 {p.name}',source_changes=[p])
                p.unlink()
        except (cr.RevisionError,cs.CaseBusyError) as err:raise HTTPException(409,str(err)) from None
        store.audit(cid, u["display"], "删除" + ("期望结果" if area == "expected" else "材料"), file=p.name)
        return back(cid)

    @app.post("/cases/{cid}/materials/delete")
    async def delete(cid: str, request: Request, u: dict = Depends(user)):
        return await _delete(cid, request, u, "materials")

    @app.post("/cases/{cid}/expected/delete")
    async def delete_expected(cid: str, request: Request, u: dict = Depends(user)):
        return await _delete(cid, request, u, "expected")

    @app.post("/cases/{cid}/analysis")
    async def analysis_query(cid: str, request: Request, u: dict = Depends(user)):
        from starlette.concurrency import run_in_threadpool
        from bonus_agent.award_insights import inspect_case
        directory=case_dir(cid)
        f=await posted(request,u)
        idle(cid)
        version=str(f.get('version',''))
        query=str(f.get('query','')).strip()
        if not query or len(query)>300:raise HTTPException(400,'请输入不超过300字的问题。')
        try:
            response=await run_in_threadpool(inspect_case,directory/'out',version,query)
        except (cs.ConfirmError,ValueError,OSError) as exc:
            raise HTTPException(409,'当前版本未通过校验，请检查案卷进度和输入文件。') from exc
        return {'version':version,'answer':response}

    @app.post("/cases/{cid}/answers")
    async def answers(cid: str, request: Request, u: dict = Depends(user)):
        d = case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        out=d/'out'
        resume = f.get('resume') == '1'
        if resume:
            need(u, 'editor')
        try:
            with service.gate(cid), cs.case_lock(out):
                idle(cid)
                if (agent and getattr(agent,'chat_decisions',False) and store.meta(cid).get('agent_user')
                        and f.get('answer_version') != service.version(cid)):
                    raise HTTPException(409,'其他入口已更新本案，请刷新后核对当前问题，旧答复未写入。')
                obj=cs.load_case(out);fixed=cr.state_of(obj)
                if resume:
                    last = ((obj or {}).get('rounds') or [{}])[-1]
                    if last.get('status') != 'NEEDS_CONFIRMATION' or _newer_progress(_display_checkpoint(out), obj, cr.active_id(cr.load(out))):
                        return back(cid, '核算进度已更新，请查看当前问题和下一步操作。')
                try:
                    done, qs = _save_form_answers(out, fixed, {k:str(v) for k,v in f.items()}, u['display'], u['roles'])
                except PermissionError as exc:
                    raise HTTPException(403, str(exc)) from None
                if resume and done:
                    remaining = _waiting_questions(qs, obj, store.meta(cid).get('period'))
        except IncompleteAnswer as err:
            return back(cid,str(err))
        except cs.CaseBusyError as err:raise HTTPException(409,str(err)) from None
        for qid in done:
            q = next(q for q in qs if q["id"] == qid)
            store.audit(cid, u["display"], "答复问题", question=qid, answer=q["answer"])
        if resume and done:
            if remaining:
                return back(cid, f"已保存 {len(done)} 个答复，还有 {len(remaining)} 个问题需要回答。")
            if not any((d / 'materials').iterdir()):
                return back(cid, '已保存答复，请先上传核算材料。')
            return start_next_round(cid, d, u)
        return back(cid, f"已保存 {len(done)} 个答复，点“运行下一轮”继续" if done else "没有新的答复")

    @app.post("/cases/{cid}/review")
    async def review_marks(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "approver")
        d = case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        out = d / "out"
        rows = rv.load(out)
        decisions = {r["key"]: (str(f.get(f"st_{r['key']}")), str(f.get(f"note_{r['key']}", "")))
                     for r in rows if f.get(f"st_{r['key']}") in (rv.OK, rv.WRONG)}
        bulk = str(f.get("bulk", ""))
        if bulk:                      # 整节确认：可疑的行（程序检查标出的）不随整节确认，要单独确认
            marks = rv.load_marks(out)
            for r in rows:
                if f"{r['scheme']}|{r['section']}" == bulk and not r["flag"] and r["key"] not in decisions \
                        and marks.get(r["key"], {}).get("status") != rv.WRONG:
                    decisions[r["key"]] = (rv.OK, "")
        errs = rv.mark(out, decisions, u["display"])
        n_ok = sum(1 for st, _ in decisions.values() if st == rv.OK)
        n_bad = sum(1 for st, _ in decisions.values() if st == rv.WRONG) - len(errs)
        if decisions:
            store.audit(cid, u["display"], "口径单确认", confirmed=n_ok, wrong=n_bad, section=bulk or "")
        return back(cid, "；".join(errs) if errs else f"已记录：确认 {n_ok} 行" + (f"，有误 {n_bad} 行（点“运行下一轮”交给智能体改正）"
                                                                            if n_bad else ""))

    @app.post("/cases/{cid}/confirm-materials")
    async def confirm_materials(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        case_dir(cid)
        f = await posted(request, u)
        try:
            service.finalize_materials(cid, u["display"], f.get("version"), displayed_digest=f.get("digest"))
        except (RuntimeError, ValueError, cs.CaseBusyError) as err:
            return back(cid, str(err))
        return back(cid, "已核对本批材料，尚未启动核算。请查看下一步操作。")

    @app.post("/cases/{cid}/run")
    async def run(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        d = case_dir(cid)
        f = await posted(request, u)
        if not any((d / "materials").iterdir()):
            return back(cid, "还没有材料，请先上传")
        if f.get('confirm_period'):
            if f.get('run_version') and f['run_version'] != service.version(cid):
                return back(cid, '核算状态有变化，请重新检查本次期间')
            idle(cid)
            meta = store.meta(cid)
            check = runner.period_report(cid, meta)
            if not check or not check['selected'] or not hmac.compare_digest(str(f['confirm_period']), check['signature']):
                return back(cid, '核算设置或材料已变化，请重新核对期间')
            meta['period_confirmation'] = check['signature']
            store.save_meta(cid, meta)
            store.audit(cid, u['display'], '确认本次核算期间', period=check['selected'], material_periods=check['declared'],
                        signature=check['signature'])
        return start_next_round(cid, d, u, new=f.get("new") == "1",
                                expected=None if f.get('confirm_period') else f.get('run_version'))

    def start_next_round(cid, d, u, *, new=False, expected=None):
        try:
            service.start(cid, u["display"], new=new, expected=expected)
        except RuntimeError as err:
            raise HTTPException(409, str(err)) from None
        return back(cid)

    @app.post("/cases/{cid}/stop")
    async def stop(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        case_dir(cid)
        f = await posted(request, u)
        try:
            service.stop(cid, u['display'], f.get('run_id'))
        except RuntimeError as err:
            raise HTTPException(409, str(err)) from None
        return back(cid)

    @app.post("/cases/{cid}/chat")
    async def chat(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        case_dir(cid)
        f = await posted(request, u)
        text = str(f.get("text", "")).strip()[:20000]
        files = [x for x in f.getlist("files") if getattr(x, "filename", "")]
        if not text and not files:
            return back(cid)
        idle(cid)
        out=case_dir(cid)/'out';obj=cs.load_case(out);fixed=cr.state_of(obj)
        try:
            if files and f.get("expected") == "1":       # 期望结果：只登记，不交给智能体
                names = await _save(cid, u, files, "expected", single=True)
                store.chat_add(cid, "user", u["display"], f"上传了期望结果：{'、'.join(names)}（只用于核对，不交给智能体）")
                if text and not fixed:
                    runner.start(cid, u["display"], message=text)
                elif text and fixed:
                    store.chat_add(cid,'user',u['display'],text)
                    store.chat_add(cid,'agent','智能体','期望结果只用于独立核对，不用于更改计算规则。请通过「财务反馈与版本修订」登记具体异议；原计算未改变。')
            elif files:                                  # 材料：附言作为说明，按新材料处理一轮
                names = await _save(cid, u, files, "materials",description=text if fixed else '')
                store.chat_add(cid, "user", u["display"], f"上传了材料：{'、'.join(names)}" + (f"\n{text}" if text else ""))
                if pending_materials(case_dir(cid), store.meta(cid)) is not None:
                    return back(cid, '已保存上传的原件。请先确认材料清单，再开始核算。')
                runner.start(cid, u["display"], instruction=None if fixed else text or None)
            elif fixed:
                store.chat_add(cid,'user',u['display'],text)
                if cr.is_explanation(text):
                    reply=cr.explanation(out,obj,text)
                    store.chat_add(cid,'agent','智能体',reply)
                    return back(cid,'已解释本版计算，不启动新轮次')
                if cr.needs_structured_change(text):
                    store.chat_add(cid,'agent','智能体','识别到正式规则/分配变更请求。请在「调整业务规则及登记适用版本」或「仅修订指定项目角色的人员份额」选择原规则、新值及范围；由财务明确确认后才改变计算。若只是对原规则执行有异议，请使用金额异议入口。')
                    return back(cid,'新规则或份额需要明确范围和财务确认；未静默改变金额')
                if re.match(r'^q[-\w]+\s*[:：选]',text,re.I):
                    return back(cid,'请在本页具体问题处保存答复，随后运行下一轮；不将答复误登记为新的异议。')
                rev=cr.submit(out,by=u['display'],description=text,stage=cr.feedback_stage(text))
                store.audit(cid,u['display'],'登记财务反馈',revision=rev['id'],owners=rev['owners'])
                runner.start(cid,u['display'])
            elif _unfinished(case_dir(cid) / "out"):      # 上一轮没完成：文字作为说明，接着做这一轮
                store.chat_add(cid, "user", u["display"], text)
                runner.start(cid, u["display"], instruction=text)
            else:
                runner.start(cid, u["display"], message=text)
        except (RuntimeError,cr.RevisionError) as err:
            raise HTTPException(409, str(err)) from None
        return back(cid)

    @app.post('/cases/{cid}/commission-feedback')
    async def commission_feedback(cid: str, request: Request, u: dict = Depends(user)):
        if not {'editor','approver'}.intersection(u['roles']):raise HTTPException(403,'需要财务经办或审批权限')
        d=case_dir(cid);idle(cid);f=await posted(request,u)
        kind=str(f.get('kind','discrepancy'))
        meta=store.meta(cid)
        existing=cr.state_of(cs.load_case(d/'out',lightweight=True)) or {}
        # Historical case authority keeps its original store. Current
        # independent cases have no cross-case store at all.
        rule_store=Path(existing['rule_store']) if existing.get('rule_store') else None
        try:
            revision=cr.submit(d/'out',by=u['display'],kind=kind,stage=str(f.get('stage','unknown')),
                owner=str(f.get('owner','')),description=str(f.get('description',''))[:20000],
                project_keys=str(f.get('project_keys','')).splitlines(),observed=str(f.get('observed',''))[:2000],
                evidence=str(f.get('evidence',''))[:4000],field=str(f.get('field','')),value=str(f.get('value','')),
                scope=str(f.get('scope','this_case')),effective_from=str(f.get('effective_from','')),
                effective_to=str(f.get('effective_to','')),role=str(f.get('role','')),shares=str(f.get('shares',''))[:8000],
                rule_store=rule_store,approver='approver' in u['roles'],base_version=str(f.get('base_version','')))
        except (cr.RevisionError,cs.CaseBusyError) as err:return back(cid,f'未登记：{err}')
        store.audit(cid,u['display'],'登记财务修订',revision=revision['id'],kind=kind,affected=revision['affected'])
        if revision['status']=='SCHEDULED':return back(cid,'已登记规则生效版本；不改变不在适用范围内的本期结果')
        store.chat_add(cid,'user',u['display'],'财务修订：'+str(f.get('description','')))
        if str(f.get('run','0'))=='1':
            try:runner.start(cid,u['display'])
            except RuntimeError as err:return back(cid,f'反馈已保存，暂不能启动：{err}')
            return back(cid,'已保存财务反馈，开始按责任节点核验；历史结果不变')
        return back(cid,'已登记修订，旧版交付停止；点击运行下一轮执行')

    @app.post('/cases/{cid}/confirm-totals')
    async def confirm_totals(cid: str, request: Request, u: dict = Depends(user)):
        need(u, 'approver')
        case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        try:
            runner.start_confirmation(cid, u['display'], str(f.get('scheme', '')), str(f.get('digest', '')))
        except RuntimeError as err:
            raise HTTPException(409, str(err)) from None
        return back(cid, '已收到总额确认请求，正在后台复算和核验；通过后自动计算人员金额')

    @app.post("/cases/{cid}/confirm")
    async def confirm(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "approver")
        d = case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        note = str(f.get("note", "")).strip()[:500]
        save = str(f.get("save", "template")) != "result"
        picked = [str(x) for x in f.getlist("revision")] if hasattr(f, "getlist") else []
        try:   # 页面上没勾选就是都不录入：选择已经摆在表单里了
            tpl = cs.confirm(d / "out", by=u["display"], note=note, save_template=save, revisions=picked,
                             expected_version=str(f.get("result_version", "")))
        except (cs.CaseBusyError, cs.ConfirmError) as err:
            store.audit(cid, u["display"], "确认被拒绝", reason=str(err))
            return back(cid, f"不能确认：{err}")
        store.audit(cid, u["display"], "确认结果", round=cs.load_case(d / "out")["confirmed"]["round"], note=note,
                    template=str(tpl.relative_to(d)) if tpl else "未录入", revisions=picked if tpl else [])
        return back(cid, "已确认并录入模板" if tpl else "已确认结果，未录入模板")

    @app.post('/cases/{cid}/reexport')
    async def reexport(cid: str, request: Request, u: dict = Depends(user)):
        if not {'editor','approver'}.intersection(u['roles']):raise HTTPException(403,'需要财务核算或审批权限')
        d=case_dir(cid);idle(cid);await posted(request,u)
        from bonus_agent.commission_report import reexport_fixed_case
        from starlette.concurrency import run_in_threadpool
        try:workbook,meta=await run_in_threadpool(reexport_fixed_case,d/'out',u['display'])
        except (cs.ConfirmError,cs.CaseBusyError,ValueError,OSError) as exc:return back(cid,f'重新导出失败：{exc}')
        store.audit(cid,u['display'],'仅报表重新导出',report=meta['id'],source_round=meta['source_round'],sha256=meta['workbook_sha256'])
        return back(cid,'已生成新版报表，核验金额和审批记录保持不变。点击上方“下载正式结果”即可保存。')

    @app.post("/cases/{cid}/template")
    async def template(cid: str, request: Request, u: dict = Depends(user)):
        from bonus_core.template import Template
        need(u, "editor")
        d = case_dir(cid)
        run_dir = d / "runs" / (datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2))
        (run_dir / "data").mkdir(parents=True)
        f = await posted(request, u)
        saved = []
        for x in [x for x in f.getlist("files") if getattr(x, "filename", "")]:
            try:
                name = safe_name(x.filename)
            except ValueError as err:
                shutil.rmtree(run_dir)
                raise HTTPException(400, str(err)) from None
            data = await x.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                shutil.rmtree(run_dir)
                raise HTTPException(413, f"{name} 超过 {MAX_UPLOAD // 1024 // 1024} MB")
            (run_dir / "data" / name).write_bytes(data)
            saved.append((name, hashlib.sha256(data).hexdigest()))
        if not saved:
            shutil.rmtree(run_dir)
            return back(cid, "没有选择数据文件")
        try:
            tpl = Template.load(d / "out" / "template")
            results, _ = tpl.run([run_dir / "data" / n for n, _ in saved])
            written = tpl.write(results, run_dir)
        except Exception as err:  # 模板被改、数据缺列、校验不通过等，如实显示
            (run_dir / "错误.txt").write_text(str(err), encoding="utf-8")
            store.audit(cid, u["display"], "按模板计算失败", run=run_dir.name, error=str(err)[:500])
            return back(cid, f"按模板计算失败：{err}")
        store.audit(cid, u["display"], "按模板计算", run=run_dir.name, data=dict(saved),
                    pools={f"{n}/{r}": res.pool for _, (n, r, res) in written})
        return back(cid, f"已算出 {len(written)} 个结果，见“按模板计算”的 {run_dir.name}")

    @app.post("/cases/{cid}/period")
    async def set_period(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        try:
            period = norm_period(f.get("period"))
        except ValueError as err:
            return back(cid, str(err))
        m = store.meta(cid)
        if f.get('adopt_period'):
            check=runner.period_report(cid,m)
            if not check or check['declared']!=[period] or not hmac.compare_digest(str(f['adopt_period']),check['signature']):
                return back(cid,'材料或核算设置已经变化，请重新核对本次期间')
        memory = f.get('memory') == '1' if m.get('scenario') and f.get('edit_memory') == '1' else m.get('memory', True)
        isolated = bool(m.get('award_target') or m.get('scenario') == 'other_bonus')
        if isolated:
            memory = False
        period_changed = period != m.get('period')
        memory_changed = not isolated and memory != m.get('memory', True)
        if period_changed or memory_changed:
            out=case_dir(cid)/'out'
            try:
                with cs.case_lock(out):
                    obj=cs.load_case(out)
                    if fixed:=cr.state_of(obj):
                        if period_changed:
                            if fixed.get('mode')=='sales_commission_v2':
                                from bonus_core.data.period import Period
                                if Period.parse(period) is None:raise ValueError('必须明确核算期间')
                            else:
                                from bonus_agent.commission_chain import one_month
                                one_month(period)
                        description = []
                        if period_changed:description.append(f"核算期间由 {m.get('period')} 改为 {period}")
                        if memory_changed:description.append('场景记忆改为'+('开启' if memory else '关闭'))
                        cr.submit_locked(out,obj,by=u['display'],kind='material_correction',description='；'.join(description))
            except (ValueError,cs.CaseBusyError) as err:return back(cid,f'不能修改本案卷设置：{err}')
            m.pop('period_confirmation', None)
        if period:
            m["period"] = period
        else:
            m.pop("period", None)
        if m.get('scenario'):
            m['memory'] = memory
        store.save_meta(cid, m)
        store.audit(cid, u["display"], "修改核算设置", period=period or "不指定", **({'memory':memory} if m.get('scenario') else {}))
        return back(cid, f"核算期间设为 {period or '不指定'}，下一轮起生效")

    @app.post("/cases/{cid}/publish")
    async def publish(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "approver")
        d = case_dir(cid)
        idle(cid)
        f = await posted(request, u)
        m, case = store.meta(cid), cs.load_case(d / "out") or {}
        conf = case.get("confirmed")
        if not m.get("scenario") or not conf:
            return back(cid, "只有属于某个场景、已经确认的案卷才能发布")
        if conf.get("template", "") is None:
            return back(cid, "最近一次确认只确认了结果、没有录入模板，不能发布")
        if any(x.get("confirmed_at") == conf.get("at") for x in m.get("published") or []):
            return back(cid, "这次确认的结果已经发布过了")
        note = str(f.get("note", "")).strip()[:300]
        try:
            rel = rl.publish(registry, m["scenario"], d / "out" / "template", u["display"], note,
                             source=f"案卷「{m['name']}」（{cid}）第 {conf['round']} 轮", questions=load_questions(d / "out"),
                             repairs=(case.get("workspace") or {}).get("repairs"))
        except ScenarioError as err:
            store.audit(cid, u["display"], "发布被拒绝", reason=str(err)[:500])
            return back(cid, f"不能发布：{err}")
        m.setdefault("published", []).append({"version": rel.version, "by": u["display"], "at": now(), "confirmed_at": conf.get("at")})
        store.save_meta(cid, m)
        store.audit(cid, u["display"], "发布规则版本", scenario=m["scenario"], version=rel.version, note=note)
        return back(cid, f"已发布为规则版本 {rel.version}")

    @app.post("/cases/{cid}/compute")
    async def compute(cid: str, request: Request, u: dict = Depends(user)):
        need(u, "editor")
        d = case_dir(cid)
        m = store.meta(cid)
        if m.get("mode") != "compute":
            raise HTTPException(400, "只有计算模式的案卷能这样算")
        f = await posted(request, u)
        run_dir = d / "runs" / (datetime.now().strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(2))
        saved = await _save_run(run_dir, f)
        if not saved:
            return back(cid, "没有选择数据文件")
        version = str(f.get("version", "")).strip() or None
        try:
            period = norm_period(f.get("period"))
            c = rl.compute(registry, m["scenario"], [run_dir / "data" / n for n, _ in saved], run_dir, version, period)
        except Exception as err:   # 输入不符合模板、版本被改、数据缺列等，如实显示
            (run_dir / "错误.txt").write_text(str(err), encoding="utf-8")
            store.audit(cid, u["display"], "计算失败", version=version or "", run=run_dir.name, error=str(err)[:500])
            return back(cid, f"没有算出结果：{str(err).splitlines()[0]}")
        store.audit(cid, u["display"], "按规则版本计算", version=c.release.version, period=str(c.period or ""), run=run_dir.name, data=dict(saved),
                    pools={f"{n}/{r}": res.pool for n, revs in c.results.items() for r, res in revs.items()})
        return back(cid, f"已按 {c.release.version} 算出 {len(c.written)} 个结果")

    async def _save_run(run_dir: Path, f) -> list[tuple[str, str]]:
        (run_dir / "data").mkdir(parents=True)
        saved = []
        for x in [x for x in f.getlist("files") if getattr(x, "filename", "")]:
            try:
                name = safe_name(x.filename)
            except ValueError as err:
                shutil.rmtree(run_dir)
                raise HTTPException(400, str(err)) from None
            data = await x.read(MAX_UPLOAD + 1)
            if len(data) > MAX_UPLOAD:
                shutil.rmtree(run_dir)
                raise HTTPException(413, f"{name} 超过 {MAX_UPLOAD // 1024 // 1024} MB")
            (run_dir / "data" / name).write_bytes(data)
            saved.append((name, hashlib.sha256(data).hexdigest()))
        if not saved:
            shutil.rmtree(run_dir)
        return saved

    @app.get("/scenarios/{sid}", response_class=HTMLResponse)
    def scenario_page(sid: str, memory_search: str = '', u: dict = Depends(user)):
        from bonus_agent.scenarios.inputs import template_text
        try:
            sc = registry.get(sid)
            guide = sc.guide_text()
        except ScenarioError as err:
            raise HTTPException(404, str(err)) from None
        rels = registry.releases(sid)
        vrows = "".join(
            f"<tr><td>{e(r.version)}</td><td>{e(r.info.get('published_by', ''))}</td><td class='mut'>{e(str(r.info.get('published_at', ''))[:16])}</td>"
            f"<td>{e(r.info.get('note', ''))}</td><td class='mut'>{e(r.info.get('source', ''))}</td>"
            f"<td class='mut'>{e('；'.join(('通过 ' if a['ok'] else '未通过 ') + a['id'] for a in r.info.get('acceptance') or []) or '无验收用例')}</td></tr>"
            for r in reversed(rels))
        mem = registry.memory(sid).items()
        approver = "approver" in u["roles"]
        mrows = "".join(f"<div class='q'>" + (f"<label><input type='checkbox' name='del' value='{e(x['id'])}'> 删除</label> " if approver else "")
                        + f"<b>问：</b>{e(x['question'])}<div><b>答：</b>{e(x['answer'])} "
                        f"<span class='mut'>（{e(x.get('version', ''))}，{e(x.get('by', ''))}）</span></div></div>" for x in mem)
        if mem and approver:
            mrows = form(f"/scenarios/{sid}/memory/delete", mrows + "<p><button>删除选中的记忆</button></p>", u["csrf"])
        adaptive_summary=''
        from bonus_agent.scenarios.identity import is_adaptive_execution
        if is_adaptive_execution(sc.execution) and not sc.independent_scope:
            from bonus_agent.adaptive_memory import AdaptiveMemory,memory_record_problem,memory_record_time
            stored_memory=AdaptiveMemory(registry.state_dir(sid)/'adaptive_memory.json',sid)
            counts=stored_memory.counts()
            active_sources,active_repairs=counts['source_candidates'],counts['verified_lessons']
            withdrawn=sum(len(x) for x in stored_memory.data.get('withdrawals',{}).values())
            adaptive_summary=f"<div id='adaptive-history'><h3>历史经验（可核对、可停用）</h3><p>可参考规则 {active_sources} 项，修复经验 {active_repairs} 项，已停用 {withdrawn} 项。只有当前原件与历史记录一致时，编制方才会参考。每批都要重新复核和确认金额。停用后下次读取即生效，已发出的请求和历史结果保留。</p>"
            if stored_memory.warning:adaptive_summary+=f"<p class='warn'>{e(stored_memory.warning)}</p>"
            else:
                adaptive_summary+=f"<form method='get' action='/scenarios/{e(sid)}#adaptive-history'><label>按材料名称、原文关键词或错误名称查找 <input name='memory_search' value='{e(memory_search)}' placeholder='输入关键词'></label> <button>查找</button></form>"
                entries=[];needle=memory_search.strip().casefold()
                for section in ('sources','repairs'):
                    for key,record in stored_memory.data[section].items():
                        loc=record.get('source_location');loc=loc if isinstance(loc,dict) else {};where=' / '.join(str(loc.get(k,'')) for k in ('file','where') if loc.get(k))
                        proposal=record.get('proposal');proposal=proposal if isinstance(proposal,dict) else {};clauses=proposal.get('clauses');clauses=clauses if isinstance(clauses,list) else []
                        steps=record.get('steps');steps=steps if isinstance(steps,list) else []
                        text='；'.join(str(x.get('quote') or x.get('meaning','')) for x in clauses if isinstance(x,dict)) if section=='sources' else '；'.join(map(str,steps))
                        if not text:text=str(proposal.get('reason') or record.get('code',''))
                        disabled=stored_memory.data.get('withdrawals',{}).get(section,{}).get(key) or record.get('withdrawn')
                        problem=memory_record_problem(section,record)
                        if section=='sources' and not problem and record.get('simulated'):
                            problem='只在模拟测试中验证过，正式核算会重新编制'
                        if needle and needle not in f'{where} {text} {record.get("code","")} {record.get("period","")} {disabled or ""}'.casefold():continue
                        title=where or ('原件规则经验（旧记录未保存精确位置）' if section=='sources' else '技术修复经验：'+str(record.get('code','')))
                        choice=f"<label><input type='checkbox' name='entry' value='{e(section+':'+key)}'> 停用</label> " if approver and not disabled else ''
                        status=(f"<span class='mut'>已停用：{e(disabled.get('reason',''))}（{e(disabled.get('by',''))}）</span>" if isinstance(disabled,dict)
                                else f"<span class='warn'>本批不会采用：{e(problem)}</span>" if problem else "<span class='ok'>可参考，仍需本批复核</span>")
                        card=f"<div class='q'>{choice}<b>{e(title)}</b> {status}<div>{e(text[:400]+('…' if len(text)>400 else ''))}</div><p class='mut'>当时核算期间：{e(record.get('period','未记录'))}</p>"
                        if len(text)>400:card+=f"<details><summary>完整经验内容</summary><div>{e(text)}</div></details>"
                        entries.append((memory_record_time(record),card+'</div>'))
                entries.sort(key=lambda x:x[0],reverse=True);rows=''.join(x[1] for x in entries[:50]);adaptive_summary+=f"<p class='mut'>找到 {len(entries)} 项；最多展示最近50项，可以输入更具体的关键词。</p>"
                if rows and approver:
                    adaptive_summary+=form(f'/scenarios/{sid}/adaptive-memory/withdraw',rows+"<p><label>为什么不再使用选中的经验？<input name='reason' required placeholder='例如：材料里的规则曾被错误理解'></label></p><p><button>停用选中的历史经验（保留原记录）</button></p>",u['csrf'])
                else:adaptive_summary+=rows or "<p class='mut'>没有符合条件的经验。</p>"
            adaptive_summary+='</div>'
        body = (f"<h1>{e(sc.display_name)}</h1><section><p>{e(sc.description)}</p><p class='mut'>场景包：{e(sc.dir)}</p>"
                f"<p class='mut'>规则版本和记忆：{e('独立案卷，不共享' if sc.independent_scope else registry.state_dir(sid))}</p></section>"
                f"<section><h2>场景说明</h2>" + (f"<pre>{e(guide)}</pre>" if guide else "<p class='mut'>还没有场景说明（guide.md）</p>") + "</section>"
                f"<section><h2>输入模板</h2>" + (f"<pre>{e(template_text(sc))}</pre>" if sc.inputs else "<p class='mut'>还没有输入模板，计算前不做格式检查</p>") + "</section>"
                f"<section><h2>规则版本</h2>" + (f"<div class='wrap'><table><tr><th>版本</th><th>发布人</th><th>时间</th><th>说明</th><th>来源</th><th>验收</th></tr>{vrows}</table></div>"
                                              if rels else "<p class='mut'>还没有发布</p>") + "</section>"
                f"<section><h2>场景记忆</h2><p class='mut'>发布规则版本时记下的、财务确认过的口径，编制时交给智能体参考。</p>"
                + adaptive_summary + (mrows or "<p class='mut'>尚无旧版规则发布记忆</p>") + "</section>")
        return page(sc.display_name, body, u)

    @app.post('/scenarios/{sid}/adaptive-memory/withdraw')
    async def adaptive_memory_withdraw(sid: str, request: Request, u: dict = Depends(user)):
        need(u,'approver');f=await posted(request,u)
        try:sc=registry.get(sid)
        except ScenarioError as err:raise HTTPException(404,str(err)) from None
        from bonus_agent.scenarios.identity import is_adaptive_execution
        if not is_adaptive_execution(sc.execution):raise HTTPException(400,'本场景没有自适应历史经验')
        from bonus_agent.adaptive_memory import AdaptiveMemory
        selections=[]
        for raw in f.getlist('entry'):
            section,sep,key=str(raw).partition(':')
            if not sep or section not in ('sources','repairs') or not key:raise HTTPException(400,'选中的经验格式无效，请刷新后选择')
            selections.append((section,key))
        try:AdaptiveMemory(registry.state_dir(sid)/'adaptive_memory.json',sid).withdraw(selections,str(f.get('reason','')),u['display'])
        except (ValueError,cs.CaseBusyError) as err:raise HTTPException(409,str(err)) from None
        return RedirectResponse(f'/scenarios/{sid}#adaptive-history',status_code=303)

    @app.post("/scenarios/{sid}/memory/delete")
    async def memory_delete(sid: str, request: Request, u: dict = Depends(user)):
        need(u, "approver")
        f = await posted(request, u)
        try:
            registry.get(sid)
        except ScenarioError as err:
            raise HTTPException(404, str(err)) from None
        registry.memory(sid).remove([str(x) for x in f.getlist("del")])
        return RedirectResponse(f"/scenarios/{sid}", status_code=303)

    @app.get("/cases/{cid}/exports/{version}/{digest}/result.xlsx")
    def download_verified_result(cid: str, version: str, digest: str, u: dict = Depends(user)):
        """Serve the exact workbook identified by the Agent, including after login."""
        from fastapi.responses import Response

        if not all(re.fullmatch(r"[0-9a-f]{64}", value) for value in (version, digest)):
            raise HTTPException(404, "下载链接不完整，请在原案卷重新获取结果。")
        out = case_dir(cid) / "out"
        stale = "核算版本或文件已变化，请在原案卷重新获取本版报表。"
        try:
            with service.gate(cid):
                idle(cid)
                with cs.case_lock(out):
                    if service.version(cid) != version:
                        raise HTTPException(409, stale)
                    _, _, outputs = cs._checked_round(out)
                    if tuple(outputs.get("excel", ())) != ("result.xlsx", digest):
                        raise HTTPException(409, stale)
                    # FileResponse opens the path later, after the lock has been
                    # released. Return only the very bytes we just verified.
                    payload = inside(out, "result.xlsx").read_bytes()
                    if hashlib.sha256(payload).hexdigest() != digest:
                        raise HTTPException(409, stale)
        except cs.CaseBusyError:
            raise HTTPException(409, "案卷正在计算或确认，请待本轮结束后再获取报表。") from None
        except (OSError, ValueError, KeyError):
            raise HTTPException(409, stale) from None
        store.audit(cid, u["display"], "下载", file="out/result.xlsx", version=version, sha256=digest)
        return Response(
            content=payload,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": 'attachment; filename="result.xlsx"'},
        )

    @app.get("/cases/{cid}/dl/{area}/{rel:path}")
    def download(cid: str, area: str, rel: str, u: dict = Depends(user)):
        d = case_dir(cid)
        if area not in ("out", "materials", "expected", "runs"):
            raise HTTPException(404)
        try:
            p = inside(d / area, rel)
        except KeyError:
            raise HTTPException(404, "没有这个文件") from None
        if p.name == cs.CASE_FILE:
            raise HTTPException(404)
        download_name=p.name
        if area=='out' and p.name=='result.xlsx' and p.is_relative_to((d/'out'/'report_versions').resolve()):
            from bonus_agent.commission_report import read_report
            try:read_report(p)
            except (cs.ConfirmError,ValueError,OSError) as err:raise HTTPException(409,str(err)) from None
            download_name='新版核算底稿.xlsx'
        if area=='out' and p.parent==d/'out' and p.name in cr.CURRENT_FINANCIAL_FILES:
            obj=cs.load_case(d/'out')
            if cr.state_of(obj):
                try:
                    cr.validate_current(d/'out',obj,final=p.name in ('result.xlsx','engine_results.json','results.json','commission_details.json','expected_check.txt'))
                    rnd=obj['rounds'][-1]
                    if p.name!='expected_check.txt' and not any(name==p.name and cs.sha256(p)==digest for name,digest in rnd.get('outputs',{}).values()):
                        raise cs.ConfirmError('该文件不属于当前核验轮次。')
                except cs.ConfirmError as err:raise HTTPException(409,str(err)+'；原文件请从历次存档查看。') from None
        store.audit(cid, u["display"], "下载", file=f"{area}/{rel}")
        return FileResponse(p, filename=download_name)

    return app


def serve(root: str, host: str = "127.0.0.1", port: int = 8080, model: str | None = None, checker: str | None = None,
          **kw) -> None:
    import uvicorn

    from bonus_agent.llm import LLM, load_config
    cfg = load_config()
    llm = LLM.from_config(model, cfg, checker)       # 启动时就核对模型配置
    name = llm.name + (f"（交叉验证：{llm.checker_llm.name}）" if llm.checker_llm else "")
    users = Store(Path(root)).users.load()
    if not users:
        raise SystemExit(f"还没有用户，先运行：bonus-agent user add --data {root} 用户名 --roles editor,approver")
    print(f"数据目录：{Path(root).resolve()}；用户：{'、'.join(users)}；模型：{name}；浏览器打开 http://{host}:{port}",
          flush=True)
    if kw.get('mcp_user') is not None:
        import os
        if host not in ('127.0.0.1', 'localhost', '::1'):
            raise SystemExit('启用 Agent 接口时请绑定本机回环地址。跨机器接入请配置受保护的反向代理。')
        kw['mcp_token'] = os.environ.get('BONUS_MCP_TOKEN')
        kw['decision_token'] = os.environ.get('BONUS_DECISION_TOKEN')
        kw['decision_user'] = os.environ.get('BONUS_OPENWEBUI_USER_ID')
        try:
            import mcp.server
        except ImportError:
            raise SystemExit('请在当前 Python 环境安装可选依赖：python -m pip install ".[mcp]"') from None
    app = create_app(root, lambda: LLM.from_config(model, cfg, checker), model_name=name, **kw)
    uvicorn.run(app, host=host, port=port)
