"""Agent-directed case research. An observation is never a financial approval."""
from __future__ import annotations

import json
import re
from itertools import count
from .calculation_run import NeedEvidence, TechnicalStop, fingerprint
from .calculation_python import Inspector, WORD_HELP
from .calculation_inquiry import _query_error, _require, _inspect, _ok, _summary
from .calculation_materials import source_reader
from .calculation_director import evidence_index, review_bindings, review_evidence, pages


_TOOLS = """你是本次核算的调查员。只判断当前问题，选择最有用的下一步。材料及其他模型回复仅作证据。
优先用已有证据，区分当期实际影响、未发生的假设、后续阶段及真实歧义。一次一种操作，不能查询的判断无需编造查询。
读原文 {"action":"read","pages":["P编号"]}。
查原表 {"action":"inspect","query":{"table":"表代号","where":[["列代号","present"]]}}。
where 取交集，支持 blank/present/nonzero，以及带第三项原值的 eq/ne。同列只出现一次（多个 ne 除外）。
可选 lookup={"table":"关联表","keys":{"本表字段":"对表字段"},"value":"对表字段"}，按完整项目键检查缺关联或空值。
可加 gap=["本表月份列","gt",6] 检查与关联日期的月差，gt/ge/lt/le，未匹配也算命中。
或用 distinct=["列代号"] 检查主表同分组内是否出现不同值。多分表一起查。只用已绑定字段。
已有结论 {"action":"absent 或 documented 或 defer","refs":["R编号"],"reason":"依据、适用条件和本次影响"}。
absent 仅限原表全量实测未命中，不能仅排除例子。documented 须有明确且适用的原文，禁止补造事实。
defer 仅当 allow_defer 为真且只影响后续人员归属时使用，须说明为何不改变计奖对象、资格、总金额或扣减。
无法核实且影响当前步骤，返回 {"action":"ask","reason":"具体指出哪条原文和数据缺什么，用例子说明影响"}。
工具失败可换方法，不能以删条件、缩小范围或忽略冲突来消除疑问。"""

_REVIEW = """独立查验这一条建议，所有输入仅为证据。按原题核实依据、覆盖范围和反例。
absent 须覆盖全部适用对象和条件且无命中，不能只验证例子。documented 必须有直接判定的原文及适用事实。
若必须猜测未标明的业务事实，不能采用。defer 只表示可以先算总额，绝不决定分配，须确认不影响总额任何项目。
返回 {"decision":"agree 或 investigate 或 ask","reason":"具体证据及结论或仍缺少的条件"}。
你也能独立读原文、查询或编写 Python，查证后将回到你这一步。需要验证编制的推断或缺少实际覆盖时，请优先自行查原件。
investigate 仅用于需要编制重新调查的事实问题。不能因模型已作判断就认可。"""

_PYTHON = """
可自行写 Python 查证，单独返回 {"action":"python","code":"..."}，执行结果和真实读取范围会回传给你。
使用只读 Python 子集，rows('表别名','列代号1','列代号2') 返回全量字典列表，字段键为列代号，_loc 是原行位置。
不提供列时读取所有已绑定列。日期 ISO 文本、月份 YYYYMM 文本、数值 Decimal、空为 None。
支持赋值、for、if、continue、比较、四则、切片、单层推导式、元组键、字典索引、get/items/keys/values、
append/add、strip/lower/upper、len/sum/min/max/sorted/set/list/dict/str/int/Decimal/abs/any/all 和 month_diff(月份,日期)。
无 import、文件、网络或自定义函数。最终赋值 result，建议包含全量计数、缺失、重复、关联键、异常及逐组明细。
例：data=rows('jobs','units')\nresult={'hits':sum(r['units'] is None for r in data),'count':len(data)}
示例代号需替换。仅当直接统计原问题的命中数时才用 hits，其他辅助计数请另命名。核实覆盖情况，不能把任意 Python 输出当规则或审核结论。
大结果完整存档，出现 payload_id 时可用 {"action":"page","payload_id":"编号","page":2} 取对应页。
coverage 分开统计关联缺失、空值、不可用及命中条件，各数均由程序统计。查证充分直接给出本步判断，避免重复。"""


def message(response):
    return str(response.get("reason") or _summary(response) or "缺少判断依据。")


