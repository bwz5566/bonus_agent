"""Host-side model adapters. A single ledger covers all runs in a campaign."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import time
from contextlib import closing
from pathlib import Path


class SessionStop(RuntimeError):
    """A request cannot be sent or its cost cannot be verified."""


class ReservationTooLarge(SessionStop):
    """Preflight only. No ledger entry or provider dispatch has taken place."""


def strict_object(content):
    """Never let the JSON decoder silently overwrite a duplicate field."""
    from .llm import LLMError, model_json_decoder

    if not isinstance(content, str) or not content.strip():
        raise ReplyFormatError("模型未返回 JSON 文本。", kind="empty_content")
    try:
        value = model_json_decoder().decode(content)
    except json.JSONDecodeError:
        raise
    except (LLMError, RecursionError, ValueError) as exc:
        raise ReplyFormatError("模型 JSON 字段重复、数值或嵌套层级无效。", kind="invalid_object") from exc
    if not isinstance(value, dict):
        raise ReplyFormatError("模型未返回对象。", kind="non_object")
    return value


class Meter:
    ENVELOPE_TOKENS = 2048
    def __init__(self, path, limit):
        self.path = Path(path)
        if type(limit) is not int or limit < 1:
            raise ValueError("请提供明确的累计 token 上限。")
        with closing(self._open()) as c, c:
            c.execute("CREATE TABLE IF NOT EXISTS cap (id INTEGER PRIMARY KEY, tokens INTEGER NOT NULL)")
            c.execute("INSERT OR IGNORE INTO cap VALUES (1,?)", (limit,))
            if c.execute("SELECT tokens FROM cap WHERE id=1").fetchone() != (limit,):
                raise SessionStop("已登记的额度不同，请核查原账本。")
            c.execute("""CREATE TABLE IF NOT EXISTS calls (
                id INTEGER PRIMARY KEY, run TEXT, node TEXT, model TEXT, request_sha TEXT,
                created REAL, reserved INTEGER NOT NULL, status TEXT NOT NULL,
                consumed INTEGER, elapsed REAL, receipt TEXT)""")

    def _open(self):
        return sqlite3.connect(self.path, timeout=20)

    @classmethod
    def inspect(cls, path):
        """Read the existing ledger without creating tables, locks for writing or new calls."""
        uri = Path(path).resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=2)) as c:
            limit = c.execute("SELECT tokens FROM cap WHERE id=1").fetchone()[0]
            result = cls._counts(c)
            elapsed = c.execute("SELECT COALESCE(SUM(elapsed),0) FROM calls").fetchone()[0]
            return dict(
                **result,
                limit=limit,
                remaining=max(0, limit - result["used"] - result["reserved"]),
                request_seconds=round(elapsed, 3),
            )

    def summary(self, run=None):
        with closing(self._open()) as c:
            return self._counts(c, run)

    @staticmethod
    def _counts(c, run=None):
        sql = """SELECT COUNT(*),COALESCE(SUM(consumed),0),
                COALESCE(SUM(CASE WHEN consumed IS NULL THEN reserved ELSE 0 END),0)
                FROM calls"""
        n, used, reserved = c.execute(
            sql + (" WHERE run=?" if run else ""), (run,) if run else ()
        ).fetchone()
        return dict(calls=n, used=used, reserved=reserved)

    def _limit(self, db, run):
        return db.execute("SELECT tokens FROM cap WHERE id=1").fetchone()[0]

    def reserve(self, run, node, model, body):
        # One UTF-8 byte per token, plus envelope overhead and the full response allowance.
        spec = json.loads(body)
        allowance = spec["max_tokens"] if "max_tokens" in spec else spec["max_output_tokens"]
        amount = len(body) + self.ENVELOPE_TOKENS + allowance
        with closing(self._open()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            limit = self._limit(c, run)
            old, unknown = c.execute(
                "SELECT COALESCE(SUM(COALESCE(consumed,reserved)),0), SUM(status='unknown') FROM calls"
            ).fetchone()
            if unknown:
                raise SessionStop("存在未回执费用，未发送请求。请先核对用量账本。")
            if old + amount > limit:
                raise ReservationTooLarge(f"剩余额度不足，未发送请求。{model} 本次需预留 {amount:,} tokens，"
                                  f"余额 {max(0,limit-old):,}，还差 {amount+old-limit:,}。"
                                  "这是发送前的预留，未发生这笔费用。")
            return c.execute(
                """INSERT INTO calls(run,node,model,request_sha,created,reserved,status)
            VALUES(?,?,?,?,?,?,'pending')""",
                (run, node, model, hashlib.sha256(body).hexdigest(), time.time(), amount),
            ).lastrowid

    def finish(self, seq, usage, receipt, seconds, *, not_sent=False):
        valid = lambda x: type(x) is int and x >= 0
        used = None
        if not_sent:
            used = 0
        elif (
            isinstance(usage, dict)
            and valid(usage.get("prompt_tokens"))
            and valid(usage.get("completion_tokens"))
        ):
            reported = usage.get("total_tokens", 0)
            if valid(reported) and usage["prompt_tokens"] > 0:
                used = max(reported, usage["prompt_tokens"] + usage["completion_tokens"])
        state = "unsent" if not_sent else ("unknown" if used is None else "ok")
        with closing(self._open()) as c, c:
            updated = c.execute(
                """UPDATE calls SET status=?, consumed=?,elapsed=?,receipt=?
                 WHERE id=? AND status='pending'""",
                (state, used, round(seconds, 3), str(receipt)[:160], seq),
            )
            if updated.rowcount != 1:
                raise SessionStop("调用记录不存在或已结算，禁止覆盖。")
        if used is None:
            raise SessionStop("没有收到有效用量，保留本次预留，拒绝自动重发。")
        return used


class ModelSession:
    """Shared host budget, interrupt and format recovery policy."""

    def __init__(self, meter, run, *, on_tick=None, stop=None, retry_format_once=False):
        self.meter = meter
        self.run = run
        self.on_tick = on_tick or (lambda **kwargs: None)
        self.retry_format_once = retry_format_once is True and on_tick is not None
        self.stop = stop or (lambda: False)
        self.interactive = False

    async def request_once(self, node, instruction, packet, *, review=False, maximum=8192, think=False):
        """A single billable response. The host owns the combined repair limit."""
        return await self._once(node, instruction, packet, review, maximum, think)

    async def request(self, node, instruction, packet, *, review=False, maximum=8192, think=False):
        for attempt in range(2):
            try:
                return await self._once(node, instruction, packet, review, maximum, think)
            except (json.JSONDecodeError, ReplyFormatError) as exc:
                if attempt or isinstance(exc, ReplyFormatError) or getattr(self, "interactive", False):
                    raise
                instruction += (
                    f" 上一轮 {str(exc)[:100]}。请缩短并返回一个紧凑的合法对象。禁止输出多个 JSON 或 Markdown。"
                )
                self.on_tick(
                    node=node, event="format_correction", attempt=attempt + 1, error=type(exc).__name__
                )


class DeepSeekSession(ModelSession):
    """No SDK retries or third-party fallbacks. Model config stays on the host."""

    def __init__(self, meter, run, config, *, on_tick=None, stop=None, retry_format_once=False):
        from bonus_agent.llm import LLM

        flash = LLM.from_config("deepseek-flash", config, "deepseek-v4-pro")
        self.models = (flash, flash.checker_llm)
        for model, expected in zip(self.models, ("deepseek-flash", "deepseek-v4-pro")):
            if (
                not model
                or model.model != expected
                or model.base_url.rstrip("/") != "https://api.deepseek.com/v1"
                or not model.api_key
            ):
                raise SessionStop("请核对本机 DeepSeek 接口与模型配置。")
        super().__init__(meter, run, on_tick=on_tick, stop=stop, retry_format_once=retry_format_once)

    async def _once(self, node, instruction, packet, review, maximum, think):
        import httpx

        if type(maximum) is not int or not 1 <= maximum <= 65536:
            raise ValueError("无效的输出额度。")
        provider = self.models[int(review)]

        def dumps(x):
            return json.dumps(x, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

        messages = [
            dict(role="system", content=instruction + " 只输出单个 JSON 对象。"),
            dict(role="user", content=dumps(packet)),
        ]
        body = dumps(
            dict(
                model=provider.model,
                messages=messages,
                temperature=0,
                response_format={"type": "json_object"},
                max_tokens=maximum,
                thinking={"type": "enabled" if think else "disabled"},
            )
        ).encode("utf8")
        for attempt in range(3):
            if self.stop():
                raise SessionStop("运行已停止。")
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(600, connect=25), trust_env=False, follow_redirects=False
            ) as client:
                seq = self.meter.reserve(self.run, node, provider.model, body)
                t = time.monotonic()
                usage = None
                choices = None
                finish = None
                receipt = ""
                unsent = False
                try:
                    self.on_tick(node=node, seq=seq, event="start", model=provider.model)
                    res = await client.post(
                        "https://api.deepseek.com/v1/chat/completions",
                        headers={
                            "Authorization": "Bearer " + provider.api_key,
                            "Content-Type": "application/json",
                        },
                        content=body,
                    )
                    if res.status_code != 200:
                        receipt = "HTTP " + str(res.status_code)
                        raise SessionStop(receipt)
                    data = res.json()
                    usage = data.get("usage")
                    receipt = data.get("id", "")
                    choices = data.get("choices")
                    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                        end = choices[0].get("finish_reason")
                        finish = end if end in ("length", "stop", "content_filter") else "other"
                except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                    unsent = True
                finally:
                    seconds = time.monotonic() - t
                    used = self.meter.finish(seq, usage, receipt, seconds, not_sent=unsent)
                    self.on_tick(
                        node=node,
                        seq=seq,
                        event="unsent" if unsent else "done",
                        used=used,
                        seconds=round(seconds, 2),
                        finish_reason=finish,
                        prompt_tokens=usage.get("prompt_tokens") if usage else None,
                        completion_tokens=usage.get("completion_tokens") if usage else None,
                        max_tokens=maximum,
                    )
                if not unsent:
                    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
                        raise ReplyFormatError("模型未返回可用选项。", kind="no_choices")
                    choice = choices[0]
                    if choice.get("finish_reason") == "length":
                        raise ReplyFormatError("模型回复达到输出上限。", kind="length")
                    if choice.get("finish_reason") != "stop":
                        raise SessionStop("接口未正常结束回复，未采用结果。")
                    message = choice.get("message")
                    if not isinstance(message, dict):
                        raise ReplyFormatError("模型未返回消息。", kind="no_message")
                    return strict_object(message.get("content"))
            if getattr(self, "interactive", False):
                raise SessionStop("连接未建立，本次请求没有发出。请确认是否重新连接。")
            if attempt < 2:
                await asyncio.sleep(2**attempt)
        raise SessionStop("在发送前连续三次连接失败。")


class ReplyFormatError(ValueError):
    def __init__(self, message, *, kind="unreadable"):
        self.kind = kind
        super().__init__(message)
