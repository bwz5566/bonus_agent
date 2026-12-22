"""
title: 奖金核算用户确认
description: 从奖金服务获取当前问题或总额，只提交聊天用户亲自核对的决定。
version: 1.2.0
requirements: httpx
"""

import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Callable

import httpx
from pydantic import BaseModel, Field


class _NotApplied(httpx.HTTPStatusError):
    """A signed refusal before the service changed the case."""


async def _request(valves, user_id, case_id, action, **fields):
    payload = dict(
        case_id=case_id,
        user_id=user_id,
        action=action,
        timestamp=int(time.time()),
        nonce=secrets.token_hex(16),
        **fields,
    )
    raw = json.dumps(payload, ensure_ascii=False).encode()
    key = valves.decision_token.encode()
    signature = hmac.new(key, b"request:" + raw, hashlib.sha256).hexdigest()
    path = "/decision" if getattr(valves, "restricted_proxy", False) else "/integrations/openwebui/decision"
    url = valves.server_url.rstrip("/") + path
    try:
        async with httpx.AsyncClient(timeout=55, follow_redirects=False, trust_env=False) as client:
            response = await client.post(
                url,
                content=raw,
                headers={"Content-Type": "application/json", "X-Bonus-Signature": signature},
            )
    except httpx.TransportError:
        if action != "commit":
            raise
        response = None
    if action == "commit" and (response is None or response.status_code >= 500):
        # A proxy timeout does not tell us whether the original POST arrived.
        # One read-only lookup, never send the decision or user's answer again.
        return await _request(valves, user_id, case_id, "outcome", request_id=hashlib.sha256(raw).hexdigest())
    if response.status_code != 409 or not response.headers.get("x-bonus-signature"):
        response.raise_for_status()
    expected = hmac.digest(
        key, b"response:" + signature.encode() + b":" + response.content, "sha256"
    ).hex()
    if not hmac.compare_digest(
        expected.encode(), response.headers.get("x-bonus-signature", "").encode()
    ):
        raise ValueError("invalid response")
    result = response.json()
    if result.get("case_id") != case_id:
        raise ValueError("wrong case")
    if response.status_code == 409:
        if result.get("request_effect") == "not_applied":
            raise _NotApplied("decision changed", request=response.request, response=response)
        response.raise_for_status()
    return result


def _suggestion_line(value):
    """Render untrusted advice as a single line, never as markup or form data."""
    if not isinstance(value, str) or len(value) > 1600:
        return ""
    line = "".join(c if c.isprintable() else " " for c in value).strip()
    return line.translate(str.maketrans("<>&[]`*~_|\\", "＜＞＆［］｀＊～＿｜＼"))


def _answer(text, options):
    # Only an unambiguous valid ordinal selects an option. All other text is verbatim.
    match = re.fullmatch(r"([0-9]{1,4})(?:[ 　]+(.+))?", text, re.S)
    if match and options:
        index = int(match.group(1)) - 1
        if 0 <= index < len(options):
            extra = (match.group(2) or "").strip()
            return dict(choice=index, text=extra), options[index] + (
                "；补充说明：" + extra if extra else ""
            )
        if not match.group(2):
            raise ValueError("invalid choice")
    return dict(text=text), text