class InquiryQuestion(NeedEvidence):
    """Only a delegated fact finder's question, never an audit verdict or an error."""
    def __init__(self, question, packet, reply):
        super().__init__(question)
        self.trace = dict(reply=reply, observations=packet["observations"],
                          evidence=packet["evidence"], previous=packet["previous"])
        if packet.get("page_refs"):
            self.trace["page_refs"]=packet["page_refs"]


def inquiry_question(reply):
    if not isinstance(reply,dict):
        return None
    if set(reply)=={"question"}:
        text=reply["question"]
    elif (set(reply) in ({"action","reason"},{"decision","reason"})
          and (reply.get("action") or reply.get("decision"))=="ask"):
        text=reply["reason"]
    else:
        return None
    return text if isinstance(text,str) and text.strip() else None


_OLD_READ_ERROR = "请选择尚未读取的材料页。"


def resolve_pages(catalog, ids):
    """Resolve stable page IDs or exact passage IDs. Never drop missing items."""
    _require(isinstance(ids,list) and ids and all(isinstance(k,str) for k in ids),
             "请使用原件目录里的页号列表。")
    by_ref={ref:page for page,rows in catalog.items() for ref in rows}
    result=[]
    for k in ids:
        page=k if k in catalog else by_ref.get(k)
        if page is None:
            raise NeedEvidence(f"本案原件目录里找不到编号 {k[:60]}。请核对原文目录及段落编号。")
        if page not in result:
            result.append(page)
    return result


def _pages(data):
    raw = json.dumps(data,ensure_ascii=False,allow_nan=False)
    return [raw[i:i+6400] for i in range(0,len(raw),6400)]


def paginate(journal, payloads, report, ident):
    """Publish the complete record locally and only address pages observed in this inquiry."""
    field = "output" if "output" in report else "details"
    data = report.get(field)
    parts = _pages(data)
    if len(parts)>1:
        journal.capture("payload-"+ident,dict(field=field,content=data))
        payloads[ident] = parts
        report[field]=dict(payload_id=ident,pages=len(parts),page=1,json_fragment=parts[0])
    return report


def _carried_pages(host, packet, ident):
    """Reopen only an observation explicitly carried into this task by the host.

    Never look up a file using an identifier supplied only by the model. Personnel
    amendments may inherit source checks from the basis, but settlement evidence
    always belongs to the current allocation journal.
    """
    if not isinstance(packet,dict) or not isinstance(ident,str) or len(ident)!=64:
        return None
    for field, findings, source in (
        ("case_checks", getattr(host,"findings",()), getattr(host,"finding_source",host.journal)),
        ("allocation_checks", getattr(host,"settled",{}).values(), host.journal),
    ):
        visible = packet.get(field)
        if not isinstance(visible, list):
            continue
        for finding in findings:
            reports = finding.get("observations",[])
            if not any(isinstance(item,dict) and item.get("observations")==reports
                       and item.get("issue")==finding.get("issue") for item in visible):
                continue
            for report in reports:
                key = "output" if "output" in report else "details"
                header = report.get(key)
                if not isinstance(header,dict) or header.get("payload_id")!=ident:
                    continue
                try:
                    if any(c not in "0123456789abcdef" for c in ident):
                        raise ValueError()
                    if key=="output" and fingerprint(report["digest"])!=ident:
                        raise ValueError()
                    saved=source.read("payload-"+ident)
                    data=saved["content"]
                    parts=_pages(data)
                    if (saved["field"]!=key or len(parts)<2 or
                            header!=dict(payload_id=ident,pages=len(parts),page=1,json_fragment=parts[0])):
                        raise ValueError()
                    if key=="output":
                        digest=fingerprint([report["reads"],data])
                        if digest!=report["digest"]:
                            raise ValueError()
                    else:
                        original={k:v for k,v in report.items() if k not in ("query","requested_by")}
                        original["details"]=data
                        if fingerprint(original)!=ident:
                            raise ValueError()
                except (OSError,KeyError,ValueError,TypeError,RecursionError) as exc:
                    raise TechnicalStop("本步引用的查证分页缺失或内容已变化，请核对原记录。未采纳本次结论。") from exc
                return parts
    return None


