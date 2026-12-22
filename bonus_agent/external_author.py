"""One ephemeral request per case run. The normal engine still owns every checkpoint."""

from contextlib import contextmanager
import hashlib
import json
import math
import secrets
import threading
import time

from bonus_agent.llm import CalculationStopped, LLM, LLMError, RunBudgetError


# Only these server-authored messages may enter the audit record and case diagnostics.
WORKER_PAUSES = {
    "budget": ("剩余额度不足以编制本步。", "核对常驻 Agent 和核算服务的剩余额度，额度足够后再继续。"),
    "model": ("编制模型没有返回可用结果。", "检查常驻 Agent 的模型配置和服务状态，恢复后再继续。"),
    "repeated": ("相同输入反复得到相同候选，已停止重复提交。", "请先核对上次退回的原因及相应原件，再决定如何修正。"),
    "protocol": ("本步的输入或回复格式未通过检查。", "请检查常驻 Agent 和核算服务的版本及本步所需字段，再继续。"),
    "window": ("本步剩余时间太短，新的编制请求尚未发出。", "请从本步继续。若反复出现，请核对领取任务的延迟和节点等待时长。"),
    "context": ("本步需要的证据和草稿超过了编制模型的输入上限。", "请按规则或表格分组后再编制，保留完整原件。单独增加调用额度无法解决这个问题。"),
    "usage_unknown": ("本次模型调用的实际用量还未核实。", "请先核对模型账单及预留用量，核清前不要重发请求。"),
    "source_recheck": ("断线后重新读取材料，上次使用的原件页内容变了，或已无法读取。未继续调用模型。",
                       "请核对本案上传的文件和版本。若更换过材料，请按新版重新核算。文件未变时，请先确认原件能打开，再从停点继续。"),
}


def worker_pause_message(reason):
    if not isinstance(reason, str) or reason not in WORKER_PAUSES:
        raise ValueError("未知的常驻 Agent 暂停原因。")
    cause, advice = WORKER_PAUSES[reason]
    return f"常驻 Agent 暂停编制（{reason}）。{cause}{advice}"


# Count only complete physical scans. Never evict cold groups and label a sample as exact.
MAX_PROFILE_GROUPS = 20_000
MAX_PROFILE_BYTES = 4_000_000


def _profile_source(cat, source, start, limit, columns):
    from bonus_agent.agent_cases import _clean

    if (not isinstance(columns, list) or not 1 <= len(columns) <= 4
            or any(type(c) is not int or c < 1 for c in columns) or len(set(columns)) != len(columns)):
        raise ValueError("请指定 1 至 4 个不同的实际列号，首列为 1。")
    sheet = source in cat.sheets
    table = cat.sheets.get(source) if sheet else cat.tables.get(source)
    if table is None:
        raise ValueError("分组计数仅支持本节点中的 S 表和 T 制度表。")
    if not 1 <= start <= len(table.rows):
        raise ValueError(f"{source} 只有 {len(table.rows)} 行，请指定实际存在的首条数据行。")

    groups = {}
    size = 0
    last_col = max(columns)
    for row in range(start, len(table.rows) + 1):
        physical = table.rows[row - 1]
        if last_col > len(physical):
            raise ValueError(f"{source} 不存在 R{row}C{last_col}，无法完整计数，请核对列号及该行宽度。")
        values = [
            table.preview_cell(row, c) if sheet else physical[c - 1]
            for c in columns
        ]
        # Match the source preview's JSON types. Python tuples would merge True and 1.
        key = json.dumps(values, ensure_ascii=False, allow_nan=False, default=str)
        if key not in groups:
            size += len(key.encode("utf-8"))
            if len(groups) >= MAX_PROFILE_GROUPS or size > MAX_PROFILE_BYTES:
                raise ValueError("不同组合过多或内容过长，未返回部分计数。请减少分组列或改用逐页查证。")
            groups[key] = [0, row]
        groups[key][0] += 1

    ranked = sorted(groups, key=lambda k: (-groups[k][0], groups[k][1]))
    items = [
        dict(values=json.loads(k), count=groups[k][0], first_row=groups[k][1])
        for k in ranked[:limit]
    ]
    if _clean(items) != items:
        raise ValueError("所选组合包含必须隐藏的本地路径，无法显示准确分组。请改用其他列。")
    omitted = len(groups) - len(items)
    return dict(
        source=source, start=start, group_columns=columns, scanned_rows=len(table.rows) - start + 1,
        distinct_count=len(groups), items=items, complete=omitted == 0, omitted_groups=omitted,
    )


