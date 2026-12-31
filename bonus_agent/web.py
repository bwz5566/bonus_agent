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
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable
from urllib.parse import quote

import yaml

from bonus_agent import case as cs
from bonus_agent.agent_cases import EXTERNAL_BUDGET_NOTE
from bonus_agent.infra.atomic import is_pending_artifact, read_state_text
from bonus_agent import review as rv
from bonus_agent import commission_revision as cr
from bonus_agent.failure import diagnosis_items, explain as explain_failure, retryable, to_text
from bonus_agent.case_service import (
    CaseService, effective_settings, save_job, WEB_CASE_SCENARIOS,
    stopped_round, pending_launch_notice,
    safe_name, norm_period, load_questions, _waiting_questions, inactive_question, pending_materials,
)
from bonus_agent.case_preflight import PeriodMaterialChanged, check_period_files, settings_explanation
from bonus_agent.material_roles import (active_material_paths, material_role_report, reference_explanation,
    isolate_reference_material, confirm_changed_input, reference_file_report, role_source_digest)
from bonus_agent.recovery import fingerprint as evidence_hash
from bonus_agent.adaptive_limits import DEFAULT_MODEL_STEPS, MAX_STEP_CONTINUATIONS, DEFAULT_JOB_SECONDS
from bonus_agent.source_review import answer_needs_detail, detail_supplied

from bonus_agent.commission_revision import now
from bonus_agent.web_runner import CID, Job, Runner, record_review_progress
# Keep existing imports stable for MCP, the command line and local integrations.
from bonus_agent.web_views import (
    MAX_BROWSE_SNAPSHOT_BYTES, ROLE_NAMES, DETAIL_NAMES, OTHER, QUESTIONS_HEAD, OUT_GROUPS,
    output_kind, round_text, _server_usage_footer, usage_text, _round_status, display_chat_text,
    _formula_scope_failure, _word_review_failure, _answered_scope_failure, current_failure_context,
    render_diagnosis, source_quality_section, render_business_question_details, IncompleteAnswer,
    _answer_updates, _save_form_answers, save_answers, CSS, STATUS, e, detail, page, form,
    material_roles_section, _display_checkpoint, _newer_progress, status_text, _case_usage_notice,
    progress_snapshot, running_case_body, pending_basis_confirmations, analysis_section, _team_only,
    basis_confirmation_section, files_table, commission_feedback_section, review_section,
)

ROLES = {"editor": "传材料、答复问题、运行、按模板计算", "approver": "确认结果、发布规则版本"}
MODES = {"author": "编制", "compute": "计算"}
# Restrict new Web cases only. Existing cases still resolve their own packs,
# versions and memory through the complete registry.
PH = "如 2026-09；季度 2026Q3；年 2026；起止 2026-07~2026-09"     # 核算期间的写法提示
COOKIE = "bonus_session"
SESSION_SECONDS = 8 * 3600       # 登录 8 小时后要重新登录
MAX_FAILURES, LOCK_SECONDS = 5, 300   # 同一用户名 5 分钟内输错 5 次，暂停登录
MAX_UPLOAD = 50 * 1024 * 1024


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
        try:
            return yaml.safe_load(read_state_text(self.path)) or {}
        except FileNotFoundError:
            return {}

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
        return effective_settings(json.loads(read_state_text(self.dir(cid)/"meta.json")))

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
    return not rounds or rounds[-1].get("status") in (None, "FAILED", "STOPPED")




def inside(base: Path, rel: str) -> Path:
    p = (base / rel).resolve()
    if not p.is_relative_to(base.resolve()) or not p.is_file():
        raise KeyError(rel)
    return p