def read_fragment(payloads, ident, number, *, host=None, packet=None):
    if host is not None and isinstance(ident,str) and ident not in payloads:
        carried = _carried_pages(host,packet,ident)
        if carried:
            payloads[ident]=carried
    _require(isinstance(ident,str) and ident in payloads and type(number) is int
             and 1 < number <= len(payloads[ident]), "该页不属于本题已保存的核查记录。")
    return dict(payload_id=ident,page=number,json_fragment=payloads[ident][number-1])


async def research(host, once, binding, stage, item, key, seed=None, *, defer=False, prior=None,
                   execution=None, shared_payloads=None):
    inv, j = host.inventory, host.journal
    tag = "probe-" + fingerprint([key, stage, binding, item])
    catalog = pages(evidence_index(inv))
    page_refs={}
    # An older request can have a subsequent saved reply bound to the old
    # rejection text. Preserve the original packet until its checkpoint verifies.
    saved_feedback=j.read(tag+"-feedback") if j.has(tag+"-feedback") else []
    shown = review_evidence(host, inv, str(item), 16, stage=stage)
    schema = review_bindings(inv, binding) if binding else {}
    read = source_reader(host.original_files, inv)
    observed, history, tried = [], [], set()
    payloads, facts, errors = {}, set(), set()
    if prior:
        history.append(dict(previous_review=prior))

    def notice(line):
        if host.dialogue:
            host.dialogue.announce("逐项查证", line)

    def record(report, owner):
        data = report.get("output",report.get("details"))
        ident = fingerprint(report.get("digest") or {k:v for k,v in report.items() if k!="query"})
        _require((owner,ident) not in facts, "已有相同核查结果，请依据已有记录判断或查不同事实。")
        facts.add((owner,ident))
        report = dict(report, requested_by=owner)
        if "reads" in report and isinstance(data,dict) and "hits" in data:
            report["hits"]=data["hits"]
        paginate(j,payloads,report,ident)
        if shared_payloads is not None and ident in payloads:
            shared_payloads[ident]=payloads[ident]
        observed.append(report)
        j.capture(tag + "-observations", observed)
        errors.clear()

    def inspect(query, owner):
        _require(binding and host.original_files, "原表尚未绑定，请查阅制度。")
        error = _query_error(binding, query)
        _require(not error, error)
        try:
            report = _inspect(read, inv, binding, query)
        except (KeyError, TypeError, IndexError, ArithmeticError) as exc:
            raise NeedEvidence(f"查询参数不能对应原表。{exc}") from exc
        record(report,owner)
        notice(f"核对 {report['scanned']} 行，符合筛选 {report['eligible']} 行，命中 {report['hits']} 行。")

    def observe(action, proposal, owner, unread):
        if action == "python":
            report=getattr(host,"report",None) if execution is not None else None
            word=getattr(host,"word",None)
            _require((binding and host.original_files) or report or word,"尚未绑定原表。请先查阅已提供的原件和原文。")
            if word and execution is not None and getattr(host,"probe_retry",None):
                # The request, step, prompt and stored output passed replay before
                # entering here. Check the former unreadable reference itself.
                for failure in saved_feedback:
                    if failure.get("rejected")!=proposal or failure.get("by")!=owner:
                        continue
                    match=re.search(r"(R[0-9]+) 不是可逐字核对的独立 Word 段落",failure.get("error",""))
                    if not match or not host.checking_probe():
                        continue
                    try:
                        reread=word(match[1])
                    except ValueError:
                        continue
                    if reread.get("kind")!="table" or reread.get("reference")!=match[1]:
                        continue
                    card=host.probe_retry
                    j.put("repaired-read-"+card["issue_id"],dict(probe=tag,step=step,
                          reference=match[1],source=reread["sha256"],evidence=fingerprint(reread)))
                    (j.root/"interaction.json").replace(j.root/("archived-"+card["issue_id"]+".json"))
                    host.probe_retry=None
                    notice("原件表格行已与原文逐字核对，继续原查证。业务口径和审核结论尚未改变。")
                    break
            result = Inspector(inv,binding,read,report=report,execution=execution,word=word,
                               selection=getattr(host,"selection",None)).run(proposal.get("code"))
            record(result,owner)
            notice(f"{owner} 使用只读 Python 查证，读取 {sum(x['count'] for x in result['reads'])} 项，完整结果已保存。")
        elif action == "page":
            ident, number = proposal.get("payload_id"), proposal.get("page")
            record(read_fragment(payloads,ident,number,host=host,packet=execution),owner)
        elif action == "read":
            ids=proposal.get("pages")
            old=dict(rejected=proposal,error=_OLD_READ_ERROR,by=owner)
            if (saved_feedback[:len(history)+1]==history+[old]
                    and j.has(tag+f"-{step+1}-inquiry_decide-checkpoint")):
                raise NeedEvidence(_OLD_READ_ERROR)
            selected=resolve_pages(catalog,ids)
            repeat=any(k not in unread for k in ids)
            for page in selected:
                shown.update(catalog[page])
            if any(page in unread for page in selected):
                errors.clear()
            if repeat:
                page_refs.update({p:list(catalog[p]) for p in selected})
                notice("正在从本案原件重新提供已读内容，同批请求的未读内容也会一并核对。")
        else:
            inspect(proposal.get("query"),owner)

    def reject(proposal,reason,owner):
        # Only fruitless repetition is bounded. Progress resets the stall detector.
        mark = fingerprint([owner,reason])
        _require(mark not in errors,"重复问题未取得新证据。" + reason)
        errors.add(mark)
        history.append(dict(rejected=proposal, error=reason, by=owner))
        j.capture(tag+"-feedback",history)
        notice("正在根据核查反馈改换方法。" + reason[:160])

    async def call(label, prompt, packet, review):
        step_name=tag + f"-{step}-{label}"
        if getattr(host,"word",None):
            # Keep the exact old prompt when resuming a previously billed probe.
            checkpoint=step_name+"-checkpoint"
            if not j.has(checkpoint) or j.read(checkpoint)["input"]!=fingerprint(
                    j.context(step_name,[prompt,packet,review])):
                prompt+=WORD_HELP if binding else _PYTHON+WORD_HELP
        async def perform():
            return await once(label, prompt, packet, review=review, maximum=4096, think=True)
        answer = await j.step(step_name, [prompt, packet, review], perform)
        _require(isinstance(answer, dict), "调查没有返回可核对的结果。")
        # Only an intermediate fact request may return to its issuer. Direct
        # objections, unresolved tool errors and independent vetoes stay open.
        question=inquiry_question(answer)
        if (execution is not None and not review and rejected_at is None
                and question and getattr(host.model,"agent_led",False)):
            if not errors:
                raise InquiryQuestion(question, packet, answer)
            if (errors=={fingerprint([owner,_OLD_READ_ERROR])} and history
                    and history[-1].get("error")==_OLD_READ_ERROR):
                # The old "ask" reply and its parent have now been replayed.
                # Read every requested page from this inventory, not the old text.
                rejected=history[-1]["rejected"]
                selected=resolve_pages(catalog,rejected.get("pages"))
                restored=dict(packet["evidence"])
                for page in selected:
                    restored.update(catalog[page])
                reads={p:list(catalog[p]) for p in selected}
                notice("已核对旧版未返回的原件页，交回发起方重新判断。")
                raise InquiryQuestion(question,dict(packet,evidence=restored,page_refs=reads),answer)
        _require(_ok(answer), message(answer))
        return answer

    if seed is not None:
        try:
            inspect(seed,"已保存的查询")
        except NeedEvidence as exc:
            history.append(dict(rejected=seed, error=str(exc)))
    reviewing = None
    rejected_at = None
    for step in count():
        unread = {p:[next(iter(v.values()))["source"],next(iter(v.values()))["text"][:65]]
                  for p,v in catalog.items() if v.keys() - shown.keys()}
        packet = dict(stage=stage, question_under_review=item, allow_defer=defer,
                      scope=inv.get("scope", {}), evidence=dict(shown), sources=schema,
                      primary=binding.get("primary"), keys=binding.get("keys"),
                      observations=list(observed), previous=history[-4:], unread=unread)
        if page_refs:
            packet["page_refs"]=dict(page_refs)
            page_refs.clear()
        review = reviewing is not None
        owner = "独立审核" if review else "编制"
        if review:
            packet["proposal"] = reviewing
        tools = _TOOLS[_TOOLS.index("读原文"): _TOOLS.index("已有结论")]
        prompt = (_REVIEW+"\n"+tools if review else _TOOLS) + (_PYTHON if binding else "")
        if execution is not None:
            packet["execution"]=execution
            if getattr(host,"selection",None) is not None:
                from .calculation_membership import HELP
                packet["selection"]=host.selection.index
                prompt+=HELP.replace("evidence_request","action=python")
            if getattr(host,"report",None):
                packet["report_index"]=host.report.index
                prompt += (" 本版视图用 results('people') 等读取完整字典列表，金额可用 Decimal 转换。"
                           "cells('表名','A1:C5') 按行返回格子列表，含 cell,value,formula,error。"
                           "查证系统已经生成的结果时，先查工作表，不能要求用户代查。")
            prompt += ("\n这是中间取证。execution 是请求方的实际公式、工具定义与本步证据，不能当作制度。"
                       "检查原件或算式后可返回 action=facts、reason 说明各项事实、refs 原文编号，"
                       "由发起方继续判断。只提供事实，不代原审核作决定。不要求用户提供工具代码或尚未生成的内容。")
        proposal = await call("inquiry_assess" if review else "inquiry_decide", prompt, packet, review)
        action = proposal.get("decision") or proposal.get("action")
        if action == "ask":
            raise NeedEvidence(message(proposal))
        identity=proposal
        if action=="read" and isinstance(proposal.get("pages"),list) and all(
                isinstance(k,str) and k in catalog for k in proposal["pages"]):
            identity=dict(action="read",pages=sorted(set(proposal["pages"])))
        signature = fingerprint([owner, identity, sorted(shown), observed])
        if (signature in tried and action=="read" and execution is not None and not review
                and rejected_at is None and not errors and observed
                and getattr(host.model,"agent_led",False) and not set(proposal)-{"action","pages","reason"}):
            # A delegated reader has no decision authority. Give the requested
            # evidence to the original decision maker, never an invented verdict.
            selected=resolve_pages(catalog,proposal["pages"])
            citations={r:row for page in selected for r,row in catalog[page].items()}
            if citations and all(shown.get(r)==row for r,row in citations.items()):
                proof=dict(issue=item,action="facts",reason="查证助手重复索取相同原文，未给出结论。"
                           "请根据实际原文自行核实，依据不足须提出具体疑问。",
                           citations=citations,
                           observations=observed)
                j.capture(tag+"-finding",proof)
                notice("已将重复请求的原文交回原模型核实，没有代替审核。")
                return proof
        _require(signature not in tried, "同一证据下重复了相同方案，已停止。" + message(proposal))
        tried.add(signature)
        try:
            _require(not (proposal.get("action") and proposal.get("decision")
                          and proposal["action"]!=proposal["decision"]), "查证操作和结论不能同时提交。")
            if action in ("read","inspect","python","page"):
                observe(action,proposal,owner,unread)
                continue
            if review:
                if action=="investigate":
                    reason=message(proposal)
                    stamp = (len(shown),len(observed))
                    _require(stamp!=rejected_at, "尚无新证据，请先自行查阅原表或原文，再决定是否退回。")
                    rejected_at = stamp
                    history.append(dict(rejected=reviewing,error=reason,by=owner))
                    j.capture(tag+"-feedback",history)
                    reviewing=None
                    continue
                _require(action=="agree" and isinstance(proposal.get("reason"),str)
                         and proposal["reason"].strip(), "请明确复核结论与依据。")
                check, proposal=proposal,reviewing
                action=proposal["action"]
            else:
                _require(proposal.get("action")==action and action is not None,"请选择查证方法或处理结论。")
            refs = proposal.get("refs", [])
            _require(isinstance(refs,list) and all(isinstance(k,str) and k in shown for k in refs),
                     "请引用实际读到的原文编号。")
            _require(isinstance(proposal.get("reason"),str) and proposal["reason"].strip(),
                     "请说明实际依据和影响。")
            if action=="facts" and execution is not None and not review:
                _require(observed or refs, "请先查证原件或引用核实过的原文。")
                proof = dict(issue=item,action="facts",reason=proposal["reason"],
                             citations={k:shown[k] for k in refs}, observations=observed)
                j.capture(tag+"-finding",proof)
                return proof
            if action == "absent":
                counts = [r["hits"] for r in observed if "hits" in r]
                _require(all(type(n) is int and n==0 for n in counts),
                         "没有全量零命中证据，不能排除问题。")
                if not any("query" in r for r in observed):
                    # Results may be tables, grouped counts, or a scalar. Only
                    # a verified full read, returned data and review are evidence.
                    probes = {r["requested_by"] for r in observed if r.get("reads") and
                              any(s.get("view")!="word" for s in r["reads"]) and
                              all(s.get("count",0)>0 for s in r["reads"]) and
                              r.get("output") not in (None,"",{},[]) and type(r["output"]) is not bool}
                    _require("编制" in probes,"没有全量零命中证据，不能排除问题。")
                    if review:
                        _require("独立审核" in probes,"请独立查证相同的适用范围并说明原表核对结果。")
            else:
                _require(refs and (action == "documented" or action == "defer" and defer),
                         "当前没有依据，不能跳过。")
        except NeedEvidence as exc:
            reject(proposal, str(exc), owner)
            continue
        if not review:
            reviewing=proposal
            continue
        _require(check.get("decision") == "agree" and isinstance(check.get("reason"),str)
                 and check["reason"].strip(), message(check))
        proof = dict(issue=item, action=action, reason=proposal["reason"], review=check["reason"],
                     citations={k:shown[k] for k in refs}, observations=observed)
        j.capture(tag+"-finding", proof)
        notice("已逐项核对。" + check["reason"][:180])
        return proof


