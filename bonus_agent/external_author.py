"""One ephemeral request per case run. The normal engine still owns every checkpoint."""

from contextlib import contextmanager
import json
import secrets
import threading
import time

from bonus_agent.llm import LLM, LLMError, RunBudgetError


class NodeChannel:
    def __init__(self, runner, job, timeout=900):
        self.runner = runner
        self.job = job
        self.timeout = timeout
        self.condition = threading.Condition()
        self.pending = None
        self.catalog = None
        self.response = None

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
            self.runner._progress(
                job, f"等待对话中的 Agent 编制 {node}。请在原聊天中继续，或停止后切换回网页编制。"
            )
            self.pending = (identity, data, encoded, deadline)
            self.condition.notify_all()
            try:
                while not job.cancel and self.response is None:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        raise RunBudgetError(
                            "未及时收到外部 Agent 的节点答复，已暂停。请在原聊天中查询进度并从已保存节点继续。"
                        )
                    self.condition.wait(min(0.3, left))
                response = self.response
            finally:
                self.pending = self.response = None
                self.runner._progress(job, "正在恢复核算并校验本节点")
        # Do not hold the channel lock while waiting for an engine slot.
        if job.cancel:
            raise RunBudgetError("已停止等待外部 Agent，保留已验收的节点。")
        return response

    def read(self, node_id=None, offset=0):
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
            if len(encoded) <= 28000 and not offset:
                return dict(**identity, **data, next_offset=None)
            end = offset + 24000
            return dict(
                **identity,
                offset=offset,
                json_part=encoded[offset:end],
                next_offset=end if end < len(encoded) else None,
            )

    def source(self, node_id, source, start, limit, column):
        with self.condition:
            if not self.read(node_id) or not node_id or self.catalog is None:
                raise ValueError("请先读取当前待编制节点。")
            if start < 1 or not 1 <= limit <= 30 or column < 1:
                raise ValueError("起始行和列从 1 开始，每次读取 1 到 30 行。")
            cat = self.catalog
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
        with self.condition:
            if (
                not self.pending
                or self.pending[0]["node_id"] != node_id
                or self.response is not None
                or self.job.cancel
                or time.monotonic() >= self.pending[3]
            ):
                raise ValueError("节点已处理或已过期，请读取最新进度，不要重复提交。")
            self.runner.store.audit(self.job.cid, "外部 Agent", "提交节点候选", **self.pending[0])
            self.response = response
            self.condition.notify_all()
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
