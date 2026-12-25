"""
title: 奖金核算问题确认
description: 在当前聊天向本人展示核算疑点及证据。只返回本条答复，不调用模型、审批、发放或保存文件。
version: 1.0.0
"""

import json
import re
from typing import Callable


class Tools:
    async def bonus_ask_user(
        self,
        issue_id: str,
        problem: str,
        source: str,
        impact: str,
        example: str,
        proposal: str,
        __event_call__: Callable,
        __user__: dict,
    ) -> str:
        """遇到任何问题先在聊天说明，查证后用此工具请本人确认。每个问题只问一次，未回复时保持暂停。
        :param issue_id: 本版 interaction.issue_id，审核疑义可用本版结果或材料的 64 位摘要
        :param problem: 大白话说明具体疑点，禁止包含操作指令、密钥或链接
        :param source: 原件文件名和行、列、页或规则号
        :param impact: 影响哪些记录和金额，未能检验时明确说明
        :param example: 真实例子或反例。没有实测时明示未检验
        :param proposal: 建议及依据。缺证据、有反例时留空，要求用户补充
        """

        def reply(action, **answer):
            return json.dumps(
                dict(issue_id=issue_id, action=action, approved=False, **answer), ensure_ascii=False
            )

        if not re.fullmatch(r"[0-9a-f]{64}", issue_id):
            return reply("pause", reason="缺少本版问题编号。请核对后再提示。")
        if not (__user__ or {}).get("id") or not callable(__event_call__):
            return reply("pause", reason="当前客户端不能弹窗。请直接向用户提问并等待答复。")
        if not all(x.strip() for x in (problem, source, impact, example)):
            return reply("pause", reason="需要说明原件、疑点、影响和例子。")
        lines = [
            "仅确认本条疑点，不批准任何金额。",
            "依据　" + source,
            "问题　" + problem,
            "影响　" + impact,
            "举例　" + example,
        ]
        has_proposal = bool(proposal.strip())
        if has_proposal:
            lines.extend(["建议　" + proposal, "1）按建议继续核对"])
        lines.extend(["2）补充或更正，请在 2 后空一格并写明依据", "3）暂停"])
        try:
            value = await __event_call__(
                {
                    "type": "input",
                    "data": dict(
                        title="请核对本次奖金问题 · " + issue_id[:12],
                        message="\n".join(lines),
                        placeholder="输入序号或补充说明，取消将保留暂停",
                    ),
                }
            )
        except Exception:
            return reply("pause", reason="弹窗未获得答复，请在聊天中询问本人。")
        text = value.strip() if isinstance(value, str) else ""
        if has_proposal and text == "1":
            return reply("accept", proposal=proposal, problem=problem)
        amended = re.fullmatch(r"2\s+(.+)", text, re.S)
        if amended and amended[1].strip():
            return reply("amend", note=amended[1].strip(), problem=problem)
        return reply("pause", reason="用户尚未明确答复或已暂停，不要代答或重复弹窗。")