def verify_observation_retry(j,request,raw,card):
    """Resume a rejected evidence shape only. Replay rechecks all stored inputs and outputs."""
    _require(not any(j.has(x) for x in ("binding","investigations","local-confirmation",
                                       "awaiting-confirmation","delivery","source-query-replay"))
             and raw.get("issues") and not raw.get("question"),"该核查不是待处理的原表验证。")
    binding={k:v for k,v in raw.items() if k!="issues"}
    saved,blocked=[],[]
    for i,item in enumerate(raw["issues"],1):
        key=f"Q{i}"
        tag="probe-"+fingerprint([[request,key],"basis",binding,item])
        if j.has(tag+"-finding"):
            _require(j.read(tag+"-finding").get("issue")==item,"问题与保留记录不符。")
            saved.append(key)
            continue
        _require(j.has(tag+"-feedback") and j.has(tag+"-observations"),"该问题没有可重放的核查记录。")
        history=j.read(tag+"-feedback")
        old="请独立用 Python 复算原表命中数 hits 或直接查询原表。"
        _require(any(h.get("by")=="独立审核" and h.get("error")==old for h in history),
                 "无法确认是旧版结果校验导致暂停。")
        labels=[p.stem for p in j.root.glob(tag+"-*-inquiry_assess.json")]
        _require(labels,"没有独立复核证据。")
        last=max(labels,key=lambda s:int(s.split("-")[-2]))
        reply,meta=j.read(last),j.read(last+"-checkpoint")
        _require(meta.get("output")==fingerprint(reply) and meta.get("contract")==j.contract(last)
                 and _ok(reply) and reply.get("decision")=="agree" and reply.get("reason"),
                 "没有可重新检验的独立审核判断。")
        blocked.append(f"{item.get('source','')} {item.get('detail','')}。重复问题未取得新证据。"+old)
    expected=((f"已保存 {'、'.join(saved)} 的核查结果。\n" if saved else "")+"\n".join(blocked))
    _require(blocked and card["problem"]==expected,"业务问题或审核意见变化，不能用旧查证恢复。")
    return dict(request=request,issue_id=card["issue_id"],revalidate=True)


