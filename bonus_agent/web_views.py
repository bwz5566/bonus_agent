"""Shared status, questions and approval rendering. No runner or application startup."""
from __future__ import annotations

from datetime import datetime
import html
import json
from pathlib import Path
import re
from typing import TYPE_CHECKING

import yaml

from bonus_agent import case as cs, commission_revision as cr, review as rv
from bonus_agent.agent_cases import EXTERNAL_BUDGET_NOTE
from bonus_agent.case_service import load_questions
from bonus_agent.commission_revision import now
from bonus_agent.failure import diagnosis_items, to_text
from bonus_agent.material_roles import reference_explanation
from bonus_agent.recovery import fingerprint as evidence_hash
from bonus_agent.source_review import answer_needs_detail, detail_supplied

if TYPE_CHECKING:
    from bonus_agent.web_runner import Job


# A browser status/list refresh is not a calculation readback. Large cases
# include full per-object traces; never decode all of them for the case list.
MAX_BROWSE_SNAPSHOT_BYTES = 8 * 1024 * 1024
ROLE_NAMES = {"editor": "经办", "approver": "审批"}
DETAIL_NAMES = {"name": "名称", "file": "文件", "new": "从头开始", "round": "轮次", "status": "状态", "error": "错误",
                "question": "问题", "answer": "答复", "note": "说明", "reason": "原因", "run": "批次", "pools": "奖金池",
                "data": "数据", "sha256": "sha256", "size": "字节", "template": "模板",
                "scenario": "场景", "mode": "模式", "version": "规则版本", "removed": "删除条数", "period": "核算期间"}
OTHER = "__other__"
QUESTIONS_HEAD = ("# 财务答复：在 answer 里填选项序号（从 0 开始）或直接写文字；有补充材料放进材料文件夹，\n"
                  "# 然后用同一个输出目录再运行一次，智能体会从这一轮接着做（不用 --answers）\n")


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
    if ar.status == "STOPPED":
        return f"第 {ar.round} 轮已按要求停止。已保存核算进度，未发布新结果。"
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
         "STOPPED": ("已按要求停止", "warn"),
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
    if state.get('status')=='OK' and not _team_only(state):choices.extend(['人员汇总','待分配汇总'])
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


def basis_confirmation_section(cid, out, case, csrf, approver, busy, current_issue='', *, pending=None, launch_notice=''):
    """Always make the next financial action and the reason for blocking visible."""
    blocks=[]
    for name,basis,digest in (pending_basis_confirmations(case or {},out) if pending is None else pending):
        amounts='<br>'.join(f'{e(k)}：{e(v)} 元' for k,v in {'奖金池':basis['pool'],**basis['totals']}.items())
        block=f'<p><b>{e(name)}</b>：{amounts}<br>核算对象 {len(basis["objects"])} 个。请同时核对逐对象底稿和金额组成。</p>'
        if launch_notice:
            block+=f'<p class="warn">{e(launch_notice)}</p>'
        elif approver and not busy:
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