class NodeChannel:
    def __init__(self, runner, job, timeout=900):
        self.runner = runner
        self.job = job
        self.timeout = timeout
        self.agent_dispatch = getattr(getattr(runner, "agent", None), "agent_dispatch", False)
        self.condition = threading.Condition()
        self.pending = None
        self.catalog = None
        self.response = None
        self.opened_at = None
        self.claimed_node = None

    @contextmanager
    def _yield_slot(self):
        self.runner.slots.release()
        try:
            yield
        finally:
            self.runner.slots.acquire()

    def request(self, node, requirements, packet, remaining):
        from bonus_agent.agent_cases import _clean

        wait = self.timeout if remaining is None else min(self.timeout, remaining)
        deadline = time.monotonic() + wait
        job = self.job
        identity = dict(run_id=job.run_id, node_id=secrets.token_hex(16), node=node)
        # Filter before paginating. Never page raw provider messages or system prompts.
        data = _clean(dict(requirements=requirements, packet=packet))
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with self._yield_slot(), self.condition:
            message = (
                f"等待常驻 Agent 提交节点 {node}。无需在聊天中重复发送。若一直停在这里，请检查常驻进程。"
                if self.agent_dispatch else
                f"等待对话中的 Agent 编制 {node}。请在原聊天中继续，或停止后切换回网页编制。"
            )
            self.runner._progress(job, message)
            self.opened_at = time.monotonic()
            self.claimed_node = None
            self.pending = (identity, data, encoded, deadline)
            self.condition.notify_all()
            try:
                while not job.cancel and self.response is None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        advice = (
                            "请检查常驻 Agent 是否运行并能连接核算服务，再从已保存的进度继续。"
                            if self.agent_dispatch else "请在原聊天中查询进度并从已保存节点继续。"
                        )
                        raise RunBudgetError("未及时收到外部 Agent 的节点答复，已暂停。" + advice)
                    self.condition.wait(min(0.3, left))
                response = self.response
            finally:
                message = (str(self.response) if isinstance(self.response, RunBudgetError)
                           else "正在恢复核算并校验本节点")
                self.pending = self.response = None
                self.runner._progress(job, message)
        # Do not hold the channel lock while waiting for an engine slot.
        # A worker failure already accepted by the channel (including
        # unknown token usage) must survive a simultaneous stop request.
        if isinstance(response, RunBudgetError):
            raise response
        if job.cancel:
            raise CalculationStopped("已停止等待外部 Agent，保留已验收的节点。")
        return response

    def wait_remaining(self):
        """Observe the actual node deadline without exposing its packet or resetting the timer."""
        with self.condition:
            if not self.pending or self.response is not None or self.job.cancel:
                return None
            return max(0, math.ceil(self.pending[3] - time.monotonic()))

    def wait_status(self):
        """One atomic snapshot. A case-level connection is not proof of a node pickup."""
        with self.condition:
            remaining = self.wait_remaining()
            if remaining is None:
                return None
            identity = self.pending[0]
            node = identity["node"]
            claimed = self.claimed_node == identity["node_id"]
            elapsed = int(time.monotonic() - self.opened_at) if self.opened_at is not None else 0
            label = next((label for prefix, label in (
                ("scope_mapping", "核算范围、分组和参与计算的原始记录"),
                ("reference_mapping", "辅助表与核算对象的对应关系"),
                ("adaptive/source_inventory", "输入材料与数据来源"),
                ("adaptive/rules/", "本组业务规则"),
                ("adaptive/roster", "人员名单和分配依据"),
                ("adaptive/award_scope", "材料适用的奖项"),
            ) if node.startswith(prefix)), "本步核算要求")
            agent = "常驻 Agent" if self.agent_dispatch else "聊天 Agent"
            if claimed:
                message = f"{agent} 已领取{label}，等待它交回结果。"
            elif self.agent_dispatch:
                message = f"常驻 Agent 尚未领取任务。待处理的是{label}。"
                if elapsed >= 30:
                    message += "请检查常驻服务是否运行并已连接。无需重新提交材料或答复。"
            else:
                message = f"聊天 Agent 尚未领取任务。待处理的是{label}。请在原聊天中继续，不要重复启动。"
            return dict(**identity, node_claimed=claimed, waiting_seconds=max(0, elapsed),
                        remaining_seconds=remaining, progress=message)

    def wait_for_node(self, seconds):
        # Never hold the per-case gate while waiting. The caller revalidates
        # permissions and job identity before handing out any new content.
        with self.condition:
            if not self.job.cancel and (not self.pending or self.response is not None):
                self.condition.wait(timeout=seconds)

    def read(self, node_id=None, offset=0, *, claim=False):
        with self.condition:
            if not self.pending or self.response is not None or self.job.cancel:
                return None
            identity, data, encoded, deadline = self.pending
            if node_id is None:
                return identity.copy()
            if (node_id and identity["node_id"] != node_id) or (offset and not node_id):
                raise ValueError("节点已更新，请重新读取当前节点。")
            if not 0 <= offset < len(encoded):
                raise ValueError("分页位置超出当前节点。")
            if claim and not offset and time.monotonic() < deadline:
                self.claimed_node = identity["node_id"]
            if len(encoded) <= 28000 and not offset:
                return dict(**identity, **data, next_offset=None)
            end = offset + 24000
            return dict(
                **identity,
                offset=offset,
                json_part=encoded[offset:end],
                packet_sha256=hashlib.sha256(encoded.encode()).hexdigest(),
                next_offset=end if end < len(encoded) else None,
            )

    def source(self, node_id, source, start, limit, column, group_columns=None):
        with self.condition:
            if not self.read(node_id) or not node_id or self.catalog is None:
                raise ValueError("请先读取当前待编制节点。")
            if start < 1 or not 1 <= limit <= 30 or column < 1:
                raise ValueError("起始行和列从 1 开始，每次读取 1 到 30 行。")
            cat = self.catalog
            if group_columns is not None:
                if column != 1:
                    raise ValueError("分组请直接指定原表列号，不要同时指定起始列偏移。")
                return _profile_source(cat, source, start, limit, group_columns)
            if source in cat.blocks:
                return dict(source=source, **cat.blocks[source])
            if not source:
                items = [
                    dict(source=k, file=v.file, sheet=v.name, rows=len(v.rows))
                    for k, v in cat.sheets.items()
                ]
                items.extend(
                    dict(source=k, file=v.file, title=v.title, rows=len(v.rows))
                    for k, v in cat.tables.items()
                )
                items.extend(
                    dict(source=k, file=v.get("file", ""), where=v.get("where", ""))
                    for k, v in cat.blocks.items()
                )
            else:
                table = cat.sheets.get(source) or cat.tables.get(source)
                if not table:
                    raise ValueError("仅支持本节点原件的 S、T、R 编号。")
                items = table.rows
            page = items[start - 1 : start - 1 + limit]
            if source:
                cells = []
                for row, values in enumerate(page, start):
                    cols = range(column, min(column + 40, len(values) + 1))
                    cells.append(
                        dict(
                            row=row,
                            width=len(values),
                            values=[
                                table.preview_cell(row, col) if source in cat.sheets else values[col - 1]
                                for col in cols
                            ],
                        )
                    )
                page = json.loads(json.dumps(cells, default=str, ensure_ascii=False))
            return dict(
                source=source,
                items=page,
                column=column,
                count=len(items),
                next_start=start + limit if start + limit <= len(items) else None,
            )

    def submit(self, node_id, response):
        if (
            not isinstance(response, dict)
            or not response
            or len(json.dumps(response, ensure_ascii=False, allow_nan=False)) > 256000
        ):
            raise ValueError("请提交本节点的完整 JSON 对象，最多 256000 字符。")
        return self._complete(node_id, response)

    def pause(self, node_id, reason):
        if not self.agent_dispatch:
            raise ValueError("未启用常驻 Agent。")
        return self._complete(node_id, RunBudgetError(worker_pause_message(reason)), reason=reason)

    def _complete(self, node_id, response, *, reason=None):
        # A pause and a candidate compete for the same single-use response slot.
        with self.condition:
            if (
                not self.pending
                or self.pending[0]["node_id"] != node_id
                or self.response is not None
                or self.job.cancel
                or time.monotonic() >= self.pending[3]
            ):
                raise ValueError("节点已处理或已过期，请读取最新进度，不要重复提交。")
            if reason:
                self.runner.store.audit(self.job.cid, "常驻 Agent", "暂停本步编制", reason=reason, **self.pending[0])
            else:
                self.runner.store.audit(self.job.cid, "外部 Agent", "提交节点候选", **self.pending[0])
            self.response = response
            self.condition.notify_all()
            if reason:
                return dict(**self.pending[0], accepted=True, paused=True, reason=reason)
            return dict(
                **self.pending[0],
                accepted=True,
                next_action="候选已接收，等待引擎校验。调用 bonus_next_node 读取下一步。",
            )


class ExternalAuthor(LLM):
    def __init__(self, configured, channel):
        if not configured.checker_llm or configured.checker_llm is configured:
            raise RuntimeError("外部编制需要独立复核模型，请检查服务的 checker 配置。")
        super().__init__(
            "mcp-author",
            "mcp-author",
            "",
            "",
            checker_llm=configured.checker_llm,
            checker_required=True,
            usage=configured.usage,
            vision=False,
            vision_llm=(
                configured.image_llm
                if getattr(configured, "vision_declared", False)
                else getattr(configured, "vision_llm", None)
            ),
        )
        self.channel = channel

    def external_request(self, node, requirements, packet, budget, catalog):
        remaining = budget.snapshot()["remaining_seconds"]
        self.usage.calls += 1
        self.last_call = {"model": self.name, "node": node}
        self.channel.catalog = catalog
        try:
            return self.channel.request(node, requirements, packet, remaining)
        finally:
            self.channel.catalog = None

    def chat(self, *args, **kwargs):
        raise LLMError("该步骤不支持外部编制，请检查节点路由。")

    chat_tools = chat