def reopen_investigation(j, request, raw, card):
    """Rebuild the interrupted plan from the same originals and unanswered review.

    Do not reinterpret an explicit refusal, a business question or an approval.
    Only the old exhausted research loop could produce this exact set of
    checkpointed investigations and outstanding requests to investigate.
    """
    prior = j.read("source-query-replay") if j.has("source-query-replay") else {}
    _require(prior.get("request")==request and not prior.get("research_retry")
             and prior.get("plan")==fingerprint(j.read("inquiry-"+request+"-inquiry_checks"))
             and raw.get("issues") and not raw.get("question")
             and not any(j.has(k) for k in ("binding","investigations","local-confirmation",
                                            "awaiting-confirmation","delivery")),
             "没有匹配的未完成调查，不能重新打开。")
    binding = {k:v for k,v in raw.items() if k!="issues"}
    outstanding, saved, blocked = {}, {}, []
    for i,item in enumerate(raw["issues"],1):
        key=f"Q{i}"
        tag = "research-" + fingerprint([[request,key],"basis",binding,item])
        checks = [p.stem for p in j.root.glob(tag+"-*-inquiry_assess.json")]
        _require(checks,"缺少原审核记录。")
        label = max(checks,key=lambda n:int(n.split("-")[-2]))
        check, meta = j.read(label),j.read(label+"-checkpoint")
        _require(meta["output"]==fingerprint(check) and meta["contract"]==j.contract(label)
                 and _ok(check), "独立审核记录已改变。")
        if check.get("decision")=="investigate" and not j.has(tag+"-finding"):
            outstanding[key]=message(check)
            blocked.append(f"{item.get('source','')} {item.get('detail','')}。现有证据仍不足以判断。"+message(check)[:640])
        else:
            _require(check.get("decision")=="agree" and j.has(tag+"-finding"), "仍有业务问题，需要本人核实。")
            finding = j.read(tag+"-finding")
            proposal = j.read(label.replace("-inquiry_assess","-inquiry_decide"))
            _require(finding["issue"]==item and finding["review"]==check["reason"]
                     and finding["action"]==proposal["action"] and finding["reason"]==proposal["reason"]
                     and finding["action"] in ("defer","absent","documented"), "已核查问题的依据发生变化。")
            saved[key]=finding
    expected = ((f"已保存 {'、'.join(saved)} 的核查结果。\n" if saved else "") + "\n".join(blocked))
    _require(outstanding and card["problem"]==expected,"本次待确认问题与原调查不一致。")
    return dict(prior,research_retry=card["issue_id"],pending_checks=outstanding,completed=saved)