def create_app(root: str | Path, llm_factory: Callable[[], object], *, max_parallel: int = 2, model_name: str = "",
               max_steps: int = DEFAULT_MODEL_STEPS, max_tokens: int = 4_000_000, scenario_dirs: list[str | Path] | None = None,
               unlimited_case_tokens: Iterable[str] = (), case_token_limits: Iterable[str] = (),
               auto_timeout_recovery: bool=False,max_seconds: float=DEFAULT_JOB_SECONDS,
               mcp_user: str | None = None, mcp_token: str | None = None,
               legacy_case_token: str | None = None,
               decision_token: str | None = None, decision_user: str | None = None):
    """scenario_dirs：另外的场景目录（如财务维护的共享目录）；数据目录下的 scenarios/ 总会用上，规则版本和记忆默认写在那里。"""
    from fastapi import Depends, FastAPI, HTTPException, Request
    from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response

    store = Store(Path(root))
    from bonus_agent.scenarios import Registry, ScenarioError
    from bonus_agent.scenarios import releases as rl
    registry = Registry([store.root / "scenarios", *(scenario_dirs or [])])
    runner = Runner(store, llm_factory, max_parallel, max_steps, max_tokens, registry=registry,
                    unlimited_case_tokens=unlimited_case_tokens, case_token_limits=case_token_limits,
                    auto_timeout_recovery=auto_timeout_recovery,max_seconds=max_seconds)
    service = CaseService(store, runner, WEB_CASE_SCENARIOS)
    app = FastAPI(title="奖金计算", docs_url=None, redoc_url=None, openapi_url=None)

    @app.exception_handler(PeriodMaterialChanged)
    async def unstable_material(request, exc):
        return Response(str(exc), status_code=409, media_type="text/plain")

    app.state.store, app.state.runner, app.state.registry = store, runner, registry
    app.state.service = service
    sessions: dict[str, tuple[str, float]] = {}            # 会话号 -> (用户名, 到期时间)；服务重启后要重新登录
    failures: dict[str, list[float]] = {}                   # 用户名 -> 最近登录失败的时间
    app.state.sessions = sessions
    agent = None
    calculator = None
    if mcp_user is not None:
        import os
        from bonus_agent.mcp.server import install
        from bonus_agent.web_links import public_origin

        def authorize_calculator():
            if "editor" not in store.users.load().get(mcp_user, {}).get("roles", ()):
                raise PermissionError("计算账号已停用或没有核算权限。")

        calculator = install(app, store.root, mcp_user, mcp_token, authorize_calculator,
                             origin=public_origin(os.environ.get("BONUS_PUBLIC_WEB_URL", "")))
    if legacy_case_token:
        if not calculator or legacy_case_token == mcp_token or decision_token == mcp_token:
            raise ValueError("旧案卷桥接、计算和本人确认需要独立的访问凭据。")
        from bonus_agent.legacy_case_bridge import install as install_legacy
        from bonus_agent.web_decisions import install_decisions
        agent = install_legacy(app, service, mcp_user, legacy_case_token)
        install_decisions(app, agent, decision_token, decision_user, legacy_case_token)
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

    import os
    session_enabled=bool(os.environ.get("BONUS_PYTHON_WEB_MODEL"))
    if session_enabled:
        if not os.environ.get("BONUS_PYTHON_WASI") or not os.environ.get("BONUS_PYTHON_WEB_LIMIT"):
            raise ValueError("自主核算需要配置隔离 Python 运行包与单案上限。")
        from bonus_agent.mcp.web_sessions import install as install_python_sessions
        install_python_sessions(app,store,user,posted,need,max_parallel)

    if calculator:
        from starlette.concurrency import run_in_threadpool
        from bonus_core.calculator.tables import MAX_BYTES

        def calculator_access(u):
            need(u, "editor")
            if u["name"] != mcp_user:
                raise HTTPException(403)

        @app.get("/calculations/{result_id}/{sha256}.xlsx")
        async def calculation_file(result_id: str, sha256: str, u: dict = Depends(user)):
            calculator_access(u)
            try:
                data = await run_in_threadpool(calculator.download, result_id, sha256)
            except ValueError:
                raise HTTPException(404, "计算编号或文件摘要有误。") from None
            return Response(data, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                            headers={"Content-Disposition":'attachment; filename="bonus-calculation.xlsx"'})

        @app.get("/calculations/import")
        async def calculation_upload_form(u: dict = Depends(user)):
            calculator_access(u)
            return {"csrf": u["csrf"]}

        @app.post("/calculations/import")
        async def calculation_upload(request: Request, u: dict = Depends(user)):
            calculator_access(u)
            form_data = await posted(request, u)
            upload = form_data.get("file")
            if not getattr(upload, "filename", ""):
                raise HTTPException(400, "需要一个数据表。")
            try:
                raw = await upload.read(MAX_BYTES + 1)
                return await run_in_threadpool(calculator.import_bytes, upload.filename, raw)
            except Exception:
                raise HTTPException(422, "请检查表格类型、大小和数据是否可读。") from None
            finally:
                await upload.close()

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
        if session_enabled and "editor" in u["roles"]:
            body='<section><a href="/python">自主核算 · 上传原件、回答问题和下载报表</a></section>'+body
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
        stopped = (not busy and last.get('status') in ('FAILED', 'STOPPED') and not (job and job.status == 'failed')
                   and stopped_round(last, fixed_saved, service.task(cid)))
        saved_failure=None if stopped else current_failure_context(last, fixed_saved, dispatch=dispatch and external)
        revision=cr.active(cr.load(out)) if fixed_saved else None
        current_issue=''
        pending_confirmations=None
        if fixed_saved:
            pending_confirmations=[]
            try:
                cs.require_active_snapshot(out, case)
                cr.validate_current(out, case, final=last.get('status') == 'OK')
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
        shown = progress or (dict(last,status="STOPPED") if stopped else None)
        info = f"<p>{status_text({'rounds': [shown]} if shown else case)}</p>"
        if progress:
            info += (f"<p>最近一次保存进度是 {e(progress['saved_at'])}。当前网页服务没有正在执行的任务。"
                     "继续时会先核对材料、答复和已保存的步骤。</p>")
        if settings_wait and not busy:
            info += '<p class="warn">当前核算设置需确认；下一次计算不会在确认前发送模型请求。以下保留已有轮次的状态。</p>'
        if role_wait:info+='<p class="warn">当前有实际材料用途或文件待核对；确认前不发送模型请求。</p>'
        if current_issue:info+=f"<p class='warn'>{e(current_issue)} 历史文件可查看，不是当前有效交付。</p>"
        if not busy and not stopped and not current_issue and fixed_saved and fixed_saved.get('status')=='FAILED':
            diagnostic=fixed_saved.get('adaptive_diagnostic') or {}
            if diagnostic.get('owner')=='export' and fixed_saved.get('receipts',{}).get('settlement_review',{}).get('status')=='PASS':
                from bonus_agent.commission_revision import approval_matches
                if approval_matches(fixed_saved):
                    info+='<p class="warn"><b>项目和人员金额已核验通过；报表待修复。</b>保留本版总额确认和人员核算，修复输出后再交付，不需要重新猜测业务口径。</p>'
        if last.get("summary"):
            info += f"<p class='mut'>方案概述：{e(last['summary'])}</p>"
        failed = (job.status == "failed" if job and not busy else False) or (last.get("status") == "FAILED" and not busy)
        failure_view = None
        if not busy and not stopped and (last.get("error") or (job and job.status == "failed")):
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
        if not busy and not current_issue:
            try:
                comparison = check.read_text(encoding='utf-8')
            except FileNotFoundError:
                pass
            except (OSError, UnicodeError):
                info += "<p class='warn'>暂时无法读取对照说明（expected_check.txt）。请检查文件是否被占用、权限和文本编码，恢复后刷新本页。</p>"
            else:
                info += f"<p class='mut'>与期望结果核对：</p><pre>{e(comparison)}</pre>"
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
        delivery_issue, review_copy = "", None
        if fixed_saved and not current_issue and not busy and last.get("status") == "OK":
            delivery = service.delivery(cid, case)
            delivery_issue, review_copy = delivery.get("message", ""), delivery.get("archive")
        reports=[];preferred_report=None
        if fixed_saved:
            from bonus_agent.commission_report import reports_for_case
            reports=reports_for_case(out,case)
            preferred_report=next((entry for entry in reports if entry['current'] and not current_issue and not delivery_issue),None)
        upload_pending = None if role_wait or busy else pending_materials(d, m)
        launch_notice = ""
        if not busy and last.get("status") != "OK":
            try:
                launch_notice = pending_launch_notice(service.budget(cid), external=external)
            except (OSError, ValueError):
                launch_notice = "暂时无法核对上次用量，请先检查用量记录。"
        resume_version = None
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
        elif launch_notice:
            action = f"<p class='warn'>{e(launch_notice)}</p>"
            if waiting_questions:
                action += '<p>可以先<a href="#questions">保存业务答复</a>，无需重复填写。</p>'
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
        elif stopped and editor and not waiting_questions:
            action = form(f'/cases/{cid}/run', '<button>从已保存的进度继续核算</button>', csrf)
            if fixed_saved:
                resume_version = service.version(cid)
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
                and last.get('status')=='OK' and fixed_saved.get('status')=='OK'):
            if delivery_issue:
                action = f"<p class='warn'>核算已完成，交付文件暂不可用。{e(delivery_issue)}</p>"
                if issues := delivery.get("issues"):
                    files = "".join(f"<li>{e(x['label'])}《{e(x['file'])}》 · {e(x['description'])}</li>" for x in issues)
                    action += f"<details><summary>查看受影响的 {len(issues)} 个文件</summary><ul>{files}</ul></details>"
                if review_copy:
                    action += (f"<a class='download-result' href='{e(review_copy['review_url'])}'>"
                               f"核验并下载第 {review_copy['round']} 轮留档（仅供核对）</a>")
            else:
                path=preferred_report['relative'] if preferred_report else 'result.xlsx'
                link=f"<a class='download-result' href='/cases/{cid}/dl/out/{e(path)}'>下载正式结果（Excel）</a>"
                more=f'<details><summary>其他核算操作</summary>{action}</details>' if action else ''
                action=link+'<p class="mut">金额已核验。下载时会再次核对文件，无需重新核算或再次确认金额。</p>'+more
        if action:
            if f'/cases/{cid}/run' in action:
                tag = f"action='/cases/{cid}/run'"
                proof = f"<input type='hidden' name='run_version' value='{resume_version or service.version(cid)}'>"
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
                from bonus_agent.web_decisions import question_suggestion
                if suggestion := question_suggestion(d,service.version(cid),{q['id'] for q in waiting_questions}):
                    qid, suggestion_text = suggestion
                    parts.append(f"<section><h2>Agent 对问题 {e(qid)} 的建议</h2>"
                                 f"<p>{e(suggestion_text)}</p><p>请核对原件，在下方问题中亲自选择。尚未采纳。</p></section>")
        if not job and not launch_notice and service.task(cid).get('status')=='interrupted' and last.get('status') not in ('OK','AWAITING_TOTAL_CONFIRMATION'):
            parts.append('<section class="warn">上次任务意外中断。可从已保存的进度继续，无需重新建案。</section>')
        roles_section=material_roles_section(cid,d,roles,csrf,editor)
        if roles_section:parts.append(roles_section)
        parts.append(f"<section><h2>状态</h2>{info}</section>")
        # Approval is the primary next action, not buried under revision forms,
        # logs and historical downloads. Viewers can see exactly why it is disabled.
        if not settings_wait and not role_wait and not progress:
            parts.append(basis_confirmation_section(cid,out,case,csrf,approver,busy,current_issue,pending=pending_confirmations,launch_notice=launch_notice))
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
        resume_proof = f"<input type='hidden' name='resume_version' value='{resume_version}'>" if resume_version else ''
        box = form(f"/cases/{cid}/chat", resume_proof + "<textarea name='text' rows='3' placeholder='直接问结果（如：E001 的季度奖怎么算的？），"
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
                if editor and waiting_questions and last.get('status') == 'NEEDS_CONFIRMATION' and not progress and not launch_notice:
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
        top = [p for p in sorted(out.glob("*"))
               if p.is_file() and p.name != cs.CASE_FILE and not is_pending_artifact(p.name)]
        if fixed_saved:
            outputs = last.get('outputs') or {}
            last_files = set()
            if isinstance(outputs, dict) and (not revision or last.get('revision_id') == revision['id']):
                last_files = {v[0] for v in outputs.values()
                              if isinstance(v, (list, tuple)) and len(v) == 2 and isinstance(v[0], str)}
            if current_issue or delivery_issue:
                last_files -= cr.CURRENT_FINANCIAL_FILES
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
            if (editor or approver) and not busy and not current_issue and not delivery_issue and last.get('status')=='OK':
                report_body+=form(f'/cases/{cid}/reexport','<p><button>按当前已核验结果重新导出（不调用大模型）</button> <span class="mut">需要新版报表时使用。程序会从原件复算并生成副本，保留原结果和审批。</span></p>',csrf)
            if report_body:parts.append('<section><h2>新版报表 / 历史导出修订</h2>'+report_body+'</section>')
        # 确认
        conf = (case or {}).get("confirmed")
        cbody = (f"<p class='{'ok' if not current_issue and conf['round']==last.get('n') else 'mut'}'>{'已确认' if not current_issue and conf['round']==last.get('n') else '历史已确认（不是本版确认）'}：第 {e(conf['round'])} 轮，{e(conf['by'])}，{e(conf['at'][:16])}"
                 + (f"，{e(conf['note'])}" if conf.get("note") else "") + "</p>") if conf else "<p class='mut'>尚未确认</p>"
        if approver and not busy and not current_issue and not delivery_issue and last.get("status") == "OK" and not last.get("confirmed"):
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
        return await _save(cid, u, [x for x in f.getlist("files") if getattr(x, "filename", "")], area, single,
                           add_only=area == "materials" and request.headers.get("X-Bonus-Materials") == "add-only")

    async def _save(cid: str, u: dict, files: list, area: str, single: bool = False, description: str = '', *, add_only=False) -> list[str]:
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
            return service.upload(cid, u["display"], area, got, single, description, add_only=add_only)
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
        except cs.DeliveryError as exc:
            raise HTTPException(409, str(exc)) from exc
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
        if done:
            try:
                notice = pending_launch_notice(service.budget(cid), external=store.meta(cid).get("controller") == "external")
            except (OSError, ValueError):
                notice = "暂时无法核对上次用量，请先检查用量记录。"
            if notice:
                return back(cid, f"已保存 {len(done)} 个答复。{notice}")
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
                # A standalone resume command is never a financial objection,
                # a business answer or approval of the amount on screen.
                if re.fullmatch(r'(?:请)?(?:继续(?:核算|计算|运行)?|从上次继续|续跑|运行下一轮)[。！!]*', text):
                    version = f.get('resume_version')
                    if not version or not stopped_round(obj['rounds'][-1], fixed, service.task(cid)):
                        return back(cid, '请查看「下一步操作」。未修改口径、确认总额或启动新任务。')
                    response = start_next_round(cid, case_dir(cid), u, expected=version)
                    store.chat_add(cid, 'user', u['display'], text)
                    return response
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
        return pinned_workbook(cid, version, digest, u)

    @app.get("/cases/{cid}/archives/{version}/{number}/{digest}/result.xlsx")
    def download_review_copy(cid: str, version: str, number: str, digest: str, u: dict = Depends(user)):
        if not re.fullmatch("[1-9][0-9]{0,15}", number):
            raise HTTPException(404, "留档轮次不完整。")
        return pinned_workbook(cid, version, digest, u, int(number))

    def pinned_workbook(cid, version, digest, u, number=None):
        """Both downloads require login and the current case, but use distinct sources."""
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
                    if number is None:
                        payload = cs.verified_workbook(out, digest)
                    else:
                        payload = cs.verified_review_copy(out, number, digest)
        except cs.DeliveryError as err:
            raise HTTPException(409, str(err)) from None
        except cs.CaseBusyError:
            raise HTTPException(409, "案卷正在计算或确认，请待本轮结束后再获取报表。") from None
        except (OSError, ValueError, KeyError, TypeError, IndexError):
            if number is not None:
                raise HTTPException(409, "本轮文件状态、留档或核算版本未通过核对。请刷新案卷后检查本轮记录。") from None
            raise HTTPException(409, stale) from None
        if number is None:
            disposition = 'attachment; filename="result.xlsx"'
            store.audit(cid, u["display"], "下载", file="out/result.xlsx", version=version, sha256=digest)
        else:
            disposition = "attachment; filename*=UTF-8''" + quote(f"第{number}轮留档-仅供核对.xlsx")
            store.audit(cid, u["display"], "下载留档核对", file=f"out/history/第{number}轮/result.xlsx",
                        version=version, sha256=digest)
        return Response(
            content=payload,
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers={"Content-Disposition": disposition},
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
        if p.name == cs.CASE_FILE or (area == "out" and is_pending_artifact(p.relative_to((d / area).resolve()))):
            raise HTTPException(404)
        download_name = p.name
        payload = None
        out = d / "out"
        try:
            if area == "out" and p.name == "result.xlsx" and p.is_relative_to((out / "report_versions").resolve()):
                from bonus_agent.commission_report import read_report
                meta = read_report(p)
                payload = cs.check_output_files(p.parent, {"excel": [p.name, meta["workbook_sha256"]]}, capture=p.name)
                download_name = "新版核算底稿.xlsx"
            elif area == "out" and p.name == "result.xlsx" and p.parent.parent == out / "history":
                # History is read-only evidence, never a substitute for a current release.
                obj = cs.load_case(out) or {}
                cs.require_active_snapshot(out, obj)
                rounds = [r for r in obj.get("rounds", []) if f"第{r.get('n')}轮" == p.parent.name]
                if len(rounds) != 1 or rounds[0].get("status") != "OK":
                    raise cs.ConfirmError("该历史报表没有唯一对应的核验轮次。")
                record = rounds[0].get("outputs", {}).get("excel")
                try:
                    payload = cs.check_output_files(p.parent, {"excel": record}, capture=p.name)
                except cs.DeliveryError:
                    raise cs.ConfirmError("该轮留档无法读取或与核验记录不符，请核对历史备份。") from None
                download_name = p.parent.name + "-历史核算结果.xlsx"
            elif area == "out" and p.parent == out and p.name in cr.CURRENT_FINANCIAL_FILES:
                with service.gate(cid):
                    idle(cid)
                    with cs.case_lock(out):
                        if p.name == "result.xlsx":
                            payload = cs.verified_workbook(out)
                        else:
                            obj = cs.load_case(out)
                            if cr.state_of(obj):
                                cs.require_active_snapshot(out, obj)
                                cr.validate_current(out, obj, final=p.name in (
                                    "engine_results.json", "results.json", "commission_details.json", "expected_check.txt"))
                                if p.name != "expected_check.txt":
                                    outputs = obj["rounds"][-1].get("outputs", {})
                                    entries = {k:v for k,v in outputs.items() if v[0] == p.name}
                                    if not entries:
                                        raise cs.ConfirmError("该文件不属于当前核验轮次。")
                                    payload = cs.check_output_files(out, entries, capture=p.name)
        except cs.CaseBusyError:
            raise HTTPException(409, "案卷正在计算或确认，请待本轮结束后再获取报表。") from None
        except cs.ConfirmError as err:
            raise HTTPException(409, str(err)) from None
        except (ValueError, OSError, KeyError, IndexError):
            raise HTTPException(409, "无法核对本轮文件，请检查文件是否可读以及本轮留档是否完整。") from None
        store.audit(cid, u["display"], "下载", file=f"{area}/{rel}")
        if payload is not None:
            # FileResponse would reopen the path after verification and lock release.
            import mimetypes
            return Response(content=payload, media_type=mimetypes.guess_type(download_name)[0] or "application/octet-stream",
                            headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(download_name)})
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
        kw['legacy_case_token'] = os.environ.get('BONUS_CASE_BRIDGE_TOKEN')
        if kw['legacy_case_token']:
            kw['decision_token'] = os.environ.get('BONUS_DECISION_TOKEN')
            kw['decision_user'] = os.environ.get('BONUS_OPENWEBUI_USER_ID')
        try:
            import mcp.server
        except ImportError:
            raise SystemExit('请在当前 Python 环境安装可选依赖：python -m pip install ".[mcp]"') from None
    app = create_app(root, lambda: LLM.from_config(model, cfg, checker), model_name=name, **kw)
    uvicorn.run(app, host=host, port=port)
