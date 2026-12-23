"""Case job ownership, worker handoff and progress. No HTTP route registration."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
import secrets
import threading
from typing import Callable, Iterable, TYPE_CHECKING

from bonus_agent import case as cs
from bonus_agent.adaptive_limits import DEFAULT_MODEL_STEPS, MAX_STEP_CONTINUATIONS, DEFAULT_JOB_SECONDS
from bonus_agent.case_preflight import check_period_files, settings_explanation
from bonus_agent.case_service import approval_request_id, effective_settings, pending_launch_notice, pending_materials, read_case_budget, save_job
from bonus_agent.commission_revision import now
from bonus_agent.failure import retryable, to_text
from bonus_agent.material_roles import (active_material_paths, material_role_report,
                                       reference_explanation, role_source_digest)
from bonus_agent.recovery import fingerprint as evidence_hash
from bonus_agent.web_views import _team_only, round_text

if TYPE_CHECKING:
    from bonus_agent.web import Store


CID = re.compile(r"^[0-9a-f]{12}$")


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
    approval_request_id: str = ""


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
                 auto_timeout_recovery: bool=False,max_seconds: float=DEFAULT_JOB_SECONDS):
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

    def _reserve(self, cid: str, user: str, *, phase: str = 'calculation', message: str = '', approval_request=None) -> Job:
        if self.store.meta(cid).get("mode") == "compute":
            raise RuntimeError("计算模式的案卷按已发布的规则版本计算，不运行智能体")
        with self.gate(cid):
            if self.running(cid):
                raise RuntimeError("这个案卷正在运行，请等本轮结束")
            # Do this before replacing task.json, also for a browser retry
            # or chat instruction while the last worker is settling a call.
            meta = self.store.meta(cid)
            try:
                budget = read_case_budget(self.store.dir(cid), self.token_limit(cid))
                notice = pending_launch_notice(budget, external=meta.get("controller") == "external")
            except ValueError as exc:
                raise RuntimeError(str(exc)) from exc
            except OSError as exc:
                raise RuntimeError("无法读取本案用量记录，未启动新任务。") from exc
            if notice:
                raise RuntimeError(notice)
            if phase == 'calculation' and pending_materials(self.store.dir(cid), meta) is not None:
                raise RuntimeError("请先核对本批材料清单并确认已传齐。未启动核算。")
            job = Job(cid, user, phase=phase, message=message)
            if approval_request is not None:
                job.approval_request_id = approval_request_id(cid, job.run_id, user, *approval_request)
            if meta.get('controller') == 'external':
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
        job = self._reserve(cid, user, phase='approval', message='已收到总额确认请求，等待后台复算',
                            approval_request=(scheme, digest))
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
                budget.should_stop = lambda: job.cancel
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
                           "STOPPED": "已按要求停止，已保存核算进度",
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