def agenda(journal):
    if not journal.has("investigations"):
        return {}
    data = journal.read("investigations")
    _require(data["context"] == fingerprint(journal.read("originals"))
             and data["seal"] == fingerprint(data["findings"]), "问题记录或原件已变化，不能继续。")
    return data["findings"]


async def resolve_group(host, once, binding, questions, request, seeds=None, *, stage="basis"):
    """Assess each item on its own evidence. Never resubmit a successful sibling."""
    j=host.journal
    replay=j.read("source-query-replay") if stage=="basis" and j.has("source-query-replay") else {}
    if replay.get("request")!=request:
        replay={}
    findings, blocked = {}, []
    for key, item in questions.items():
        if key in replay.get("completed",{}):
            kept=replay["completed"][key]
            _require(kept["issue"]==item,"旧核查项与当前问题不同。")
            findings[key]=kept
            continue
        try:
            findings[key] = await research(host, once, binding, stage, item, [request,key],
                                           (seeds or {}).get(key), defer=stage=="basis",
                                           prior=replay.get("pending_checks",{}).get(key))
        except NeedEvidence as exc:
            blocked.append(f"{item.get('source','')} {item.get('detail','')}。{exc}")
    if blocked:
        completed = "、".join(findings)
        raise NeedEvidence((f"已保存 {completed} 的核查结果。\n" if completed else "") + "\n".join(blocked))
    return findings


async def bind_issues(host, once, binding, questions, request, seeds):
    findings = await resolve_group(host, once, binding, questions, request, seeds)
    j = host.journal
    records = agenda(j)
    records[request] = findings
    j.capture("investigations", dict(context=fingerprint(j.read("originals")), findings=records,
                                     seal=fingerprint(records)))
    return binding


async def settle(host, binding, rid):
    """An unresolved obligation blocks the first stage that actually depends on it."""
    source=getattr(host,"finding_source",host.journal)
    pending = {fingerprint([request,k]):v["issue"] for request,batch in agenda(source).items()
               for k,v in batch.items() if v["action"] == "defer"}
    if not pending:
        return {}
    async def investigate():
        once = getattr(host.model, "request_once", host.model.request)
        return await resolve_group(host, once, binding, pending, rid, stage="allocation")
    settled = await host.journal.step("allocation-findings", [rid,binding,pending], investigate)
    _require(settled.keys() == pending.keys() and all(v["issue"] == pending[k]
             and v["action"] in ("absent","documented") for k,v in settled.items()),
             "仍有影响人员分配的问题，不能提交。")
    return settled
