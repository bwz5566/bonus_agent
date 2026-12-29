"""Opt-in local Agent using the official Responses API. No MCP credentials go to the provider."""
from __future__ import annotations

import json
import os
import re
import time

import httpx

from .calculation_session import ModelSession, ReplyFormatError, SessionStop, strict_object


def output_format(node):
    # Many nodes return source-defined dictionaries with arbitrary keys. Only
    # constrain closed contracts here. The same semantic validators run for both.
    if node != "project_contract":
        return {"type": "json_object"}
    properties = dict(supported={"type": "boolean"}, proof={"type": "string"},
                      objections={"type": "array", "items": {"type": "string"}})
    return dict(type="json_schema", name=node, strict=True,
                schema=dict(type="object", additionalProperties=False,
                            properties=properties, required=list(properties)))


def final_message(messages):
    """Select by protocol phase, never by which text parses or agrees with a draft."""
    if not messages:
        raise ReplyFormatError("接口已返回用量，但没有助手消息。", kind="no_message")
    for msg in messages:
        if msg.get("role") != "assistant":
            raise SessionStop("回复中的消息身份不是助手，未采用结果。")
        if msg.get("status", "completed") != "completed":
            raise SessionStop("回复中包含未完成的消息，未采用结果。")
        if msg.get("tool_calls") or msg.get("function_call"):
            raise SessionStop("回复中包含工具请求，未采用结果。")
        if msg.get("refusal"):
            raise SessionStop("模型拒绝请求，未采用结果。")
        parts = msg.get("content")
        if isinstance(parts, list) and (not parts or any(
            not isinstance(p, dict) or p.get("type") != "output_text"
            or not isinstance(p.get("text"), str) for p in parts
        )):
            raise SessionStop("回复中含拒绝信息或非文本内容，未采用结果。")
        if msg.get("phase") == "commentary" and not isinstance(parts, (str, list)):
            raise SessionStop("进度消息的内容异常，未采用结果。")
    phases = [m.get("phase") for m in messages]
    # Legacy routes omit phase. Preserve only the unambiguous singleton case.
    if phases == [None]:
        return messages[0]
    if any(p not in ("commentary", "final_answer") for p in phases):
        raise SessionStop(f"收到 {len(messages)} 条消息，阶段标记缺失或不明，无法识别终稿。")
    count = phases.count("final_answer")
    if not count:
        raise ReplyFormatError("只收到进度说明，没有最终答复。", kind="progress_only")
    if count > 1:
        raise SessionStop(f"同时收到 {count} 份终稿，无法确定采用哪一份。")
    if phases[-1] != "final_answer":
        raise SessionStop("终稿之后又收到进度说明，无法确认回复顺序。")
    return messages[-1]


def extract(data):
    if data.get("status") == "incomplete" and (
        data.get("incomplete_details") or {}
    ).get("reason") == "max_output_tokens":
        raise ReplyFormatError("模型回复达到输出上限。", kind="length")
    if data.get("status") != "completed" or data.get("error") or data.get("incomplete_details"):
        raise SessionStop("OpenAI 响应未完成，未使用本次结果。")
    output = data.get("output")
    if not isinstance(output, list) or any(not isinstance(x, dict) or x.get("type")
                                           not in {"reasoning", "message"} for x in output):
        raise SessionStop("OpenAI 返回了非预期输出。")
    messages = [x for x in output if x["type"] == "message"]
    content = final_message(messages).get("content")
    if not isinstance(content, list) or len(content) != 1 or not isinstance(content[0], dict) or (
        content[0].get("type") != "output_text"
    ):
        raise SessionStop("OpenAI 拒绝请求或未返回单一文本，未采纳结果。")
    return strict_object(content[0].get("text"))


class OpenAISession(ModelSession):
    def __init__(self, meter, run, config, **kwargs):
        super().__init__(meter, run, **kwargs)
        provider = config["providers"].get("openai") or {}
        self.key = (os.environ.get("OPENAI_API_KEY") or provider.get("api_key") or "").strip()
        if not self.key or (provider.get("base_url") or "https://api.openai.com/v1").rstrip(
            "/"
        ) != "https://api.openai.com/v1":
            raise SessionStop("请核对 OpenAI 官方接口与本机密钥。")

    async def _once(self, node, instruction, packet, review, maximum, think):
        if type(maximum) is not int or not 1 <= maximum <= 65536:
            raise ValueError("无效的输出额度。")
        if self.stop():
            raise SessionStop("运行已停止。")
        model = "gpt-6.3-astra" if review else "gpt-6.2-sol"

        def encode(obj):
            return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)

        body = encode(dict(
            model=model, store=False, instructions=instruction + " 只输出单个 JSON 对象。",
            input="JSON input:\n" + encode(packet), text={"format": output_format(node)},
            reasoning={"effort": "medium" if think else "low"}, max_output_tokens=maximum,
        )).encode("utf8")
        async with httpx.AsyncClient(timeout=httpx.Timeout(600, connect=25), follow_redirects=False) as client:
            seq = self.meter.reserve(self.run, node, model, body)
            t = time.monotonic()
            usage, receipt, data, unsent = {}, "", {}, False
            try:
                self.on_tick(node=node, seq=seq, event="start", model=model)
                response = await client.post("https://api.openai.com/v1/responses",
                                             headers={"Authorization": "Bearer " + self.key,
                                                      "Content-Type": "application/json"}, content=body)
                receipt = f"HTTP {response.status_code}"
                if response.status_code != 200:
                    # A rejected request never yielded a model response. Do not
                    # classify timeouts or ambiguous service failures as free.
                    unsent = response.status_code in {400, 401, 403, 404, 422, 429}
                    try:
                        error = response.json()["error"]
                        for field in ("type", "code", "param"):
                            value = error.get(field)
                            if isinstance(value, str) and re.fullmatch(r"[a-z_.]{1,64}", value):
                                receipt += " " + value
                    except (KeyError, TypeError, AttributeError, ValueError):
                        pass
                    raise SessionStop("OpenAI 请求未成功，" + receipt + "。未自动重发。")
                data = response.json()
                if not isinstance(data, dict):
                    raise SessionStop("OpenAI 未返回有效响应。")
                receipt = data.get("id", "")
                raw = data.get("usage") or {}
                usage = dict(prompt_tokens=raw.get("input_tokens"), completion_tokens=raw.get("output_tokens"),
                             total_tokens=raw.get("total_tokens", 0))
            except (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                unsent = True
                raise SessionStop("OpenAI 连接未建立，请检查网络。") from None
            finally:
                seconds = time.monotonic() - t
                used = self.meter.finish(seq, usage, receipt, seconds, not_sent=unsent)
                self.on_tick(node=node, seq=seq, event="unsent" if unsent else "done", used=used,
                             model=model, seconds=round(seconds, 2), max_tokens=maximum,
                             finish_reason=data.get("status"), **usage)
        return extract(data)