class Tools:
    class Valves(BaseModel):
        server_url: str = Field("", description="奖金服务根地址，不含 /mcp，只使用受保护的内网或 HTTPS")
        restricted_proxy: bool = Field(False, description="经限定代理时使用 /decision 短路径")
        decision_token: str = Field(
            "",
            description="管理员配置的独立 BONUS_DECISION_TOKEN，禁止使用 MCP 令牌",
            json_schema_extra={"input": {"type": "password"}},
        )

    def __init__(self):
        self.valves = self.Valves()

    async def bonus_switch_controller(
        self, case_id: str, target: str, __user__: dict, __event_call__: Callable
    ) -> str:
        """用户要求接管已有案卷或切回后台时，请本人确认编制方。仅限空闲且已授权的案卷。
        :param case_id: 当前案卷编号
        :param target: external 由常驻 Agent 或手动聊天编制，internal 由网页后台编制
        """
        uid = (__user__ or {}).get("id")
        if (
            not uid
            or target not in ("internal", "external")
            or not re.fullmatch("[0-9a-f]{12}", case_id)
        ):
            return "请核对当前用户、案卷和编制方。"
        if (
            len(self.valves.decision_token) < 32
            or not self.valves.server_url
            or not callable(__event_call__)
        ):
            return "请先配置实时确认工具。"
        try:
            card = await _request(self.valves, uid, case_id, "switch_preview", target=target)
            author = "服务器常驻 Agent" if card.get("agent_dispatch") else "聊天 Agent"
            who = f"{author}，可读取原件并提交规则和公式" if target == "external" else "网页后台模型"
            text = f"{card['name']} · {card['period']} · {case_id}\n交给{who}编制。保留材料与答复，后续运行可能重新复核和确认金额。本次只切换，不启动核算。"
            result = await __event_call__(
                {"type": "confirmation", "data": dict(title="确认切换本案编制方", message=text)}
            )
            if result is not True:
                return "未切换，请等待用户决定。"
            reply = await _request(
                self.valves, uid, case_id, "switch_commit", target=target, receipt=card["receipt"]
            )
            return json.dumps(reply, ensure_ascii=False)
        except Exception:
            return "未核实切换结果。请先查询 bonus_status，检查案卷是否空闲、已授权且尚未等候总额审批。"

    async def bonus_user_decision(self, case_id: str, __user__: dict, __event_call__: Callable) -> str:
        """仅当有待确认的业务问题或总额时，请本人在弹窗中确认。取消后停下，不自动重复询问。
        :param case_id: 当前案卷编号
        """
        uid = (__user__ or {}).get("id")
        if not (
            uid
            and callable(__event_call__)
            and self.valves.server_url
            and len(self.valves.decision_token) >= 32
            and re.fullmatch("[0-9a-f]{12}", case_id)
        ):
            return "确认工具未配置或没有实时用户会话。请核对案卷，不要代答。"
        cancelled = "未收到本人明确确认，未提交。请等待用户决定，不要重复弹窗。"
        submitted = False
        try:
            card = await _request(self.valves, uid, case_id, "preview")
            heading = f"{card['name']} · {card['period']} · {case_id}"
            commit = dict(receipt=card["receipt"])
            if card["kind"] == "total" and card.get("launch_notice"):
                return f"{heading}\n本次未提交总额确认。{card['launch_notice']}"
            if card["kind"] == "answer":
                options = card["options"]
                parts = [heading, card["text"]]
                for key, title in (
                    ("identified", "已知"),
                    ("related_material", "相关材料"),
                    ("missing", "待确认"),
                    ("impact", "影响"),
                    ("example", "举例"),
                ):
                    value = card["details"].get(key)
                    if value:
                        parts.append(f"{title}　{value}")
                evidence = card["details"].get("evidence") or card["details"].get("source") or []
                if not isinstance(evidence, list):
                    evidence = [evidence]
                for item in evidence[:4]:
                    if not isinstance(item, dict):
                        parts.append("材料　" + str(item)[:240])
                        continue
                    location = " / ".join(
                        str(item[k]) for k in ("file", "where", "sheet", "id") if item.get(k)
                    )
                    if item.get("row"):
                        location += f" 第{item['row']}行 {item.get('column','')}列"
                    note = "已核对原文" if item.get("ok") is True else "请核对原件"
                    quote = str(item.get("quote") or item.get("value", ""))
                    parts.append(
                        f"{note}　{location}　{quote[:360]}" + ("…" if len(quote) > 360 else "")
                    )
                if len(evidence) > 4:
                    parts.append(f"共 {len(evidence)} 处依据，此处显示前 4 处。可取消并查看案卷原件。")
                suggestion = _suggestion_line(card.get("agent_suggestion"))
                if suggestion:
                    parts.append("Agent 建议（仅供参考，尚未采纳）　" + suggestion)
                    parts.append("请核对原件后亲自作答。只有你填写并确认的内容才会生效。")
                parts.extend(f"{i}）{opt}" for i, opt in enumerate(options, 1))
                hint = (
                    "请填选项序号"
                    if card["restricted"]
                    else ("填序号，可空格后补充说明，或写完整口径" if options else "请写完整口径")
                )
                text = await __event_call__(
                    {
                        "type": "input",
                        "data": dict(
                            title="核对本案业务口径", message="\n".join(parts), placeholder=hint
                        ),
                    }
                )
                if type(text) is not str or not text.strip():
                    return cancelled
                fields, answer = _answer(text.strip(), options)
                commit.update(fields)
                action = (
                    f"保存后还有 {card['remaining']} 个问题。"
                    if card["remaining"]
                    else "保存后继续核算，可能产生模型费用。"
                )
                if not card["remaining"] and card.get("launch_notice"):
                    action = "本次只保存答复。" + card["launch_notice"]
                prompt = f"{heading}\n{card['text']}\n\n你填写的口径　{answer}\n{action}"
                title = "确认这条业务答复"
            elif card["kind"] == "total":
                title = "确认本版总额"
                action = "生成汇总报表" if card["team_only"] else "继续人员分配"
                parts = [
                    heading,
                    card["scheme"],
                    f"对象数　{card['count']}",
                    "奖金池　" + card["pool"] + " 元",
                ]
                parts.extend(f"{name}　{value} 元" for name, value in card["totals"].items())
                parts.extend(
                    [
                        "版本　" + card["digest"][:16],
                        "请核对金额和底稿。确认后由后台复算并" + action + "，可能产生模型费用。",
                    ]
                )
                prompt = "\n".join(parts)
            else:
                return cancelled
            result = await __event_call__(
                {"type": "confirmation", "data": dict(title=title, message=prompt)}
            )
            if result is not True:
                return cancelled
            submitted = True
            reply = await _request(self.valves, uid, case_id, "commit", **commit)
            return json.dumps(reply, ensure_ascii=False)
        except _NotApplied as exc:
            return json.dumps(exc.response.json(), ensure_ascii=False)
        except Exception:
            if submitted:
                return json.dumps(dict(case_id=case_id, request_effect="unknown",
                                       message="提交状态尚未核实。先用 bonus_status 核对最新进度，不要重复提交。"),
                                  ensure_ascii=False)
            return "未提交。请核对选项、实时会话、绑定账号、服务配置与案卷当前状态。"
