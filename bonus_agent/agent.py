"""大模型主导的奖金计算智能体：不写死流程，模型通过工具自己决定看什么、怎么建模、怎么核对。

模型能做的事都封装成工具（看文件、看表、看图、定义数据表、写规则、试算、查算式、算表达式、提问、完成），
程序只负责：执行工具、校验输入、保存工作区状态。金额始终由计算引擎按模型写的规则算出。

长任务的上下文控制：工作区状态（笔记、已定义的数据表、规则、问题、试算结论）每轮重新附在请求末尾，
所以模型不会因为对话变长而“忘记”已经做过的事。对话历史超过上限时才整理一次：较早的工具结果只留摘要，
仍然太长就丢弃最早的几轮。两次整理之间历史只追加、不改动，请求前缀保持不变，便于前缀缓存命中
（私有化部署的 vLLM 自动缓存；百炼部分模型可在配置里开启显式缓存）。
"""
from __future__ import annotations
from contextlib import closing

import itertools
import json
import re
import time
import unicodedata
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Callable

import yaml
from pydantic import ValidationError

from bonus_agent.auto import (DATA_SUFFIXES, MAX_FILES, Inventory, PlanDataset, TooManyFiles, build_inventory,
                              check_dataset, collect_files, filter_sheet)
from bonus_agent import case as cs, clauses as cl, failure, fixes, lint
from bonus_agent import facts as fx
from bonus_agent.extract_rules import Extraction, Question, check_quotes, prompt
from bonus_agent.llm import LLM, LLMError, RunBudgetError, image_part, parse_json
from bonus_agent.adaptive_limits import DEFAULT_MODEL_STEPS
from bonus_core.data.mapping import DatasetMapping, apply_mapping
from bonus_core.data.population import prepare as apply_patches
from bonus_core.data.table_detect import (ROW_ID, add_row_ids, combine_columns, normalize_unpivot_share_columns,
                                          normalize_unpivot_split_columns, rename_unpivot_columns,
                                          scope_unpivot_source, table_at, unpivot_by)
from bonus_core.dsl.functions import describe as describe_functions
from bonus_core.dsl.models import DatasetDef, RuleSet, Variable
from bonus_core.dsl.parser import SELF_COMPARE_HINT, Call, ExprError, Num, parse, self_compares, walk
from bonus_core.dsl.parser import names as parse_names
from bonus_core.dsl.scope import Layout
from bonus_core.dsl.validator import validate
from bonus_core.engine.allocation import AdjustConflict
from bonus_core.engine.evaluator import EvalError, Evaluator, fmt
from bonus_core.engine.issues import EngineError, Issue
from bonus_core.engine.run import Adjustment, Engine, Result, compute, detail_trace_id
from bonus_core.engine.tree import ROOT_LEVEL, build_tree
from bonus_core.report.excel import write_excel

MAX_RESULT_CHARS = 6000
DEFAULT_SCHEME = "默认"        # 只有一个方案时的方案名
SCHEME_REF = re.compile(r"""scheme_paid\(\s*["']([^"']+)["']\s*(?:,\s*["']([^"']+)["']\s*)?\)""")   # 规则里引用别的方案
SHARED = "共用"                # 多个方案共用的部分（权重、校验、共用变量），合并进每个方案
AGENT_TEMPERATURE = 0          # 工作循环用 0：同样的材料和状态尽量走同样的路，过程稳定、可复现
MAX_STUCK = 3                  # 同一调用原样重复、或同一工具连续失败达到这个次数就算卡住
MIN_CONTEXT = 65536            # 模型服务上下文长度的下限：智能体每步输入约 4～5 万 tokens（材料包、工作区状态、对话历史），再加输出
PHASES = (     # 工作分阶段：每个阶段的产出都存在工作区里（结构化），进入下一阶段时清空对话历史，只带工作区和材料包往下走
    ("读懂材料", "逐份读规则文档：record_facts 登记参数，record_clauses 摘出计算条款（这两样是后面写规则和验算的依据）",
     "每份规则文档都登记了参数、摘出了条款"),
    ("写规则并试算", "define_dataset 定义数据表，set_rules 写规则，cover_clauses 标注每条条款落在哪，trial_run 试算并抽查",
     "每个方案都已试算，条款全部落实"),
    ("独立验算", "对“待独立验算”里的每个对象用 verify 按材料原文另写算式，和试算结果对到分；对不上就用 explain 找出哪一步不同，改错的那一边",
     "待独立验算全部通过"),
    ("核对并结束", "调用 finish；被拦下的逐条处理：规则错了就改，需要财务定的用 ask_question，数字对不上的不能自己放过",
     "finish 成功"),
)
SOURCE_CHECKS = 5               # 每轮提问前查原文最多几次（每次一次交叉验证模型调用）
IDLE_WARN = 6                  # 连续这么多次只查询（evaluate / explain）、没有任何改动：提醒根据已查到的做决定；两倍就算卡住
QUERY_TOOLS = {"evaluate", "explain"}
READ_TOOLS = {"read_document", "read_sheet", "view_image"}
READ_WARN = 15                 # 连续这么多次只读材料、没有登记、定义或写规则：提醒先把读到的落下来
READ_AGAIN = 10                # 之后每读这么多次再提醒一次（只提醒，不算卡住：材料多时开头确实要读很多）
# 连续只读（含 read_workspace、查数）不写入：提醒 / 算卡住。正常读材料最长一段约 25 步；
# 曾有案卷 read_workspace 从头翻参数台账连续 78～178 步，四轮烧掉约 1600 万 tokens 而没有一次写入
QUIET_WARN = 25
QUIET_STUCK = 40
DEEP_LIMIT = 24                # 每一轮最多这么多步用深度思考（出错、卡住的那几步），防止一直思考把时间和 tokens 用完
MAX_REFLECT = 2                # 卡住时先让智能体停下来反思、换做法接着做，最多这么多次；再卡住才停下，把原因报给财务
DEFAULT_HISTORY_CHARS = 40000  # 模型配置没写 max_history_chars 时对话历史的上限（字符）
KEEP_FULL_RESULTS = 6          # 整理历史时，最近几条工具结果保留全文
BRIEF_CHARS = 240              # 较早的工具结果保留的开头字数
READ_ONLY = {"list_files", "read_document", "read_sheet", "view_image", "explain", "evaluate", "suggest_links", "validation_report", "read_parameter_table", "diagnose_datasets"}
READ_ONLY |= {'read_workspace','query_dataset'}
NO_IGNORE = ("查找表 ", "抵扣 ")    # 程序检查里不能写进 ignored 放过的项
MUST_FIX = ("抵扣 ", "计算契约 ")              # 连提问也不能放过、只能改规则的项
_CURRENCY_HEAD = re.compile(r"币种|币别|币制|结算币|外币|汇率|(?<![A-Za-z])(?:currency|exchange\s*rate|fx)(?![A-Za-z])", re.I)
REREAD_TIMES = 3                   # 一轮里同一份文档累计读到全文的这么多倍后，只给小段
REREAD_MIN = 60000                 # 短文档反复读不费多少，读够这么多字才限制
REREAD_SMALL = 1500                # 限制后每次还能读的字数（一次正常读取最多约 5800 字）
REREAD_EXTRA = 10                  # 限制后最多再读这么多次小段，之后只给提示（防止用很小的 limit 把全文再读一遍）
GATES_SHOWN = 15                   # 程序检查一次列出的条数


def _GATE_ORDER(key: str) -> int:
    """程序检查项的先后：会让整片结果算错或悄悄为 0 的（取值对不上、参数表没接上、照抄、抵扣）在前，
    要问财务的口径（阶梯方式、名称+百分比）其次，常数出处最后（条数多，常常只是核对一下）。"""
    head = key.split(" ", 1)[0]
    return {"抵扣": 0, "查找表": 0, "取值": 1, "未用": 1, "同字段比较": 1, "分档": 2, "参数表": 2, "名称百分比": 2,
            "阶梯方式": 2, "币种": 2, "全零": 1, "金额": 3, "状态": 3}.get(head, 4 if head in ("常数", "百分号") else 3)
VERIFY_TOL = Decimal("0.005")   # 按份额分配时，独立算式和引擎未舍入的份额之差不超过半分，才算尾差
WRITE_TOOLS = {"define_dataset", "remove_dataset", "set_rules", "record_facts", "record_parameter_cells", "bind_facts", "compile_table", "validate_parameters", "review_calculation", "preview_repair", "verify_repair", "apply_repair", "remove_facts", "ask_question",
               "record_clauses", "cover_clauses",
               "answer_question", "review_question", "update_dataset"}
WRITE_TOOLS |= {'plan_calculation','prepare_data','compile_formulas','calculate_basis','review_basis'}
WRITE_TOOLS |= {'plan_formula_tasks', 'set_scheme_datasets', 'check_formula_task', 'compile_coefficient_table',
                'submit_formula_task', 'submit_construction_repair'}
RULE_SUFFIXES = {".docx", ".pptx", ".pdf", ".png", ".jpg", ".jpeg", ".txt", ".md"}   # 规则文档：要登记参数
CHAT_SOURCE = "财务对话"       # 财务在对话里贴的规则原文、口径说明：和材料一样可以引用核对
ANSWER_NOTE = "回答财务"       # 财务的说明里带了提问：智能体把回答记在这条笔记里，网页放在本轮回复的开头（没算完也显示）
TRIAGE_MIN_PAGES = 4            # 至少这么多页的文档才做预筛（短文档整份都有用的多，不值得多调一次模型）
TRIAGE_CHUNK_CHARS = 24000      # 预筛一次送给模型的字数上限，超过就分几次
TRIAGE_PAGE_CHARS = 900         # 每页送多少字给模型判断
FOLD_LABELS = ("背景", "装饰", "空白")    # 预筛判为这几类、又没有表格和带单位数字的页，折叠成一行，不进上下文
PIN_DOC_CHARS = 12000          # 不超过这么长的文档全文附在任务里（材料包），不必用工具读
PIN_TOTAL_CHARS = 40000        # 材料包里文档全文的总长上限
PIN_SHEET_ROWS = 30            # 不超过这么多行的工作表整表附上，更长的只附表头和前几行


class ToolError(Exception):
    """工具参数或执行出错，错误信息原样返回给模型。"""


class DistinctFieldError(ToolError):
    def __init__(self, message, fields):
        super().__init__(message)
        self.fields = dict(fields)


# 工具定义（发给模型的 schema）在 tool_specs.py；这里按原名导出，其他模块和测试照常从 agent 导入
from bonus_agent.tool_specs import FIELD_SCHEMA, TOOLS, _I, _S, _obj  # noqa: E402,F401


def _in_text(quote: str, text: str, least: int = 8) -> bool:
    """quote 能在 text 里逐字找到（忽略空白、全半角和首尾标点），且至少 least 个字。"""
    norm = lambda x: re.sub(r"\s+", "", unicodedata.normalize("NFKC", x or ""))
    q = norm(quote).strip("。，,.；;：:「」“”\"'")
    return len(q) >= least and q in norm(text)


def _used_helpers(expr: str, pool: dict) -> dict:
    """验算式（经辅助变量传递）用到的辅助变量。写错的式子原样带上，交给后面的检查报错。"""
    out, todo = {}, [expr]
    while todo:
        try:
            got = set(parse_names(parse(todo.pop())))
        except ExprError:
            continue
        for n in sorted(got & set(pool) - set(out)):
            out[n] = pool[n]
            todo.append(str(pool[n].get("expr", "")))
    return out


def _helper_scope(rs: RuleSet, name: str, scope: str) -> str:
    """辅助变量的 scope：层级名、关联实体表名或 global。写成层级的实体表名（如「个人」层的「员工」表）时换成层级名，两者是同一个对象。"""
    levels = {lv.level for lv in rs.allocation}
    lay = Layout(rs)
    if scope in levels or scope in lay.aux or scope in ("global", ROOT_LEVEL):
        return "global" if scope == ROOT_LEVEL else scope
    d = rs.datasets.get(scope)
    if d is not None and d.key in lay.key_level:
        return rs.allocation[lay.key_level[d.key]].level
    raise ToolError(f"辅助变量 {name} 的 scope「{scope}」不对：只能写层级（{'、'.join(levels)}）、"
                    f"关联实体表（{'、'.join(lay.aux) or '无'}）或 global")


def _verify_key(scheme: str, node: str, amount: str) -> str:
    return json.dumps([scheme, node, amount], ensure_ascii=False, separators=(",", ":"))


def _split_thought(arguments: str) -> tuple[str, str]:
    """(思考, 去掉思考后的参数)：重复调用按去掉思考后的参数判断。"""
    try:
        a = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return "", arguments
    if not isinstance(a, dict):
        return "", arguments
    t = a.pop("thought", "")
    return (t.strip() if isinstance(t, str) else ""), json.dumps(a, ensure_ascii=False, sort_keys=True)


def _guess_tool(name: str, bare: str, handlers: dict) -> tuple[str, str] | None:
    """工具名不存在、但参数恰好只对得上一个只读工具时，按那个工具执行：(工具名, 提示)。
    只读工具读错了也不改动工作区，所以可以替模型纠正；会写入的工具不猜。"""
    if name in handlers:
        return None
    try:
        args = json.loads(bare or "{}")
    except json.JSONDecodeError:
        return None
    if not isinstance(args, dict) or not args:
        return None
    hits = []
    for t in TOOLS:
        props = set(t["parameters"].get("properties") or {}) - {"thought"}      # thought 每个工具都有，不参与判断
        need = set(t["parameters"].get("required") or []) - {"thought"}
        if t["name"] in READ_ONLY and t["name"] in handlers and need <= set(args) <= props:
            hits.append(t["name"])
    if len(hits) != 1:
        return None
    return hits[0], (f"（工具名写成了「{name}」，程序按参数当作 {hits[0]} 执行。"
                     "thought 不是工具，是每个工具里写思考的参数；下次直接调用 " + hits[0] + "。）")


def _fix_arguments(text: str) -> str:
    """模型输出的参数不是合法 JSON 时尽量修复；修不好就换成说明错误的合法 JSON。
    历史里的参数必须是合法 JSON，否则服务端会拒绝之后的所有请求。修复过的参数带 _note，执行时告诉模型改了什么。"""
    try:
        json.loads(text or "{}")
        return text or "{}"
    except ValueError:
        pass
    raw = (text or "").strip()
    err, pos = "参数不是 JSON 对象", None
    try:
        json.loads(raw)
    except json.JSONDecodeError as e:
        err, pos = e.msg, e.pos
    fixed = _repair_json(raw, close=False)
    if fixed is not None and isinstance(fixed[0], dict):
        fixed[0]["_note"] = f"（参数格式有误，程序已自动修正：{fixed[1]}。下次按正确格式写。）"
        return json.dumps(fixed[0], ensure_ascii=False)
    for cand, note in ((raw, "后面多出的内容已忽略"), (re.sub(r",\s*([}\]])", r"\1", raw), "多余的逗号已去掉"),
                       *_split_objects(raw)):
        try:
            obj, end = json.JSONDecoder().raw_decode(cand)
        except json.JSONDecodeError:
            continue
        if '"' in cand[end:]:          # 后面还有内容（多半是被截断或拆开的参数），不能悄悄丢掉
            continue
        if isinstance(obj, dict):
            obj["_note"] = f"（参数格式有误，程序已自动修正：{note}。下次按正确格式写。）"
            return json.dumps(obj, ensure_ascii=False)
    near, hint = "", ""
    if pos is not None:
        near = f"，出错位置（▲处）：…{raw[max(0, pos - 80):pos]}▲{raw[pos:pos + 40]}…"
        if raw[pos : pos + 1] == "{" and re.search(r"}\s*,\s*$", raw[:pos]):
            hint = ("这里在一个对象里写了 }, { 把各项分成了几个对象。几项要写在同一个对象里："
                    "{\"a\": {...}, \"b\": {...}}，不要写成 {\"a\": {...}}, {\"b\": {...}}。")
    return json.dumps({"_invalid_json": f"参数不是合法 JSON（{err}{near}），未执行。{hint}请重新调用：字符串用双引号，"
                                        "表达式里的双引号要转义成 \\\"，不要有注释和多余的逗号；参数很长时分几次调用"
                                        "（如 set_rules 先写 variables，再写 allocation、pool），每次少写一些"}, ensure_ascii=False)


def _split_objects(raw: str):
    """常见写法错误：一个对象里的几项被 }, { 分成了几个对象（{"a": {...}}, {"b": {...}}）。
    在解析出错的位置去掉多出的 } 和 {，合成一个对象；最多修 50 处，修完能解析才算数。"""
    text, fixed = raw, 0
    for _ in range(50):
        try:
            json.loads(text)
            break
        except json.JSONDecodeError as e:
            m = re.search(r"}\s*,\s*$", text[:e.pos])
            if not (e.msg.startswith("Expecting property name") and text[e.pos : e.pos + 1] == "{" and m):
                return
            text = text[:m.start()] + ", " + text[e.pos + 1:]
            fixed += 1
    if fixed:
        yield text, f"把被 }}, {{ 分开的 {fixed + 1} 段合成了一个对象"


def _coerce_args(tool: str, args: dict) -> dict:
    """常见的参数写法偏差改回来：数组、对象被写成 JSON 字符串（思考模式下常见）；tables / variables 只写了一项、
    把名字放进了 name 字段（{"name": "x", "expr": ...} → {"x": {"expr": ...}}）。"""
    props = next((t["parameters"]["properties"] for t in TOOLS if t["name"] == tool), {})
    out = dict(args)
    for k, v in args.items():
        if isinstance(v, str) and props.get(k, {}).get("type") in ("array", "object") and v.strip()[:1] in "[{":
            try:
                out[k] = json.loads(v)
                continue
            except ValueError as e:
                err = e
            got = _repair_json(v)
            extra = _sibling_args(v, props, args) if got is None else None
            if extra is not None:
                out.update(extra)
                out["_fixed"] = (out.get("_fixed", "") + f"（参数 {k} 的字符串后面接着写了 {'、'.join(x for x in extra if x != k)}，"
                                 "程序已拆成单独的参数。下次每个参数分开写，直接写对象、不要套引号）")
                continue
            if got is not None:
                out[k] = got[0]
                out["_fixed"] = (out.get("_fixed", "") + f"（参数 {k} 写成了字符串，JSON 也有错，程序已修正：{got[1]}；"
                                 "请核对内容是否完整。下次直接写对象，不要套引号）")
            else:
                raise ToolError(f"参数 {k} 写成了 JSON 字符串，而且这段 JSON 本身有错（{err}）。"
                                f"{k} 直接写成{'对象 {...}' if props[k]['type'] == 'object' else '列表 [...]'}，不要外面套引号；"
                                "内容很长时分几次提交")
    for k, v in list(out.items()):         # 对象写成了列表：[{"x": {...}}, ...] 或 [{"name"/"id": "x", ...}, ...]
        if props.get(k, {}).get("type") == "object" and isinstance(v, list) and v and all(isinstance(i, dict) for i in v):
            out[k] = _list_to_obj(v)
    if tool == "set_rules":
        for k in ("tables", "variables"):
            v = out.get(k)
            if isinstance(v, dict) and isinstance(v.get("name"), str) and ("expr" in v or "kind" in v):
                item = {a: b for a, b in v.items() if a != "name"}
                out[k] = {v["name"]: item}
            v = out.get(k)
            # 别的参数（checks、payout…）写进了 variables / tables 里面：不像一个变量或表（没有 expr / kind），就挪出来
            moved = [a for a, b in (v.items() if isinstance(v, dict) else [])
                     if a in props and a not in ("thought", "scheme", k) and a not in args
                     and not (isinstance(b, dict) and ("expr" in b or "kind" in b))]
            for a in moved:
                out[a] = v.pop(a)
            if moved:
                out["_fixed"] = (out.get("_fixed", "") + f"（{'、'.join(moved)} 是 set_rules 的参数，写进了 {k} 里面，"
                                 f"程序已挪到外面。下次和 {k} 并列写）")
    return out


def _sibling_args(text: str, props: dict, args: dict) -> dict | None:
    """一个参数的 JSON 字符串后面接着写了别的参数：'{"x": {...}}, "checks": [...]'。
    拆成 {参数: 前一段, checks: [...]}；后面的键都是这个工具的其他参数、而且调用里没写过时才拆。"""
    key = next((k for k, v in args.items() if v is text), None)
    try:
        first, end = json.JSONDecoder().raw_decode(text.strip())
    except ValueError:
        return None
    rest = text.strip()[end:].strip()
    if not rest.startswith(","):
        return None
    body = "{" + rest[1:].strip() + "}"
    try:
        more = json.loads(body)
    except ValueError:
        more = (_repair_json(body) or [None])[0]
    if not isinstance(more, dict) or not more or not all(m in props and m not in args and m != key for m in more):
        return None
    if props.get(key, {}).get("type") == "object" and not isinstance(first, dict):
        return None
    return {key: first, **more}


def _missing_args(tool: str, e: TypeError) -> str:
    """Python 的 “missing 1 required positional argument: 'sheet'” 换成能照着改的话：缺哪个参数、它是什么。"""
    props = next((t["parameters"]["properties"] for t in TOOLS if t["name"] == tool), {})
    bad = re.findall(r"unexpected keyword argument '(\w+)'", str(e))
    if bad:       # 参数写成了别的工具的（如 record_facts 写了 note 的 topic / text）
        own = [k for k in props if k != "thought"]
        other = [t["name"] for t in TOOLS if t["name"] != tool and set(bad) <= set(t["parameters"]["properties"])]
        return (f"{tool} 没有参数 {'、'.join(bad)}，它的参数是 {'、'.join(own)}"
                + (f"；{'、'.join(bad)} 是 {'、'.join(other[:3])} 的参数，是不是想调用那个工具" if other else ""))
    names = re.findall(r"'(\w+)'", str(e)) if "required" in str(e) and "missing" in str(e) else []
    if not names:
        return str(e)
    return "缺少必填参数 " + "；".join(f"{n}（{props.get(n, {}).get('description', '')}）".replace("（）", "") for n in names)


_BARE_KEY = re.compile(r"([{,]\s*)(-?[A-Za-z0-9_.\u4e00-\u9fff]+)(\s*:)")


def _quote_keys(text: str) -> str:
    """对象的键没加引号（{1: 1.0}、{a: 1}，模型常见写法）：字符串外面的才补双引号。"""
    out, i, n = [], 0, len(text)
    while i < n:
        if text[i] == '"':                       # 跳过整个字符串
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            out.append(text[i:j + 1])
            i = j + 1
            continue
        m = _BARE_KEY.match(text, i) if text[i] in "{," else None
        if m and m.group(2) not in ("true", "false", "null"):
            out.append(f'{m.group(1)}"{m.group(2)}"{m.group(3)}')
            i = m.end()
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _escape_quotes(text: str) -> str:
    """字符串里的英文双引号没转义（原文写的是 "已确认"，抄进 quote 时没加 \\）：字符串在这个引号处提前结束，
    后面紧跟的不是 , } ] 而是文字，JSON 报 “Expecting ',' delimiter”。把这个引号转义，接着找下一处，最多 100 处。
    只修“引号后面紧跟文字”的位置；漏写逗号（"a" "b"）等其他错误不动。"""
    t = text
    for _ in range(100):
        try:
            json.loads(t)
            break
        except json.JSONDecodeError as e:
            if not e.msg.startswith("Expecting ',' delimiter") or e.pos >= len(t) or t[e.pos] in "\"{}[],:":
                break
            j = e.pos - 1
            while j >= 0 and t[j] in " \t\r\n":
                j -= 1
            if j < 0 or t[j] != '"' or (j > 0 and t[j - 1] == "\\"):
                break
            t = t[:j] + '\\"' + t[j + 1:]
    return t


def _repair_json(text: str, close: bool = True):
    """依次尝试几种常见修法，返回 (能解析的对象, 改了什么) 或 None。close=False 时不补结尾括号
    （整段参数被截断时不能当成写完了）。"""
    got = _repair_steps(text, close)
    if got is None and (esc := _escape_quotes(text)) != text:
        note = "字符串里没转义的双引号已转义"
        try:
            return json.loads(esc), note
        except ValueError:
            got = _repair_steps(esc, close)
            return (got[0], f"{note}、{got[1]}") if got else None
    return got


def _repair_steps(text: str, close: bool):
    cands, t = [], text
    fixes = [(_quote_keys, "键补了双引号"), (lambda x: re.sub(r",\s*([}\]])", r"\1", x), "去掉了多余的逗号")]
    if close:
        fixes.append((lambda x: _close_json(x) or x, "补上了结尾的括号"))
    for fix, note in fixes:
        u = fix(t)
        if u != t:
            cands.append(note)
            t = u
            try:
                return json.loads(t), "、".join(cands)
            except ValueError:
                continue
    return None


HISTORY_THOUGHT_CHARS = 300     # 历史里保留的思考长度：之后每一步都要重发，太长的只留开头


def _not_found_hint(id: str, known: list[str]) -> str:
    """explain 找不到节点时，列出名字里带同样片段（如员工编号）的已有节点，而不是只给一个示例。"""
    parts = [p for p in re.split(r"[:：/\-\s]+", id) if p]
    hits = {p: [k for k in known if p in k] for p in parts}
    near = []
    for p in sorted((p for p in parts if hits[p]), key=lambda p: len(hits[p])):  # 最少见的片段（如员工编号）优先
        near += [k for k in hits[p] if k not in near]
        if len(near) >= 8:
            break
    msg = f"没有找到「{id}」的计算链（这个对象不在这次试算的节点里，可能不属于这个上级或这个方案）"
    if near:
        return msg + "。名字相近的节点：" + "、".join(near[:8])
    return msg + "。节点 id 形如 " + "、".join(known[:5])


def _short_thought(text: str) -> str:
    """回复（JSON）里的 thought 太长时，记进历史的只留开头；执行和运行步骤里用的仍是原文。"""
    try:
        obj = json.loads(text)
    except ValueError:
        return text
    t = obj.get("thought") if isinstance(obj, dict) else None
    if not isinstance(t, str) or len(t) <= HISTORY_THOUGHT_CHARS:
        return text
    return json.dumps({**obj, "thought": t[:HISTORY_THOUGHT_CHARS] + "…（思考较长，已省略）"}, ensure_ascii=False)


def _clip(text: str, n: int) -> str:
    return text if len(text) <= n else text[:n] + "…"


def _close_json(text: str) -> str | None:
    """JSON 只是结尾少了 } 或 ]（模型常见的漏写）：补上。不在字符串中间、括号配得上时才补。"""
    stack, in_str, esc = [], False, False
    for ch in text:
        if in_str:
            esc, in_str = (False, True) if esc else (ch == "\\", ch != '"')
        elif ch == '"':
            in_str = True
        elif ch in "{[":
            stack.append("}" if ch == "{" else "]")
        elif ch in "}]":
            if not stack or stack.pop() != ch:
                return None
    if in_str or not stack:
        return None
    return text.rstrip() + "".join(reversed(stack))


def _list_to_obj(items: list[dict]):
    if all(len(i) == 1 for i in items):
        return {k: v for i in items for k, v in i.items()}
    for key in ("name", "id"):
        if all(isinstance(i.get(key), str) for i in items):
            out = {}
            for i in items:
                rest = {k: v for k, v in i.items() if k != key}
                out[i[key]] = next(iter(rest.values())) if len(rest) == 1 else rest
            return out
    return items


THOUGHT = {"type": "string", "description": "思考（必填，1～3 句、不超过 150 字）：上一步观察到了什么、为什么做这一步、预期看到什么；上一步出错时先说明原因。不要复述结果、原文和规则"}
for _t in TOOLS:          # 思考-行动-观察：每次行动都带上思考，记进运行步骤
    _p = _t["parameters"]
    _p["properties"] = {"thought": THOUGHT, **_p.get("properties", {})}
    _p["required"] = ["thought", *_p.get("required", [])]


def openai_tools(tool_definitions=None) -> list[dict]:
    return [{"type": "function", "function": t} for t in (TOOLS if tool_definitions is None else tool_definitions)]


# ---------------- 工作区 ----------------
@dataclass
class Step:
    tool: str
    args: dict
    result: str
    ok: bool
    thought: str = ""
    deep: bool = False            # 这一步是在深度思考下做的（出错、卡住后）
    at: str = ""                  # 开始时间
    secs: float = 0.0             # 工具执行用时（秒）
    model_secs: float = 0.0       # 这次模型回复用时（一次回复里有几个调用时记在第一个上）
    tokens_in: int = 0            # 这次模型回复的输入 / 输出 tokens（同上）
    tokens_out: int = 0
    request: dict = field(default_factory=dict)  # actual serving model, finish reason and request id


@dataclass
class Workspace:
    llm: LLM
    inv: Inventory
    datasets: dict[str, DatasetDef] = field(default_factory=dict)
    mapping: dict[str, DatasetMapping] = field(default_factory=dict)
    drafts: dict[str, dict] = field(default_factory=dict)  # 方案 -> 规则草稿（tables / variables / pool / allocation ...）
    questions: list[Question] = field(default_factory=list)
    transcripts: dict[str, str] = field(default_factory=dict)
    triage: dict[str, dict] = field(default_factory=dict)   # 材料预筛：文档 -> {"hash": 内容指纹, "pages": {页码: {label, reason, topic, fold}}}
    results: dict[str, dict[str, Result]] = field(default_factory=dict)   # 方案 -> 修订（R0 为基准）-> 结果
    untested: set[str] = field(default_factory=set)        # 最近修改后还没试算成功的方案
    summary: str = ""
    ignored: list[dict] = field(default_factory=list)
    notes: dict[str, str] = field(default_factory=dict)
    done: bool = False
    chat_by: str = ""                                       # 对话模式：发消息的财务；空表示普通的一轮处理
    report_required: bool = False                           # 场景写了输出要求：finish 前规则要有 report
    period: object = None                                   # 本次核算期间（bonus_core.data.period.Period）；None 表示没指定
    changed: bool = False                                   # 对话里改过规则、数据表、台账或问题
    reply_text: str = ""
    budget: str = ""
    _verify_misses: dict = field(default_factory=dict)       # 每个对象（金额）验算对不上的次数，提示先核对验算式自己
    checker_down: str = ""                                  # 交叉验证模型调用失败、改用主模型时的说明
    _source_calls: int = 0                                  # 本轮提问前查原文的次数
    _source_skip: bool = False                              # 刚查到原文退回过：下一次提问直接记录
    round: int = 1                                          # 第几轮（同一案卷和财务来回的次数）
    _page_warned: set = field(default_factory=set)          # 已提示过“可能抄错页”的参数（再提交就登记）
    facts: list[fx.Fact] = field(default_factory=list)      # 参数台账：从材料里登记的参数和口径
    clauses: list[cl.Clause] = field(default_factory=list)  # 条款清单：每份规则文档的计算条款，及落在规则的哪里
    conflicts: dict[str, fx.Conflict] = field(default_factory=dict)   # 已提问的参数冲突
    _sheet_corpus: dict[str, str] = field(default_factory=dict)
    progress: tuple[int, int] = (0, 0)                      # 已用步数、上限
    pinned: set[str] = field(default_factory=set)           # 全文已附在材料包里的文件 / 工作表
    _verify_note: str = ""
    _probe_cache: dict = field(default_factory=dict)
    _full_gap_cache: tuple | None = None
    _full_coverage: dict = field(default_factory=dict)
    _trial_details: dict = field(default_factory=dict)
    _trial_versions: dict = field(default_factory=dict)
    _prev_fields: dict = field(default_factory=dict)        # 每张表上一次定义成功的 fields：只改 key / link / filter 重新定义时沿用
    _gap_cache: tuple | None = None
    reread: dict = field(default_factory=dict)              # 独立复读的结果（见 reread.py），材料没变时复用
    check_vars: dict = field(default_factory=dict)          # 独立验算定义过的辅助变量 {名字: {scope, expr}}，后面的验算直接引用，不必重写
    verified: dict = field(default_factory=dict)            # "方案|对象" -> 独立验算记录 {expr, at, basis}，结束前按最新规则重新比对
    read_nums: dict = field(default_factory=dict)           # 方案 -> 规则读取的数据字段里出现的数（直接读表的参数算用上了）
    lint: dict = field(default_factory=dict)                # 方案 -> 程序检查结果（lint.Report），finish 前要处理其中的 gates
    said: str = ""                                          # 财务在对话里发过的文字：和材料一样可以引用（file 写「财务对话」）
    doc_reads: dict = field(default_factory=dict)           # 本轮每份文档已读的字数（不存进案卷，每轮从 0 起）
    _corrections: list = field(default_factory=list)        # 本次对话里财务更正过的答复：(编号, 原答复, 新答复, 更正时规则的指纹)
    _tidy_shown: bool = False                               # finish 前清理没用上的数据表、变量的提醒已给过
    repairs: dict = field(default_factory=dict)             # bounded isolated candidates, never user answers
    repair_attempts: dict = field(default_factory=dict)
    repair_regressions: list[dict] = field(default_factory=list, repr=False)
    _source_version: dict = field(default_factory=dict)
    _unit_defaults: dict = field(default_factory=dict, repr=False)
    _unit_pages: dict = field(default_factory=dict, repr=False)
    _unit_rejections: list | None = field(default=None, repr=False)
    _fact_rejections: list[str] = field(default_factory=list)
    workflow: dict = field(default_factory=dict)

    @property
    def staged(self):
        return bool(self.workflow.get('enabled'))

    def _flow(self):
        from bonus_agent.workflow import Workflow
        return Workflow(self)

    def plan_calculation(self, summary: str, outputs: list[str], files: dict, schemes: list[str],
                         ignored: list[dict] | None = None, output_targets: dict | None = None):
        return self._flow().plan(summary, outputs, files, schemes, ignored, output_targets)

    def read_workspace(self, section: str, scheme: str | None = None, offset: int = 0, limit: int = 20, name: str | None = None,
                       query: str | None = None, file: str | None = None, page: int | None = None,
                       detail_offset: int | None = None, detail: bool = False):
        from bonus_agent.context import workspace_view
        return workspace_view(self,section,scheme,offset,limit,name,query,file,page,detail_offset,bool(detail))

    def query_dataset(self, dataset: str, expr: str | None = None, values_of: str | None = None, offset: int = 0):
        try:
            return self._flow().query_dataset(dataset, expr, values_of=values_of, offset=offset)
        except EvalError as exc:
            raise ToolError('原表统计失败：' + str(exc)) from None

    def prepare_data(self):
        return self._flow().prepare_data()

    def compile_formulas(self):
        return self._flow().compile()

    def plan_formula_tasks(self, tasks: list[dict], replace: bool = False):
        from bonus_agent.construction import TaskBoard
        board = TaskBoard(self)
        if tasks == [] and replace is False:
            if report := board.register_required_roots():
                return report
        return board.plan(tasks, replace)

    def set_scheme_datasets(self, scheme: str, datasets: list[str]):
        name = self._scheme(scheme, for_write=True)
        if name == SHARED or not isinstance(datasets, list) or not datasets or any(
                not isinstance(dataset, str) or dataset not in self.datasets for dataset in datasets):
            raise ToolError('scheme.datasets：须指定一个实际方案和该方案用到的已有数据集名称')
        selected = sorted(set(datasets))
        scopes = self.workflow.setdefault('scheme_datasets', {})
        if scopes.get(name) == selected:
            return {'status': 'PASS', 'scheme': name, 'datasets': selected, 'changed': False}
        scopes[name] = selected
        self.untested.add(name)
        return {'status': 'PASS', 'scheme': name, 'datasets': selected, 'changed': True}

    def check_formula_task(self, task: str):
        from bonus_agent.construction import TaskBoard
        return TaskBoard(self).check(task)

    def submit_formula_task(self, task: str, value=None, bindings: list[dict] | None = None,
                            facts: list[dict] | None = None, changes: dict | None = None):
        from bonus_agent.rule_package import submit
        return submit(self, task, value, bindings, facts, changes=changes)

    def submit_construction_repair(self, scheme: str, task: str, formulas: list[dict],
                                   datasets: list[dict] | None = None, tiers: list[dict] | None = None):
        from bonus_agent.rule_package import submit_repair
        return submit_repair(self, scheme, task, formulas, datasets or (), tiers or ())

    def calculate_basis(self, scheme: str | None = None):
        try:
            return self._flow().calculate_basis(scheme)
        except (EngineError, EvalError) as exc:
            raise ToolError('基础金额计算失败：' + str(exc)) from None

    def review_basis(self, scheme: str | None = None):
        try:
            result=self._flow().review_basis(scheme)
            self.workflow.pop('review_error',None)
            return result
        except LLMError as exc:
            reason=str(exc)+(f'；{self.checker_down}' if self.checker_down else '')
            self.workflow['review_error']={'version':self._flow().version(),'error':reason}
            self.done=True
            return {'status':'ERROR','error':reason,'next':'必要独立复核未完成，保留工作区等待复核恢复；不出正式金额'}
        except ToolError:
            self._pause_unresolved_review()
            raise
        except (EngineError, EvalError) as exc:
            raise ToolError('独立金额公式执行失败：' + str(exc)) from None

    def _pause_unresolved_review(self):
        if not self.staged:
            return False
        flow = self._flow()
        if flow.evidence_wait():
            self.done = True
            return True
        if not any(ref.get('spec_state') == 'unresolved' for ref in self.workflow.get('references', {}).values()):
            return False
        blocked = flow.unresolved_review()
        if not blocked:
            return False
        from bonus_agent.review_population import BLANK_SCOPE_OPTIONS, blank_scope_question

        scheme, review = blocked
        if not review.get('scope_questions') and flow.record_independent_settlement_question(scheme, review):
            return True
        flow.record_applicability_questions(scheme, review)
        for label, rows in review.get('scope_questions', {}).items():
            evidence, bad = self._evidence([{'file': row['file'], 'sheet': row['sheet'], 'row': row['row'],
                                             'columns': row['empty_columns']} for row in rows])
            if bad or len(evidence) != len(rows):
                continue
            question = blank_scope_question(rows)
            if not any(q.text == question and not q.withdrawn for q in self.questions):
                # The independent check already examined the materials. Preserve the
                # verified coordinates directly instead of calling a second source checker.
                self.questions.append(Question(
                    id=_next_qid(self.questions), text=question, round=self.round,
                    related=f'{scheme} / {label}', evidence=evidence,
                    options=list(BLANK_SCOPE_OPTIONS),
                ))
        self.workflow['review_error'] = {'kind': 'evidence', 'version': flow.version(), 'scheme': scheme,
                                         'execution_profile': review.get('execution_profile'),
                                         'reviewer_policy': flow.reviewer_policy(), 'error': review['diagnostic']}
        self.done = True
        return True

    def __post_init__(self):
        self._source_version = cs.fingerprint(self.inv.files)

    def _check_source_version(self):
        try:
            current = cs.fingerprint(self.inv.files)
        except OSError as e:
            raise ToolError(f"材料不可读取，不能继续验证：{e}") from None
        if current != self._source_version:
            raise ToolError("材料在本轮运行期间发生变化，原文缓存与数据版本不一致；请重建工作区后重新核算")

    @property
    def data_files(self) -> list[Path]:
        return [f for f in self.inv.files if f.suffix.lower() in DATA_SUFFIXES]

    # ---- 文件 ----
    def _file(self, name: str) -> Path:
        hit = [f for f in self.inv.files if f.name == name or str(f) == name]
        if not hit:
            raise ToolError(f"没有文件「{name}」，可用文件：{[f.name for f in self.inv.files]}")
        return hit[0]

    def suggest_links(self, file: str, sheet: str, base_file: str, base_sheet: str) -> str:
        from bonus_agent.skills.link_suggest import suggest
        tables = []
        for fn, sh in ((base_file, base_sheet), (file, sheet)):
            f = self._file(fn)
            st = self.inv.sheet(f"{f.name}/{sh}")
            if st is None:
                sheets = [r.split("/", 1)[1] for r in self.inv.sheet_text if r.startswith(f.name + "/")]
                raise ToolError(f"{f.name} 里没有自动识别出表格的工作表「{sh}」，可选：{sheets}")
            tables.append(st)
        return suggest(tables[0], tables[1])

    def list_files(self) -> str:
        lines = []
        for f in self.inv.files:
            if f.suffix.lower() in DATA_SUFFIXES:
                lines.append(f"- {f.name}（Excel）")
                for ref, body in self.inv.sheet_text.items():
                    if ref.startswith(f.name + "/"):
                        st = self.inv.sheet(ref)
                        if st is None:
                            lines.append(f"  · 工作表「{ref.split('/', 1)[1]}」：未识别出规整表格（{body.count(chr(10)) + 1} 行），可用 read_sheet 查看")
                        else:
                            lines.append(f"  · 工作表「{st.sheet}」：表头在第 {st.header_row} 行，{len(st.rows)} 行数据"
                                         + (f"，{len(st.totals)} 行合计" if st.totals else "")
                                         + f"；表头 {[h for h in st.headers if h]}")
            else:
                d = next(d for d in self.inv.docs if d.name == f.name)
                imgs = sum(1 for b in d.blocks if b.kind == "image")
                lines.append(f"- {f.name}（{f.suffix[1:]}，约 {len(d.full_text())} 字" + (f"，{imgs} 张图片" if imgs else "") + "）")
        if self._chat_text():
            lines.append(f"- {CHAT_SOURCE}（财务在对话里发的文字和问题答复，约 {len(self._chat_text())} 字；里面的规则和参数与材料同样有效，"
                         f"record_facts / record_clauses 引用时 file 写「{CHAT_SOURCE}」）")
        return "\n".join(lines)

    def read_document(self, file: str, offset: int = 0, limit: int = MAX_RESULT_CHARS - 200, folded: bool = False) -> str:
        if file==CHAT_SOURCE:
            text=self._chat_text() or '本案尚无财务对话。这是虚拟来源，不是缺失文件。'
            return text[max(0,offset):max(0,offset)+max(1,min(limit,MAX_RESULT_CHARS-200))]
        f = self._file(file)
        d = next((d for d in self.inv.docs if d.name == f.name), None)
        if d is None:
            raise ToolError(f"{file} 是 Excel，请用 read_sheet")
        if f.name in self.pinned and limit < 10 ** 9:
            return f"{f.name} 的全文已在任务开头的【材料包】里（每轮都在），直接看那里，不必再读。"
        summary = _json_data_summary(f)
        if summary and limit < 10 ** 9:
            return (summary + "\n这是结构化数据文件，不能逐页读、也不能直接定义成数据表。"
                    "同样的数据在 Excel 里有时用 Excel 的工作表定义数据表；它是唯一来源时请用 ask_question 请财务提供 Excel。")
        text = self._render_doc(d, folded)
        done = self.doc_reads.get(f.name, 0)
        inner = limit >= 10 ** 9            # 程序自己读全文（简报、复读）：不计、不限
        limit = max(1, min(int(limit or 0) or MAX_RESULT_CHARS - 200, MAX_RESULT_CHARS - 200)) if not inner else limit
        note = ""
        if not inner and done >= max(REREAD_TIMES * len(text), REREAD_MIN):
            # 同一份文档整段整段地反复读（如每核对一条条款就把整份 PPT 再读一遍）：上下文和 tokens 很快用光，结果也不会更准。
            # 只给 offset 处的一小段；小段也只给有限几次，用很小的 limit 逐段读同样绕不开
            small = self.doc_reads.get(f.name + "#small", 0)
            if small >= REREAD_EXTRA:
                return (f"{f.name} 这一轮已经读了约 {done:,} 字（全文 {len(text):,} 字），限制后又读了 {small} 段，不再给原文。"
                        "条款和参数已经记在条款清单和台账里，直接看那里；拿不准的口径用 ask_question 问财务。")
            self.doc_reads[f.name + "#small"] = small + 1
            limit = min(limit, REREAD_SMALL)
            note = (f"\n\n（{f.name} 这一轮已经读了约 {done:,} 字，是全文 {len(text):,} 字的 {done / max(len(text), 1):.1f} 倍，"
                    f"之后每次只给 {REREAD_SMALL} 字。条款和参数已经记在条款清单和台账里，核对时直接看那里；"
                    "要看原文某处，用 offset 指到那一页。拿不准的口径用 ask_question 问财务）")
        chunk = text[offset:offset + limit]
        if not inner:
            self.doc_reads[f.name] = done + len(chunk)
        more = len(text) - offset - len(chunk)
        return chunk + (f"\n\n……还有 {more} 字，用 offset={offset + len(chunk)} 继续读取" if more > 0 else "") + note

    def _render_doc(self, d, folded: bool = False) -> str:
        """文档的文字：按页分段，页首标一次页码；预筛判为背景、装饰、空白的页折叠成一行（folded=True 时照常展开）；
        每页都重复的页眉只留第一次；和前面相同的图片、转写不出内容的图片只留一句。"""
        pages = (self.triage.get(d.name) or {}).get("pages", {})
        header = _repeated_lines(d) if len({b.page for b in d.blocks}) >= TRIAGE_MIN_PAGES else set()
        same = self._same_images(d)
        parts, k, page, run, shown, said = [], 0, object(), [], set(), {}

        def flush():
            if run:
                a, z = run[0][0], run[-1][0]
                span = f"第{a}页" if a == z else f"第{a}–{z}页"
                why = "；".join(dict.fromkeys(f"{r[1]}：{r[2]}" for r in run))[:300]
                parts.append(f"[{span} 已折叠（预筛判为不参与计算）：{why}。需要时 read_document 带 folded=true 查看]")
                run.clear()
        for b in d.blocks:
            if b.page != page:
                page = b.page
                info = pages.get(str(page)) or pages.get(page) or {}
                if info.get("fold") and not folded:
                    run.append((page, info.get("label", ""), info.get("reason", "")))
                else:
                    flush()
                    parts.append(f"—— {d.name}" + (f" 第{page}页" if page else "") + " ——")
            if b.kind == "image":
                k += 1
            info = pages.get(str(b.page)) or pages.get(b.page) or {}
            if info.get("fold") and not folded:
                continue
            if b.kind == "image":
                if k in same:       # 和前面某张一模一样（多为每页都有的模板图、logo）：不再重复转写内容
                    parts.append(f"[图片 #{k}：和图片 #{same[k]} 完全相同]")
                    continue
                t = self.transcripts.get(f"{d.name}#{k}")
                if t is not None and _empty_transcript(t):
                    parts.append(f"[图片 #{k}：没有可用的文字内容]")
                    continue
                flat = re.sub(r"\s+", "", t or "")
                if flat and flat in said:     # 图片不一样、转写出来的字一样（每页的 logo、模板）：只给一次
                    parts.append(f"[图片 #{k}：转写内容和图片 #{said[flat]} 相同]")
                    continue
                if flat:
                    said[flat] = k
                parts.append(f"[图片 #{k}]" + (f"（已转写）\n{t}" if t else "（用 view_image 查看）"
                                               if self.llm.image_llm else "（当前模型不能看图，未转写）"))
            elif b.text:
                text = b.text
                if header and b.kind != "table":      # 表格里的行不当页眉去掉
                    keep = [ln for ln in text.split("\n") if ln.strip() not in header or ln.strip() not in shown]
                    shown |= {ln.strip() for ln in text.split("\n") if ln.strip() in header}
                    text = "\n".join(keep).strip()
                    if not text:
                        continue
                parts.append(("[表格]\n" if b.kind == "table" else "") + text)
        flush()
        return "\n\n".join(parts)

    def triage_all(self) -> None:
        """材料预筛：多页的规则文档先让模型按页分类（规则 / 参数 / 数据说明 / 背景 / 装饰 / 空白），
        背景、装饰、空白而且没有表格和带单位数字的页折叠起来，不进上下文。模型出错或输出不对就不折叠（宁可多留）。
        独立复读、常数出处核对仍看全文。内容没变的文档不重复预筛。"""
        import hashlib
        for d in self.inv.docs:
            pages = _doc_pages(d, self.transcripts)
            if len(pages) < TRIAGE_MIN_PAGES:
                continue
            h = hashlib.sha1("\n".join(f"{p}:{t}" for p, t in pages.items()).encode()).hexdigest()[:16]
            if (self.triage.get(d.name) or {}).get("hash") == h:
                continue
            labels: dict[str, dict] = {}
            chunk, size = [], 0
            batches = []
            for p, t in pages.items():
                piece = f"### 第{p}页\n{t[:TRIAGE_PAGE_CHARS]}"
                if chunk and size + len(piece) > TRIAGE_CHUNK_CHARS:
                    batches.append(chunk)
                    chunk, size = [], 0
                chunk.append(piece)
                size += len(piece)
            if chunk:
                batches.append(chunk)
            try:
                for part in batches:
                    out = self.llm.chat_json([{"role": "system", "content": prompt("triage")},
                                              {"role": "user", "content": f"【材料预筛】文件 {d.name}\n\n" + "\n\n".join(part)}],
                                             temperature=0)
                    for it in (out.get("pages") or []) if isinstance(out, dict) else []:
                        if isinstance(it, dict) and str(it.get("page", "")).strip():
                            labels[str(it["page"]).strip()] = {"label": str(it.get("label", "")).strip(),
                                                               "reason": str(it.get("reason", "")).strip()[:120],
                                                               "topic": str(it.get("topic", "") or "").strip()[:60]}
            except (LLMError, ValueError, TypeError):
                continue        # 预筛失败不影响开工：整份照常给
            tables = {str(b.page) for b in d.blocks if b.kind == "table"}
            for p, info in labels.items():
                text = pages.get(p if p in pages else int(p) if p.isdigit() else p, "")
                # 兜底：有表格、有带单位的数字（%、万、元、系数等）的页不折叠，哪怕模型判成了背景
                info["fold"] = info["label"] in FOLD_LABELS and p not in tables and not _has_figures(text)
            self.triage[d.name] = {"hash": h, "pages": labels}

    def triage_report(self) -> list[str]:
        """预筛折叠了哪些页（给财务和模型看）：文件 -> 页码和理由。"""
        out = []
        for name, t in self.triage.items():
            folded = [(p, i) for p, i in (t.get("pages") or {}).items() if i.get("fold")]
            if folded:
                pages = "、".join(f"第{p}页" for p, _ in sorted(folded, key=lambda x: int(x[0]) if x[0].isdigit() else 0))
                out.append(f"{name}：折叠了 {pages}（{'、'.join(dict.fromkeys(i['label'] for _, i in folded))}）")
        return out

    def _same_images(self, d) -> dict[int, int]:
        """文档里和前面某张字节完全相同的图片：序号 -> 第一次出现的序号（PPT 每页的 logo、模板底图）。"""
        import hashlib
        first, out = {}, {}
        for k, b in enumerate([b for b in d.blocks if b.kind == "image"], start=1):
            h = hashlib.sha1(b.image or b"").hexdigest() if b.image else None
            if h is None:
                continue
            if h in first:
                out[k] = first[h]
            else:
                first[h] = k
        return out

    def view_image(self, file: str, index: int = 1, focus: str = "") -> str:
        f = self._file(file)
        d = next((d for d in self.inv.docs if d.name == f.name), None)
        imgs = [b for b in d.blocks if b.kind == "image"] if d else []
        if not 1 <= index <= len(imgs):
            raise ToolError(f"{file} 中有 {len(imgs)} 张图片，index 应在 1~{len(imgs)}")
        orig = self._same_images(d).get(index)
        if orig and not focus and f"{d.name}#{orig}" in self.transcripts:     # 一模一样的图只转写一次
            text = self.transcripts[f"{d.name}#{orig}"]
            self.transcripts[f"{d.name}#{index}"] = text
            return f"（和图片 #{orig} 完全相同）\n{text}"
        b = imgs[index - 1]
        seer = self.llm.image_llm
        if seer is None:
            raise ToolError(f"当前模型 {self.llm.name} 不能看图，也没有配置看图的模型（models.yaml 里的 vision）。"
                            "图片里的规则如果影响计算，用 ask_question 请财务提供文字版，不要猜")
        ask = "请转写这张图片。" + (f"重点看清：{focus}" if focus else "")
        text = seer.chat([{"role": "system", "content": prompt("transcribe")},
                              {"role": "user", "content": [image_part(b.image, b.mime), {"type": "text", "text": ask}]}],
                             temperature=0).strip()
        self.transcripts[f"{d.name}#{index}"] = text
        return text

    def read_sheet(self, file: str, sheet: str, start_row: int = 1, rows: int = 40) -> str:
        f = self._file(file)
        if f"{f.name}/{sheet}" in self.pinned:
            return f"{f.name}/{sheet} 整表已在任务开头的【材料包】里（每轮都在），直接看那里，不必再读。"
        if f"{f.name}/{sheet}" not in self.inv.sheet_text:
            sheets = [r.split("/", 1)[1] for r in self.inv.sheet_text if r.startswith(f.name + "/")]
            raise ToolError(f"{f.name} 中没有工作表「{sheet}」，可选：{sheets}")
        import openpyxl
        start_row, rows = max(1, start_row), max(1, min(rows, 80))
        out, total = [], 0
        with closing(openpyxl.load_workbook(f, data_only=True, read_only=True)) as wb:
            for i, r in enumerate(wb[sheet].iter_rows(values_only=True), start=1):
                total = i
                if start_row <= i < start_row + rows:
                    cells = [_cell(v) for v in r]
                    while cells and cells[-1] == "":
                        cells.pop()
                    out.append(f"第{i}行 | " + " | ".join(cells))
        st = self.inv.sheet(f"{f.name}/{sheet}")
        head = (f"工作表共 {total} 行" + (f"，自动识别表头在第 {st.header_row} 行、{len(st.rows)} 行数据" if st else "，未自动识别出表格")
                + f"；以下为第 {start_row}~{min(start_row + rows - 1, total)} 行")
        if st and st.segments:
            head += "\n" + _segments_text(st)
        end = start_row + rows - 1
        tail = (f"\n（还有第 {end + 1}~{total} 行，用 start_row={end + 1} 继续；数据表不必读完，define_dataset 会读取全部行）"
                if end < total else "\n（已到末尾）")
        return head + "\n" + "\n".join(out) + tail

    def transcribe_all(self):
        """开工前把所有图片转写好，材料包里直接给文字，模型不必逐张查看。"""
        if self.llm.image_llm is None:
            return
        for d in self.inv.docs:
            same = self._same_images(d)
            for k, _ in enumerate([b for b in d.blocks if b.kind == "image"], start=1):
                if k in same and f"{d.name}#{same[k]}" in self.transcripts:
                    self.transcripts[f"{d.name}#{k}"] = self.transcripts[f"{d.name}#{same[k]}"]
                elif f"{d.name}#{k}" not in self.transcripts:
                    try:
                        self.view_image(d.name, k)
                    except (LLMError, ToolError):
                        pass       # 转写失败的图片留给模型自己用 view_image 看

    def briefing(self) -> str:
        """材料包：短文档全文（含图片转写）、小工作表整表、大工作表的表头和前几行。附在任务里，每轮都在，
        较早的对话被裁剪也不会丢，模型不用反复读。"""
        self.pinned = set()
        parts, used = [], 0
        if self.triage_report():
            parts.append("材料预筛（程序先让模型逐页分类）把介绍、目录、致谢这类不参与计算的页折叠了，文中标了“已折叠”：\n"
                         + "\n".join(f"- {r}" for r in self.triage_report())
                         + "\n觉得折叠的页里可能有规则时，用 read_document 带 folded=true 查看。")
        for d in self.inv.docs:
            text = self.read_document(d.name, 0, limit=10 ** 9)
            summary = _json_data_summary(self._file(d.name)) if len(text) > PIN_DOC_CHARS else ""
            if summary:
                parts.append(f"## 文件 {d.name}（结构化数据，共 {len(text)} 字，不要逐页读）\n{summary}")
                continue
            if len(text) <= PIN_DOC_CHARS and used + len(text) <= PIN_TOTAL_CHARS:
                used += len(text)
                self.pinned.add(d.name)
                parts.append(f"## 文件 {d.name}（全文）\n{_strip_tags(text, d.name)}")
            else:
                parts.append(f"## 文件 {d.name}（共 {len(text)} 字，太长未全附，以下为开头；需要时用 read_document 按 offset 读）\n"
                             + text[:1500])
        for f in self.data_files:
            for ref in [r for r in self.inv.sheet_text if r.startswith(f.name + "/")]:
                sheet = ref.split("/", 1)[1]
                full = self.read_sheet(f.name, sheet, 1, PIN_SHEET_ROWS + 1)
                if "（已到末尾）" in full:
                    self.pinned.add(ref)
                    parts.append(f"## 工作表 {ref}（整表）\n{full.split(chr(10), 1)[1].removesuffix('（已到末尾）').rstrip()}")
                else:
                    parts.append(f"## 工作表 {ref}（数据表，只附前 5 行；define_dataset 会读取全部行）\n"
                                 + self.read_sheet(f.name, sheet, 1, 6))
        if self._chat_text():
            parts.append(f"## {CHAT_SOURCE}（财务在对话里发的文字和问题答复，全文；引用时 file 写「{CHAT_SOURCE}」）\n{self._chat_text()}")
        return "\n\n".join(parts)

    def note(self, topic: str, text: str) -> str:
        if text.strip():
            self.notes[topic] = text.strip()
        else:
            self.notes.pop(topic, None)
        return f"已记录「{topic}」（共 {len(self.notes)} 条笔记，每轮都会附在工作区状态里）"

    # ---- 参数台账 ----
    def _chat_text(self, *, omit_answers=()) -> str:
        """来源「财务对话」的全文：财务在对话里发的文字，加上问题的答复（问题表里答的和对话里答的都算），
        这样按答复登记参数时也能引用原话核对。"""
        answered = [f"{q.id} {q.text} → {q.answer}" for q in self.questions     # 和任务里列答复的写法一样，照抄就能核对
                    if q.answer not in (None, "") and not getattr(q, "withdrawn", "") and q.id not in omit_answers]
        return "\n\n".join([t for t in [self.said] if t] + answered)

    def _unit_chat_sources(self):
        from bonus_agent.review_population import confirmed_blank_scope_rows

        # Fixed blank-row choices have verified, local meaning. Every other
        # message and answer remains part of the unit-evidence source version.
        scoped = {q.id for q in self.questions if confirmed_blank_scope_rows(self, q)}
        full = self._chat_text()
        return (self._chat_text(omit_answers=scoped), full) if scoped else (full,)

    def _lines(self, name: str) -> list[str]:
        """文件的原文，按行：文档文字、图片转写、Excel 每行单元格。"""
        if name == CHAT_SOURCE:
            return self._chat_text().splitlines()
        f = self._file(name)
        if f.suffix.lower() in DATA_SUFFIXES:
            if f.name not in self._sheet_corpus:
                import openpyxl
                with closing(openpyxl.load_workbook(f, data_only=True, read_only=True)) as wb:
                    self._sheet_corpus[f.name] = "\n".join(
                        " | ".join("" if v is None else str(v) for v in r) for w in wb.worksheets
                        for r in w.iter_rows(values_only=True))
            return self._sheet_corpus[f.name].splitlines()
        d = next(d for d in self.inv.docs if d.name == f.name)
        return (d.full_text() + "\n" + "\n".join(t for k, t in self.transcripts.items()
                                                   if k.rsplit("#", 1)[0] == f.name)).splitlines()

    def _page_texts(self, name: str) -> dict[int, str]:
        """多页文档（PPT、PDF）每一页规范化后的文字，含这一页图片的转写。"""
        return {p: fx.norm(t) for p, t in self._page_raw(name).items()}

    _GENERIC_WORDS = ("新项目", "老项目", "项目", "提成", "比例", "系数", "阶梯", "金额", "上限", "下限", "以上", "以下", "参数",
                      "规则", "标准", "奖金", "计算", "基数", "取值", "档位", "档", "第", "万元", "万", "元")

    def _generic_only(self, t: str) -> bool:
        """去掉通用词（提成、比例、阶梯、第几档……）和数字后不剩两个字：不是区分区域、产品线的词。"""
        rest = re.sub(r"[\d.%一二三四五六七八九十]", "", t)
        for w in sorted(self._GENERIC_WORDS, key=len, reverse=True):
            rest = rest.replace(w, "")
        return len(rest) < 2

    @staticmethod
    def _quote_pages(quote: str, pages: dict[int, str]) -> list[int]:
        """引用原文所在的页（整段在这一页，或分行引用时每一行都在这一页）。"""
        q = fx.norm(quote)
        parts = [fx.norm(x) for x in str(quote).splitlines() if fx.norm(x)]
        if not q:
            return []
        return [p for p, t in pages.items() if q in t or (len(parts) > 1 and all(x in t for x in parts))]

    _NUM_TOKEN = re.compile(r"(?<![\d.])(\d+(?:\.\d+)?)(%?)")

    @classmethod
    def _numeric_page(cls, raw: str) -> bool:
        """这一页有成组的数（像参数表、阶梯表）：至少 2 个百分数，或至少 4 个不是年份、不是单个数字的数。"""
        pct = nums = 0
        for n, sign in cls._NUM_TOKEN.findall(raw):
            if sign:
                pct += 1
            elif len(n.split(".")[0]) >= 2 and not re.fullmatch(r"(19|20)\d\d", n):
                nums += 1
        return pct >= 2 or nums >= 4

    def _page_gaps(self, skipped: set[str]) -> list[str]:
        """结束前检查：多页规则文档（PPT、PDF）里有成组数字的每一页，都要有登记的参数或摘出的条款引用到它，
        或者写进 ignored 说明为什么不用。防止整页的参数表（如某个区域、产品线的阶梯表）被漏掉、按别的表算。"""
        out = []
        docs = [f.name for f in self.inv.files if f.suffix.lower() in RULE_SUFFIXES]
        for d in docs:
            if d in skipped:
                continue
            pages = self._page_texts(d)
            if len(pages) < 2:
                continue
            raw = self._page_raw(d)
            cited: set[int] = set()
            for x in [*(f for f in self.facts if f.file == d), *(c for c in self.clauses if c.file == d)]:
                cited.update(self._quote_pages(x.quote, pages))
            for p in sorted(pages):
                ref = f"{d}#{p}"
                if p in cited or ref in skipped or not self._numeric_page(raw.get(p, "")):
                    continue
                head = re.sub(r"\s+", " ", raw.get(p, ""))[:60]
                out.append(f"「{d}」第 {p} 页（{head}……）有成组的参数，但台账和条款都没有引用这一页〔{ref}〕")
        return out

    def _wider_sources(self, st, file: str) -> list[str]:
        """另有表头基本相同、行数明显更多的表（常见：当月明细 vs 年内累计明细）：提示规则要累计、月平均等历史数据时用那份。"""
        mine = {str(h).strip() for h in st.headers if str(h).strip()}
        if len(mine) < 3:
            return []
        out = []
        for o in self.inv.sheets:
            if o is st or (Path(o.file).name == file and o.sheet == st.sheet):
                continue
            theirs = {str(h).strip() for h in o.headers if str(h).strip()}
            if len(mine & theirs) >= 0.7 * len(mine) and len(o.rows) >= 1.5 * max(len(st.rows), 1):
                out.append(f"另有「{Path(o.file).name}/{o.sheet}」表头和这张表基本相同、行数多得多（{len(o.rows)} 行，这张 {len(st.rows)} 行），"
                           "可能含更多月份。规则里要用累计或历史数据（如本年 1 月到本月的月平均、累计出货）时，用那份数据定义，"
                           "并写 period（月份字段）和 window: year_to_date；只用当月数据的不用管这条")
        return out

    def _page_raw(self, name: str) -> dict[int, str]:
        """多页文档每一页的原始文字（含图片转写），不做规范化，用来数数字、给提示。"""
        d = next((d for d in self.inv.docs if d.name == name), None)
        if d is None:
            return {}
        out: dict[int, list[str]] = {}
        k = 0
        for b in d.blocks:
            if b.kind == "image":
                k += 1
                t = self.transcripts.get(f"{d.name}#{k}", "")
            else:
                t = b.text
            if b.page is not None and t:
                out.setdefault(b.page, []).append(t)
        return {p: "\n".join(ts) for p, ts in out.items()}

    def read_parameter_table(self, file: str, page: int | None = None) -> dict:
        from bonus_agent.source_cells import read_ppt_tables,ppt_page_index
        self._check_source_version()
        try:
            path = self._file(file)
            index = ppt_page_index(path)
            if page is not None and not 1<=page<=len(index):
                raise ValueError(f'source.page：页码{page}不存在；有效范围1—{len(index)}。省略page读取真实标题索引，不要猜页码')
            registered=[f for f in self.facts if f.file==file and f.source_cell and (page is None or f.page==page)]
            if page is None:
                return {'file':file,'page_count':len(index),'pages':[{**item,
                    'registered':sum(f.page==item['page'] for f in registered)} for item in index]}
            return {'file':file,'page':page,'page_count':len(index),'page_context':index[page-1]['context'],
                    'page_scope':index[page-1]['scope'],
                    'registered_count':len(registered),'registered_examples':[f.name for f in registered[:4]],
                    'lookup':{'tool':'read_workspace','args':{'section':'facts','file':file,'page':page}},
                    'tables':read_ppt_tables(path,page)}
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

    def record_parameter_cells(self, file: str, page: int, table: int, cells: list[dict],
                               applies_to: str | None = None, unit_basis: dict | None = None) -> dict:
        from bonus_agent.source_cells import parameter_cell,ppt_page_index
        self._check_source_version()
        path = self._file(file)
        index = ppt_page_index(path)
        import hashlib
        source_hash=hashlib.sha256(path.read_bytes()).hexdigest()
        if not 1 <= page <= len(index):
            raise ToolError(f'source.page：页码不存在，有效范围1—{len(index)}')
        if not cells:
            raise ToolError('source.cell：须提供至少一个单元格')
        # 坐标生成的参数名不带区域、产品线等区分词，_wrong_page 按参数名找区分词的检查对它不起作用。
        # 改由调用方写明适用范围，程序核对它确实在所选那一页：相似的表选错页时在登记阶段就拦下
        scope=str(applies_to or '').strip()
        if not scope or self._generic_only(scope):
            raise ToolError('source.scope：applies_to 须写明这些单元格适用的区分范围（如区域、事业部、产品线或页标题），'
                            '程序核对它在本页原文里；不能只写“提成比例”这类通用词。本次未登记')
        pages=self._page_texts(file)
        if fx.scope_norm(scope) not in fx.scope_norm(pages.get(page,'')):
            elsewhere=[p for p,t in sorted(pages.items()) if fx.scope_norm(scope) in fx.scope_norm(t)]
            raise ToolError(f'source.scope：「{scope}」不在第 {page} 页的原文里'
                            + (f'，而在第 {"、".join(map(str,elsewhere[:6]))} 页' if elsewhere else '，整份文件里也没有')
                            + '。相似的表容易选错页：先 read_parameter_table(file) 按真实页标题核对，再读正确的 page。本次未登记')
        returned=[]
        failed=[]
        for cell in cells:
            if not isinstance(cell,dict) or set(cell)-{'row','column','line','unit'}:
                raise ToolError('source.cell：只传row/column/line/unit，不能传自拟name/value/context')
            try:
                record = parameter_cell(path, page, table, cell['row'], cell['column'], cell.get('line'))
            except (ValueError, KeyError, TypeError) as exc:
                failed.append(f"R{cell.get('row')}C{cell.get('column')}：{exc}")      # 逐格说明，其余格照常登记
                continue
            args={'name':record['name'],'file':file,'page':page,'context':scope,
                  'value':record['value'],'quote':record['quote'],'source_cell':record['locator'],
                  'unit':cell.get('unit'),'component':'literal'}
            if cell.get('unit') and unit_basis:
                args['unit_basis'] = unit_basis
            try:
                expected = self._declared_cell_unit(fx.Fact.model_validate(args), self._corpus())
            except ValueError as exc:
                failed.append(f"R{cell['row']}C{cell['column']}：{exc}")
                continue
            prior=[f for f in self.facts if f.file==file and f.page==page and f.source_cell and
                all(f.source_cell.get(k,1)==record['locator'].get(k,1) for k in ('table','row','column','line')) and
                f.source_hash==source_hash and f.unit==expected.unit and fx.norm(f.value)==fx.norm(record['value']) and
                (not expected.unit_basis or all((f.unit_basis or {}).get(k)==v for k,v in expected.unit_basis.items())) and
                not fx.check_fact(f,self._corpus()) and not self._wrong_page(f)]
            if prior:
                fact=prior[0]
            else:
                try:
                    self.record_facts([args])
                except ToolError as exc:
                    if 'parameter.unit' in str(exc):
                        failed.append(f"R{cell['row']}C{cell['column']}：parameter.unit：当前单元格或行列标题没有支持所填单位的原文。"
                                      f"选中原文={record['selected']!r}，行列标题={record['labels']!r}。"
                                      + str(exc).removeprefix('错误：'))
                        continue
                    failed.append(f"R{cell['row']}C{cell['column']}：{str(exc).removeprefix('错误：')}")
                    continue
                self.changed=True
                fact=next(f for f in self.facts if f.name==record['name'])
            returned.append({'name':fact.name,'value':fact.value,'page':page,'source_cell':fact.source_cell,
                             'meaning':fact.meaning,'unit':fact.unit,'numeric':str(fx.numeric(fact)) if fx.numeric(fact) is not None else None,
                             'reused':bool(prior)})
        self._fact_rejections=[]
        if failed and not returned:
            raise ToolError('没有登记任何单元格：\n' + '\n'.join(failed[:12]))
        out={'status':'PARTIAL' if failed else 'PASS','file':file,'page':page,'page_context':index[page-1]['context'],'facts':returned}
        if failed:
            out['failed']=failed[:12]
            out['next']='上面 facts 已登记；failed 里的格逐个按说明处理，不要整批重交'
        return out

    def _wrong_page(self, f) -> str:
        """参数名里写了区分用的词（如区域、产品线），引用的原文却在另一页、那一页没有这个词：多半是抄错了页（如把南方国家区的阶梯当成美洲的）。"""
        pages = self._page_texts(f.file)
        if len(pages) < 2:
            return ""
        hit = self._quote_pages(f.quote, pages)
        if not hit:
            return ""
        if f.page in hit:
            hit = [f.page]  # repeated values on another page cannot justify the selected page's scope
        pages = {p:fx.scope_norm(text) for p,text in pages.items()}
        if f.page in hit and f.context and fx.scope_norm(f.context) in fx.scope_norm(pages.get(f.page, '')):
            return ""  # explicit verified heading/page outrank name-word heuristics (including script variants)
        # 参数名里能在材料某几页找到、却不在引用所在页的词（取最长的）：参数名常写成一整串（如 海外美洲新项目阶梯），逐段找
        name = fx.scope_norm(f.name)
        if f.source_cell and f.page:
            from bonus_agent.source_cells import ppt_cell
            try:
                _, labels = ppt_cell(self._file(f.file), f.page, f.source_cell)
                for label in labels:
                    term = fx.scope_norm(label)
                    if term and len(term) >= 2 and not fx.number(term):
                        name = name.replace(term, '|')
            except ValueError:
                pass  # the authoritative coordinate check reports this separately
        for w in sorted(self._GENERIC_WORDS, key=len, reverse=True):     # 先按通用词切开，只在剩下的段里找（不会切出“成比”这种半个词）
            name = name.replace(fx.scope_norm(w), "|")
        name = re.sub(r"[\d.%-]+", "|", name)
        cands = []
        for seg in [x for x in name.split("|") if len(x) >= 2]:
            for i in range(len(seg)):
                for j in range(min(len(seg), i + 8), i + 1, -1):
                    t = seg[i:j]
                    if t.isdigit() or self._generic_only(t) or any(t in c for c in cands):
                        continue
                    on = [p for p, txt in pages.items() if t in txt]
                    if on and len(on) <= max(1, len(pages) // 2) and not any(t in pages[p] for p in hit):
                        cands.append(t)
                        break
        for t in sorted(cands, key=len, reverse=True)[:1]:
            term = t
            elsewhere = sorted(p for p, txt in pages.items() if t in txt)
            if len(t) >= 2:
                return (f"参数名里的「{term}」不在引用原文所在的第 {'、'.join(map(str, hit))} 页，而在第 {'、'.join(map(str, elsewhere[:6]))} 页。"
                        "这一条可能抄错了页（不同区域、产品线的表很像）。回到写着「" + term + "」的那一页核对取值再登记；"
                        "先read_parameter_table(file)核对真实标题索引，再读正确page，用record_parameter_cells按坐标登记；"
                        "read_workspace(section=facts,file,page,query)可找已登记项，不能通过换名字或重复提交绕过。图片标题需另行核对")
        return ""

    def _corpus(self) -> dict[str, str]:
        """每个文件规范化后的全文，用来核对引用。"""
        key = (tuple(sorted(self._source_version.items())),
               json.dumps(self.transcripts, ensure_ascii=False, sort_keys=True), self._chat_text())
        cached = getattr(self, '_source_corpus_cache', None)
        if cached is not None and cached[0] == key:
            return cached[1]
        out = {f.name: fx.norm("".join(self._lines(f.name))) for f in self.inv.files}
        if self._chat_text():
            out[CHAT_SOURCE] = fx.norm("".join(self._lines(CHAT_SOURCE)))
        self._source_corpus_cache = (key, out)
        return out

    def _unit_proof_options(self, fact, corpus, quotes):
        contexts = [fact.context]
        if not fact.context and fact.page is not None and Path(fact.file).suffix.lower() == '.pptx':
            from bonus_agent.source_cells import ppt_page_index
            pages = ppt_page_index(self._file(fact.file))
            if 1 <= fact.page <= len(pages):
                contexts += [title for title in pages[fact.page - 1]['context']
                             if title and not self._generic_only(title)]
        found = []
        for context in dict.fromkeys(contexts):
            for source in quotes:
                candidate = fact.model_copy(update={'context': context, 'unit_basis': source})
                if fx.unit_basis_matches(candidate, corpus):
                    found.append({'context': context, 'unit_basis': source})
                    if len(found) >= 4:
                        return found
            if found and context == fact.context:
                break
        return found

    def _unit_evidence_quotes(self):
        from bonus_agent.stuck_question import UNIT_RELATED
        roles = (self.workflow.get('plan') or {}).get('files', {})
        files = [doc.name for doc in self.inv.docs]
        files.extend(f.name for f in self.data_files if roles.get(f.name) == 'rule')
        # Default-unit table rows are evidence only for their declared physical coordinates.
        scoped = {(b['file'], fx.norm(b['quote'])) for _, b in self._unit_defaults.values()}
        sources = [{'file': name, 'quote': line.strip()} for name in files for line in self._lines(name)
                   if 0 < len(line.strip()) <= fx.MAX_QUOTE and (name, fx.norm(line)) not in scoped]
        sources += [{'file': CHAT_SOURCE, 'quote': line.strip()} for line in self.said.splitlines()
                    if 0 < len(line.strip()) <= fx.MAX_QUOTE]
        sources += [{'file': CHAT_SOURCE, 'quote': str(q.answer)} for q in self.questions
                    if q.answer not in (None, '') and not q.withdrawn and not q.related.startswith(UNIT_RELATED)]
        return sources

    def _declared_cell_unit(self, fact, corpus):
        from bonus_agent.stuck_question import UNIT_RELATED, cell_unit_key

        if any(q.related.startswith(UNIT_RELATED) for q in self.questions):
            key = cell_unit_key(self, fact) if fact.source_cell else None
            for q in self.questions:
                if not q.related.startswith(UNIT_RELATED) or not q.answer or not q.evidence or len(q.options) < 2:
                    continue
                cited = fact.unit_basis or {}
                if q.related != key or q.withdrawn:
                    if cited.get('file') == CHAT_SOURCE and fx.norm(cited.get('quote', '')) == fx.norm(q.answer):
                        raise ValueError('parameter.unit：这条财务答复属于其他单元格或原表版本')
                    continue
                evidence = q.evidence[0]
                if (evidence.get('source_hash') != self._source_version.get(fact.file)
                        or evidence.get('raw_value') != fact.value):
                    continue
                if q.answer == q.options[1]:
                    return fact.model_copy(update={'unit': None, 'unit_basis': None})
                if q.answer == q.options[0]:
                    import hashlib
                    basis = {'file': CHAT_SOURCE, 'quote': q.answer,
                             'source_hash': hashlib.sha256(self._chat_text().encode()).hexdigest()}
                    verified = fact.model_copy(update={'unit': evidence['requested_unit'], 'unit_basis': basis})
                    if fx.unit_basis_matches(verified, corpus):
                        return verified
        if not self._unit_defaults:
            return fact
        from bonus_agent.source_cells import apply_cell_unit
        supplied = fact.unit_basis or {}
        declaration = any(b['file'] == supplied.get('file') and fx.norm(b['quote']) == fx.norm(supplied.get('quote', ''))
                          for _, b in self._unit_defaults.values()) if supplied else False
        if declaration:
            fact = fact.model_copy(update={'unit_basis': None})  # reselect by native labels
        if fact.file not in self._source_version or Path(fact.file).suffix.lower() != '.pptx':
            resolved = fact
        elif fact.page is None:
            # A missing coordinate on a declared table still needs to be identified,
            # even if the model also omitted the page. Never select a cell by value.
            for page in self._quote_pages(fact.quote, self._page_texts(fact.file)):
                apply_cell_unit(fact.model_copy(update={'page': page, 'source_cell': None}), self._file(fact.file),
                                self._unit_defaults, self._unit_pages, corpus)
            resolved = fact
        else:
            resolved = apply_cell_unit(fact, self._file(fact.file), self._unit_defaults, self._unit_pages, corpus)
        if declaration and (resolved.unit_basis or {}).get('quote') != supplied.get('quote'):
            raise ValueError('parameter.unit：所引默认单位声明不对应此单元格的表标题、行和列')
        return resolved

    def record_facts(self, facts: list[dict]) -> str:
        self._check_source_version()
        corpus, lines, added, dup = self._corpus(), [], 0, 0
        self._fact_rejections=lines
        unit_quotes = None
        for i, a in enumerate(facts, start=1):
            try:
                f = fx.Fact.model_validate({**a, "round": self.round}) if isinstance(a, dict) else None
            except ValidationError as e:
                lines.append(f"第 {i} 条格式不对：{str(e)[:200]}")
                continue
            if f is None:
                lines.append(f"第 {i} 条应为对象")
                continue
            previous = [g for g in self.facts if (g.name,g.file,fx.norm(g.quote),fx.norm(g.value)) ==
                        (f.name,f.file,fx.norm(f.quote),fx.norm(f.value))]
            for attr in ('component','unit','meaning','override'):
                values = {getattr(g,attr) for g in previous}
                if attr not in a and len(values) == 1:
                    setattr(f,attr,next(iter(values)))
            try:
                f = self._declared_cell_unit(f, corpus)
            except ValueError as exc:
                lines.append(f'第 {i} 条「{f.name}」未登记：{exc}')
                continue
            bad = fx.check_fact(f, corpus)
            if bad and bad.startswith('parameter.unit：quote'):
                if unit_quotes is None:
                    unit_quotes = self._unit_evidence_quotes()
                options = self._unit_proof_options(f, corpus, unit_quotes)
                if (len(options) == 1 and options[0]['context'] == f.context
                        and (not f.unit_basis or f.unit_basis.get('file') == f.file)):
                    f = f.model_copy(update=options[0])
                    bad = fx.check_fact(f, corpus)
                elif options:
                    bad += '。有原文可选。核对后补传对应 context 和 unit_basis：' + json.dumps(options, ensure_ascii=False)
            if bad:
                near = fx.nearest(f, self._lines(f.file)) if f.file in corpus and "找不到" in bad else ""
                lines.append(f"第 {i} 条「{f.name}」未登记：{bad}" + (f"。原文里最接近的一句：{near}（照这句改 quote，不必重读文件）"
                                                                      if near else ""))
                continue
            from bonus_agent.source_cells import ppt_cell, scalar_tokens
            if f.source_cell:
                try:
                    selected, labels = ppt_cell(self._file(f.file), f.page, f.source_cell)
                    if fx.norm(selected) not in fx.norm(f.quote):
                        raise ValueError(f'source.cell：source_cell 指的格是「{selected}」，不在 quote 里；quote 要包含这一格（照抄这一行），或者改 source_cell 指到 quote 里的那一格' + self._cell_hint(f))
                    # The raw number must belong to this cell; a typed unit may be in its
                    # verified row/column heading rather than repeated inside the cell.
                    if fx.check_fact(
                        f.model_copy(update={'quote': selected, 'unit': None}), {f.file: fx.norm(selected)}
                    ):
                        raise ValueError(f'source.cell：source_cell 指的格是「{selected}」（{" / ".join(labels)}），value「{f.value}」不在这一格里；不能从其他区域或新老项目列取值' + self._cell_hint(f))
                    native='\n'.join([*labels,selected])
                    if (f.unit and fx.check_fact(f.model_copy(update={'quote': native}), {f.file: fx.norm(native)})
                            and not fx.unit_basis_matches(f, corpus)):
                        raise ValueError(f'source.cell：这一格「{selected}」和它的行列标题（{" / ".join(labels)}）里都没有单位「{f.unit}」。'
                                         '须引用同一参数或已核对适用标题的单位依据')
                    f.meaning = ' | '.join([*labels, selected])
                except (ValueError, ArithmeticError) as exc:
                    lines.append(f'第 {i} 条「{f.name}」未登记：{exc}')
                    continue
            elif Path(f.file).suffix.lower() == '.pptx' and f.component == 'literal' and len(scalar_tokens(f.quote)) > 1 and '|' in f.quote:
                spots = self._cells_with(f) if f.page else []
                lines.append(f'第 {i} 条「{f.name}」未登记：source.cell：引用的表格行里有多个数值，要用 source_cell 指明取哪一格'
                             + (f"。按 quote 和 value 找到的格：{'；'.join(spots[:4])}，选对的那一格写进 source_cell（新老项目、"
                                "不同区域在不同列，别选错列）" if spots else "，写 {table, row, column}（同一格多行再加 line）")
                             + '；也可以直接用 record_parameter_cells 按坐标登记')
                continue
            wrong = self._wrong_page(f)
            if wrong:
                self._page_warned.add((f.name, fx.norm(f.quote)))
                lines.append(f"第 {i} 条「{f.name}」未登记：{wrong}")
                continue
            import hashlib
            f.source_hash = hashlib.sha256(self._file(f.file).read_bytes()).hexdigest() if f.file != CHAT_SOURCE else hashlib.sha256(self._chat_text().encode()).hexdigest()
            if f.page is not None and f.page not in self._quote_pages(f.quote, self._page_texts(f.file)):
                lines.append(f"第 {i} 条「{f.name}」未登记：引用不在指定页 {f.page}")
                continue
            if f.page is None:
                hits = self._quote_pages(f.quote, self._page_texts(f.file))
                if f.context:
                    hits = [p for p in hits if fx.scope_norm(f.context) in fx.scope_norm(self._page_texts(f.file)[p])]
                if len(hits) == 1:
                    f.page = hits[0]
            if f.context:
                body = self._page_texts(f.file).get(f.page, corpus.get(f.file,''))
                if fx.scope_norm(f.context) not in fx.scope_norm(body):
                    lines.append(f'第 {i} 条未登记：context 不在指定原文页；核对适用标题与页码')
                    continue
            # 同名、同一单元格、同值、同原文版本的参数已经有了：引文写成单元格还是整行只是写法不同，不再登记第二条。
            # 否则重读后换一种引文重录，台账里每个单元格出现两次（实测 144 条里多出 16 条），后续每次通读都更长
            cell = lambda g: tuple(int((g.source_cell or {}).get(k, 1)) for k in ('table', 'row', 'column', 'line'))
            located = [g for g in self.facts if f.source_cell and g.source_cell and g.name == f.name
                       and g.file == f.file and g.page == f.page and cell(g) == cell(f)
                       and fx.norm(g.value) == fx.norm(f.value)]
            def same_unit(g):
                return g.unit == f.unit and all((g.unit_basis or {}).get(k) == v
                                                for k, v in (f.unit_basis or {}).items())
            if any(same_unit(g) and fx.same_value(g) == fx.same_value(f) and g.source_hash == f.source_hash
                   and not fx.check_fact(g, corpus) for g in located):
                dup += 1
                continue
            same = [g for g in self.facts if g in located or
                    (g.name,g.file,fx.norm(g.quote)) == (f.name,f.file,fx.norm(f.quote))]
            if same and all((fx.same_value(g),g.override,fx.norm(g.meaning),g.source_hash) ==
                            (fx.same_value(f),f.override,fx.norm(f.meaning),f.source_hash)
                            and same_unit(g) and not fx.check_fact(g,corpus)
                            and all(attr not in a or getattr(g,attr)==getattr(f,attr) for attr in ('component','unit','page','context'))
                            for g in same):
                dup += 1
                continue
            if same and any(g.source_hash == f.source_hash and fx.same_value(g) != fx.same_value(f)
                            and fx.norm(g.value) != fx.norm(f.value) and not fx.check_fact(g, corpus) for g in same):
                lines.append(f'第 {i} 条未登记：同名参数在同一引用里有多个不同值；逐项改名登记，更正旧登记先 remove_facts。')
                continue
            if same:
                # Re-reading changed evidence/types replaces the old proof, never silently retains its bindings.
                self.facts = [g for g in self.facts if g not in same]
            self.facts.append(f)
            added += 1
            if f.source_cell and f.unit_basis and self.questions:
                from bonus_agent.stuck_question import cell_unit_key
                for q in self.questions:
                    if not q.answer and not q.withdrawn and q.related == cell_unit_key(self, f):
                        q.withdrawn = '已从本轮材料核实这个单元格的单位'
        if self._unit_rejections is not None and any('parameter.unit：quote须有明确单位表头' in x for x in lines):
            self._unit_rejections.append((facts, '\n'.join(lines)))
        if not added:       # 一条也没登记上：作为失败返回，避免模型以为成功、反复提交同样的内容
            raise ToolError("没有登记任何新参数。" + (f"{dup} 条之前已登记过，不要重复登记。" if dup else "") + "\n".join(lines)
                            + f"\n下一步（程序判断）：{self.next_hint()}")
        new = fx.detect(self.facts, self.conflicts, self.questions, self.round)
        out = [f"已登记 {added} 条（台账共 {len(self.facts)} 条）。" + (f"另有 {dup} 条之前已登记过，已跳过。" if dup else "")] + lines
        for n in fx.multi_valued(self.facts):
            out.append(f"注意：「{n}」登记了几个不同的取值。如果是阶梯的几档、几个区域的系数这类一组参数，请用 remove_facts 删掉它，"
                       "每档（每项）用不同的名字重新登记（如 …-第1档）；如果同一参数在材料里前后写法矛盾，用 ask_question 问财务")
        for n in fx.mixed_names(self.facts):
            out.append(f"注意：「{n}」下既有数值又有文字说明，像是两个不同的参数（如权重 10% 和归一化公式），"
                       "请换成两个名字分别登记（如 …-权重、…-公式）；同一参数的不同写法才用同一个名字")
        if new:
            out.append("程序发现取值冲突，已自动向财务提问（阻断，不要自行取舍，相关规则先按待定处理）：")
            out += [f"- {q.id} {q.text}" for q in new]
        return "\n".join(out)

    def _binding_scopes(self) -> dict:
        """Read-only evidence view of rules and executable mapping parameters.

        Mapping remains workspace-owned, never persisted in a rule draft. Only
        executable filters and declared share defaults are exposed; arbitrary metadata cannot
        satisfy a parameter. Missing/deleted datasets deliberately leave dangling
        targets visible to validation instead of erasing their evidence.
        """
        import copy

        filters = {}
        for name, mapping in self.mapping.items():
            if name not in self.datasets:
                continue
            valid = {}
            for column, value in mapping.filter.items():
                if isinstance(value, dict) and set(value) != {'not'}:
                    continue
                valid[column] = copy.deepcopy(value)
            filters[name] = {'filter': valid}
            spec = mapping.unpivot or {}
            if 'default_share' in spec and any(column == spec.get('share') and field in self.datasets[name].fields
                                               for field, column in mapping.columns.items()):
                from bonus_core.data.table_detect import normalize_unpivot_default_share
                try:
                    default = normalize_unpivot_default_share(spec['default_share'], share=spec.get('share'),
                                                             remainder=spec.get('remainder') or '')
                except ValueError:
                    pass  # an invalid/non-executable setting cannot prove a parameter
                else:
                    filters[name]['unpivot'] = {'default_share': str(default)}
        scopes = {s: self._merged(s) for s in self.schemes}
        if SHARED in self.drafts:
            scopes[SHARED] = self.drafts[SHARED]
        return {s: {**draft, 'mapping': copy.deepcopy(filters)} for s, draft in scopes.items()}

    def bind_facts(self, bindings: list[dict]) -> str:
        """Bind a material parameter to exact DSL positions without changing its value."""
        self._check_source_version()
        updates = []
        scopes = self._binding_scopes()
        unit_chat = None
        for spec in bindings:
            found = [f for f in self.facts if f.name == spec.get("name")]
            if not found or not spec.get("targets"):
                raise ToolError("bind_facts 需要已登记的 name 和非空 targets，如 tables.rate.steps.0.1")
            has, chosen = fx.chosen(spec['name'], self.conflicts, self.questions, self.facts)
            if has:
                if chosen is None:
                    raise ToolError(f"parameter.conflict：参数「{spec['name']}」原文里有不同的取值，还没确认用哪个" + self._conflict_wait(spec['name']) + "；确认前不能通过绑定选一个，先做不用它的部分")
                found = [f for f in found if fx.same_value(f) == chosen]
                if not found:
                    raise ToolError(f"parameter.conflict：参数「{spec['name']}」确认的取值 {chosen} 在现在的台账里找不到原文（材料可能换过）；read_workspace(section='facts') 核对后重新登记这个取值的原文")
            for f in found:
                import hashlib
                current_hash = (hashlib.sha256(self._file(f.file).read_bytes()).hexdigest() if f.file != CHAT_SOURCE else
                                hashlib.sha256(self._chat_text().encode()).hexdigest())
                if not f.source_hash or f.source_hash != current_hash:
                    raise ToolError(f'parameter.source_version：{f.name} 的原文版本已变化；先 record_facts 重新核对登记，旧绑定未生效')
                page = spec.get("page", f.page)
                pages = self._page_texts(f.file)
                hits = self._quote_pages(f.quote, pages)
                if pages and (page is None or page not in hits):
                    raise ToolError(f"{f.name} 必须指定包含引用的 page，可选 {hits}")
                context = str(spec.get("context", f.context))
                body = pages.get(page, self._corpus().get(f.file, ""))
                if context and fx.scope_norm(context) not in fx.scope_norm(body):
                    raise ToolError(f"{f.name} 的适用条件 context 不在指定原文位置")
                candidate = fx.binding_candidate(f, list(spec["targets"]), spec.get("component"), spec.get("unit"), spec.get('unit_basis'))
                candidate.page, candidate.context = page, context
                try:
                    candidate = self._declared_cell_unit(candidate, self._corpus())
                except ValueError as exc:
                    raise ToolError(str(exc)) from None
                if candidate.unit_basis:
                    basis = dict(candidate.unit_basis)
                    if basis.get('file') == CHAT_SOURCE:
                        if unit_chat is None:
                            unit_chat = self._unit_chat_sources()
                        quote = fx.norm(str(basis.get('quote') or ''))
                        text = next((text for text in unit_chat if quote in fx.norm(text)), unit_chat[-1])
                        body = text.encode()
                    else:
                        body = self._file(basis.get('file', '')).read_bytes()
                    basis['source_hash'] = hashlib.sha256(body).hexdigest()
                    candidate.unit_basis = basis
                error = fx.check_fact(candidate, self._corpus())
                errors = fx.binding_errors([candidate], scopes)
                if error or errors:
                    raise ToolError("parameter.binding：本批绑定未生效。" + str(error or '；'.join(errors))
                                    + "。按上述具体诊断修正类型、单位、component或绑定位置；不要重复试算。")
                updates.append((f, candidate))
        changed = 0
        for f, candidate in updates:
            targets, page, context = candidate.targets, candidate.page, candidate.context
            if f.model_dump() != candidate.model_dump():
                changed += 1
            f.targets, f.page, f.context = targets, page, context
            f.component, f.unit = candidate.component, candidate.unit
            f.unit_basis = candidate.unit_basis
            # Compile evidence into the target table; the model never has to copy its rate again.
            for target in targets:
                qualifier, path = fx.split_target(target)
                for scope, draft in self.drafts.items():
                    if qualifier is not None and qualifier != scope:
                        continue
                    for name, table in (draft.get("tables") or {}).items():
                        try:
                            owner = {"tables": {name: table}}
                            fx.target_value(owner, path)
                        except (KeyError, IndexError, TypeError, ValueError):
                            continue
                        source = {"doc": f.file, "page": page, "quote": f.quote}
                        if source not in table.setdefault("sources", []):
                            table["sources"].append(source)
                            changed += 1
        # Evidence metadata cannot change computed money. Do not invalidate an existing trial.
        return (f"已校验绑定 {len(updates)} 条参数，类型、数值、目标均一致；更新 {changed} 处。"
                if changed else "no-op：绑定已一致，已复验类型、数值、目标、出处；没有状态变化，无需重新试算。")

    def validate_parameters(self, repair: bool = True) -> dict:
        """Repair declared, grounded evidence without changing calculation formulas."""
        self._check_source_version()
        repaired, errors = [], []
        if repair:
            scopes = self._binding_scopes()
            repaired += fx.prune_orphan_targets(self.facts, scopes)
            for f in self.facts:
                if f.targets and fx.numeric(f) is None and fx.interval(f.value) is not None:
                    try:
                        self.bind_facts([{"name": f.name, "targets": f.targets, "page": f.page, "context": f.context}])
                        repaired.append(f.name)
                    except ToolError as e:
                        errors.append(str(e))
            from bonus_agent.parameter_repair import declared_parameter_repairs
            for spec in declared_parameter_repairs(self):
                try:
                    self.bind_facts([spec])
                except ToolError:
                    continue  # The normal report retains any unsupported binding.
                repaired.append(spec['name'])
        gaps = self._binding_gaps()
        return {"status": "FAIL" if gaps or errors else "PASS", "repaired": repaired, "gaps": gaps,
                "errors": errors, "next": "修正所列参数类型、单位或目标；证据问题不需要重跑金额" if gaps or errors else "参数检查通过；继续其他未完成检查"}

    _CELL_REF = re.compile(r"R(\d+)C(\d+)(?:L(\d+))?", re.I)

    def _cell_ref(self, ref, cells_from: dict):
        """compile_table 里的 R行C列[L行号] → 该单元格已登记参数的名字（模型不必为了找名字通读台账）。不是坐标写法的原样返回。"""
        m = self._CELL_REF.fullmatch(str(ref or "").strip())
        if not m:
            return ref
        file, page, table = cells_from["file"], cells_from["page"], cells_from["table"]
        want = (table, int(m[1]), int(m[2]), int(m[3] or 1))
        names = sorted({f.name for f in self.facts if f.file == file and f.page == page and f.source_cell
                        and (f.source_cell.get("table"), f.source_cell.get("row"), f.source_cell.get("column"),
                             f.source_cell.get("line", 1)) == want})
        where = f"《{file}》第 {page} 页表 {table} 的 {str(ref).strip().upper()}"
        if not names:
            raise ToolError(f"parameter.ref：{where} 还没有登记。先 record_parameter_cells(file, page, table, applies_to, "
                            f"cells=[{{row: {want[1]}, column: {want[2]}" + (f", line: {want[3]}" if m[3] else "")
                            + "}])，再编译；本次未保存")
        if len(names) > 1:
            # 同一格先后用 record_parameter_cells 和 record_facts 登记过（实测常见）：取值相同就是同一个参数，直接用
            vals = {fx.numeric(fx.binding_candidate(f, ["tables/x/steps/1/0"])) for f in self.facts if f.name in names}
            if len(vals) == 1 and None not in vals:
                return names[0]
            raise ToolError(f"parameter.ref：{where} 登记了多个取值不同的参数（{'、'.join(names[:4])}），"
                            "直接写其中一个参数名；不该存在的那条用 remove_facts 删掉")
        return names[0]

    # 档位格是上限写法（“<25%”“200万以下”）：它是这一档的上限，不是下界
    _UPPER_BAND = re.compile(r"^\s*[<＜≤≦]|以下|以内|低于|不足|未满|不超过|不到")

    def _band_cells(self, cells_from: dict) -> list:
        """cells_from 那张表里登记过的档位格（第 1 行或第 1 列的格）：[(坐标, 原文, 投影后的下界, 是否上限写法)]。"""
        out = []
        for f in self.facts:
            sc = f.source_cell or {}
            if f.file != cells_from["file"] or f.page != cells_from["page"] or sc.get("table") != cells_from["table"]:
                continue
            if sc.get("row") != 1 and sc.get("column") != 1:
                continue
            text = (f.quote or "").splitlines()[-1] if f.quote else str(f.value)
            lower = fx.numeric(fx.binding_candidate(f, ["tables/x/steps/1/0"]))
            out.append((f"R{sc.get('row')}C{sc.get('column')}" + (f"L{sc['line']}" if sc.get("line", 1) != 1 else ""),
                        text, lower, bool(self._UPPER_BAND.search(text)), f.name))
        return sorted(out, key=lambda x: (x[0].split("C")[0], len(x[0]), x[0]))

    def _band_hint(self, cells_from: dict) -> str:
        cells = self._band_cells(cells_from)
        if not cells:
            return ""
        return ("这张表登记过的档位格：" + "；".join(
            f"{c}「{t}」" + ("是上限写法，不能当 lower" if up else f"→ 下界 {low}")
            for c, t, low, up, _ in cells[:8]) + "。档位是“<A、A–B、…、X以上”时：第 1 档 lower 写 0，第 2 档写「A–B」那一格，依次类推")

    def _cells_with(self, f) -> list[str]:
        """PPT 表格里内容是 value、且所在行出现在 quote 里的格，写成可直接复制的 source_cell。"""
        from bonus_agent.source_cells import read_ppt_tables
        try:
            tables = read_ppt_tables(self._file(f.file), f.page)
        except Exception:  # noqa: BLE001 - 只是给建议，读不到就不给
            return []
        want, quote, out = fx.norm(f.value), fx.norm(f.quote), []
        for t in tables:
            for r in t["rows"]:
                if not all(fx.norm(" ".join(c["lines"])) in quote for c in r["cells"][:1]):
                    continue
                for c in r["cells"]:
                    for n, text in enumerate([x for x in c["lines"] if x.strip()], 1):
                        if want and want in fx.norm(text):
                            line = f', "line": {n}' if len([x for x in c["lines"] if x.strip()]) > 1 else ""
                            out.append(f'{{"table": {t["table"]}, "row": {r["row"]}, "column": {c["column"]}{line}}}（{text.strip()}）')
        return out

    def _cell_hint(self, f) -> str:
        spots = self._cells_with(f) if f.page else []
        return f"。按 quote 和 value 找到的格：{'；'.join(spots[:4])}" if spots else ""

    def _conflict_wait(self, ref: str) -> str:
        """参数冲突在等哪个问题的答复；没有对应问题时说明要先提问。"""
        ids = [q.id for q in self.questions if not q.answer and not getattr(q, 'withdrawn', False)
               and ref in (q.text + " " + " ".join(getattr(q, 'related', None) or []))]
        return f"（等财务答复 {'、'.join(ids)}）" if ids else "（还没问财务：用 ask_question 列出各处原文和取值请财务定）"

    def _ref_problem(self, ref: str) -> str:
        """compile_table 引用的参数为什么用不了：说清是哪一种，以及怎么改。"""
        originals = [f for f in self.facts if f.name == ref]
        if not originals:
            import difflib
            near = difflib.get_close_matches(ref, sorted({f.name for f in self.facts}), n=4, cutoff=0.4)
            return (f"参数「{ref}」没有登记。" + (f"名字相近的已登记参数：{'、'.join(near)}。" if near else "")
                    + "名字要和登记时完全一致；有 cells_from 时也可以直接写单元格坐标（如 R4C1）；还没登记就先登记原文")
        values = sorted({f.value for f in originals})
        if len(values) > 1:
            return (f"参数「{ref}」登记了不同的取值（{'、'.join(values[:4])}），冲突还没确认"
                    + self._conflict_wait(ref) + "。确认前先做不用它的部分")
        f = originals[-1]
        if f.component != "literal" and fx.interval(f.value) is None:
            return f"参数「{ref}」的取值「{f.value}」不是区间，却标成了区间的{f.component}；单个数不要写 component"
        return (f"参数「{ref}」的取值「{f.value}」不是数值，不能编进表里。如果它是档位文字（如“5000万以上”），"
                f"重新登记，value 只写数「{(re.search(r'[0-9.]+[%‰万亿元]*', f.value) or [''])[0] or '…'}」；"
                "如果原文就是文字口径，就不能放进阶梯或查找表")

    def compile_coefficient_table(self, name: str, rows: list[dict], cells_from: dict,
                                  applies_to: str, scheme: str | None = None) -> dict:
        from bonus_agent.coefficient import compile_coefficients
        try:
            return compile_coefficients(self, name, rows, cells_from, applies_to, scheme)
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise ToolError(str(exc)) from None

    def compile_table(self, name: str, rows: list[dict], scheme: str | None = None,
                      kind: str | None = None, mode: str | None = None, applies_when: str | None = None,
                      lower_inclusive: bool | None = None, below_first: str | None = None, cells_from: dict | None = None,
                      algorithm_basis: dict | None = None) -> str:
        """Compile table cells from registered facts instead of retyping business numbers."""
        import copy
        owner = self._scheme(scheme, for_write=True)
        existing = self._merged(owner).get('tables', {}).get(name, {})
        kind = kind if kind is not None else existing.get('kind', 'tier')
        if kind not in ("tier", "lookup") or not rows:
            raise ToolError("compile_table 需要非空 rows，kind 为 tier 或 lookup")
        prior = existing if existing.get('kind') == kind else {}
        if algorithm_basis:
            from bonus_agent.semantics import mode_basis
            try:
                expected = mode_basis(self, algorithm_basis)
            except ToolError as exc:
                if str(exc).startswith('algorithm.source') and mode in (None, 'whole') and cells_from:
                    from bonus_agent.coefficient import suggestion
                    hint = suggestion(self, name, rows, cells_from, self._scheme(scheme, for_write=True))
                    raise ToolError(str(exc) + hint) from None
                raise
            if mode is not None and mode != expected:
                raise ToolError(f'algorithm.mode：所选{mode}与引用原文要求{expected}不一致；本次未保存。按原文重编')
            mode = expected
        mode = mode if mode is not None else prior.get('mode', 'whole')
        guard = applies_when if applies_when is not None else prior.get('applies_when', '')
        if guard:
            try:
                parse(guard)
            except ExprError as exc:
                raise ToolError(f'parameter.applicability：参数表「{name}」的适用条件不是有效公式。{exc}。'
                                '原表范围用来源记录说明，适用条件须使用实际字段和取值；本次未保存') from None
        escape = lambda s: str(s).replace('~', '~0').replace('/', '~1')
        bindings, sources = [], copy.deepcopy(prior.get('sources', []))
        if cells_from is not None:
            if not isinstance(cells_from, dict) or {"file", "page", "table"} - set(cells_from):
                raise ToolError("parameter.ref：cells_from 要写 {file, page, table}")
            if kind == 'tier' and mode == 'excess' and algorithm_basis:
                from bonus_agent.coefficient import amount_tier_origin

                rows = amount_tier_origin(self, rows, cells_from)
            rows = [{k: (self._cell_ref(v, cells_from) if k in ("value", "lower") else v) for k, v in row.items()}
                    for row in rows]
        from bonus_agent.construction import guard_table_target
        guard_table_target(self, owner, name, (row['value'] for row in rows))

        def take(ref, path):
            originals = [f for f in self.facts if f.name == ref]
            fs = [fx.binding_candidate(f, [path]) for f in originals]
            has, pick = fx.chosen(ref, self.conflicts, self.questions, self.facts)
            fs = [f for f in fs if fx.numeric(f) is not None and (not has or format(fx.numeric(f).normalize(), 'f') == pick)]
            if not fs or len({fx.numeric(f) for f in fs}) != 1:
                raise ToolError(self._ref_problem(ref) + "；本次未保存")
            f = fs[-1]
            if self._page_texts(f.file) and f.page is None:
                raise ToolError(f"参数「{ref}」需先用 record_facts 补齐原文 page/context，再 compile_table；表未创建时不使用 bind_facts")
            bindings.append((next(o for o in originals if o.file == f.file and o.quote == f.quote), f,
                             self._scheme(scheme, for_write=True) + '::' + path))
            source = {"doc": f.file, "page": f.page, "quote": f.quote}
            if source not in sources:
                sources.append(source)
            return str(fx.numeric(f))

        # Rebuilding row values must not reset an existing table's independently
        # confirmed policy. Explicit False/empty arguments still override it.
        table = {k: copy.deepcopy(v) for k, v in prior.items() if k not in ('steps', 'mapping', 'sources')}
        table.update(kind=kind, applies_when=guard)
        prefix = '/tables/' + escape(name)
        if kind == "tier":
            table.update(mode=mode,
                         lower_inclusive=lower_inclusive if lower_inclusive is not None else prior.get('lower_inclusive', True),
                         below_first=below_first if below_first is not None else prior.get('below_first', 'zero'), steps=[])
            for i, row in enumerate(rows):
                ref = row.get("lower")
                if (cells_from and ref and not any(f.name == ref for f in self.facts)
                        and re.fullmatch(r'[+-]?\d+(?:\.\d+)?%?', str(ref)) and not (i == 0 and str(ref) in {"0", "0.0"})):
                    # 模型常直接写数（0.25）：这张表的档位格里恰好有一格的下界就是这个数，就用那一格（数仍来自原文）
                    want = fx.number(str(ref))
                    if want is None:
                        try:
                            want = Decimal(str(ref))
                        except InvalidOperation:
                            want = None
                    hits = [c for c in self._band_cells(cells_from) if not c[3] and c[2] == want]
                    if len(hits) == 1:
                        ref = hits[0][4]
                if cells_from and ref:
                    band = next((c for c in self._band_cells(cells_from) if c[4] == ref), None)
                    if band and band[3]:
                        raise ToolError(f"parameter.ref：第 {i + 1} 档的 lower 用了 {band[0]}「{band[1]}」，这是上限写法"
                                        f"（“<A”“A以下”指 A 以内都在这一档），不是这一档的下界。{self._band_hint(cells_from)}；本次未保存")
                if ref and not any(f.name == ref for f in self.facts) and re.fullmatch(r'[+-]?\d+(?:\.\d+)?%?', str(ref)):
                    if i == 0 and str(ref) in {"0", "0.0"}:
                        ref = None  # the documented implicit structural origin, never a business threshold
                    else:
                        raise ToolError(f'parameter.ref：第 {i + 1} 档的 lower={ref!r} 是数字，不是参数名。'
                                        + ('有 cells_from 时，lower 直接写这一档档位所在单元格的坐标（如 R4C1）：'
                                           '档位格是“200-1000万”这样的区间时自动取下界，“5000万以上”取 5000万，'
                                           '格子没登记会提示先登记哪一格。' + self._band_hint(cells_from) + '。' if cells_from else
                                           'lower 写登记过的参数名（区间参数如“200-1000万”自动取下界），首档 0 可省略。'
                                           '边界还没登记就先登记原文。')
                                        + '本次未保存')
                lower = take(ref, f'{prefix}/steps/{i}/0') if ref else "0"
                if i and not row.get("lower"):
                    raise ToolError(f"第 {i + 1} 档没写 lower：只有第 1 档可以省略（从 0 起），其余每档都要写下界" + ("（写这一档档位格的坐标，如 R4C1）" if cells_from else "（写登记过的参数名）") + "；本次未保存")
                table["steps"].append([lower, take(row["value"], f'{prefix}/steps/{i}/1')])
            if any(Decimal(a[0]) >= Decimal(b[0]) for a, b in zip(table['steps'], table['steps'][1:])):
                raise ToolError('parameter.order：档位下界必须严格递增，本次未保存表或绑定；核对档位列与比例列，'
                                '不要把新项目比例当下界、老项目比例当取值。按原文档位从小到大列出rows')
            if prior.get('step_inclusive'):
                old_lowers = [Decimal(str(row[0])) for row in prior.get('steps', [])]
                new_lowers = [Decimal(str(row[0])) for row in table['steps']]
                if (old_lowers != new_lowers or lower_inclusive is not None and
                        any(value != lower_inclusive for value in prior['step_inclusive'])):
                    raise ToolError('algorithm.boundary：既有step_inclusive逐档边界不能套用到变更后的档位或全局边界；'
                                    '本次未保存。按原文重建逐档边界；指标系数表使用compile_coefficient_table，'
                                    '金额表用set_rules同时明确steps和step_inclusive，不能静默清空边界政策')
        else:
            table["mapping"] = {}
            for row in rows:
                key = str(row["key"])
                if key in table["mapping"]:
                    raise ToolError(f"查找键重复：{key}")
                table["mapping"][key] = take(row["value"], prefix+'/mapping/'+escape(key))
        table["sources"] = sources
        if algorithm_basis:
            basis_source = {'doc':algorithm_basis['file'], 'quote':algorithm_basis['quote'], 'page':algorithm_basis.get('page')}
            if basis_source not in table['sources']:
                table['sources'].append(basis_source)
        out = self.set_rules(scheme=scheme, tables={name: table})
        # 重编同一张表时，上一版自动建的绑定要先去掉：实测首档先写了 R1C2（“<25%”）后改成 0，
        # R1C2 仍绑在 steps/0/0 上，编译公式一直报“与原文 25% 不一致”
        mine = self._scheme(scheme, for_write=True) + '::' + prefix + '/'
        for f in self.facts:
            f.targets = [t for t in f.targets if not t.startswith((mine + 'steps/', mine + 'mapping/'))]
        for f, candidate, path in bindings:
            f.component, f.unit = candidate.component, candidate.unit
            if path not in f.targets:
                f.targets.append(path)
        if self.staged:
            from bonus_agent.construction import TaskBoard
            board = TaskBoard(self)
            tasks = [task for task, spec in board.state['tasks'].items()
                     if spec['scheme'] == owner and spec['target'] == prefix]
            if len(tasks) == 1:
                checked = board.check(tasks[0], include_next=False, link_clauses=False)
                out += f"\n参数表任务 {tasks[0]} 局部检查 {checked['status']}。"
                if checked['issues']:
                    self.last_blocking = list(dict.fromkeys([*(self.last_blocking or []), *checked['issues']]))
                    out += ' ' + '。'.join(checked['issues'][:3])
        return out + "\n参数表由原文参数直接编译，已自动建立单元格绑定。"

    def _binding_gaps(self) -> list[str]:
        import hashlib
        gaps = list(getattr(self, '_phase_binding_gaps', []))
        hashes = {}
        unit_hashes = {}
        ignored = {i.get("ref") for i in self.ignored if i.get("rules") == self._rules_print()}
        used = [f for f in self.facts if f.targets]
        for f in used:
            if self._unit_defaults:
                try:
                    required = self._declared_cell_unit(f, self._corpus())
                except ValueError as exc:
                    gaps.append(f'{f.name}：{exc}')
                    continue
                if required.unit != f.unit or required.unit_basis != f.unit_basis:
                    gaps.append(f'{f.name}：parameter.unit，现有登记与本期单位依据不一致，须重新登记并复核绑定')
            if f.file not in hashes:
                hashes[f.file] = hashlib.sha256(self._file(f.file).read_bytes()).hexdigest() if f.file != CHAT_SOURCE else hashlib.sha256(self._chat_text().encode()).hexdigest()
            current = hashes[f.file]
            if not f.source_hash or f.source_hash != current:
                gaps.append(f"{f.name}：原文版本变化或缺少指纹，需要重新登记")
            if f.unit_basis:
                basis = f.unit_basis
                source = basis.get('file', '')
                if source not in unit_hashes:
                    bodies = (text.encode() for text in self._unit_chat_sources()) if source == CHAT_SOURCE else (
                        self._file(source).read_bytes(),)
                    unit_hashes[source] = {hashlib.sha256(body).hexdigest() for body in bodies}
                if basis.get('source_hash') not in unit_hashes[source] or fx.check_fact(f, self._corpus()):
                    gaps.append(f'{f.name}：parameter.unit，单位确认来源已变化或无效，须重新bind_facts核对unit_basis')
        # Numeric parameters read directly from data tables retain their data-source binding.
        read = set().union(*(self.read_nums.get(s, set()) for s in self.schemes))
        active = []
        for f in self.facts:
            v = fx.numeric(f)
            if v is None or (f.file, format(v.normalize(), 'f')) in read:
                if v is None and f.targets:
                    if fx.interval(f.value) is not None or f.unit:
                        gaps.append(f"{f.name}：parameter.type，原值 {f.value} 不能作为绑定数值；用 validate_parameters 局部修复或明确 component/unit")
                    else:
                        active.append(f)
                continue
            if not f.targets and f.name in ignored:
                continue
            error = fx.check_fact(f, self._corpus())
            if error:
                gaps.append(f'{f.name}：parameter.source_literal，旧登记不符合当前原文校验：{error}；'
                            '用record_facts按同名同出处重新登记正确原文值，旧的无效证明和绑定会被替换，不能直接沿用')
                continue
            has, chosen = fx.chosen(f.name, self.conflicts, self.questions, self.facts)
            if has and chosen != format(v.normalize(), 'f'):
                continue
            active.append(f)
        scopes = self._binding_scopes()
        from bonus_agent.parameter_repair import covered_range_labels
        supporting = {row[:3] for row in covered_range_labels(self, active, scopes)}
        active = [f for f in active if (f.name, f.file, f.quote) not in supporting]
        gaps += fx.binding_errors(active, scopes)
        from bonus_agent.source_diagnostics import explicit_sources, source_reference_error, report_source_issue
        corpus = self._corpus()
        for scheme in self.schemes:
            draft = self._merged(scheme)
            rs = self._ruleset(scheme)
            for name, variable in rs.variables.items():
                if variable.ratio_default and not variable.sources:
                    gaps.append(f"variables.{name} 的 ratio_default 缺少明确原文依据")
            for path, source in explicit_sources(rs.model_dump(mode='json', exclude={'report'})):
                if bad := source_reference_error(self, source, corpus):
                    location = '/' + '/'.join(str(p).replace('~', '~0').replace('/', '~1') for p in path)
                    gaps.append(f"source.quote：{scheme}::{location}：{bad}")
            for path, value in fx.unbound_table_cells(draft.get("tables") or {}, active, scheme):
                gaps.append(f"方案「{scheme}」{path}={value} 缺少精确参数绑定")
            report = rs.report
            if report:
                if self.report_required and len(report.totals) > 1 and not report.balances:
                    gaps.append(f"方案「{scheme}」有多项汇总但未声明 report.balances 对账关系")
                if (self.report_required and report.people and report.totals and
                        self._ruleset(scheme).pool.scope != "global" and not report.distributions):
                    gaps.append(f"方案「{scheme}」缺少 report.distributions：在奖金池层用原文应分配总额，对账分配池与已列示 pending；不能只对账总额=正常+暂扣")
                for section in ('balances', 'pending', 'distributions', 'details', 'totals'):
                    for index, item in enumerate(getattr(report, section)):
                        if not item.sources and section != 'totals':
                            gaps.append(report_source_issue(self, scheme, section, index, item,
                                                            'source.required', '缺少原文依据'))
                        for source_index, source in enumerate(item.sources):
                            bad = source_reference_error(self, source.model_dump(mode='json'), corpus)
                            if bad:
                                gaps.append(report_source_issue(self, scheme, section, index, item,
                                                                'source.quote', bad, source_index=source_index))
        return gaps

    # ---- 条款清单 ----
    def record_clauses(self, clauses: list[dict]) -> str:
        corpus, lines, added = self._corpus(), [], []
        for i, a in enumerate(clauses or [], start=1):
            if not isinstance(a, dict) or not str(a.get("point", "")).strip():
                lines.append(f"第 {i} 条要写 point（要点）、file、quote")
                continue
            file, quote, point = str(a.get("file", "")), str(a.get("quote", "")), str(a["point"]).strip()
            bad = cl.check_quote(file, quote, corpus)
            if bad:
                lines.append(f"第 {i} 条未登记：{bad}")
                continue
            if any(c.file == file and fx.norm(c.quote) == fx.norm(quote) and c.point == point for c in self.clauses):
                lines.append(f"第 {i} 条之前已登记过")
                continue
            c = cl.Clause(id=cl.next_id(self.clauses), point=point[:cl.MAX_POINT], file=file, quote=quote, round=self.round)
            self.clauses.append(c)
            added.append(c.id)
        if not added:
            raise ToolError("没有登记任何条款。\n" + "\n".join(lines))
        return (f"已登记 {len(added)} 条：{added[0]}～{added[-1]}（清单共 {len(self.clauses)} 条，每一步都附在工作区状态里）。"
                + ("\n" + "\n".join(lines) if lines else "") + "\n写好规则后用 cover_clauses 标注每条落在哪里")

    def cover_clauses(self, items: dict) -> dict:
        if not isinstance(items, dict) or not items:
            raise ToolError('items 写成 {"C1": "variables.net_receipt", ...}')
        byid = {c.id: c for c in self.clauses}
        known, qids = cl.known_refs(self.drafts, self.datasets), {q.id for q in self.questions}
        ok, bad, rejected = [], [], []
        for cid, where in items.items():
            c = byid.get(str(cid).strip())
            if c is None:
                bad.append(f"{cid}：清单里没有这条")
                rejected.append({'id': str(cid), 'where': str(where), 'message': '清单里没有这条'})
                continue
            err = cl.check_where(str(where), known, qids)
            if err:
                bad.append(f"{cid}：{err}")
                rejected.append({'id': c.id, 'where': str(where), 'message': err})
                continue
            c.where = str(where).strip()
            ok.append(c.id)
        left = [c.id for c in self.clauses if not c.where]
        if not ok:
            raise ToolError("没有标注任何条款：\n" + "\n".join(bad))
        return {
            'status': 'FAIL' if bad else 'PASS', 'applied': ok, 'rejected': rejected, 'issues': bad,
            'remaining_clauses': left,
            'message': f'已标注 {len(ok)} 条；失败 {len(bad)} 条。已成功部分保留。',
            'scope': '仅核对条款引用位置；不代表业务口径、公式或计算结果已通过。',
            'next': '只修复rejected中的位置，按错误给出的实际报告路径重新标注。' if bad
                    else ('继续落实remaining_clauses。' if left else '引用位置已标注，继续程序校验与独立复核。'),
            'review': self._side_by_side([byid[i] for i in ok]),
        }

    def _element_texts(self) -> dict[str, list[str]]:
        """规则元素位置 -> 各方案里的内容（各方案相同的只列一次）。"""
        out: dict[str, list[str]] = {}
        many = len(self.drafts) > 1
        for sch, d in self.drafts.items():
            for root in ('report', 'allocation', 'payout', 'offsets', 'checks'):
                if d.get(root):
                    out.setdefault(root, []).append(f'「{sch}」' + json.dumps(d[root], ensure_ascii=False, sort_keys=True))
            for ref, value in cl.report_elements(d).items():
                out.setdefault(ref, []).append(f'「{sch}」{ref} ' + json.dumps(value, ensure_ascii=False, sort_keys=True))
            for ref, line in _rules_lines(d):
                text = (f"「{sch}」" if many else "") + line.strip().split("  ", 1)[-1]
                if text not in out.setdefault(ref, []):
                    out[ref].append(text)
        for n, d in self.datasets.items():
            units = {f: fd.unit for f, fd in d.fields.items() if fd.unit}
            m = self.mapping.get(n)
            out[f"datasets.{n}"] = [f"数据表 {n} ← {m.file}/{m.sheet}" + (f" 筛选 {m.filter}" if m and m.filter else "")
                                    + (f"，金额单位 {units}（程序已换算成元）" if units else "")] if m else [f"数据表 {n}"]
        return out

    def _clause_sig(self, c, texts: dict[str, list[str]]) -> str:
        return "\n".join(t for r in cl.refs(c.where) for t in texts.get(r, []))

    def _side_by_side(self, clauses: list, limit: int = 6000) -> str:
        """条款原文和它落到的规则并排列出，让模型逐条核对；列出过的记下当时的规则内容。"""
        texts, lines = self._element_texts(), []
        for c in clauses:
            sig = self._clause_sig(c, texts)
            body = "\n".join(f"      {t[:200]}" for t in sig.splitlines()) or f"      {c.where}"
            lines.append(f"- {c.id} 原文（{c.file}）：{c.quote[:160]}\n    要点：{c.point}\n    规则：\n{body}")
            c.checked = sig
        text = "\n".join(lines)
        if len(text) > limit:
            text = text[:limit] + "……"
        return ("逐条核对：规则有没有完整体现原文？条件、范围（筛选、期间、截止日）、边界（含不含）、单位、取整、"
                "作用的层级是否一致？发现出入就改规则，再重新标注。\n" + text)

    def _clause_gaps(self, skipped: set[str]) -> list[str]:
        """结束前检查：每份规则文档都有条款；每条条款都落到了现有的规则元素上（规则改过后会重新核对）。"""
        docs = [f.name for f in self.inv.files if f.suffix.lower() in RULE_SUFFIXES]
        out = [f"规则文档「{d}」还没有摘出条款（用 record_clauses；确实与计算无关的写进 ignored，ref 写文件名）"
               for d in docs if d not in skipped and not any(c.file == d for c in self.clauses)]
        known, qids = cl.known_refs(self.drafts, self.datasets), {q.id for q in self.questions}
        for c in self.clauses:
            if c.file in skipped or c.id in skipped:
                continue
            err = cl.check_where(c.where, known, qids)
            if err:
                original = getattr(self, '_phase_source_drafts', None)
                omitted = []
                if original is not None:
                    missing = set(cl.refs(c.where)) - known
                    for scheme, draft in original.items():
                        for ref in missing & cl.known_refs({scheme: draft}, self.datasets):
                            omitted.append({'scheme': scheme, 'path': '/' + '/'.join(
                                p.replace('~', '~0').replace('/', '~1') for p in ref.split('.'))})
                if omitted:
                    out.append(f'{c.id}「{c.point}」：clause.phase_reference，'
                               + cl.phase_reference_message(self._phase_name, sorted(omitted, key=lambda x: (x['scheme'], x['path']))))
                    # Keep genuinely missing references blocking as well; projection is not an exemption.
                    err = cl.check_where(c.where, cl.known_refs(original, self.datasets), qids)
                if err:
                    out.append(f"{c.id}「{c.point}」：{err}")
        return out

    # ---- 数据表 ----
    def define_dataset(self, name: str, file: str, sheet: str, fields: dict | None = None, key: str | None = None,
                       link: str | None = None, desc: str = "", header_rows: list[int] | None = None,
                       filter: dict | None = None, distinct: bool = False, unpivot: dict | None = None,
                       unmatched: str = "block", period: str | None = None, window: str = "period",
                       combine: dict | None = None, unmatched_basis: dict | None = None,
                       population_from: str | None = None) -> str:
        before, untested = self._rules_print(), set(self.untested)
        reuse = ""
        if not fields:      # 重新定义时只改 key / link / filter：沿用上一次的字段（模型常只写要改的部分，反复因缺 fields 失败）
            fields = self._prev_fields.get(name)
            if not fields:
                raise ToolError(f"缺少 fields（字段名 -> {{column, type}}）。「{name}」之前没有定义成功过，要写全字段")
            reuse = f"没写 fields，沿用上一次定义「{name}」时的 {len(fields)} 个字段"
        args = dict(name=name, file=file, sheet=sheet, fields=fields, key=key, link=link, desc=desc,
                    header_rows=header_rows, filter=filter, distinct=distinct, unpivot=unpivot, unmatched=unmatched,
                    period=period, window=window, combine=combine, unmatched_basis=unmatched_basis)
        try:
            out = self._define_dataset(**args)
        except ToolError:
            from bonus_agent.dataset_projection import recover_entity
            repaired = recover_entity(self, args, population_from)
            if repaired is None:
                raise
            out = repaired
        self._prev_fields[name] = {field: spec for field, spec in fields.items() if field in self.datasets[name].fields}
        self.datasets[name].population_from = population_from
        if self._rules_print() == before:
            self.untested = untested
            place = self._dataset_place(name)
            return ("no-op：数据定义和映射未变化，未触发重新试算。" + (f"\n{place}" if place else "")
                    + (f"\n{reuse}" if reuse else ""))
        return out + (f"\n{reuse}" if reuse else "")

    def _dataset_place(self, name: str) -> str:
        """定义没变时说清这张表现在挂在哪、在别的层要怎么取它的数。
        实测「客户预算」按客户简称挂在「呆滞库存」下，模型以为再提交 link 就能挂到客户层，同样的 update_dataset 交了 7 次被判卡住。"""
        try:
            rs = self._ruleset()
            lay = Layout(rs)
        except Exception:  # noqa: BLE001 - 只是补充说明，算不出来就不说
            return ""
        d = self.datasets.get(name)
        if d is None:
            return ""
        kind, target, fld = lay.parent.get(name, ("root", None, None))
        if kind == "aux":
            users = [n for n, o in self.datasets.items() if fld in o.fields and n not in (name, target)][:3]
            return (f"现在的结构：「{name}」link={fld}，挂在「{target}」下（以 {fld} 为主键的关联实体是「{target}」），"
                    f"再提交同样的 link 不会有任何变化，不要再改 link。要在别处按 {fld} 取「{name}」的数：先定义 scope=「{target}」的变量"
                    f"（如 x = sum(字段, of: \"{name}\")），行里有 {fld} 的表" + (f"（如 {'、'.join(users)}）" if users else "")
                    + f"及其所在层都能直接引用 x（{fld} 在「{target}」里没有的对象取不到值，按材料定怎么算）")
        if kind == "level":
            return f"现在的结构：「{name}」按 {fld} 挂在「{rs.allocation[target].level}」层；再提交同样的定义不会有变化"
        if name in lay.aux:
            return (f"现在的结构：「{name}」是以 {d.key} 为主键的关联实体，行里有 {d.key} 的表能直接引用它的字段"
                    f"和 scope=「{name}」的变量；再提交同样的定义不会有变化")
        return ""

    def _dataset_definition(self, name):
        """Reconstruct tool arguments with unambiguous physical column labels."""
        if name not in self.datasets or name not in self.mapping:
            raise ToolError('dataset.patch：没有已保存的数据定义')
        d, m = self.datasets[name], self.mapping[name]
        try:
            st = (table_at(self._file(Path(m.file).name), m.sheet, m.header_rows) if m.header_rows
                  else self.inv.sheet(f'{Path(m.file).name}/{m.sheet}'))
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from None
        if st:
            from bonus_core.data.mapping import rebind_dup_columns
            m, _ = rebind_dup_columns(m, st.headers)
        dup = _dup_names(st.headers) if st else {}
        alias = lambda c: f'{c}({dup[c]}列)' if c in dup else c
        fields = {key:{**value.model_dump(exclude_defaults=True), 'column':alias(m.columns[key])}
                  for key,value in d.fields.items() if key in m.columns}
        combine = {key:[alias(c) for c in cols] for key,cols in (m.combine or {}).items()}
        unpivot = rename_unpivot_columns(m.unpivot, alias) if m.unpivot else None
        return dict(name=name,file=Path(m.file).name,sheet=m.sheet,fields=fields,key=d.key,link=d.link,
                    desc=d.desc,header_rows=m.header_rows,filter={alias(k):v for k,v in m.filter.items()},
                    distinct=d.distinct,unpivot=unpivot,unmatched=d.unmatched,period=d.period,window=d.window,
                    combine=combine or None,population_from=d.population_from)

    def update_dataset(self, name: str, changes: dict) -> str:
        """Patch a saved definition without rewriting its successful identity mapping."""
        import copy
        if not changes or set(changes)-{'key','link','period','window','filter','population_from','fields','combine','unpivot',
                                          'unmatched','unmatched_basis'}:
            raise ToolError('dataset.patch：只允许局部修改关联、期间、筛选、fields、combine、unpivot和unmatched（须带unmatched_basis原文依据）')
        args = self._dataset_definition(name)
        d, m = self.datasets[name], self.mapping[name]
        fields, combine = args['fields'], args['combine']
        identity = {field: copy.deepcopy(fields.get(field)) for field in (d.key, d.link) if field}
        patch=copy.deepcopy(changes)
        if not isinstance(patch.get('fields',{}),dict) or not isinstance(patch.get('combine',{}),dict):
            raise ToolError('dataset.patch：fields和combine须为对象')
        for key,value in patch.pop('fields',{}).items():
            if value is None:     # 删除字段：报错建议“从 fields 去掉某字段”时，局部修改必须能照做，否则只能原地重试到卡住
                if key not in fields:
                    raise ToolError(f'dataset.patch：「{name}」没有字段 {key}，现有：{"、".join(fields)}')
                if key in {patch.get(k, getattr(d, k)) for k in ('key', 'link', 'period')}:
                    raise ToolError(f'dataset.patch：{key} 是「{name}」的 key/link/period；同一次修改里先把它换成别的字段再删除')
                fields.pop(key)
                continue
            if not isinstance(value, dict):
                raise ToolError('dataset.patch：字段属性须为对象；删除字段写 null')
            fields[key]={**fields.get(key,{}),**value}
        if 'combine' in patch:
            args['combine']={**(args['combine'] or {}),**patch.pop('combine')}
        if 'unpivot' in patch:
            if not isinstance(patch['unpivot'], dict):
                raise ToolError('dataset.patch：unpivot须为对象')
            args['unpivot']={**(args['unpivot'] or {}),**patch.pop('unpivot')}
        args.update(patch)
        if ('unmatched_basis' not in patch and args['unmatched'] == d.unmatched == 'ignore'
                and args['key'] == d.key and args['link'] == d.link and args['combine'] == (combine or None)
                and all(fields.get(field) == original for field, original in identity.items())):
            args['unmatched_basis'] = m.unmatched_basis
        try:
            return self.define_dataset(**args)
        except ToolError:
            from bonus_agent.dataset_projection import component_rebind
            result = component_rebind(self, args, changes)
            if result is None:
                raise
            return result

    def diagnose_datasets(self) -> dict:
        """Source-level diagnostics remain available even when allocation cannot build a tree."""
        from collections import Counter
        from bonus_core.engine.tree import _SEP, _norm_id
        issues=[]
        coverage=[]
        def values(name,field,path=()):
            if name in path:
                raise ToolError('dataset.population：对象范围循环引用')
            if name not in self.datasets or name not in self.mapping:
                raise ToolError(f'dataset.population：对象范围引用的数据表「{name}」尚未定义或映射')
            own=set(self._values(name,field))
            d=self.datasets[name]
            if d.population_from and field==d.key:
                own &= values(d.population_from,field,path+(name,))
            return own
        owners={d.key:name for name,d in self.datasets.items() if d.key}
        for name,d in self.datasets.items():
            if not d.key or d.population_from:
                continue
            own=self.mapping[name]
            for source,detail in self.datasets.items():
                peer=self.mapping[source]
                if source == name or detail.link != d.key or not peer.filter:
                    continue
                if (own.file, own.sheet) != (peer.file, peer.sheet):
                    continue
                if (own.combine or {}).get(d.key) != (peer.combine or {}).get(d.key):
                    continue
                if not own.combine and own.columns.get(d.key) != peer.columns.get(d.key):
                    continue
                extra=values(name,d.key)-values(source,d.key)
                if extra:
                    issues.append({'code':'dataset.population','dataset':name,'detail':source,'extra_keys':len(extra),
                        'action':{'tool':'update_dataset','args':{'name':name,'changes':{'population_from':source}}},
                        'condition':'仅在原文要求按有效明细建对象时应用；否则说明保留范围的依据'})
        relations={(name,owners[d.link],d.link,d.link) for name,d in self.datasets.items() if d.link in owners}
        strict_relations=set()
        for scheme in self.schemes:
            try:
                levels=self._ruleset(scheme).allocation
            except (ValueError,TypeError) as exc:
                issues.append({'code':'dataset.schema','scheme':scheme,'error':str(exc)[:400]})
                continue
            for i,lv in enumerate(levels[1:],1):
                child = owners.get(lv.key)
                parent = owners.get(levels[i - 1].key)
                if child and parent and lv.parent_key:
                    relation=(child,parent,lv.parent_key,levels[i-1].key)
                    relations.add(relation)
                    strict_relations.add(relation)
        for child,parent,field,parent_field in sorted(relations):
            if field not in self.mapping[child].columns:
                continue
            wanted = values(parent, parent_field)
            actual = values(child, field)
            canon=lambda x:_SEP.sub('',str(x))
            counts=Counter(canon(v) for v in wanted)
            strict=(child,parent,field,parent_field) in strict_relations
            # 计算时编号只差大小写/全半角/空格、且只对上唯一一个的，按上级写法对上（engine.tree._canonical_refs，同 Excel VLOOKUP）：
            # 诊断也要这样算，否则把 BELVAPE ↔ Belvape 报成“对不上”，模型去改结构或设 unmatched
            cases=Counter(_norm_id(v) for v in wanted)
            loose=lambda v:counts[canon(v)]==1 or cases[_norm_id(v)]==1
            matched=lambda v:v in wanted or (not strict and loose(v))
            aliases={v for v in actual if v not in wanted and loose(v)}
            missing={v for v in actual if not matched(v)}
            coverage.append({'dataset':child,'parent':parent,'field':field,'parent_keys':len(wanted),
                             'child_keys':len(actual),'matched_keys':len(actual)-len(missing),'unmatched_keys':len(missing),
                             'separator_only_keys':len(aliases),'exact_required':strict})
            if not missing:
                continue
            proposals=[]
            for f in self.datasets[child].fields:
                column=self.mapping[child].columns.get(f,'')
                if not re.search(r'日期|月份|年月|period|month|date', f + ' ' + column, re.I):
                    continue
                try:
                    narrowed=set(self._values(child,field,period_field=f))
                except (ValueError, KeyError, TypeError):
                    continue
                if narrowed and len(narrowed)<len(actual):
                    proposals.append({'period_field':f,'keys':len(narrowed),
                        'matched':sum(matched(v) for v in narrowed),
                        'separator_only':sum(v not in wanted and counts[canon(v)]==1 for v in narrowed),
                        'action':{'tool':'update_dataset','args':{'name':child,'changes':{'period':f}}}})
            # 实测只给数字和例子时模型反复诊断、反复改错地方：按对不上的形态直接说下一步
            blank=[v for v in missing if not str(v).strip() or str(v).strip() in ('(空白)','（空白）','空白','合计','总计')]
            if len(missing)==len(actual):
                todo=(f'「{child}」的 {field} 和「{parent}」一个都对不上：多半映射错了列，或编号要由几列拼成。'
                      f'read_sheet 对比两张表这一列的取值，再 update_dataset 改 fields/combine')
            elif proposals:
                todo='先按 period_candidates 里的 action 限定期间，再诊断'
            elif blank and len(blank)==len(missing):
                todo=f'对不上的只有空白/合计行：update_dataset 加 filter 去掉 {field} 为空或合计的行'
            else:
                todo=(f'有 {len(missing)} 个取值在「{parent}」里没有（如 {sorted(missing)[:3]}）。材料写明这类记录不参与时：'
                      f'update_dataset(name="{child}", changes={{"unmatched": "ignore", "unmatched_basis": {{"file": 材料文件名, "quote": 逐字原文}}}})；'
                      '材料没写：ask_question 问财务这些记录算不算（列出例子），先做不受影响的部分'
                      + ('；如果是编号写法不同（分隔符、空格）就统一合成键' if strict else ''))
            issues.append({'code':'dataset.reference','dataset':child,'parent':parent,'field':field,
                           'expected_keys':len(wanted),'actual_keys':len(actual),'unmatched':len(missing),
                           'examples':sorted(missing)[:3],'period_candidates':proposals,'exact_required':strict,
                           'next':todo})
            if strict and aliases:
                identity={'code':'dataset.identity','dataset':child,'parent':parent,'field':field,
                          'separator_only_keys':len(aliases),
                          'message':'分配层的父键必须完全一致；分隔符相似只供诊断，不能当成已匹配。按原文核对组成字段后统一合成键。'}
                pm,cm=self.mapping[parent],self.mapping[child]
                ingredients=[]
                for column in (pm.combine or {}).get(pm.columns[parent_field],[]):
                    fields=[f for f,c in pm.columns.items() if c==column and f in cm.columns]
                    if len(fields)!=1:
                        ingredients=[]
                        break
                    ingredients.append(cm.columns[fields[0]])
                if ingredients:
                    target='__linked_'+field
                    identity['action']={'tool':'update_dataset','args':{'name':child,'changes':{
                        'fields':{field:{'column':target}},'combine':{target:ingredients}}}}
                issues.append(identity)
        return {'status':'FAIL' if issues else 'PASS' if relations else 'INCOMPLETE','period':str(self.period),'issues':issues,'coverage':coverage,
                'scope':'仅检查已声明数据关联，不代表金额或规则已通过核对'}

    def _define_dataset(self, name: str, file: str, sheet: str, fields: dict, key: str | None = None,
                        link: str | None = None, desc: str = "", header_rows: list[int] | None = None,
                        filter: dict | None = None, distinct: bool = False, unpivot: dict | None = None,
                        unmatched: str = "block", period: str | None = None, window: str = "period",
                       combine: dict | None = None, unmatched_basis: dict | None = None) -> str:
        f = self._file(file)
        try:
            st = table_at(f, sheet, header_rows) if header_rows else self.inv.sheet(f"{f.name}/{sheet}")
        except (KeyError, ValueError) as e:
            raise ToolError(str(e)) from None
        if st is None:
            raise ToolError(f"{f.name}/{sheet} 没有自动识别出表格，请先 read_sheet 查看，再用 header_rows 指定表头行")
        raw = st
        fields, combine, unpivot, filter = _resolve_dup_columns(st, fields, combine, unpivot, filter)
        self._dup_choice_check(st, fields, combine, unpivot, filter)
        period = str(period or '').strip() or None
        window = str(window or 'period').strip() or 'period'
        if window not in ('period', 'year_to_date', 'to_date'):
            raise ToolError('未保存：window 只能写 period、year_to_date 或 to_date')
        if window != 'period' and not period:
            raise ToolError('未保存：写 window 时要同时写 period（记日期或月份的字段）')
        if self.period and period and isinstance(unpivot, dict) and isinstance(fields, dict):
            columns = {field: fd.get('column') for field, fd in fields.items() if isinstance(fd, dict)}
            period_column = columns.get(period)
            if period not in fields and list(columns.values()).count(period) == 1:
                period_column = period
            st = scope_unpivot_source(st, unpivot, period_column, self.period.window(window))
        spec = _unpivot_spec(unpivot, st) if unpivot else None
        if spec:
            try:
                st = unpivot_by(st, spec)
            except ValueError as exc:
                if not str(exc).startswith('unpivot.share_parse：'):
                    raise ToolError(str(exc)) from None
                from bonus_agent.data_profile import unpivot_column_shapes
                raise ToolError(f'{exc}。{unpivot_column_shapes(st, spec)}。按原文核对各列提供姓名、纯比例，'
                                '还是姓名及比例；按已确认口径修改当前 unpivot，先验证这条配置。') from None
        comb = _combine_spec(combine, st, fields) if combine else None
        if comb:
            st = combine_columns(st, comb)
        if isinstance(fields, dict) and any(isinstance(d, dict) and d.get("column") == ROW_ID for d in fields.values()):
            st = add_row_ids(st)
        if getattr(raw, "unsure", None):      # 另一段表头对不上第一段、又没法按列名对回：用到这些列就不能保存
            want = {d.get("column") for d in (fields or {}).values() if isinstance(d, dict)} | set((spec or {}).get("columns") or [])
            want.update(col for columns in (comb or {}).values() for col in columns)
            used = {raw.headers.index(c) for c in want if c in raw.headers}
            unsure = sorted({raw.headers[i] for _, ix in raw.unsure for i in ix if i in used})
            if unsure:
                raise ToolError(f"未保存：{_segments_text(raw, used)}。用到的列「{'、'.join(unsure)}」在另一段里没法按列名对回第一段"
                                "（列名重复或对不上），不知道该读哪一列。用 ask_question 问财务这两段各列的对应关系，"
                                "或用 header_rows 只取其中一段分别定义")
        fixed = []
        if isinstance(fields, dict):     # key / link 不在 fields 里：是表里的列（含 combine 合成的新列）且没有字段用到它，就补成编号字段
            used_cols = {d.get("column") for d in fields.values() if isinstance(d, dict)}
            for which, val in (("key", key), ("link", link)):
                if not val or val in fields:
                    continue
                spare = [c for c in (comb or {}) if c not in used_cols]
                col = val if val in st.headers and val not in used_cols else (spare[0] if len(spare) == 1 else None)
                if col and not any(isinstance(d, dict) and d.get("column") == val for d in fields.values()):
                    fields = {**fields, val: {"column": col, "type": "id"}}
                    used_cols.add(col)
                    fixed.append(f"{which} 字段 {val} 没写进 fields，已按列「{col}」补上（类型 id）")
        if isinstance(fields, dict):     # key / link 写成了 Excel 列名（如 entity_id），而字段已改名（dept_id ← entity_id）
            for which, val in (("key", key), ("link", link)):
                hit = [f for f, d in fields.items() if isinstance(d, dict) and d.get("column") == val] if val and val not in fields else []
                if len(hit) == 1:
                    fixed.append(f"{which} 写的是列名 {val}，已改成对应的字段名 {hit[0]}（key / link 要写字段名）")
                    key, link = (hit[0], link) if which == "key" else (key, hit[0])
        unmatched = str(unmatched or "block").strip().lower()
        basis = None
        if unmatched == "ignore":
            if not link and not key:
                raise ToolError("unmatched: ignore 只用于写了 link 的明细表，或作为下一层分配对象的实体表（写了 key，"
                                "分配层级用 parent_key 挂到上一层）")
            # 财务说过的话，或财务答复过的问题（问题里写了表名、答复说怎么处理）：问题原文这里也算，表名多半只出现在问题里
            told = "\n".join([self.said] + [f"{q.text} {q.answer}" for q in self.questions if str(q.answer or "").strip()])
            sh = "" if re.fullmatch(r"(?i)sheet\s*\d*|工作表\s*\d*", str(sheet or "").strip()) else sheet   # Sheet1 这类名字到处都有，不算
            if unmatched_basis is not None or not any(x and x in told for x in (name, sh, Path(str(file)).stem)):
                # 材料原文已经写明“对不上的不参与”时，逐字引用原文也算依据（T3：场景说明里写了，仍被要求再问一遍，
                # 提问又因“原文已有答案”被退回，两头卡住）
                why = self._quote_basis(unmatched_basis)
                if why:
                    source = str(unmatched_basis.get('file') or '') if isinstance(unmatched_basis, dict) else ''
                    if candidates := self._unmatched_source_quotes(source):
                        raise ToolError(f"未保存：unmatched_basis.source：unmatched: ignore 要有依据。{why}"
                                        "已在所引材料定位到关于未匹配记录的原文。"
                                        "核对适用表和匹配方向后，复制正确的原文作为 unmatched_basis 再提交：\n"
                                        + json.dumps(candidates, ensure_ascii=False))
                    raise ToolError(f"未保存：unmatched: ignore 要有依据。{why}两种依据都可以："
                                    "① 材料原文写明了对不上的记录不参与：加参数 unmatched_basis，写 {\"file\": 材料文件名, \"quote\": 逐字复制的那句原文}；"
                                    f"② 材料没写：先用 ask_question 问财务「{name}」里在上级找不到的记录怎么处理（问题里写上表名、编号例子），"
                                    "财务答复“不参与 / 按默认值”后再写 ignore")
                basis = {'file': unmatched_basis['file'], 'quote': unmatched_basis['quote'].strip()}
        try:
            pd = PlanDataset(sheet=sheet, key=key or None, link=link or None, desc=desc, fields=fields,
                             distinct=bool(distinct), unmatched=unmatched)
        except ValidationError as e:
            raise ToolError(f"参数格式不对：{e}") from None
        types = {fn: (fd.type, n) for n, d in self.datasets.items() if n != name for fn, fd in d.fields.items()}
        def _neg(v):
            return isinstance(v, dict) and set(v) == {"not"} and isinstance(v["not"], (str, int, float, list))
        if filter is not None and not (isinstance(filter, dict) and all(isinstance(v, (str, int, float, list)) or _neg(v)
                                                                         for v in filter.values())):
            raise ToolError('filter 的格式是 {"列名": "取值"}、{"列名": ["取值1", "取值2"]}（只取这些行），'
                            '或 {"列名": {"not": ["取值"]}}（去掉这些行）')

        def _vals(v):
            return [str(x) for x in v] if isinstance(v, list) else str(v)
        flt = {str(k): ({"not": _vals(v["not"]) if isinstance(v["not"], list) else [str(v["not"])]} if _neg(v) else _vals(v))
               for k, v in (filter or {}).items()}
        held = self._filter_drops_pending(st, flt)
        if held:
            raise ToolError("未保存：filter 排除了还在等财务答复的问题里问到的记录（" + "；".join(held) + "）。"
                            "财务答复前不要自己排除，答复后按答复处理；先做不受影响的部分，然后 finish 等答复")
        period_window = self.period.window(window) if period and self.period else None
        distinct_conflicts = {}
        d, m, warnings, errors = check_dataset(name, pd, st, types, header_rows, flt, period_field=period,
                                               period_window=period_window, distinct_conflicts=distinct_conflicts)
        if errors:
            owner = next((n for n, o in self.datasets.items() if n != name and key and o.key == key), None)
            if owner and any("重复值" in e for e in errors):
                errors.append(f"{key} 是「{owner}」的主键，这张表应写 link={key}（不写 key），每行挂到对应的{owner}上")
            message = "未保存，请修正：\n" + "\n".join(f"- {e}" for e in fixed + errors)
            if len(distinct_conflicts) == len(errors):
                raise DistinctFieldError(message, distinct_conflicts)
            raise ToolError(message)
        warnings = fixed + warnings
        if period:
            if period not in d.fields:
                hit=[field for field,column in m.columns.items() if column==period]
                if len(hit)!=1:
                    raise ToolError(f"未保存：period 要写唯一的日期或月份字段名（现有字段：{'、'.join(d.fields)}）")
                warnings.append(f'period列名{period}唯一对应字段{hit[0]}，已使用字段名')
                period=hit[0]
            col = st.headers.index(m.columns[period]) if m.columns.get(period) in st.headers else None
            vals = [v[col] for _, v in st.rows if col is not None and col < len(v)]
            from bonus_core.data.period import Period
            probe = Period.parse("1900-01~2999-12")
            bad = [v for v in vals if probe.span_of(v) is None]
            if bad:
                raise ToolError(f"未保存：period 字段 {period} 有 {len(bad)} 行认不出日期或月份（如 {bad[0]!r}）。"
                                "写法要像 年-月、六位年月、年-月-日 或 Excel 日期；空值或其他写法先问财务")
            d.period, d.window = period, window
            spans = sorted({probe.span_of(v) for v in vals})
            coverage = f'数据覆盖 {spans[0][0]} ~ {max(end for _, end in spans)}' if spans else '筛选后无记录'
            warnings.append(f"按 {period} 筛选核算期间：{coverage}"
                            + (f"；本次核算期间 {self.period}，计算时只取" + {"period": "期间里的行", "year_to_date": f"{self.period.window(window)} 年初累计的行",
                               "to_date": f"{self.period.end} 及以前的行"}[window] if self.period else "；本次没有指定核算期间，全部行都参与"))
        if window == "period":
            warnings += self._wider_sources(raw, f.name)
        if spec:
            m.unpivot = spec
        if comb:
            m.combine = comb
        m.unmatched_basis = basis
        prev = (self.datasets.get(name), self.mapping.get(name))
        self.datasets[name], self.mapping[name] = d, m
        bad, loose = self._link_mismatch(name)
        if bad:          # 关联字段的取值一个都对不上：多半映射错了列（如编号列没有表头，拿别的列顶替），保存了也全挂不上
            if prev[0] is None:
                del self.datasets[name], self.mapping[name]
            else:
                self.datasets[name], self.mapping[name] = prev
            raise ToolError("未保存，请修正：\n" + "\n".join(f"- {e}" for e in bad))
        warnings += loose
        self.untested |= set(self.schemes)
        kind = f"实体表，主键 {d.key}" if d.key else f"明细表，关联 {d.link}" if d.link else "公司级表"
        sample = []
        from bonus_core.data.table import convert
        st, _ = filter_sheet(st, flt)
        for _, vals in st.rows[:3]:
            sample.append({fn: fmt(convert(vals[st.headers.index(c)], d.fields[fn])) for fn, c in m.columns.items()})
        lines = [f"已保存「{name}」（{kind}），{len(st.rows)} 行" + (f"，另有 {len(st.totals)} 行合计（不计入）" if st.totals else "")
                 + (f"，另有 {len(st.repeats)} 行是重复的表头（第 {'、'.join(map(str, st.repeats[:5]))} 行，不计入）"
                    if getattr(st, "repeats", None) else "")]
        if getattr(raw, "segments", None):
            cols = set(m.columns.values()) | set((spec or {}).get("columns") or [])
            cols.update((spec or {}).get('share_columns', {}).values())
            used = {raw.headers.index(c) for c in cols if c in raw.headers}
            moved = [(j, {i: k for i, k in mp.items() if k in used or i in used}) for j, mp in getattr(raw, "remaps", [])]
            if any(mp for _, mp in moved):
                lines.append("注意：" + "；".join(
                    f"第 {j} 行起的一段把列换了位置，已按列名挪回：" + "、".join(f"第{i + 1}列→第{k + 1}列「{raw.headers[k]}」"
                                                             for i, k in sorted(mp.items()))
                    for j, mp in moved if mp))
            hit = [(j, {i: c for i, c in ch.items() if i in used}) for j, ch in raw.segments]
            if any(ch for _, ch in hit):
                warnings.append(_segments_text(raw, used) + "。列名都能对回第一段的已按列名挪回；新出现的列名按列的位置读："
                                "用到的这些列在两段里含义不一样时（如一段是金额、一段是比例文字），用 ask_question 问财务，不要猜")
            else:
                lines.append(_segments_text(raw))
        if spec:
            lines.append(f"已展开 {len(spec['columns'])} 列（{'、'.join(spec['columns'])}），展开成每个值一行，"
                         f"值在「{spec['value']}」列" + (f"，原列名在「{spec['label']}」列" if spec.get("label") else ""))
            if spec.get('split_shares_columns'):
                lines.append(f"「{'、'.join(spec['split_shares_columns'])}」按单元格内的姓名和比例逐项展开")
            if spec.get('share_columns'):
                lines.append('已绑定独立比例列：' + '、'.join(f'{name} → {ratio}' for name, ratio in spec['share_columns'].items()))
            if spec.get('blank'):
                lines.append(f"按 blank 配置记录空白人员去向「{spec['blank']}」")
        lines += [f"注意：{w}" for w in warnings]
        lines += [f"关联提示：{h}" for h in self._relation_hints(name)]
        lines.append("前 3 行（金额已换算为元）：" + json.dumps(sample, ensure_ascii=False))
        return "\n".join(lines)

    def _filter_drops_pending(self, st, flt: dict) -> list[str]:
        """filter 筛掉的行里，筛选列的取值出现在待答复问题原文里的：问题 -> 这些取值。"""
        if not flt or not self.pending:
            return []
        from bonus_core.data.mapping import cell_text
        from bonus_agent.auto import filter_sheet
        kept, _ = filter_sheet(st, flt)
        keep = {j for j, _ in kept.rows}
        dropped = {c: {cell_text(v[st.headers.index(c)]) for j, v in st.rows if j not in keep}
                   for c in flt if c in st.headers}
        out = []
        for q in self.pending:
            text = q.text + " " + " ".join(q.options)
            hit = sorted({x for vals in dropped.values() for x in vals if x and len(x) >= 2 and x in text})
            if hit:
                out.append(f"{q.id}：{'、'.join(hit[:8])}")
        return out

    def _currency_gates(self, rs) -> list[tuple[str, str]]:
        """数据表所在的工作表里有币种、汇率这类列，规则却没用它们：金额可能混着外币，或者要按汇率折算后再计提。
        材料和财务都没说怎么折算时必须问；已经问过（问题或答复里提到这个列名）、或写进 ignored 的不再拦。"""
        from bonus_core.data.mapping import cell_text
        out, seen = [], set()
        reached = lint.reached(rs)
        asked = " ".join(f"{q.text} {q.answer or ''}" for q in self.questions)
        for name, m in self.mapping.items():
            try:
                st = table_at(Path(m.file) if Path(m.file).exists() else self._file(Path(m.file).name), m.sheet, m.header_rows) \
                    if m.header_rows else self.inv.sheet(f"{Path(m.file).name}/{m.sheet}")
            except Exception:
                continue
            ds = rs.datasets.get(name)
            if st is None or ds is None or not any(fd.type == "money" for fd in (ds.fields or {}).values()):
                continue
            mapped = {c: f for f, c in m.columns.items()}
            for h in st.headers:
                if not h or not _CURRENCY_HEAD.search(h) or h in seen:
                    continue
                f = mapped.get(h)
                if f is not None and f in reached:        # 已经映射成字段、规则也用到了
                    continue
                if h in asked:
                    continue
                i = st.headers.index(h)
                vals = {cell_text(v[i]) for _, v in st.rows if v[i] not in (None, "")}
                if h and len(vals) <= 1 and not (vals and re.search(r"汇率|rate|fx", h, re.I) and vals != {"1"}):
                    continue                  # 整列只有一种币种（或汇率都是 1）：没有折算的问题
                seen.add(h)
                out.append((f"数据表「{name}」所在的工作表里有「{h}」这一列（币种 / 汇率），"
                            f"{'规则没有读它' if f is None else f'字段 {f} 没有接进计算'}。金额列里可能混着外币，或者计提前要按汇率折算"
                            "（折算用哪个汇率、有没有扣减、折算后的金额算不算计提基数）。材料没写清的，用 ask_question 问财务："
                            "问题里写列名和例子；答复后把这一列映射成字段，在规则里按答复折算",
                            f"币种 {h}"))
        return out

    def _exclusion_gates(self, rs) -> list[tuple[str, str]]:
        """材料或财务说某类行不参与（如“销售金额为 0 的不计算”“判断为‘剔除’的行不参与”），数据表筛完后却还有这样的行，
        规则里也没按这一列比较：这些行会被算进对象个数、出货月份、合计里。"""
        from bonus_core.data.mapping import _in, _num, cell_text
        from bonus_agent.auto import filter_sheet
        text = "\n".join([*(l for f in self.inv.files if f.suffix.lower() not in DATA_SUFFIXES for l in self._lines(f.name)),
                          self.said, *(str(q.answer or "") for q in self.questions)])
        clauses = [c.strip() for c in re.split(r"[。；;\n]", unicodedata.normalize("NFKC", text)) if _EXCLUDE.search(c)]
        if not clauses:
            return []
        exprs = " ".join(e for _, e in lint._exprs(rs))
        read = set(lint._read(rs, lint._names(rs)))
        out, seen = [], set()
        for name, m in self.mapping.items():
            if name not in read:
                continue
            try:
                st = table_at(Path(m.file) if Path(m.file).exists() else self._file(Path(m.file).name), m.sheet, m.header_rows) \
                    if m.header_rows else self.inv.sheet(f"{Path(m.file).name}/{m.sheet}")
            except Exception:
                continue
            if st is None:
                continue
            kept, err = filter_sheet(st, m.filter or None)
            if err:
                continue
            fld_of = {c: f for f, c in m.columns.items()}
            col_vals = [{cell_text(r[i] if i < len(r) else None) for _, r in st.rows} for i in range(len(st.headers))]
            for c in clauses:
                cn = re.sub(r"\s+", "", c)
                pairs = []
                for i, h in enumerate(st.headers):          # 「列名 为/等于/= 值」
                    if not h or len(h) < 2:
                        continue
                    mm = re.search(re.escape(re.sub(r"\s+", "", h)) + r"(?:为|是|等于|=|==)(零|空|[-\d.]+)", cn)
                    if mm:
                        v = {"零": "0", "空": ""}.get(mm.group(1), mm.group(1))
                        pairs.append((i, h, v))
                for v in re.findall(r"[「“\"‘']([^「」“”\"‘’']{1,20})[」”\"’']", c):   # 引号里的取值出现在某一列
                    for i, h in enumerate(st.headers):
                        if h and v in col_vals[i]:
                            pairs.append((i, h, v))
                for i, h, v in pairs:
                    if (name, h) in seen:
                        continue
                    f = fld_of.get(h)
                    if f and re.search(rf"(?<![\w.]){re.escape(f)}\s*(==|!=|<>|>=|<=|>|<)|(==|!=|<>|>=|<=|>|<)\s*{re.escape(f)}(?![\w])", exprs):
                        continue                    # 规则里按这个字段比较过（如 where 里排除），交给验算核对
                    nums = {n for n in [_num(v)] if n is not None}
                    left = sum(1 for _, r in kept.rows if _in(cell_text(r[i] if i < len(r) else None), {v}, nums))
                    if not left:
                        continue
                    seen.add((name, h))
                    out.append((f"材料写了「{c[:80]}」，但数据表「{name}」筛选后还有 {left} 行「{h}」是「{v or '空'}」，"
                                "这些行会被算进对象个数、月份数和合计。按材料在 define_dataset 的 filter 里去掉它们"
                                f"（如 {{\"{h}\": {{\"not\": [\"{v}\"]}}}}），或在规则里按这个字段排除；"
                                "这句和这张表无关的写进 ignored 说明原因",
                                f"排除条款 {name}.{h}"))
        return out

    def _values(self, name: str, fld: str, combine: dict | None = None, *, period_field: str | None = None) -> list[str]:
        """数据表某个字段的全部取值（文字），用来判断表之间的关联。combine 给了就按它合成（试换一列时用）。"""
        from bonus_core.data.mapping import cell_text, rebind_dup_columns
        m = self.mapping[name]
        st = table_at(Path(m.file) if Path(m.file).exists() else self._file(Path(m.file).name), m.sheet, m.header_rows) \
            if m.header_rows else self.inv.sheet(f"{Path(m.file).name}/{m.sheet}")
        if st is None or fld not in m.columns:
            return []
        m, _ = rebind_dup_columns(m, st.headers)
        ds = self.datasets[name]
        period_field = period_field or ds.period
        win = self.period.window(ds.window) if self.period else None
        if m.unpivot:
            st = scope_unpivot_source(st, m.unpivot, m.columns.get(period_field), win)
            try:
                st = unpivot_by(st, m.unpivot)
            except ValueError as exc:
                raise ToolError(str(exc)) from None
        if combine or m.combine:
            st = combine_columns(st, combine or m.combine)
        if ROW_ID in m.columns.values():
            st = add_row_ids(st)
        st, _ = filter_sheet(st, m.filter or None)
        if win and period_field and period_field in m.columns:
            period_col = st.headers.index(m.columns[period_field])
            st = replace(st, rows=[(n,v) for n,v in st.rows if win.contains(v[period_col])])
        i = st.headers.index(m.columns[fld])
        return [cell_text(v[i]) for _, v in st.rows if v[i] not in (None, "")]

    def _link_mismatch(self, name: str) -> tuple[list[str], list[str]]:
        """按 link 关联的表和被关联的实体表，取值要对得上：一个都对不上就不保存（返回错误），
        对上不到一半给提醒。两张表谁先定义都查（后定义实体表时，查已经按它关联的表）。"""
        d = self.datasets[name]
        pairs = []
        if d.link:
            owner = next((n for n, o in self.datasets.items() if n != name and o.key == d.link), None)
            if owner:
                pairs.append((name, owner))
        if d.key:
            pairs += [(n, name) for n, o in self.datasets.items() if n != name and o.link == d.key]
        bad, loose = [], []
        try:
            for child, owner in pairs:
                fld = self.datasets[child].link
                vals, keys = set(self._values(child, fld)), set(self._values(owner, fld))
                if not vals or not keys:
                    continue
                hit = len(vals & keys)
                if hit < len(vals):        # 只差分隔符（202609|C1 ↔ 202609C1）的，计算时按去掉分隔符的写法对上（见 engine.tree._loose_get）
                    from bonus_core.engine.tree import _SEP
                    loose_keys = {}
                    for k in keys:
                        loose_keys.setdefault(_SEP.sub("", str(k)), []).append(k)
                    sep_hit = sum(1 for v in vals - keys if len(loose_keys.get(_SEP.sub("", str(v)), [])) == 1)
                    if sep_hit:
                        loose.append(f"「{child}」的 {fld} 有 {sep_hit} 个取值和「{owner}」的编号只差分隔符（如 "
                                     f"{sorted(vals - keys)[0]} ↔ {loose_keys[_SEP.sub('', str(sorted(vals - keys)[0]))][0] if loose_keys.get(_SEP.sub('', str(sorted(vals - keys)[0]))) else '…'}），"
                                     "计算时按去掉分隔符后的写法自动对上，不用改")
                        hit += sep_hit
                    # 只差大小写 / 全半角 / 空格、宽松写法下只对上唯一一个的，计算时按上级写法对上（engine.tree._canonical_refs）
                    from collections import Counter
                    from bonus_core.engine.tree import _norm_id
                    wide = Counter(_norm_id(k) for k in keys)
                    case = sorted(v for v in vals - keys if len(loose_keys.get(_SEP.sub("", str(v)), [])) != 1
                                  and wide[_norm_id(v)] == 1)
                    if case:
                        loose.append(f"「{child}」的 {fld} 有 {len(case)} 个取值和「{owner}」的编号只差大小写或全半角（如 {case[0]}），"
                                     "计算时按「" + owner + "」的写法自动对上（同 Excel VLOOKUP），不用改")
                        hit += len(case)
                col = self.mapping[child].columns.get(fld, fld)
                soft = {v for v in vals - keys if len(loose_keys.get(_SEP.sub("", str(v)), [])) == 1
                        or wide[_norm_id(v)] == 1} if hit > len(vals & keys) else set()
                miss = sorted(vals - keys - soft)[:3]
                if hit == 0:
                    msg = (f"「{child}」的 {fld}（列「{col}」）取值和「{owner}」的主键 {fld} 一个都对不上："
                           f"本表如 {sorted(vals)[:3]}，「{owner}」如 {sorted(keys)[:3]}。多半是映射错了列，"
                           f"或编号要由几列拼成；先 read_sheet 看清是哪一列（没有表头的列也能选，名字见表头列表），不要拿别的列顶替")
                    (bad if child == name else loose).append(msg)
                elif hit < len(vals) / 2:
                    loose.append(f"「{child}」的 {fld} 只有 {hit}/{len(vals)} 个取值能在「{owner}」里找到（对不上的如 {miss}），"
                                 f"对不上的行挂不到任何{owner}上；确认列和编号写法（空格、大小写、前导 0）")
                if hit < len(vals):
                    better = self._better_owner(child, fld, vals, hit, owner)
                    if better:
                        (bad if hit == 0 and child == name else loose).append(better)
                    swap = self._better_combine(child, fld, vals, hit, owner)
                    if swap:
                        sig = ("swap", child, owner, swap)
                        seen = self.__dict__.setdefault("_swap_seen", set())
                        (loose if sig in seen else bad).append(swap)
                        seen.add(sig)
        except Exception:      # 取值失败不影响保存
            pass
        return bad, loose

    def _better_combine(self, child: str, fld: str, vals: set, hit: int, owner: str) -> str:
        """「owner」的编号由几列合成（combine），其中一列换成同一类的另一列（如 客户编码 ↔ 送达方客户、两列同名的客户简称）后，
        「child」能对上的明显更多、而且全部对上：多半是合成编号时选错了列。按数据指出换哪一列。"""
        from bonus_agent.skills.link_suggest import kind
        m = self.mapping.get(owner)
        if not m or not m.combine or m.columns.get(fld) not in m.combine:
            return ""
        st = self.inv.sheet(f"{Path(m.file).name}/{m.sheet}")
        if st is None:
            return ""
        new = m.columns[fld]
        cols = list(m.combine[new])
        opts = [[(i, h) for h in st.headers if h and h not in cols and kind(h) == kind(c)] for i, c in enumerate(cols) if kind(c)]
        singles = [o for g in opts for o in g]
        tries = [(s,) for s in singles] + [(a, b) for a, b in itertools.combinations(singles, 2) if a[0] != b[0] and a[1] != b[1]]
        best, reach = None, set()
        for swaps in tries:                     # 换一列或同时换两列（如客户编码和客户简称都选错）
            alt_cols = list(cols)
            for i, h in swaps:
                alt_cols[i] = h
            try:
                got = vals & set(self._values(owner, fld, {**m.combine, new: alt_cols}))
            except Exception:
                continue
            reach |= got
            if best is None or len(got) > len(best[1]) or (len(got) == len(best[1]) and len(swaps) < len(best[0])):
                best = (swaps, got)
        try:
            reach |= vals & set(self._values(owner, fld))
        except Exception:
            pass
        # 只比“换列后能对上的”这部分（参考表跨期间、多出别的客户时，其余取值怎么换都对不上，不算在内）
        n = len(reach)
        if not best or len(best[1]) < n or len(best[1]) - hit < max(2, n * 0.05):
            return ""
        swaps, got = best[0], len(best[1])
        how = "、".join(f"「{cols[i]}」换成「{h}」" for i, h in swaps)
        return (f"「{owner}」的编号 {fld} 由 {'+'.join(cols)} 合成，「{child}」的取值只对上 {hit} 个；"
                f"把{how}（同一张表里同一类的列）后能对上 {got} 个（共 {len(vals)} 个）。多半是合成编号时选错了列："
                f"重新 define_dataset「{owner}」（以及用同样几列合成编号、挂在它下面的表），combine 里改用新列。"
                f"确实应该用原来的列的（材料原文写明了），再提交一次就会保存，并在 note 里写明依据")

    def _better_owner(self, child: str, fld: str, vals: set, hit: int, owner: str) -> str:
        """挂到「owner」上有取值对不上，而另一张表的某个字段能对上更多（全部或明显更多）：多半挂错了表
        （如两张参考表互相挂，其实都该按客户挂到明细的客户上）。按数据找出对得最好的表和字段，告诉模型。"""
        best = None
        for n, o in self.datasets.items():
            if n in (child, owner):
                continue
            for f, fd in o.fields.items():
                if fd.type not in ("id", "text"):
                    continue
                try:
                    got = len(vals & set(self._values(n, f)))
                except Exception:
                    continue
                if got > hit and (best is None or got > best[2]):
                    best = (n, f, got)
        if not best or best[2] < max(hit + 1, len(vals) * 0.8):
            return ""
        n, f, got = best
        o = self.datasets[n]
        how = (f"把这张表的 {fld} 对应到「{n}」的主键，写 link={f}（字段名改成 {f}，column 不变）" if o.key == f else
               f"「{n}」的 {f} 不是主键：把 {f} 定义成一个实体（每个 {f} 一行的表，key={f}，或在「{n}」所在层级之上加一层），"
               f"这张表和「{n}」都按 {f} 挂上去，不要两张参考表互相挂")
        return (f"「{child}」的 {fld} 挂在「{owner}」上只对上 {hit}/{len(vals)} 个，而「{n}」的字段 {f} 能对上 {got}/{len(vals)} 个："
                f"多半挂错了表。{how}；对不上的少数编号再按材料核对或问财务")

    def _relation_hints(self, name: str) -> list[str]:
        """程序按数据判断的关联问题：编号列取值是别的表的主键却没同名、link 找不到被关联的表、该写 key 的没写。"""
        d, out = self.datasets[name], []
        keys = {o.key: n for n, o in self.datasets.items() if o.key and n != name}
        try:
            for f, fd in d.fields.items():
                if fd.type not in ("id", "text") or f == d.key:
                    continue
                vals = set(self._values(name, f))
                if not vals:
                    continue
                for k, n in keys.items():
                    if k != f and k not in d.fields and vals <= set(self._values(n, k)):
                        out.append(f"字段 {f} 的取值都是「{n}」的主键 {k}（如 {sorted(vals)[0]}）。要和「{n}」关联，"
                                   f"请把这个字段命名为 {k}（column 不变）" + ("，并写 link" if not d.link and not d.key else ""))
            if d.link and d.link not in keys and not any(d.link == o.link for n, o in self.datasets.items() if n != name):
                own = [n for n, o in self.datasets.items() if n != name and d.link in o.fields]
                out.append(f"link={d.link} 目前没有以 {d.link} 为主键的表" + (
                    f"；「{own[0]}」有 {d.link} 列，如果它每行一个 {d.link}，把它重新定义为 key={d.link} 的实体表"
                    if own else "；它应该是某个层级（如部门、小组、个人）或关联实体的主键"))
            if not d.key and not d.link:
                ids = [f for f in d.fields if f in keys]
                if ids:
                    out.append(f"这张表有 {ids[0]} 字段却没写 link，会被当作公司级表；按 {ids[0]} 挂到「{keys[ids[0]]}」上请写 link={ids[0]}")
            for n, o in self.datasets.items():
                if n != name and o.link and o.link in d.fields and d.key != o.link and o.link not in keys:
                    vals = self._values(name, o.link)
                    if vals and len(set(vals)) == len(vals):
                        out.append(f"「{n}」按 {o.link} 关联，而本表每行一个不同的 {o.link}：本表应写 key={o.link}（成为关联实体）")
        except Exception:      # 提示只是辅助，取值失败不影响保存
            pass
        return out

    def remove_dataset(self, name: str) -> str:
        if name not in self.datasets:
            raise ToolError(f"没有数据表「{name}」")
        for review in self.workflow.get('references', {}).values():
            if review.get('spec_state') != 'population_difference':
                continue
            checks = review.get('report', {}).get('population', {}).get('checks', [])
            if (any(c.get('scope') == 'rows:' + name and c.get('status') == 'FAIL' for c in checks)
                    and review.get('version') == self._flow().version('basis')):
                raise ToolError(f'「{name}」正在核对原表取数差异，删除整表会使已编译的核算中断。'
                                '先运行 review_basis 核对独立声明和差异原行；原文证实生产映射有误时用 update_dataset 原子更正。')
        del self.datasets[name], self.mapping[name]
        self.untested |= set(self.schemes)
        return f"已删除「{name}」"

    # ---- 规则（可以有多个方案，"共用" 方案合并进每个方案） ----
    def _planned_schemes(self) -> list[str]:
        """分阶段流程里 plan_calculation 声明的方案（没有计划时为空）。"""
        return list(((self.workflow or {}).get('plan') or {}).get('schemes') or []) if self.staged else []

    def _scheme(self, scheme: str | None, *, for_write: bool = False) -> str:
        planned = self._planned_schemes()
        if scheme:
            if not for_write and scheme not in self.schemes:
                raise ToolError(f"没有方案「{scheme}」，已有方案：{self.schemes or '无'}")
            if for_write and planned and scheme != SHARED and scheme not in planned and scheme not in self.schemes:
                # 写进计划外的方案会让编译公式时“已声明方案与计划不一致”，实测因此连续被拦、判为卡住
                raise ToolError(f"未保存：方案「{scheme}」不在计划里，计划的方案是 {planned}。写到计划里的方案"
                                + ("（只有一个方案时 scheme 可省略）" if len(planned) == 1 else "")
                                + "；确实要增加方案，先依据原文用 plan_calculation 调整计划")
            return scheme
        if for_write and len(planned) == 1:
            return planned[0]      # 省略 scheme 时写到计划里唯一的方案，不另建计划外的“默认”方案
        if for_write and len(planned) > 1 and len(self.schemes) != 1:
            raise ToolError(f"计划里有多个方案 {planned}，请用 scheme 指定写到哪一个")
        if for_write or not self.schemes:
            return self.schemes[0] if len(self.schemes) == 1 else DEFAULT_SCHEME
        if len(self.schemes) == 1:
            return self.schemes[0]
        raise ToolError(f"有多个方案 {self.schemes}，请用 scheme 指定")

    @property
    def schemes(self) -> list[str]:
        """要计算的方案（不含共用部分）。"""
        return [s for s in self.drafts if s != SHARED]

    def set_rules(self, scheme: str | None = None, bindings: list[dict] | None = None, **parts) -> str:
        name = self._scheme(scheme, for_write=True)
        if name == SHARED and parts.get("pool") is not None:
            raise ToolError("pool 是每个方案自己的，不能写在共用部分")
        if self.staged and parts.get('pool') is not None:
            from bonus_agent.construction import TaskBoard
            from bonus_agent.funding_plan import pool_input_gap

            if gap := pool_input_gap(TaskBoard(self), name):
                raise ToolError(gap['message'])
        temp = _temp_wording(parts, self._corpus)
        if temp:      # 为了让试算通过写的临时口径：算出来的数没有意义，还会被当成结果
            raise ToolError(f"未保存：规则里写了「{temp}」。规则只能按材料和财务答复写，不能用临时、假设的口径凑出试算结果。"
                            "口径不清楚就 ask_question，受影响的部分等答复后再写，先做不受影响的部分")
        draft = json.loads(json.dumps(self.drafts.get(name, {})))
        for k in ("tables", "variables"):
            for n, v in (parts.get(k) or {}).items():
                if v is None:
                    draft.setdefault(k, {}).pop(n, None)
                else:
                    draft.setdefault(k, {})[n] = v
        for k in ("pool", "allocation", "payout", "offsets", "checks", "patches", "revisions", "report"):
            if parts.get(k) is not None:
                draft[k] = parts[k]
        for lv in draft.get("allocation") or []:       # 最上层不需要权重，模型常写成 null
            if isinstance(lv, dict) and lv.get("weight") is None:
                lv["weight"] = ""
        try:
            _revisions(draft.get("revisions"), strict=True)
            targets = (self.schemes or [SHARED]) if name == SHARED else [name]   # 还没有方案时也先校验共用部分的格式
            rss = {t: self._ruleset(t, {**self.drafts, name: draft}) for t in targets}
        except (ValidationError, ValueError) as e:
            hint = ""
            for k in ("variables", "tables"):
                v = draft.get(k)
                if isinstance(v, dict) and ("expr" in v or "kind" in v):
                    hint += f"\n{k} 要写成 {{名字: {{...}}}}，每一项以名字为键，如 {{\"emp_sales\": {{\"expr\": \"...\", \"scope\": \"个人\"}}}}"
            raise ToolError(f"规则格式不对，未保存：{str(e)[:2500]}{hint}") from None
        broken = _broken_exprs(rss.values())
        if broken:       # 式子解析不了就不保存：存进去之后试算、查询都会报同一个错，又不知道是哪一条
            raise ToolError("未保存：这些式子解析不了，改好后再一起提交（其余部分也没保存）：\n"
                            + "\n".join(f"- {w}：{m}" for w, m in broken[:6]))
        # Validate proposed evidence against the proposed rules before committing either side.
        if bindings:
            import copy
            preview = copy.copy(self)
            preview.drafts = copy.deepcopy({**self.drafts, name: draft})
            preview.facts = [f.model_copy(deep=True) for f in self.facts]
            preview.bind_facts(bindings)
            draft = preview.drafts[name]
        planned = self._planned_schemes()
        if planned and name != SHARED and name not in planned and not any(draft.values()):
            # 计划外的方案（如早先省略 scheme 时建的“默认”）清空后就去掉，不再挡住编译公式
            self.drafts.pop(name, None)
            self.untested.discard(name)
            return f"已去掉计划外的空方案「{name}」；现有方案 {self.schemes}，计划 {planned}。"
        if draft == self.drafts.get(name) and (not bindings or preview.facts == self.facts):
            return "no-op：规则完全相同，没有保存新版本或触发重算；继续处理当前验证缺口。"
        self.drafts[name] = draft
        if bindings:
            self.facts = preview.facts
        deleted = {(section, key) for section in ('tables', 'variables')
                   for key, value in (parts.get(section) or {}).items() if value is None}
        detached = fx.detach_targets(self.facts, name, deleted, {s: self._merged(s) for s in self.schemes})
        self.untested |= set(targets) - {SHARED}
        out = [f"已保存{'共用部分' if name == SHARED else f'方案「{name}」'}。"]
        if detached:
            out.append(f'已同步清理指向本次删除对象的{detached}条绑定；原文参数仍保留，继续绑定到正确位置。')
        self.last_blocking = set()
        from bonus_agent.construction import TaskBoard
        from bonus_core.dsl.validator import basis_rules, validate_basis
        basis_phase = self.staged and TaskBoard(self).phase() == 'basis'
        for t, rs in rss.items():
            full = self._merged(t)
            issues = self._validate(t, rs)
            deferred = []
            if basis_phase:
                full_issues, full_static = issues, lint.static_gates(rs)
                selected = basis_rules(rs)
                issues = validate_basis(rs)
                issues += [i for i in self._validate(t, selected)
                           if i.severity == 'blocking' and i.code == 'global_in_level']
                current = {(i.code, i.where, i.message) for i in issues if i.severity == 'blocking'}
                deferred = [str(i) for i in full_issues if i.severity == 'blocking'
                            and (i.code, i.where, i.message) not in current]
                current_static = set(lint.static_gates(selected))
                deferred += [message for key, message in full_static if (key, message) not in current_static]
                rs = selected
            if "pool" not in full:
                issues = [i for i in issues if i.where != "pool"]
            later = ""
            if not full.get("allocation"):     # 还没写分配层级：层级名的 scope 先不算错，写好 allocation 后再校验
                wait = sorted({m.group(1) for i in issues if i.code == "scope_bad"
                               for m in [re.search(r"scope「([^」]*)」", i.message)] if m})
                issues = [i for i in issues if i.code not in ("no_levels", "scope_bad")]
                later = ("还没有分配层级（allocation）" + (f"，用到的层级 {'、'.join(wait)} 先记下" if wait else "")
                         + "；写好 allocation 后再完整校验。")
            if t == SHARED:     # 只有共用部分时，引用的变量可能由各方案自己定义（如共用的分配层级用各方案的权重变量）：先记下，合并后再校验
                names_later = sorted({m.group(1) for i in issues if i.code == "name_unknown"
                                      for m in [re.search(r"无法识别的名字 (\S+)", i.message)] if m})
                issues = [i for i in issues if i.code != "name_unknown"]
                if names_later:
                    later += (f"共用部分引用的 {'、'.join(names_later)} 还没有定义：如果由各方案自己定义，写入各方案后会合并校验；"
                              "否则在共用部分的 variables 里补上。")
            blocking = [str(i) for i in issues if i.severity == "blocking"]
            static = lint.static_gates(rs)
            blocking += [message for _, message in static]
            self.last_blocking |= {(t, 'static', key) for key, _ in static}
            warns = [str(i) for i in issues if i.severity == "warning"]
            head = f"「{t}」" + ("（尚未设定 pool）" if "pool" not in full else "")
            self.last_blocking |= {(t, i.code, i.where) for i in issues if i.severity == "blocking"}
            if blocking:
                out.append(head + "静态校验发现问题，需要修正：\n" + "\n".join(f"- {e}" for e in blocking)
                           + fixes.hints([i for i in issues if i.severity == "blocking"]))
            else:
                out.append(head + ("基础阶段静态校验通过。" if basis_phase else "静态校验通过。")
                           + ("\n提示：\n" + "\n".join(f"- {w}" for w in warns) if warns else ""))
            if later:
                out.append(later)
            if deferred:
                out.append('后续分配阶段检查延期，当前基础公式保存不以这些问题判失败；人员分配前仍须全部通过：\n'
                           + '\n'.join(f'- {message}' for message in dict.fromkeys(deferred)))
            warnings = lint.compile_warnings(rs)
            if warnings:
                out.append('结构提示：\n' + '\n'.join(warnings[:3]))
        tiers = [_tier_text(n, t) for n, t in (parts.get("tables") or {}).items() if isinstance(t, dict) and t.get("kind") == "tier"]
        if tiers:
            out.append("阶梯表按下面的意思计算，请和材料原文逐档核对：\n" + "\n".join(f"- {t}" for t in tiers if t))
        if not self.schemes:
            out.append("还没有具体方案；用 set_rules(scheme=方案名, pool=...) 写入各方案后再完整校验。")
        return "\n".join(out)

    def _merged(self, scheme: str, drafts: dict | None = None) -> dict:
        drafts = self.drafts if drafts is None else drafts
        base, own = drafts.get(SHARED, {}), drafts.get(scheme, {})
        out = {k: v for k, v in base.items() if k not in ("tables", "variables")}
        for k in ("tables", "variables"):
            if base.get(k) or own.get(k):
                out[k] = {**base.get(k, {}), **own.get(k, {})}
        out.update({k: v for k, v in own.items() if k not in ("tables", "variables")})
        return out

    def _scheme_datasets(self, scheme):
        """A confirmed funding scheme may keep its original input membership."""
        assigned = self.workflow.get('scheme_datasets', {}).get(scheme)
        if assigned is None:
            return self.datasets
        return {name: dataset for name, dataset in self.datasets.items() if name in assigned}

    def _ruleset(self, scheme: str | None = None, drafts: dict | None = None) -> RuleSet:
        scheme = scheme or self._scheme(None)
        draft = {k: v for k, v in self._merged(scheme, drafts).items() if k != "revisions"}
        ext = Extraction.model_validate({"pool": {"expr": "0"}, "allocation": [], **draft})
        return RuleSet(name=scheme if scheme != DEFAULT_SCHEME else (self.summary[:30] or "智能体草稿"),
                       version="agent-draft", datasets=self._scheme_datasets(scheme), **ext.model_dump(exclude={"questions"}))

    def _data(self, rs: RuleSet):
        self._check_source_version()
        data, issues = apply_mapping(rs, self.data_files, self.mapping, self.period)
        blocking = [i for i in issues if i.severity == "blocking"]
        if blocking:
            raise ToolError("数据问题：\n" + "\n".join(f"- {i}" for i in blocking[:8]))
        from bonus_agent.contracts import identity_conflicts
        conflicts = identity_conflicts(rs, data, self.mapping)
        if conflicts:
            raise ToolError("数据身份校验失败，不能静默跳过：" + json.dumps(conflicts, ensure_ascii=False))
        return data, issues

    def trial_run(self, scheme: str | None = None) -> str:
        from bonus_core.dsl.phases import funding_only

        if not self.datasets:
            raise ToolError("还没有定义数据表")
        names = [self._scheme(scheme)] if scheme or len(self.schemes) <= 1 else self._order(self.schemes)
        parameters = self.validate_parameters()
        out = []
        if parameters["gaps"] or parameters["errors"]:
            out.append("【草稿试算：参数预检未通过，不推进验收阶段】先修复来源、类型和绑定缺口："
                       + json.dumps(parameters, ensure_ascii=False))
        for name in names:
            draft = self._merged(name)
            if "pool" not in draft or (not draft.get("allocation") and not funding_only(self._ruleset(name))):
                raise ToolError(f"方案「{name}」的规则还缺 pool 或 allocation")
            out.append(self._trial(name))
        return "\n\n".join(out)

    def _deps(self, name: str) -> set[tuple[str, str]]:
        """方案引用的其他方案（修订）：规则里 scheme_paid("方案", "修订") 的参数。"""
        out: set[tuple[str, str]] = set()

        def walk(v):
            if isinstance(v, str):
                out.update((m[0], m[1] or "R0") for m in SCHEME_REF.findall(v))
            elif isinstance(v, dict):
                for x in v.values():
                    walk(x)
            elif isinstance(v, list):
                for x in v:
                    walk(x)
        walk(self._merged(name))
        return out

    def _order(self, names: list[str]) -> list[str]:
        """被引用的方案排在前面。"""
        out: list[str] = []

        def visit(n, path):
            if n in out:
                return
            if n in path:
                raise ToolError(f"方案之间循环引用：{' → '.join(path + [n])}")
            for d, _ in sorted(self._deps(n)):
                if d in self.schemes:
                    visit(d, path + [n])
            out.append(n)
        for n in names:
            visit(n, [])
        return [n for n in out if n in names]

    def _refs(self, name: str, _path: tuple = ()) -> dict[str, Result]:
        """本方案引用的其他方案结果；还没试算或改过的，先试算。"""
        refs = {}
        for s, rev in sorted(self._deps(name)):
            if s == name or s in _path:
                raise ToolError(f"方案「{name}」不能引用自己或形成循环引用（{s}）")
            if s not in self.schemes:
                raise ToolError(f"方案「{name}」引用了不存在的方案「{s}」，现有方案：{self.schemes}")
            if s in self.untested or s not in self.results:
                self._trial(s, _path + (name,))
            if rev not in self.results[s]:
                raise ToolError(f"方案「{name}」引用了「{s}」的修订 {rev}，但该方案只有 {list(self.results[s])}")
            refs[f"{s}/{rev}"] = self.results[s][rev]
        return refs

    def _validate(self, scheme: str, rs: RuleSet) -> list[Issue]:
        """静态校验；全局变量在某层按对象引用、又没明确写 scope 的，必须先处理（写明 scope），不能只当提示。"""
        variables = self._merged(scheme).get("variables") or {}
        out = []
        for i in validate(rs):
            m = re.match(r"变量 (\S+) 没写 scope", i.message) if i.code == "global_in_level" else None
            if m and "scope" not in (variables.get(m.group(1)) or {}):
                i = Issue.block(i.code, i.message + "。必须明确写 scope（要全公司合计就写 scope: global）", i.where)
            out.append(i)
        return out

    def _trial(self, name: str, _path: tuple = ()) -> str:
        self._check_source_version()
        if self.staged:
            self._flow().guard_allocation(name)
        rs = self._ruleset(name)
        guard = [str(i) for i in self._validate(name, rs) if i.code == "global_in_level" and i.severity == "blocking"]
        if guard:
            raise ToolError(f"方案「{name}」试算前需要修正：\n" + "\n".join(f"- {g}" for g in guard))
        version = self._calculation_version()
        if name in self.results and self._trial_versions.get(name) == version:
            self.untested.discard(name)
            spot = '\n'.join(line for line in self._trial_details.get(name, '').splitlines() if line.startswith('抽查'))
            return (f"no-op：方案「{name}」规则与数据没有变化，复用已有试算，奖金池 "
                    + self.results[name]["R0"].pool + "。继续处理验证缺口；重复试算不会消除证据或业务问题。"
                    + (f'\n已有试算的抽查：\n{spot}' if spot else ''))
        data, issues = self._data(rs)
        refs = self._refs(name, _path)
        try:
            eng = Engine(rs, data, refs, self.period)
            res = {"R0": eng.compute()}
            done: list[Adjustment] = []
            for rev in _revisions(self._merged(name).get("revisions")):
                done += [Adjustment(a["node"], Decimal(str(a["amount"])), reason=a.get("reason", ""), id=a.get("id", ""),
                                    created_at=f"{len(done) + i:06d}") for i, a in enumerate(rev["adjust"])]
                res[rev["name"]] = eng.compute(list(done))
        except EngineError as e:
            raise ToolError(f"方案「{name}」试算失败：\n" + "\n".join(f"- {i}" for i in e.issues[:8]) + fixes.hints(e.issues)
                            + self._unmatched_text(e.issues)) from None
        except (EvalError, AdjustConflict, ValueError) as e:
            raise ToolError(f"方案「{name}」试算失败：{e}") from None
        prev = self.results.get(name, {}).get("R0")
        self.results[name] = res
        self.read_nums[name] = fx.data_numbers(rs, data)
        self.untested.discard(name)
        self.untested |= {s for s in self.schemes if s != name and name in {d for d, _ in self._deps(s)}}  # 引用本方案的要重算
        base = res["R0"]
        if self.staged:
            try:
                self._flow().check_basis_result(name, rs, base)
            except ToolError:
                self.results.pop(name, None)
                self.untested.add(name)
                raise
        lines = [f"方案「{name}」金额试算执行完成（尚未验收）。奖金池 {fmt(Decimal(base.pool))} 元（精确值 {base.pool_exact}）"]
        if prev is not None and Decimal(prev.pool) != 0 and Decimal(base.pool) != 0:
            k = abs(Decimal(base.pool) / Decimal(prev.pool))
            if k >= 10 or k <= Decimal("0.1"):       # T3：改了分档表，奖金池从十几万变成一千多亿，没人发现
                lines.append(f"⚠ 奖金池从上次试算的 {fmt(Decimal(prev.pool))} 变成 {fmt(Decimal(base.pool))}，差了 {k:.1f} 倍。"
                             "多半是刚改的部分写错了（百分号、单位、分档表的上下限、表达式）；先核对刚改的地方，不要在这个结果上继续")
        if base.totals:
            lines.append("汇总核算：" + "；".join(f"{n} {fmt(Decimal(v))}" for n, v in base.totals))
        if base.people:
            top = sorted(base.people, key=lambda o: -Decimal(o["final"]))
            lines.append(f"分配人员 {len(top)} 行：" + "；".join(f"{o['name']} {fmt(Decimal(o['final']))}" for o in top[:12])
                         + ("……" if len(top) > 12 else ""))
        for lv in base.levels:
            ns = sorted((n for n in base.nodes.values() if n.level == lv), key=lambda n: -float(n.final))
            if not ns:
                lines.append(f"「{lv}」0 个：这一层没有任何对象，没有人能分到钱。核对这一层的数据表、映射和筛选条件")
                continue
            total = sum(float(n.final) for n in ns)
            zero = sum(1 for n in ns if float(n.final) == 0)
            top = "，".join(f"{n.id}（{n.label}）{fmt(Decimal(n.final))}" for n in ns[:8])
            lines.append(f"「{lv}」{len(ns)} 个，合计 {total:,.2f}，为 0 的 {zero} 个；最多的：{top}"
                         + ("……" if len(ns) > 8 else "") + f"；最少的：{ns[-1].id} {fmt(Decimal(ns[-1].final))}")
        for lv in base.levels:                          # 抽查：每层取一个中间对象，列出权重代入后的数值
            ns = sorted((n for n in base.nodes.values() if n.level == lv), key=lambda n: float(n.final))
            nid = ns[len(ns) // 2].id if ns else ""
            tr = base.traces.get(f"{nid}/权重")
            while tr is not None and tr.expr.isidentifier() and f"{nid}/{tr.expr}" in base.traces:   # 权重直接写成变量名时展开
                tr = base.traces[f"{nid}/{tr.expr}"]
            if tr is not None and tr.rendered != tr.expr:
                lines.append(f"抽查「{lv}」{tr.id}：{tr.rendered[:400]} = {tr.value}")
        for rev, r in list(res.items())[1:]:
            changed = [k for k, n in r.nodes.items() if n.final != base.nodes[k].final]
            lines.append(f"修订 {rev}：{len(changed)} 个对象金额变化，奖金池 {fmt(Decimal(r.pool))}；"
                         + "，".join(f"{k} {fmt(Decimal(base.nodes[k].final))}→{fmt(Decimal(r.nodes[k].final))}"
                                    for k in changed[:6]))
        held = sum(float(p.held) for p in base.payouts.values())
        if base.payouts:
            rows = base.payout_rows()
            paid = sum(Decimal(p.paid) for p in rows)
            off = sum(Decimal(p.offset or 0) for p in rows)
            ded = sum(Decimal(getattr(p, "deducted", 0) or 0) for p in rows)
            over = sum(Decimal(p.overpaid or 0) for p in rows)
            lines.append(f"发放：本次实发合计 {paid:,.2f}，暂缓合计 {held:,.2f}"
                         + (f"，已发（预发）合计 {off:,.2f}，其中实际抵扣 {ded:,.2f}、超发待核对 {over:,.2f}"
                            f"（勾稽：应得 = 本次实发 + 暂缓 + 实际抵扣）" if off or over else ""))
            if base.rollups:
                rs_ = sorted(base.rollups.values(), key=lambda r: r.key)
                lines.append(f"按「{rs_[0].entity}」汇总后抵扣：{len(rs_)} 个；"
                             + "，".join(f"{r.key}（{r.label}）可发上限 {fmt(Decimal(r.cap))} 抵扣 {fmt(Decimal(r.deducted))} "
                                        f"实发 {fmt(Decimal(r.paid))}" + (f" 超发 {fmt(Decimal(r.overpaid))}" if Decimal(r.overpaid) else "")
                                        for r in rs_[:8]) + ("……" if len(rs_) > 8 else ""))
            if held == 0 and any(p.get("pay_ratio") or p.get("hold_ratio") for p in self._merged(name).get("payout") or []):
                lines.append("请核对：写了按比例发放，但所有对象都全额可发、暂缓为 0。比例的分子分母是否写反"
                             "（如应为 回款 ÷ 销售），筛选条件是否对")
        if refs:
            lines.append("引用：" + "、".join(refs))
        mismatch = self._period_mismatch(name)
        if mismatch:
            lines.append("请核对：" + mismatch)
        warns = [str(i) for i in list(issues) + list(base.issues) if i.severity == "warning"]
        if warns:
            lines.append("数据提示：\n" + "\n".join(f"- {w}" for w in warns[:8]))
        heads = {f"{n}.{f}": f"{m.sheet or ''} {c}" for n, m in self.mapping.items() for f, c in m.columns.items()}
        others = {w for k, d in self.drafts.items() if k != name
                  for w in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", json.dumps(d, ensure_ascii=False))}
        elsewhere: set[str] = set()
        for s in self.schemes:          # 共用的参数表、变量只要有一个方案用到就不算没用
            if s != name:
                try:
                    elsewhere |= lint.reached(self._ruleset(s))
                except Exception:
                    pass
        tables = self._merged(name).get('tables') or {}
        tier_quotes = {}
        corpus = self._corpus()
        for table, definition in tables.items():
            if definition.get('kind') != 'tier':
                continue
            for source in definition.get('sources', ()):
                doc, quote, page = source['doc'], source['quote'], source.get('page')
                if (not cl.check_quote(doc, quote, corpus)
                        and (page is None or page in self._quote_pages(quote, self._page_texts(doc)))):
                    tier_quotes.setdefault(table, []).append(quote)
        for clause in self.clauses:
            linked = [ref.removeprefix('tables.') for ref in cl.refs(clause.where) if ref.startswith('tables.')]
            linked = [table for table in linked if table in tables and tables[table].get('kind') == 'tier']
            if linked and not cl.check_quote(clause.file, clause.quote, corpus):
                for table in linked:
                    tier_quotes.setdefault(table, []).append(clause.quote)
        generated_values = {}
        for dataset_name, dataset in rs.datasets.items():
            mapping = self.mapping.get(dataset_name)
            transform = (mapping.unpivot or {}) if mapping else {}
            generated = {pattern.replace('{label}', label) for pattern in (transform.get('blank'), transform.get('remainder'))
                         if pattern for label in transform.get('columns', [])}
            for fld in dataset.fields or {}:
                current = generated if mapping and mapping.columns.get(fld) == transform.get('value') else set()
                # A field shared by two data sources only has their common generated values.
                generated_values[fld] = generated_values.get(fld, current) & current
        rep = self.lint[name] = lint.check(rs, data, self._rule_text(), base.traces, sourced=self._sources_readable(),
                                           headers=heads, tiers=base.tier_stats, used_elsewhere=others,
                                           coverage=base.coverage, reached_elsewhere=elsewhere,
                                           said=self._finance_said(), tier_quotes=tier_quotes,
                                           table_percentages=fx.table_percentage_evidence(tables, self.facts, name),
                                           generated_values=generated_values)
        from bonus_agent.contracts import ratio_default_gaps
        for path, message in ratio_default_gaps(rs):
            rep.gates.append(message)
            rep.keys.append(f"计算契约 {path}")
        from bonus_core.data.population import gaps as population_gaps
        for entity, message in population_gaps(rs, data, self.mapping):
            rep.gates.append(message)
            rep.keys.append(f"对象范围 {entity}")
        for g, k in [*self._currency_gates(rs), *self._exclusion_gates(rs)]:
            rep.gates.append(g)
            rep.keys.append(k)
        tidy = self._tidy_text()
        if tidy:
            rep.warns.append(tidy + "；试错时建的临时表、旧变量请删掉")
        if rep.warns:
            lines.append("程序检查提示：\n" + "\n".join(f"- {w}" for w in rep.warns[:8]))
        gates = self._open_gates(rep)
        if gates:
            lines.append(f"程序检查发现 {len(gates)} 处要处理（finish 前必须改好、问财务，或写进 finish 的 ignored 说明原因）：\n"
                         + "\n".join(f"- {g}" for g in gates[:GATES_SHOWN])
                         + (f"\n……还有 {len(gates) - GATES_SHOWN} 处没列出（先处理上面的，改完再 trial_run 会列出其余的）"
                            if len(gates) > GATES_SHOWN else ""))
        self._trial_details[name] = "\n".join(lines)
        self._trial_versions[name] = version
        return self._trial_details[name]

    def _calculation_version(self) -> str:
        """Hash typed semantics; evidence descriptions cannot invalidate computed money."""
        from pydantic import BaseModel
        import hashlib
        def clean(value):
            if isinstance(value, BaseModel):
                return {k: clean(getattr(value,k)) for k in type(value).model_fields
                        if k not in {'sources','desc','confidence','confirmed_by'}
                        and not (isinstance(value, RuleSet) and k == 'name')}
            if isinstance(value, dict):
                return {k: clean(v) for k,v in value.items()}
            if isinstance(value, (list,tuple)):
                return [clean(v) for v in value]
            return value
        body = {'rules': {s: clean(self._ruleset(s)) for s in self.schemes},
                'mapping': clean(self.mapping), 'period': str(self.period),
                'revisions': {s: self._merged(s).get('revisions') for s in self.schemes},
                'answers': [(q.id,q.text,q.answer,q.withdrawn) for q in self.questions if q.answer not in (None,'')],
                'said':self.said}
        return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()

    def _refresh_result_versions(self):
        if self.results:
            current = self._calculation_version()
            self.untested.update(s for s in self.results if self._trial_versions.get(s) != current)

    def _finance_said(self) -> str:
        """财务自己说过的话：对话原文和各问题的答复。答复只是选了一个选项（很短）时带上问题和选项，
        否则只带答复本身（问题是智能体写的，里面提到“累进”不等于财务说过）。"""
        parts = [self.said]
        for q in self.questions:
            a = str(q.answer or "").strip()
            if not a:
                continue
            short = len(a) <= 12
            parts.append(f"{q.text} {' '.join(q.options)} {a}" if short else a)
        return "\n".join(parts)

    def _unmatched_text(self, issues) -> str:
        """编号在上级表里找不到（link_unmatched）：按表汇总行数和编号；同一批编号第二次还对不上，明确要求去问财务，不要换着法子绕。"""
        groups: dict[tuple[str, str, str], list[str]] = {}
        for i in issues:
            m = re.match(r"「(.+?)」中 (\S+?)=(.*) 在「(.+?)」中找不到", getattr(i, "message", "")) \
                if getattr(i, "code", "") == "link_unmatched" else None
            if m:
                groups.setdefault((m.group(1), m.group(2), m.group(4)), []).append(m.group(3))
        if not groups:
            return ""
        seen = getattr(self, "_unmatched_seen", {})
        self._unmatched_seen = seen
        lines = []
        again = False
        for (tbl, fld, level), keys in groups.items():
            uniq = sorted(set(keys))
            sig = (tbl, fld, level, tuple(uniq[:50]))
            seen[sig] = seen.get(sig, 0) + 1
            again |= seen[sig] >= 2
            lines.append(f"「{tbl}」有 {len(keys)} 行的 {fld} 在「{level}」里找不到（{len(uniq)} 个编号，如 {'、'.join(uniq[:6])}）")
        out = "\n汇总：" + "；".join(lines) + "。"
        for (tbl, fld, level), keys in groups.items():       # 上级表按期间取数、这张表跨期：多半是漏写了 period，别当成编号问题
            d = self.datasets.get(tbl)
            dates = [n for n, f in (d.fields.items() if d else []) if f.type == "date"]
            if d is not None and self.period is not None and not d.period and dates \
                    and any(x.period for n, x in self.datasets.items() if n != tbl):
                out += (f"\n先排除一种常见原因：「{tbl}」有日期字段 {'、'.join(dates)}，却没有写 period，所以其他期间的行也进来了，"
                        f"而「{level}」只取本次核算期间（{self.period.label}）的行。材料说这张表只取核算期间的行（或它本来按期间记录）时，"
                        f"重新 define_dataset 并写 period: \"{dates[0]}\"，不用问财务")
                break
        for (tbl, fld, level), keys in groups.items():       # 别的表能对上更多：多半挂错了表，先改挂法
            try:
                vals = set(self._values(tbl, fld))
                hit = len(vals & set(self._values(level, fld))) if level in self.datasets else len(vals - set(keys))
            except Exception:
                continue
            better = self._better_owner(tbl, fld, vals, hit, level) or self._better_combine(tbl, fld, vals, hit, level)
            if better:
                out += "\n" + better
        if again:
            out += ("\n同一批编号已经第 2 次对不上了。不要再换着改规则或映射绕开，也不要自己决定排除或补录："
                    "编号写法不同（空格、大小写、前导 0）才改映射；否则现在就用 ask_question 问财务这些记录怎么处理"
                    "（问题里写上表名、行数、编号例子，选项如：补录到上级表 / 不参与计算 / 归到某一类），先做不受影响的部分，然后 finish 等答复")
        else:
            out += "先核对编号写法和映射的列；是漏录还是该排除，材料没写就用 ask_question 问财务，不要自己补数据或排除"
        out += ("。财务答复“找不到的不参与 / 按默认值（如系数 1）”时，重新 define_dataset 这张明细表并写 unmatched: \"ignore\"，"
                "按对象取值的地方用 if(count(...) == 0, 默认值, ...) 写出默认值")
        return out

    def _rule_text(self) -> str:
        """规则材料的原文（规则文档、没定义成数据表的工作表、财务的话和答复），程序检查用来找常数和取值的出处。"""
        used = {(m.file, m.sheet) for m in self.mapping.values()}
        parts = [l for f in self.inv.files if f.suffix.lower() not in DATA_SUFFIXES for l in self._lines(f.name)]
        for ref, body in self.inv.sheet_text.items():
            file, sheet = ref.split("/", 1)
            if (file, sheet) not in used and not any(Path(str(a)).name == file and b == sheet for a, b in used):
                parts.append(body)
        parts.append(self.said)
        parts += [f"{q.text} {q.answer or ''}" for q in self.questions]
        return "\n".join(parts)

    def _sources_readable(self) -> str:
        """常数出处能不能核对：没有规则材料，或有图片还没转写时返回原因（常数只提示、不拦）。"""
        if not any(f.suffix.lower() not in DATA_SUFFIXES for f in self.inv.files) and not self.said:
            return "没有规则文档"
        n = sum(1 for d in self.inv.docs for k, b in enumerate([b for b in d.blocks if b.kind == "image"], start=1)
                if f"{d.name}#{k}" not in self.transcripts)
        return f"材料里有 {n} 张图片还没转写" if n else ""

    def _reread_gaps(self, skipped: set[str]) -> list[tuple[str, str]]:
        """执行、覆盖和数值冲突不可豁免；财务答复进入原文后仍须重新算到一致。"""
        from bonus_agent import reread as rr
        res = rr.run(self)
        asked = " ".join(f"{q.text} {q.answer or ''}" for q in self.questions)
        # 独立算式在数据上算出的数和规则不一样（至少两次独立写得一致）：智能体不能自己判定谁对、写进 ignored 放过，
        # 只能改规则，或者把两种算法写给财务定（问题里写明方案名和“奖金池 / 可发比例”）
        # 提问时 related 写了这条的编号就算处理过（按编号认，不靠问题措辞）；措辞里写到也认，作为兜底
        refs = self._asked_refs()
        semantic = [(k, t) for k, t in rr.compare(self, res)
                    if k not in skipped and k not in refs and k.split(" ", 2)[-1] not in asked]
        numeric = rr.calc_gaps(self, res)
        return semantic + numeric

    def _asked_refs(self) -> set[str]:
        """问题 related 里写到的检查项编号（可以用、；, 分隔写多个）。"""
        out = set()
        for q in self.questions:
            if not getattr(q, "withdrawn", ""):
                out |= {r.strip(" 「」[]【】") for r in re.split(r"[、;；,，\n]", q.related or "") if r.strip()}
        return out

    def _open_gates(self, rep) -> list[str]:
        """还没处理的程序检查项：已写进 ignored，或已有问题提到这个取值 / 常数的，算处理过。
        有两类不能由智能体自己放过：照抄数据表的查找表（下一期悄悄算错），只能改规则或问财务；
        已发抵扣写进奖金池（发放表应得、抵扣、超发三列错），写进 ignored 或提问都不算，只能改成 offsets。"""
        skipped = {str(i.get("ref", "")) for i in self.ignored if i.get("rules") == self._rules_print()
                   and not str(i.get("ref", "")).startswith(NO_IGNORE)}
        asked = " ".join(f"{q.text} {q.answer or ''}" for q in self.questions)
        # 每条后面给出写进 ignored 用的 ref（模型自己拼的 ref 常对不上，同一条拦了又拦）
        refs = self._asked_refs()
        pairs = sorted(zip(rep.gates, rep.keys), key=lambda p: _GATE_ORDER(p[1]))   # 会让结果整片算错的排在前面，常数出处排最后
        return [g + (f"〔提问时 related 写「{k}」〕" if k.startswith(NO_IGNORE)
                     else f"〔放过时 ignored 的 ref 写「{k}」，提问时 related 写同样内容〕")
                if not k.startswith(MUST_FIX) else g
                for g, k in pairs
                if k.startswith(MUST_FIX) or (k not in skipped and (k.startswith("名称百分比") or (
                    k not in refs and k.split(" ", 1)[1] not in asked)))]       # 名称百分比：问过、答复过也不算处理，数据里真的拆开才算

    def _period_mismatch(self, name: str) -> str:
        """奖金池和分配权重用的统计期间（日期、period == "Q3" 这类取值）对不上时给出提示，常见于把按季度算的权重放在共用部分、
        年度方案也跟着用了。只提示，不阻断。"""
        full = self._merged(name)
        variables = full.get("variables") or {}

        def periods(expr: str, depth: int = 0) -> set[str]:
            out = set(re.findall(r'"(\d{4}-\d{2}-\d{2})"', expr)) | set(re.findall(r'==\s*"([^"]{1,4})"', expr))
            if depth < 4:
                for n in set(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", expr)) & set(variables):
                    out |= periods(str((variables[n] or {}).get("expr", "")), depth + 1)
            return out
        own = [full.get("pool") or {}] + list(full.get("payout") or []) + list(full.get("offsets") or [])
        pool = periods(" ".join(str(v) for p in own if isinstance(p, dict) for k, v in p.items()
                                if k in ("expr", "pay_ratio", "hold_ratio")))
        weight = periods(" ".join(str(lv.get("weight") or "") for lv in full.get("allocation") or []))
        if pool and weight and not pool & weight:
            src = "（allocation 来自共用部分）" if "allocation" not in self.drafts.get(name, {}) else ""
            return (f"方案「{name}」的奖金池和发放用的期间是 {sorted(pool)}，分配权重用的是 {sorted(weight)}{src}。"
                    "如果权重应按本方案的期间计算，把 allocation 写到这个方案里")
        return ""

    @property
    def result(self) -> Result | None:
        """第一个方案的基准结果（兼容只有一个方案的情况）。"""
        s = self.schemes[0] if self.schemes else None
        return self.results.get(s, {}).get("R0") if s else None

    @property
    def dirty(self) -> bool:
        return bool(self.untested) or not self.schemes or any(s not in self.results for s in self.schemes)

    def explain(self, id: str, scheme: str | None = None, revision: str = "R0") -> str:
        name = self._scheme(scheme)
        res = self.results.get(name, {}).get(revision)
        if res is None:
            raise ToolError(f"方案「{name}」{revision} 还没有试算结果，先 trial_run")
        tr = res.traces
        keys = [k for k in tr if k == id or k.startswith(id + "/")] or [k for k in tr if id in k]
        if not keys:
            raise ToolError(_not_found_hint(id, list(res.nodes) + [k for k in tr if k not in res.nodes]))
        out = []
        for k in keys[:12]:
            t = tr[k]
            out.append(f"{t.id}：{t.expr}\n  = {t.rendered}\n  = {t.value}" + (f"\n  明细行：{', '.join(t.rows[:5])}" if t.rows else ""))
        if id in res.nodes:
            n = res.nodes[id]
            out.append(f"{id} 最终金额 {fmt(Decimal(n.final))}（权重 {n.weight}，上级 {n.parent}）")
        return "\n".join(out)

    def evaluate(self, expr: str, node: str = ROOT_LEVEL, scheme: str | None = None) -> str:
        from bonus_core.dsl.phases import funding_only

        name = self._scheme(scheme) if self.schemes else self._scheme(None, for_write=True)
        # Pre-allocation review must be able to inspect the already calculated
        # project/region/customer indicators without fabricating a recipient tree.
        basis_probe = bool(self.staged and not self._merged(name).get("allocation"))
        if not basis_probe and not self._merged(name).get("allocation") and not funding_only(self._ruleset(name)):
            raise ToolError("需要先用 set_rules 设定 allocation（pool 可以先写 0）")
        # 验算时定义过的辅助变量在 evaluate 里也能用（规则里同名的变量优先），按正式规则的语义计算
        rule_vars = set((self._merged(name).get("variables") or {}))
        extra = {k: v for k, v in _used_helpers(expr, self.check_vars).items() if k not in rule_vars}
        try:
            same_field = self_compares(parse(expr))
        except ExprError:
            same_field = []
        if same_field:
            raise ToolError(f"{'、'.join(dict.fromkeys(same_field))} {SELF_COMPARE_HINT}")
        v, rendered = self._probe(name, expr, node, extra=extra or None, basis=basis_probe)
        return f"{expr} = {rendered} = {fmt(v)}"

    def _probe(self, name: str, expr: str, node: str, helpers: dict | None = None, extra: dict | None = None,
               *, basis: bool = False):
        """在方案的数据上（已应用数据修订、带上引用的其他方案结果）对某个节点计算表达式，和正式计算用同样的数据。
        helpers：独立验算自己定义的辅助变量 {名字: {scope, expr}}，给出时只认这些变量，不带规则里的变量。
        extra：evaluate 用到的已保存辅助变量，加在规则变量旁边，语义和正式计算一样。"""
        key = id(self.results.get(name))           # 试算结果没变时规则和数据也没变，不必重读文件
        hit = self._probe_cache.get(name)
        if not basis and hit and hit[0] == key and name in self.results and name not in self.untested:
            rs, data, patched = hit[1:]
        else:
            rs = self._ruleset(name)
            if not basis:
                data, _ = self._data(rs)
                data, patched = apply_patches(rs, data)
                self._probe_cache[name] = (key, rs, data, patched)
        if helpers is not None:
            try:
                hv = {k: Variable.model_validate(v) for k, v in helpers.items()}
            except ValueError as e:
                raise ToolError(f"辅助变量写法不对：{e}") from None
            hv = {k: v.model_copy(update={"scope": _helper_scope(rs, k, v.scope)}) for k, v in hv.items()}
            rs = rs.model_copy(update={"variables": hv})
        elif extra:
            try:
                ev_ = {k: Variable.model_validate(v) for k, v in extra.items()}
                ev_ = {k: v.model_copy(update={"scope": _helper_scope(rs, k, v.scope)}) for k, v in ev_.items()}
            except (ValueError, ToolError):
                ev_ = {}
            rs = rs.model_copy(update={"variables": {**rs.variables, **ev_}})
        if basis:
            from bonus_core.dsl.phases import basis_rules
            rs = basis_rules(rs, additional_inputs=(expr,))
            data, _ = self._data(rs)
            data, patched = apply_patches(rs, data)
        root, by_level, issues = build_tree(rs, data)
        blocking = [i for i in patched + issues if i.severity == "blocking"]
        if blocking:
            raise ToolError("建树失败：" + "；".join(str(i) for i in blocking[:5]))
        nodes = {n.id: n for n in root.walk()}
        nodes.update({n.id: n for tbl in (root.index or {}).values() for n in tbl.values()})
        if node not in nodes:
            raise ToolError(f"没有节点「{node}」，例：{list(nodes)[:5]}")
        ev = Evaluator(rs, root, by_level, self._refs(name), self.period)
        ev.peer_scope = helpers is not None      # 独立验算：对本层或上层实体表求和按上一层范围取同级（见 Evaluator.peer_scope）
        try:
            v = ev._eval_traced(expr, nodes[node], "probe", "probe").v     # evaluate 也能看文字取值（如编号、状态）
        except (EvalError, ValueError) as e:
            raise ToolError(f"计算失败：{e}") from None
        return v, ev.traces["probe"].rendered

    @staticmethod
    def _independent_declarations(rs: RuleSet, spec: dict) -> RuleSet:
        tables = Extraction.model_validate({"pool": {"expr": "0"}, "allocation": [],
                                            "tables": spec.get("tables") or {}}).tables
        helpers = {key: Variable.model_validate(value) for key, value in (spec.get("helpers") or {}).items()}
        helpers = {key: var.model_copy(update={"scope": _helper_scope(rs, key, var.scope)})
                   for key, var in helpers.items()}
        return rs.model_copy(update={"variables": helpers, "tables": tables})

    def _independent_env(self, name: str, spec: dict, *, basis: bool = False):
        """独立复读写的算式的计算环境：只用它自己的辅助变量和参数表（不带规则的变量和参数表）。写法不对抛 ToolError。"""
        rs = self._ruleset(name)
        if basis:
            from bonus_core.dsl.validator import basis_rules
            rs = basis_rules(rs)
        data, _ = self._data(rs)
        data, patched = apply_patches(rs, data)
        try:
            rs = self._independent_declarations(rs, spec)
            for e in [spec.get("pool"), spec.get("pay_ratio")] + [v.expr for v in rs.variables.values()]:
                if e not in (None, ""):
                    parse(str(e))
        except (ValueError, ExprError) as e:
            raise ToolError(f"写法不对：{str(e)[:400]}") from None
        root, by_level, issues = build_tree(rs, data)
        blocking = [i for i in patched + issues if i.severity == "blocking"]
        if blocking:
            raise ToolError("建树失败：" + "；".join(str(i) for i in blocking[:3]))
        ev = Evaluator(rs, root, by_level, self._refs(name), self.period)
        ev.peer_scope = True
        return rs, root, by_level, ev

    def _independent_people(self, name: str, spec: dict) -> dict[str, Decimal]:
        """Independent recipient totals, including explicitly named pending components."""
        base = self._ruleset(name)
        if not base.report or not base.report.people:
            return {}
        cfg = spec.get('people')
        if not cfg:
            if self.report_required:
                raise ToolError('缺少人员汇总独立验算 people；须按原文明确分配权重与舍入时点')
            return {}
        if not isinstance(cfg, dict) or not isinstance(cfg.get('key'), str):
            raise ToolError('people 须给出 key（人员字段表达式）与 mode（allocation / after_sum / per_record）')
        rs, root, by_level, ev = self._independent_env(name, spec)
        mode = cfg.get('mode', 'allocation')
        if mode == 'allocation':
            weights = cfg.get('weights') or {}
            start = next((i for i, lv in enumerate(rs.allocation) if lv.level == rs.pool.scope), -1)
            missing = [lv.level for lv in rs.allocation[start+1:] if not weights.get(lv.level)]
            if missing:
                raise ToolError(f'人员独立验算缺少这些层的独立权重：{missing}，不能借用主规则权重')
            levels = [lv.model_copy(update={'weight': weights.get(lv.level, '')}) for lv in rs.allocation]
            from bonus_core.dsl.models import Report
            independent = rs.model_copy(update={'allocation': levels,
                'pool': rs.pool.model_copy(update={'expr': str(spec['pool'])}),
                'checks': [], 'patches': [], 'payout': [], 'offsets': [], 'report': Report(people=cfg['key'])})
            data, _ = self._data(base)
            data, issues = apply_patches(base, data)
            if any(i.severity == 'blocking' for i in issues):
                raise ToolError('独立人员验算的数据修订未通过')
            reference = Engine(independent, data, self._refs(name), self.period).compute()
            out = {r['name']: Decimal(r['final']) for r in reference.people}
        elif mode in ('after_sum', 'per_record'):
            leaf = rs.allocation[-1].level
            nodes = by_level.get(leaf) or []
            values = self._independent_eval(ev, str(cfg.get('expr') or ''), nodes, '人员记录金额')
            out = {}
            for n in nodes:
                person = ev._eval_traced(cfg['key'], n, f'{n.id}/复读人员', '复读').v
                if person in (None, ''):
                    raise ToolError(f'独立人员验算的人员字段为空：{n.id}')
                amount = values[n.id]
                if mode == 'per_record':
                    amount = amount.quantize(Decimal('.01'), ROUND_HALF_UP)
                out[str(person)] = out.get(str(person), Decimal(0)) + amount
        else:
            raise ToolError(f'不支持的独立人员舍入方式：{mode}')
        for pending in base.report.pending:
            expr = (spec.get('pending') or {}).get(pending.name)
            if not expr:
                raise ToolError(f'缺少待分配项「{pending.name}」的独立表达式 pending')
            nodes = self._independent_report_nodes(root, by_level, pending.level)
            if not nodes or pending.name in out:
                raise ToolError(f'待分配项「{pending.name}」' + ('和某个人员同名，换一个名字' if pending.name in out else f'所在层级「{pending.level}」没有对象，请核对分配层级、辅助实体和数据范围'))
            out[pending.name] = sum(self._independent_eval(ev, expr, nodes, f'待分配/{pending.name}').values(), Decimal(0))
        return out

    @staticmethod
    def _independent_report_nodes(root, by_level, level):
        if level == 'global':
            return [root]
        return by_level.get(level) or list((root.index or {}).get(level, {}).values())

    def _independent_details(self, name: str, spec: dict, *, basis: bool = False, raw: bool = False) -> dict[str, Decimal]:
        base=self._ruleset(name)
        if basis:
            from bonus_core.dsl.validator import basis_rules
            base = basis_rules(base)
        if not base.report or not base.report.details:
            return {}
        _,root,by_level,ev=self._independent_env(name,spec,basis=basis)
        out={}
        for item in base.report.details:
            expr=(spec.get('details') or {}).get(item.name)
            if not expr:
                raise ToolError(f'缺少对象金额报告「{item.name}」的独立表达式 details')
            nodes=self._independent_report_nodes(root, by_level, item.level)
            if not nodes:
                raise ToolError(f'对象金额报告「{item.name}」所在层级「{item.level}」没有对象，请核对分配层级、辅助实体和数据范围')
            values=self._independent_eval(ev,expr,nodes,f'对象金额/{item.name}')
            out.update({json.dumps([item.name,nid],ensure_ascii=False):(value if raw else value.quantize(Decimal('.01'),ROUND_HALF_UP))
                        for nid,value in values.items()})
        return out

    @staticmethod
    def _independent_eval(ev, expr: str, nodes, label: str) -> dict[str, Decimal]:
        out = {}
        for n in nodes:
            try:
                v = ev.evaluate(expr, n, f"{n.id}/复读{label}", "复读")
            except (EvalError, ValueError) as e:
                error = ToolError(f"{label}在 {n.id} 上算不出来：{str(e)[:300]}")
                if isinstance(e, EvalError) and e.detail_field_binding:
                    helper = next((f['rule_item'] for f in e.frames if f['rule_item'] in ev.rs.variables), None)
                    error.review_binding = {**e.detail_field_binding, 'helper': helper,
                                            'scope': ev.rs.variables[helper].scope if helper else n.level}
                raise error from None
            if isinstance(v, bool) or not isinstance(v, Decimal):
                raise ToolError(f"{label}在 {n.id} 上算出的不是数：{v}")
            out[n.id] = v
        return out

    def _independent_pool(self, name: str, spec: dict, strict: bool = False) -> dict[str, Decimal]:
        """独立复读按材料写的奖金池算式，在奖金池所在层的每个对象上计算。返回 {对象: 金额}；写法不对、算不出来抛 ToolError。
        strict：复读写算式时用，分档表有传入值不在任何一档里（比例悄悄成了 0）也算写法不对，交还复读改。"""
        rs, root, by_level, ev = self._independent_env(name, spec)
        targets = self._independent_report_nodes(root, by_level, rs.pool.scope)
        if not targets:
            raise ToolError('独立奖金池没有核算对象，请核对作用域与原始数据')
        out = self._independent_eval(ev, str(spec["pool"]), targets, "奖金池")
        if strict:
            self._independent_holes(rs, ev)
        return out

    @staticmethod
    def _independent_holes(rs, ev) -> None:
        # 和规则的程序检查同一条：复读的分档表漏了最低一段（如下限 0 又不含下限，传入 0 就不在任何一档），
        # 不交还复读改的话，复读自己算错的数会被当成“规则可能错了”拿去问财务
        holes = lint.tier_holes(rs, ev.tier_stats)
        if holes:
            raise ToolError("；".join(
                f"分档表 {n} 有 {k} 个传入值不在任何一档里（第一档从 {lint._fmt(lo)} 起"
                f"{'、不含下限' if not rs.tables[n].includes_lower(0) else ''}，最小传入值 {lint._fmt(low)}），比例按 0 算了。"
                f"按材料补上这一段：材料规定这些值按第一档算，就在表上写 \"below_first\": \"first\"；规定不发就加一档比例 0"
                for n, lo, k, low in holes))

    def _independent_pay(self, name: str, spec: dict, strict: bool = False) -> dict[str, Decimal]:
        """独立复读按材料写的可发比例（本次可发上限 ÷ 应得），在发放层（最末层）每个对象上计算；没写返回 {}。"""
        if spec.get("pay_ratio") in (None, ""):
            return {}
        rs, root, by_level, ev = self._independent_env(name, spec)
        out = self._independent_eval(ev, str(spec["pay_ratio"]), by_level.get(rs.leaf.level, []), "可发比例")
        if strict:
            self._independent_holes(rs, ev)
        bad = [k for k, v in out.items() if v < 0 or v > 1]
        if bad:
            raise ToolError(f"可发比例要在 0~1 之间，{bad[0]} 上算出 {out[bad[0]]}")
        return out

    def _caps(self, name: str) -> dict[str, tuple[Decimal, Decimal, int]]:
        """规则算出的发放层每个对象：(应得, 可发上限, 发放条件个数)，未修订的 R0。"""
        res = self.results[name]["R0"]
        n = max(1, len(self._ruleset(name).payout))
        return {k: (Decimal(p.final), Decimal(p.cap or p.final), n) for k, p in res.payouts.items()}

    def _var_values(self, name: str, nids: list[str], spec: dict | None = None) -> dict[str, dict[str, Decimal]]:
        """在几个对象上算出每个变量的值：{对象: {变量: 值}}。spec 给出时算独立复读的辅助变量，否则算规则变量。
        算不出来的（如下层变量在上层对象上要先聚合、文字或是否值）跳过。只建一次树，所有变量共用一个计算器。"""
        if spec is not None and spec.get("_verify"):      # 独立验算的辅助变量：和 verify 一样用规则的参数表
            rs = self._ruleset(name)
            data, _ = self._data(rs)
            data, _ = apply_patches(rs, data)
            hv = {k: Variable.model_validate(v) for k, v in (spec.get("helpers") or {}).items()}
            hv = {k: v.model_copy(update={"scope": _helper_scope(rs, k, v.scope)}) for k, v in hv.items()}
            rs = rs.model_copy(update={"variables": hv})
            root, by_level, _ = build_tree(rs, data)
            ev = Evaluator(rs, root, by_level, self._refs(name), self.period)
            ev.peer_scope = True
            names = list(hv)
        elif spec is not None:
            rs, root, by_level, ev = self._independent_env(name, spec)
            names = list(spec.get("helpers") or {})
        else:
            rs = self._ruleset(name)
            data, _ = self._data(rs)
            data, _ = apply_patches(rs, data)
            root, by_level, _ = build_tree(rs, data)
            ev = Evaluator(rs, root, by_level, self._refs(name), self.period)
            names = list(rs.variables)
        nodes = {n.id: n for n in root.walk()}
        nodes.update({n.id: n for tbl in (root.index or {}).values() for n in tbl.values()})
        out: dict[str, dict[str, Decimal]] = {}
        for nid in nids:
            if nid not in nodes:
                continue
            got = out.setdefault(nid, {})
            for v in names:
                try:
                    x = ev.variable(v, nodes[nid]).v
                except Exception:
                    continue
                if isinstance(x, Decimal) and not isinstance(x, bool):
                    got[v] = x
        return out

    def _pool_values(self, name: str) -> dict[str, Decimal]:
        """规则算出的奖金池（未修订的 R0），按奖金池所在层的对象。"""
        res = self.results[name]["R0"]
        scope = self._ruleset(name).pool.scope
        targets = [ROOT_LEVEL] if scope == "global" else [n.id for n in res.nodes.values() if n.level == scope]
        out = {}
        for nid in targets:
            trace = res.traces.get(f"{nid}/奖金池")
            if trace is None or trace.rule_item != "pool":
                raise ToolError(f"奖金池追踪不完整：{nid}，不能判定验算通过")
            out[nid] = Decimal(str(trace.value))
        return out

    # ---- 独立验算 ----
    def verify(self, node: str, expr: str, basis: str, at: str | None = None, scheme: str | None = None,
               amount: str = "应得", helpers: dict | None = None) -> str:
        name = self._scheme(scheme)
        if name in self.untested or name not in self.results:
            raise ToolError(f"方案「{name}」最近修改后还没有试算，先 trial_run")
        if amount not in ("应得", "实发"):
            raise ToolError("amount 写 应得 或 实发")
        if node not in self._amounts(name, amount):
            raise ToolError(f"方案「{name}」没有对象「{node}」的{amount}金额，要验算的对象见工作区状态的“待独立验算”")
        if not basis.strip():
            raise ToolError("basis 写依据的材料原文（条款号或原句）")
        if helpers is not None and not (isinstance(helpers, dict) and all(isinstance(v, dict) for v in helpers.values())):
            raise ToolError('helpers 写成 {"名字": {"scope": "项目", "expr": "..."}}')
        used = _used_helpers(expr, {**self.check_vars, **(helpers or {})})     # 之前定义过的辅助变量直接可用；记录里存全，单独可复算
        rec = {"expr": expr, "at": at or node, "basis": basis.strip(), "amount": amount,
               **({"helpers": used} if used else {})}
        bad = self._verify_mismatch(name, node, rec, explain=True)
        if helpers and not bad.startswith(("验算式写错了", "辅助变量", "验算式算不出来")):
            self.check_vars.update(helpers)      # 写法没问题的辅助变量留着复用（金额对不上时也留着，改哪个就重写哪个）
        if bad:
            raise ToolError(bad)
        self.verified[_verify_key(name, node, amount)] = rec
        note = self._verify_note          # 下面重新比对别的对象会覆盖它，先取出来
        left = self._verify_gaps()
        return (f"验算通过：{node} 的{amount} {note}。"
                + (f"还要验算：{'；'.join(left[:6])}" if left else "程序指定的对象都已验算通过"))

    def _amounts(self, name: str, kind: str) -> dict[str, tuple[Decimal, bool]]:
        """对象 -> (引擎金额, 是否带按份额分配的舍入尾差)。应得取各层对象金额；实发取发放口径（有按人汇总的抵扣时取汇总行）。"""
        res = self.results[name]["R0"]

        def tail(nid):
            n = res.nodes.get(nid)
            return n is not None and Decimal(n.exact).quantize(Decimal("0.01"), ROUND_HALF_UP) != Decimal(n.final)
        if kind == "应得":
            return {k: (Decimal(n.final), tail(k)) for k, n in res.nodes.items()}
        return {r.node_id: (Decimal(r.paid), any(tail(m) for m in getattr(r, "members", [r.node_id])))
                for r in res.payout_rows()}

    def _terminal_samples(self, name):
        """Re-evaluate signed full-review expressions at the requested sample scope."""
        from bonus_agent.recovery import fingerprint
        from bonus_core.dsl.phases import funding_only
        from bonus_core.engine.allocation import round_pool

        rr = self.reread or {}
        version = rr.get('terminal_version')
        result = self.results.get(name, {}).get('R0')
        spec = (rr.get('calc') or {}).get('schemes', {}).get(name)
        if (not self.staged or not version or version != self._flow().version() or not result
                or name in self.untested or not spec):
            return {}
        rs = self._ruleset(name)
        direct = len(rs.allocation) == 1 and rs.allocation[0].level == rs.pool.scope
        if not (funding_only(rs) or (direct and not rs.payout and not rs.offsets)):
            return {}
        targets = self._verify_targets(name)
        key = (name, version, result.input_hash, fingerprint(spec), tuple((n, k) for n, k, _ in targets))
        cache = getattr(self, '_terminal_samples_cache', {})
        if key not in cache:
            expected = {nid: value for nid, (value, _) in self._amounts(name, '应得').items()}
            values = self._independent_pool(name, spec, strict=True)
            cache[key] = {(nid, kind): round_pool(values[nid]) for nid, kind, _ in targets
                          if kind == '应得' and nid in values and round_pool(values[nid]) == expected.get(nid)}
            self._terminal_samples_cache = cache
        return cache[key]

    def _record_terminal_samples(self):
        count = 0
        rr = self.reread or {}
        if not rr.get('terminal_version'):
            return count
        for name, spec in rr['calc']['schemes'].items():
            for nid, kind in self._terminal_samples(name):
                self.verified[_verify_key(name, nid, kind)] = {
                    'expr': spec['pool'], 'at': nid, 'amount': kind, 'basis': '同版原文独立复核逐对象算式',
                    'terminal_signature': rr['sig'],
                }
                count += 1
        return count

    def _verify_mismatch(self, name: str, node: str, rec: dict, explain: bool = False) -> str:
        """按当前规则和数据重新比对一条验算记录；一致返回空串，并把比对说明放在 _verify_note。
        explain：这次是智能体调用 verify（不是事后重新比对），对不上时再逐步找分岔处、记对不上的次数。"""
        if "terminal_signature" in rec:
            rr = self.reread or {}
            kind = rec.get("amount", "应得")
            if rr.get('sig') == rec['terminal_signature']:
                value = self._terminal_samples(name).get((node, kind))
                expected = self._amounts(name, kind).get(node)
                if expected is not None and value == expected[0]:
                    return ""
            return "独立复核的来源或样本金额已变化，须重新验算"
        helpers = rec.get("helpers") or {}
        srcs = [rec["expr"]] + [str(h.get("expr", "")) for h in helpers.values()]
        try:
            asts = [parse(x) for x in srcs]
        except ExprError as e:
            return f"验算式写错了：{e}"
        same_field = [c for t in asts for c in self_compares(t)]
        if same_field:     # 1103 回归 Q2：where: project_id == project_id 把所有项目都加了进来，同一个验算对不上重试 8 次
            return f"验算式里的 {'、'.join(dict.fromkeys(same_field))} {SELF_COMPARE_HINT}"
        rs = self._ruleset(name)
        same = sorted(set(helpers) & set(rs.variables))
        if same:
            return f"辅助变量 {'、'.join(same)} 和规则变量同名，换个名字（如加 v_ 前缀），独立验算不能和规则混用"
        names = set().union(*(set(parse_names(t)) for t in asts))
        if not (names & set(rs.field_owner())) and not any(isinstance(c, Call) and c.fn == "count" for t in asts for c in walk(t)):
            # 1103 回归 Q7：模型把上一层的数（班组奖金池、本组权重合计）直接写成数字，被拦下后不知道怎么改，原样重复了 400 多次
            return ("验算式没有用到任何数据字段。独立验算要从原始数据算起（字段、参数表），不能直接写结果数字。"
                    "要用到别的层的数（如上一层的奖金池、本组的合计）时，用 helpers 在那一层另写辅助变量再引用："
                    "helpers 写 {\"v_上层数\": {\"scope\": \"那一层的层级名\", \"expr\": \"按材料从字段算起的式子\"}}，"
                    "expr 里引用 v_上层数；同一层的合计用 sum(本层辅助变量, of: \"本层的表名\")")
        digits = {id(c.args[1]) for t in asts for c in walk(t) if isinstance(c, Call) and c.fn == "round" and len(c.args) > 1}
        loose = [k for k in (lint._key(abs(n.value)) for t in asts for n in walk(t) if isinstance(n, Num) and id(n) not in digits)
                 if Decimal(k) not in lint.FREE and k not in lint.material_numbers(self._rule_text())]
        if loose:
            return (f"验算式里的数 {'、'.join(dict.fromkeys(loose))} 在材料里找不到。独立验算只能用材料写明的数"
                    "（比例、系数、阈值）和数据字段，不能把结果或中间结果直接写成数字")
        own = sorted((names - set(helpers)) & set(rs.variables))
        if own:
            return (f"验算式引用了规则变量 {'、'.join(own)}。独立验算不能借用规则的中间结果，按材料原文直接从字段、参数表重新写；"
                    "需要先在某一层算出中间数（如每个项目的有效销售额）时，用 helpers 自己定义辅助变量")
        kind = rec.get("amount", "应得")
        got = self._amounts(name, kind).get(node)
        if got is None:
            return f"{node} 现在没有{kind}金额（对象变了），按新的结果重新验算"
        try:
            v, rendered = self._probe(name, rec["expr"], rec["at"], helpers)
        except ToolError as e:
            hint = ""
            if rec["at"] != node:
                # 1103 回归 Q1：验算小组却在部门上算（at 写部门），部门上取不到这个小组自己的权重、字段，换了十几种写法都报错
                hint = (f"。你是在「{rec['at']}」上算「{node}」的：在别的对象上取不到「{node}」自己的字段和辅助变量。"
                        f"去掉 at，直接在「{node}」上算：上层的数（如上层的奖金池）写成 scope 为上层层级的辅助变量，在下层直接引用；"
                        f"同一个上层对象下各同级的合计写 sum(本层辅助变量, of: \"本层的表名\")，本对象的份额也可以写 share(本层辅助变量)")
            return f"验算式算不出来：{e}{hint}"
        if isinstance(v, bool) or not isinstance(v, Decimal):
            return f"验算式算出的不是金额：{fmt(v)}"
        final, has_tail = got
        mine = v.quantize(Decimal("0.01"), ROUND_HALF_UP)
        if mine == final:
            self._verify_note = f"引擎 {fmt(final)} 元，独立验算 {fmt(mine)} 元，一致"
            return ""
        if has_tail and abs(mine - final) <= Decimal("0.01"):     # 按份额分配，舍入后的尾差分到了别人身上
            exact = self.results[name]["R0"].nodes[node].exact if node in self.results[name]["R0"].nodes else ""
            if kind == "实发" or abs(v - Decimal(exact)) <= VERIFY_TOL:
                self._verify_note = f"引擎 {fmt(final)} 元，独立验算 {fmt(v)} 元；差 {fmt(final - mine)} 元是按份额分配的舍入尾差"
                return ""
        cents = abs(mine - final)
        # 只差一两分：多半是舍入的位置不同（如一个先把应得舍到分再乘比例，一个乘完一次舍入），不是口径错
        near = (f"只差 {fmt(cents)} 元，多半是舍入的位置不同：对照材料哪一步要先舍到分"
                "（如先把应得舍到分、再乘比例后再舍，还是一次算完再舍），把验算式里的 round 放到同样的位置。") \
            if Decimal(0) < cents <= Decimal("0.02") else ""
        key = _verify_key(name, node, kind)
        if explain:
            self._verify_misses[key] = self._verify_misses.get(key, 0) + 1
        return (f"{node} 的{kind}对不上：引擎算出 {fmt(final)} 元，独立验算 {rec['expr']} = {rendered} = {fmt(v)}。{near}"
                f"{self._engine_side(name, node, kind)}{self._verify_split(name, node, rec) if explain else ''}"
                f"先想清楚哪一边不符合材料（{rec['basis'][:100]}）：用 explain 查看 {node} 的计算链逐项对照，规则错了就改规则后重新试算，"
                "验算式错了就改验算式；拿不准就 ask_question"
                + (f"。{node} 已经对不上 {self._verify_misses[key]} 次：规则也可能是对的、错在验算式。"
                   f"先用 evaluate 在 {node}（下层的辅助变量在它下面的对象上）把验算式里每个辅助变量算出来，"
                   "和 explain 列出的规则中间数逐项对照，确认验算式本身没写错（筛选条件、汇总的表、取整），再决定改哪边"
                   if explain and self._verify_misses.get(key, 0) >= 2 else ""))

    def _verify_split(self, name: str, node: str, rec: dict) -> str:
        """验算对不上时，在这个对象上逐个算验算式的辅助变量和规则的变量，指出从哪一步开始不一样（同复读对不上）。"""
        from bonus_agent import reread as rr
        helpers = rec.get("helpers") or {}
        if not helpers:
            return ""
        try:
            mine = self._var_values(name, [node], {"helpers": helpers, "_verify": True})
            theirs = self._var_values(name, [node])
        except Exception:
            return ""
        found = rr.split_steps(helpers, mine, theirs, [node])
        if found:
            return f"程序在 {node} 上逐个算了验算式的辅助变量和规则的变量：{found}。"
        if mine.get(node) and theirs.get(node) and all(
                any(rr._same_num(x, y) for y in theirs[node].values()) for x in mine[node].values()):
            return "验算式的辅助变量在规则里都有同样的数，不一样的是最后把它们组合起来的这一步（验算式本身）。"
        return ""

    def _lineage(self, name: str, node: str) -> str:
        """对象的归属链（如 个人:E015 → 小组:G04（2部1组）→ 部门:D02（行业业务部）），验算时按它取上级的池和权重合计。"""
        nodes = self.results[name]["R0"].nodes
        chain, cur = [], nodes.get(node)
        while cur is not None and cur.parent and cur.parent in nodes and len(chain) < 10:
            cur = nodes[cur.parent]
            if cur.level == ROOT_LEVEL:
                break
            chain.append(cur.id + (f"（{cur.label}）" if cur.label and cur.label != cur.key else ""))
        return f"{node} 属于 " + " → ".join(chain) if chain else ""

    def _belongs(self, name: str, node: str) -> str:
        line = self._lineage(name, node)
        return "，" + line.removeprefix(f"{node} ") if line else ""

    def _engine_side(self, name: str, node: str, kind: str) -> str:
        """对不上时把引擎这一侧的关键数摆出来，便于逐项对照（归属、应得、暂缓、抵扣）。"""
        res = self.results[name]["R0"]
        parts = [self._lineage(name, node)]
        if node in res.nodes and kind == "应得":
            parts.append(f"引擎权重 {res.nodes[node].weight}")
        if kind == "实发":
            r = next((r for r in res.payout_rows() if r.node_id == node), None)
            if r is not None:
                parts.append(f"引擎：应得 {fmt(Decimal(r.final))}，暂缓 {fmt(Decimal(r.held))}，可发上限 {fmt(Decimal(r.cap or r.final))}，"
                             f"已发抵扣 {fmt(Decimal(r.offset))}（实际抵扣 {fmt(Decimal(r.deducted))}，超发待核对 {fmt(Decimal(r.overpaid))}），"
                             f"实发 {fmt(Decimal(r.paid))}"
                             "（实发对不上时先单独核对应得，再核对比例、暂缓和抵扣）")
        parts = [p for p in parts if p]
        return ("；".join(parts) + "。") if parts else ""

    def _verify_targets(self, name: str) -> list[tuple[str, str, str]]:
        """程序指定要独立验算的 (对象, 应得 / 实发, 原因)，不由模型挑：每层应得最高的；最末层再加最低的非零对象和一个为 0 的对象。
        有暂缓或已发抵扣时，再验算实发：实发最高的、有超发登记的、有暂缓的。"""
        base = self.results[name]["R0"]
        out = []
        for i, lv in enumerate(base.levels):
            ns = sorted((n for n in base.nodes.values() if n.level == lv), key=lambda n: (Decimal(n.final), n.id))
            if not ns:
                continue
            picks = [(ns[-1], "金额最高")]
            if i == len(base.levels) - 1:
                nz = [n for n in ns if Decimal(n.final) != 0]
                if nz and nz[0] is not ns[-1]:
                    picks.append((nz[0], "金额最低的非零"))
                zero = [n for n in ns if Decimal(n.final) == 0]
                if zero and zero[0] is not ns[-1]:
                    picks.append((zero[0], "金额为 0"))
            out += [(n.id, "应得", f"应得{why}，引擎算出 {fmt(Decimal(n.final))} 元" + self._belongs(name, n.id)) for n, why in picks]
        rs = self._ruleset(name)
        # Cover each observed condition outcome and tier band, rather than just money extrema.
        selected = {nid for nid, _, _ in out}
        from bonus_agent.validation import covered_nodes
        for branch in getattr(base, "coverage", []):
            for outcome, nids in (branch.get("nodes") or {}).items():
                candidates = [base.nodes[n] for n in covered_nodes(base, nids) if base.nodes[n].level in base.levels]
                if not candidates or any(n.id in selected for n in candidates):
                    continue
                pick = min(candidates, key=lambda n: (base.levels.index(n.level), -abs(Decimal(n.final)), n.id))
                selected.add(pick.id)
                out.append((pick.id, "应得", f"覆盖 {branch['kind']} {branch['what']}={outcome}" + self._belongs(name, pick.id)))
        if rs.offsets or rs.payout:
            rows = sorted(base.payout_rows(), key=lambda r: (Decimal(r.paid), r.node_id))
            picks = [(rows[-1], "实发最高")] if rows else []
            picks += [(r, "有超发登记") for r in rows if Decimal(r.overpaid) > 0][:1]
            picks += [(r, "有暂缓") for r in rows if Decimal(r.held) > 0][:1]
            seen = set()
            for r, why in picks:
                if r.node_id not in seen:
                    seen.add(r.node_id)
                    out.append((r.node_id, "实发", f"{why}，引擎算出实发 {fmt(Decimal(r.paid))} 元" + self._belongs(name, r.node_id)))
        return out

    def _verify_gaps(self) -> list[str]:
        """还没通过独立验算的对象（含规则或数据改过之后重新比对不一致的）。"""
        key = (tuple((s, id(self.results.get(s)), s in self.untested) for s in self.schemes),
               json.dumps(self.verified, ensure_ascii=False, sort_keys=True))
        if self._gap_cache and self._gap_cache[0] == key:
            return list(self._gap_cache[1])
        out = self._verify_gaps_now()
        self._gap_cache = (key, out)
        return list(out)

    def _verify_gaps_now(self) -> list[str]:
        out = []
        for name in self.schemes:
            if name in self.untested or name not in self.results:
                continue
            for node, kind, why in self._verify_targets(name):
                rec = self.verified.get(_verify_key(name, node, kind))
                if rec is None:
                    out.append(f"方案「{name}」{node}（{why}" + ("，verify 写 amount=实发" if kind == "实发" else "") + "）")
                    continue
                bad = self._verify_mismatch(name, node, rec)
                if bad:
                    out.append(f"方案「{name}」{node} 之前验算通过，按现在的规则重新比对不一致：{bad[:300]}")
        return out

    # ---- 问题与完成 ----
    def ask_question(self, text: str, options: list[str] | None = None, suggested: int | None = None, related: str = "",
                     blocking: bool = True, evidence: list[dict] | None = None, diagnosis: dict | None = None) -> str:
        from bonus_agent.question_match import same_pending
        from bonus_agent.question_review import invalidate_changed_reviews, review_disputed_question
        if self.workflow.get('question_reviews'):
            invalidate_changed_reviews(self)
            for prior in self.questions:
                audit = self.workflow['question_reviews'].get(prior.id, {})
                if (prior.withdrawn and audit.get('result', {}).get('status') == 'WITHDRAWN'
                        and prior.related == related and prior.text.strip() == text.strip()
                        and list(prior.options) == list(options or [])):
                    return f'{prior.id} 已经独立核对原文：{prior.withdrawn}。请继续对应规则核验。'
        same = next((q for q in self.questions if not q.withdrawn and
                     (q.text.strip() == text.strip() or same_pending(q,text,related))), None)
        if same is not None:
            if same.answer:
                return f"这个问题（{same.id}）财务已答复：{same.answer}。请按答复处理"
            return f"这个问题已经问过（{same.id}），还在等财务答复"
        details = failure.question_diagnosis(diagnosis)
        if (diagnosis is not None and details is None) or (details is None and failure.vague(text)):
            raise ToolError('问题缺少可核查的原因。请写清项目或指标、已识别的原文或实际数据、具体缺失的口径或字段，以及影响的计算。'
                            '例如已找到同一项目的两个客户编码，但规则只写“按客户编码”，需确认列名才能关联预算。')
        ev, bad = self._evidence(evidence)
        if suggested is not None and bad:
            raise ToolError("建议尚未保存：依据引用未核对通过。请用 read_sheet 复制真实原文，不要用省略号拼接；"
                            "也可提供 evidence 的 file/sheet/row/columns，让程序读取真实单元格。"
                            + '；'.join(bad[:3]))
        if suggested is not None and not ev:
            raise ToolError("写了 suggested（建议）就要在 evidence 里给出依据：file 写材料文件名，quote 逐字复制支持这个建议的原文或数据取值。"
                            "财务会对照原文判断，没有依据的建议容易误导财务；找不到依据就不要写 suggested")
        if blocking:
            found = self._answer_in_material(text, options or [])
            if found:
                return found
        own = self._own_numbers(text)
        if own:
            text = (text + f"\n（程序提示：问题里的 {'、'.join(own)} 是智能体在规则里自己写的数，材料和数据里都找不到；"
                    "请按材料原文判断，不要只看推荐答案）")
        q = Question(id=_next_qid(self.questions), text=text, options=options or [], suggested=suggested,
                     related=related, blocking=blocking, round=self.round, evidence=ev, diagnosis=details or {})
        self.questions.append(q)
        note = (f"（依据里有 {len(bad)} 条在原文里找不到，答复页上会标出“没核对上”：{'；'.join(bad[:3])}）" if bad else "")
        if blocking:
            audit = review_disputed_question(self, q)
            if audit and audit['status'] == 'WITHDRAWN':
                return f"问题 {q.id} 经独立核对原文已撤回：{audit['reason']}。请继续对应规则核验。"
            return (f"已记录问题 {q.id}，等财务答复{note}。不要自行选择口径或补出算法；"
                    "继续做不受影响的部分，全部问完后调用 finish 结束本轮")
        return f"已记录提示 {q.id}（不影响金额，不必等答复）{note}"

    def review_question(self, id: str, reason: str, evidence: list[dict], retry_technical: bool = False) -> dict:
        from bonus_agent.question_review import review_question
        return review_question(self, id, reason, evidence, retry_technical=retry_technical)

    def _dup_choice_check(self, st, fields, combine, unpivot, filter) -> None:
        """表里有几列同名（如两列都叫“客户简称”）时，用的那一列的取值要和其他表里同名的列对得上：另一列对得上得更多就不保存。
        两列都明确写了列号也会选错（项目和参考表用的是另一列，对不上的客户整批被当成“参考表里多出来的”悄悄丢掉）。"""
        dup = _dup_names(st.headers)
        if not dup:
            return
        used = set()
        for d in (fields or {}).values():
            if isinstance(d, dict) and d.get("column"):
                used.add(str(d["column"]))
        for v in (combine or {}).values():
            used |= {str(c) for c in v} if isinstance(v, list) else set()
        used |= {str(c) for c in ((unpivot or {}).get("columns") or [])} | {str(k) for k in (filter or {})}
        for base in sorted(b for b in dup if b in used or any(u.startswith(f"{b}(") and u.endswith("列)") for u in used)):
            sibs = [base] + [h for h in st.headers if h.startswith(f"{base}(") and h.endswith("列)")]
            ref = set()
            for o in self.inv.sheets:
                if o is st or (o.file, o.sheet) == (st.file, st.sheet) or base not in o.headers:
                    continue
                j = o.headers.index(base)
                ref |= {str(v[j]).strip() for _, v in o.rows if j < len(v) and v[j] not in (None, "")}
            if not ref:
                continue
            idx = {h: st.headers.index(h) for h in sibs}
            vals = {h: {str(v[i]).strip() for _, v in st.rows if i < len(v) and v[i] not in (None, "")} for h, i in idx.items()}
            hits = {h: len(vals[h] & ref) for h in sibs}
            chosen = [h for h in sibs if h in used]
            best = max(sibs, key=lambda h: hits[h])
            show = lambda h: f"{h}({dup[base]}列)" if h == base else h
            for c in chosen:
                if hits[best] > hits[c]:
                    ci, bi = idx[c], idx[best]
                    pairs = []
                    for _, v in st.rows:
                        a, b2 = (str(v[ci]).strip() if ci < len(v) and v[ci] is not None else ""), \
                                (str(v[bi]).strip() if bi < len(v) and v[bi] is not None else "")
                        if a not in ref and b2 in ref and (a, b2) not in pairs:
                            pairs.append((a, b2))
                    eg = "、".join(f"{a}→{b2}" for a, b2 in pairs[:4])
                    raise ToolError(
                        f"未保存：「{show(c)}」的取值和其他表里的「{base}」对得上 {hits[c]} 种，同表另一列「{show(best)}」对得上 {hits[best]} 种"
                        f"（参考表共 {len(ref)} 种）。只有另一列才对得上的例子（「{show(c)}」→「{show(best)}」）：{eg}。"
                        f"项目、关联用的客户必须和参考表是同一种写法，否则这些客户的项目会整批对不上参考表、被悄悄丢掉。"
                        f"改用「{show(best)}」；如果材料明确说要用「{show(c)}」，用 ask_question 问财务并列出这几个例子，不要自己决定")

    def _quote_basis(self, basis) -> str:
        """材料原文作依据：file、quote 逐字核对得上、且这句话确实在说“不参与 / 不计算 / 不影响”才算。返回不通过的原因，通过返回空。"""
        if not isinstance(basis, dict) or not str(basis.get("quote") or "").strip():
            return "还没有给出依据。"
        ev, bad = self._evidence([basis])
        if bad or not ev:
            return f"unmatched_basis 的原文在《{basis.get('file', '')}》里找不到，要逐字复制。"
        if len(fx.norm(ev[0]["quote"])) < 8 or not _EXCLUDE.search(ev[0]["quote"]) and "不影响" not in ev[0]["quote"]:
            return "unmatched_basis 引用的原文没有说明对不上的记录不参与（要引用写明“不参与 / 不计算 / 不影响”的那一句）。"
        return ""

    def _unmatched_source_quotes(self, file: str) -> list[dict[str, str]]:
        """Suggest literal exclusion clauses from the cited source, without changing the join."""
        if not file or file not in self._corpus():
            return []
        quotes = []
        for line in self._lines(file):
            for sentence in re.split(r'(?<=[。；！？])', line):
                quote = re.sub(r'^[-*]\s+', '', sentence.strip())
                absent = _REFERENCE_ABSENT.search(quote)
                if (absent and 8 <= len(quote) <= fx.MAX_QUOTE and not quote.endswith(('?', '？'))
                        and (_EXCLUDE.search(quote, absent.end()) or '不影响' in quote[absent.end():])):
                    quotes.append(quote)
        return [{'file': file, 'quote': quote} for quote in list(dict.fromkeys(quotes))[:4]]

    def _evidence(self, evidence) -> tuple[list[dict], list[str]]:
        """逐字核对或从真实单元格生成提问依据；带建议的问题不能提交未通过的引用。"""
        if not evidence:
            return [], []
        corpus, out, bad = self._corpus(), [], []
        for e in evidence if isinstance(evidence, list) else [evidence]:
            if not isinstance(e, dict):
                continue
            file, quote = str(e.get("file") or "").strip(), str(e.get("quote") or "").strip()
            if e.get('sheet') is not None or e.get('row') is not None:
                st=self.inv.sheet(f"{file}/{e.get('sheet','')}")
                row=next((v for r,v in st.rows if r==e.get('row')),None) if st else None
                columns=e.get('columns') or (st.headers if st else [])
                if row is None or not isinstance(columns,list) or any(c not in st.headers for c in columns):
                    bad.append(f'《{file}》单元格定位无效：{e.get("sheet")}!{e.get("row")}')
                    continue
                from bonus_core.data.mapping import cell_text
                actual=' | '.join(f'{c}={cell_text(row[st.headers.index(c)])}' for c in columns)
                # A supplied quotation must still be checked; coordinates cannot bless invented text.
                if quote and fx.norm(quote) not in fx.norm(actual):
                    bad.append(f'《{file}》引用与指定单元格不一致')
                    continue
                out.append({'file':file,'quote':actual,'ok':True,'sheet':st.sheet,'row':e['row'],'columns':columns})
                continue
            if not quote:
                continue
            name = next((n for n in corpus if n == file or Path(n).stem == Path(file).stem), file)
            q = fx.norm(quote)
            ok = bool(q) and name in corpus and (q in corpus[name] or all(
                fx.norm(x) in corpus[name] for x in quote.splitlines() if fx.norm(x)))
            out.append({"file": name, "quote": quote[:300], "ok": ok})
            if not ok:
                bad.append(f"《{file}》{quote[:40]}")
        return out, bad

    def _own_numbers(self, text: str) -> list[str]:
        """问题里出现、规则常数里有、但材料原文和数据里都没有的数（多半是智能体给空值或查不到时自己设的占位数）。
        T2：给空毛利率填了 −99，又拿“最低 −9900%”当数据事实去问，财务照推荐项确认了。"""
        consts = set()
        for s in self.schemes:
            try:
                consts |= {lint._key(abs(n)) for n, _ in lint.constants(self._ruleset(s))}
            except Exception:
                continue
        if not consts:
            return []
        base = "\n".join([*(l for f in self.inv.files if f.suffix.lower() not in DATA_SUFFIXES for l in self._lines(f.name)),
                          *self.inv.sheet_text.values(), self.said])
        known = lint.material_numbers(base)
        asked = lint.material_numbers(text)
        return sorted(k for k in asked & consts if k not in known and Decimal(k) not in lint.FREE)

    def _answer_in_material(self, text: str, options: list[str]) -> str:
        """提问前先查原文：让交叉验证模型只看材料（规则文档、财务答复、参数表，不含数据行）找能直接回答这个问题的原文。
        找到、而且这句原文逐字核对得上，就先不问财务，把原文退回给智能体按原文处理（1103 回归 Q1：财务答复里写明了回款口径，
        模型把两种理解拿去问财务）。智能体认为原文不够时再问一次，这次直接记录；每轮最多查 SOURCE_CHECKS 次，查不了就照常记录。"""
        from bonus_agent import reread as rr
        if self._source_skip or self._source_calls >= SOURCE_CHECKS:
            self._source_skip = False
            return ""
        self._source_calls += 1
        body = rr.material(self)
        msgs = [{"role": "system", "content": prompt("source_check")},
                {"role": "user", "content": body + "\n\n# 智能体准备问财务的问题\n" + text
                 + ("\n可选答案：" + "；".join(map(str, options)) if options else "")}]
        try:
            data = parse_json(rr._ask(self, msgs))
        except (LLMError, ValueError):
            return ""
        if not isinstance(data, dict) or data.get("answerable") is not True:
            return ""
        quote = str(data.get("quote") or "").strip()
        if not _in_text(quote, body):
            return ""          # 原文对不上（模型编的或改了字）：不算数，照常提问
        self._source_skip = True
        src = str(data.get("source") or "").strip()
        return (f"先别问财务：独立核对在材料里找到了能回答这个问题的原文{f'（{src}）' if src else ''}：「{quote}」。"
                f"按这句原文：{str(data.get('answer') or '').strip()}。请对照这句原文处理：规则或验算和原文不一致就改。"
                "如果你认为这句原文回答不了这个问题，再调用一次 ask_question，在问题里写明这句原文为什么不够（这次会直接记录）")

    @property
    def pending(self) -> list[Question]:
        """还在等财务答复的问题。"""
        from bonus_agent.question_review import invalidate_changed_reviews
        invalidate_changed_reviews(self)
        return self._unanswered_questions()

    def _unanswered_questions(self) -> list[Question]:
        pending = [q for q in self.questions if q.blocking and not q.answer and not q.withdrawn]
        effects = self.workflow.get('batch_question_effects', {})
        if not any(q.id in effects for q in pending):
            return pending
        flow = self._flow()
        version = flow.version('basis')
        return [q for q in pending if effects.get(q.id, {}).get('version') != version
                or effects[q.id].get('question') != flow._question_identity(q)]

    def _report_output_gaps(self) -> list[str]:
        """A calculation basis can feed a recipient scheme without impersonating people."""
        if not self.report_required:
            return []
        from bonus_core.dsl.validator import _weighted
        referenced = {}
        for name in self.schemes:
            result = self.results.get(name, {}).get('R0')
            if not result:
                continue
            rules = self._ruleset(name)
            weighted = {level.level for level in _weighted(rules)}
            roots = set()
            for node in result.nodes.values():
                if node.level == rules.pool.scope or rules.pool.scope == 'global' and node.parent is None:
                    roots.add(f'{node.id}/奖金池')
                if node.level in weighted:
                    roots.add(f'{node.id}/权重')
            for node in result.payouts:
                for condition in rules.payout:
                    roots.add(f'{node}/{"可发比例" if condition.pay_ratio.strip() else "挂起比例"}/{condition.id}')
            for offset in rules.offsets:
                nodes = {node.id for node in result.nodes.values() if node.level == offset.scope}
                if offset.scope != rules.leaf.level:
                    nodes.update(result.rollups)
                roots.update(f'{node}/已发抵扣/{offset.id}' for node in nodes)
            if rules.report:
                claimed = {item for contract in rules.report.distributions for item in contract.pending}
                for trace in result.traces.values():
                    if trace.rule_item == 'report.pending' and any(
                            item.name in claimed and trace.id == f'{trace.node_id}/待分配/{item.name}'
                            for item in rules.report.pending):
                        roots.add(trace.id)
            inputs, todo = set(), list(roots)
            while todo:
                identity = todo.pop()
                if identity in inputs:
                    continue
                inputs.add(identity)
                if identity in result.traces:
                    todo.extend(result.traces[identity].inputs)
            for upstream, revision in self._deps(name):
                source = self.results.get(upstream, {}).get(revision)
                if source:
                    used = {node for node in {*source.payouts, *source.rollups, *source.funding}
                            if f'{upstream}/{revision}:{node}' in inputs}
                    if used:
                        referenced.setdefault(upstream, set()).update(used)
        gaps = []
        for name in self.schemes:
            report = self._ruleset(name).report
            result = self.results.get(name, {}).get('R0')
            if not report or not report.totals:
                gaps.append(f'方案「{name}」缺少 report.totals 汇总核算')
            elif not result or {item.name for item in report.totals} - {label for label, _ in result.totals}:
                gaps.append(f'方案「{name}」声明的 totals 尚无完整试算结果')
            if not (report and report.people) and name not in referenced:
                gaps.append(f'方案「{name}」缺少 report.people；只有被其他方案实际引用的核算基础可省略人员报告')
            elif not (report and report.people):
                details = {node for item in report.details if item.level != 'global'
                           for node in result.details.get(item.name, {})} if report and result else set()
                if not details or referenced[name] - details:
                    gaps.append(f'方案「{name}」省略人员报告时须用 report.details 完整保留被引用对象的核算明细')
        return gaps

    def finish(self, summary: str, ignored: list[dict] | None = None, review: bool = True) -> str:
        self._check_source_version()
        if self.staged and self._flow().has_plan():
            ignored=[*self.workflow['plan'].get('ignored',[]),*(ignored or [])]
        if self.staged and not self.pending:
            if not self.schemes:
                raise ToolError('workflow.gate：还没有任何方案的规则，不能结束。当前阶段：' + self._flow().hint())
            for name in self.schemes:
                self._flow().guard_allocation(name)
        self._refresh_result_versions()
        stamp = self.validation_fingerprint()
        current = [{**i, "fingerprint": stamp, "rules": self._rules_print()} for i in (ignored or []) if isinstance(i, dict)]
        prior = [i for i in self.ignored if i.get("fingerprint") == stamp]
        ignored = list({str(i.get("ref", "")): i for i in [*prior, *current]}.values())
        self.ignored = ignored                 # finish 被拦下时也保留，修正后再 finish 不必重写
        skipped = {str(i.get("ref", "")) for i in ignored}
        docs = [f.name for f in self.inv.files if f.suffix.lower() in RULE_SUFFIXES]
        bare = [d for d in docs if d not in skipped and not any(f.file == d for f in self.facts)]
        if bare:
            raise ToolError(f"这些规则文档还没有登记参数：{'、'.join(bare)}。请用 record_facts 登记其中的参数和口径"
                            "（程序靠台账比对冲突）；确实与计算无关的写进 finish 的 ignored（ref 写文件名，说明原因）")
        if self.pending:     # 有问题等答复：结束本轮，不出正式结果
            self.summary, self.ignored, self.done = summary, ignored, True
            return f"本轮结束，等待财务答复 {len(self.pending)} 个问题：{'、'.join(q.id for q in self.pending)}"
        if not self.schemes:
            raise ToolError("还没有写入规则")
        pending = [s for s in self.schemes if s in self.untested or s not in self.results]
        if pending:
            raise ToolError(f"方案 {pending} 最近一次修改之后还没有成功试算，请先 trial_run")
        bindings = self._binding_gaps()
        if bindings:
            raise ToolError("参数证据绑定未通过（不能用其他位置的相同数字代替）：\n" + "\n".join(bindings[:20]))
        from bonus_agent.validation import result_integrity
        invalid = [(s, rev, result_integrity(res)) for s, revs in self.results.items() for rev, res in revs.items()]
        invalid = [(s, rev, check) for s, rev, check in invalid if not check.ok]
        if invalid:
            raise ToolError("金额完整性验证失败，不能忽略：" + str([(s, rev, c.examples) for s, rev, c in invalid]))
        gaps = self._page_gaps(skipped)
        if gaps:
            raise ToolError("规则文档里这些页有成组的参数（像参数表、阶梯表），台账和条款却都没有引用：多半是漏了这一页，"
                            "相应的项目会被错套别的表。逐页打开原文核对：要用的就 record_facts 登记这一页的参数、record_clauses 摘出条款，"
                            "并在规则里用上；确实与计算无关（如示例、说明、往年数据）的写进 finish 的 ignored，ref 照抄〔〕里的写法，"
                            "reason 说明原因：\n" + "\n".join(f"- {g}" for g in gaps[:15])
                            + (f"\n……共 {len(gaps)} 页" if len(gaps) > 15 else ""))
        gaps = self._clause_gaps(skipped)
        if gaps:
            raise ToolError("条款清单还有没落实的（逐条处理后再 finish；用 cover_clauses 标注）：\n"
                            + "\n".join(f"- {g}" for g in gaps[:15]) + (f"\n……共 {len(gaps)} 条" if len(gaps) > 15 else ""))
        miss = [n for n in fx.unused(self.facts, self.drafts, self.conflicts, self.questions,
                                set().union(*(self.read_nums.get(s, set()) for s in self.schemes))) if n.split("（")[0] not in skipped]
        if miss:
            raise ToolError(f"台账里这些参数的数值在规则里没有出现：{'、'.join(miss)}。请核对规则是否漏了或写错；"
                            "确实不参与计算的写进 ignored（ref 写参数名，说明原因）")
        report_gaps = self._report_output_gaps()
        if report_gaps:
            raise ToolError('场景输出尚未完整：' + '；'.join(report_gaps)
                            + '。各方案须保留汇总核算；最终人员方案按材料规定的分配与舍入口径生成人员汇总，'
                              '项目基础方案保留对象明细，不要为通过检查把项目编号充当人名。')
        gates = [f"方案「{s}」：{g}" for s in self.schemes if s in self.lint for g in self._open_gates(self.lint[s])]
        if gates:
            raise ToolError("程序检查还有没处理的（逐条改规则；需要财务确认的用 ask_question；确实无关的写进 ignored，"
                            "ref 照抄每条末尾〔〕里给出的写法，reason 说明原因）：\n" + "\n".join(f"- {g}" for g in gates[:GATES_SHOWN])
                            + (f"\n……共 {len(gates)} 处，还有 {len(gates) - GATES_SHOWN} 处没列出（先处理上面的）"
                               if len(gates) > GATES_SHOWN else ""))
        diffs = self._reread_gaps(skipped)
        if diffs:
            other = getattr(self.llm, "checker_llm", None)
            who = (f"另一个模型 {other.name} 另起一次" if other is not None and not self.checker_down else "同一模型另起一次")
            raise ToolError(f"独立复读（{who}，只看材料和表头，没看你的规则）和规则有这些出入。逐条对照材料原文核对："
                            "规则错了就改规则；规则是对的（复读理解错了）就写进 finish 的 ignored，ref 写行首方括号里的编号，"
                            "reason 引用材料原文说明依据；材料没写清、需要财务定的用 ask_question（related 写同一个编号）。"
                            "其中「复读 奖金池 / 复读 可发比例」是在数据上算出来的数对不上，不能写进 ignored："
                            "找到两边从哪一步开始不一样，规则错了就改；你认为规则对，就用 ask_question 把两种算法和差异写给财务定"
                            "（related 写行首方括号里的编号）：\n"
                            + "\n".join(f"- [{k}] {t}" for k, t in diffs[:15])
                            + (f"\n……共 {len(diffs)} 处" if len(diffs) > 15 else ""))
        left = self._verify_gaps()
        if left:
            raise ToolError("独立验算还没全部通过（金额错一分都不能出结果）。对下面每个对象用 verify：按材料原文从原始字段另写算式，"
                            "不引用规则变量，引擎结果要和它对到分：\n" + "\n".join(f"- {g}" for g in left[:12])
                            + (f"\n……共 {len(left)} 个" if len(left) > 12 else ""))
        if review:                           # 规则在核对之后又改过的条款，结束前再并排核对一次
            texts = self._element_texts()
            stale = [c for c in self.clauses if cl.refs(c.where) and not c.where.startswith((cl.BUILTIN, cl.NOT_APPLY, cl.ASKED))
                     and self._clause_sig(c, texts) != c.checked]
            if stale:
                raise ToolError(f"结束前自查：这 {len(stale)} 条条款对应的规则在核对之后改过（或还没核对过），请逐条对照后再 finish"
                                "（没有问题就直接再调用 finish）：\n" + self._side_by_side(stale))
            tidy = self._tidy_text()
            if tidy and not self._tidy_shown:
                self._tidy_shown = True
                raise ToolError("结束前清理：" + tidy + "。试错时建的临时表、改结构后留下的旧变量会让结果文件和口径单难以核对："
                                "用 remove_dataset 删掉没用的数据表，用 set_rules 删掉没用的变量（删完要再 trial_run）；"
                                "要保留的（如只是展示用）直接再调用 finish")
        self.summary, self.ignored, self.done = summary, ignored, True
        return "已完成"

    def validation_fingerprint(self) -> str:
        import hashlib
        payload = {"rules": self._rules_print(), "period": str(self.period),
                   "files": cs.fingerprint(self.inv.files),
                   "answers": [(q.id, q.answer, q.withdrawn) for q in self.questions],
                   "said": self.said, "transcripts": self.transcripts}
        payload["regressions"] = [{**c, "hashes": cs.fingerprint([Path(p) for p in [*c['files'], c['expected']]])}
                                  for c in self.repair_regressions]
        return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode()).hexdigest()

    def validation_report(self) -> dict:
        from bonus_agent.validation import CheckResult, Status, result_integrity
        checks = []
        try:
            self._check_source_version()
        except ToolError as e:
            return {"status": "ERROR", "checks": [CheckResult("source.version", Status.ERROR, str(e)).to_dict()]}
        self._refresh_result_versions()
        for scheme, revs in self.results.items():
            for rev, res in revs.items():
                check = result_integrity(res)
                check.id = f"{scheme}/{rev}/{check.id}"
                checks.append(check)
        gaps = self._verify_gaps()
        expected = [(s, node, kind) for s in self.schemes if s in self.results and s not in self.untested
                    for node, kind, _ in self._verify_targets(s)]
        checked = sum(_verify_key(s, node, kind) in self.verified for s, node, kind in expected)
        checks.append(CheckResult("independent.samples", Status.INCOMPLETE if gaps or not expected else Status.PASS,
                                  "独立样本验算", expected=len(expected), checked=checked, examples=gaps))
        bindings = self._binding_gaps()
        binding_count = sum(1 for f in self.facts if fx.numeric(f) is not None)
        binding_count += sum(len(list(fx.table_cells(self._merged(s).get('tables') or {}))) for s in self.schemes)
        checks.append(CheckResult("evidence.bindings", Status.FAIL if bindings else Status.PASS,
                                  "数值事实和参数表位置均已检查；缺口见反例", expected=binding_count, checked=binding_count, examples=bindings))
        program_gaps = [f"{s}: {g}" for s, rep in self.lint.items() for g in self._open_gates(rep)]
        checks.append(CheckResult("program.contracts", Status.FAIL if program_gaps else Status.PASS if self.results else Status.INCOMPLETE,
                                  "程序及业务结构校验", examples=program_gaps))
        from bonus_agent import reread as rr
        gaps = rr.calc_gaps(self, self.reread)
        state = (Status.ERROR if any(k.startswith('复读 执行') for k,_ in gaps) else
                 Status.INCOMPLETE if any(k.startswith(('复读 覆盖', '复读 未定论')) for k,_ in gaps) else
                 Status.FAIL if gaps else Status.PASS)
        if (not self.results or self.untested) and state == Status.PASS:
            state = Status.INCOMPLETE
        checks.append(CheckResult("independent.full", state,
                                  "独立全量复算", expected=sum(v['expected'] for v in self._full_coverage.values()),
                                  checked=sum(v['checked'] for v in self._full_coverage.values()), examples=gaps))
        if not self.results or self.untested or self.pending:
            checks.append(CheckResult("run.complete", Status.INCOMPLETE, "没有有效结果、存在未重算方案或待确认问题"))
        status = 'ERROR' if any(c.status == Status.ERROR for c in checks) else 'FAIL' if any(c.status == Status.FAIL for c in checks) else 'INCOMPLETE' if any(not c.ok for c in checks) else 'PASS'
        return {"fingerprint": self.validation_fingerprint(), "status": status,
                "checks": [c.to_dict() for c in checks]}

    def review_calculation(self) -> dict:
        self._refresh_result_versions()
        if not self.results or self.untested:
            raise ToolError("先完成当前版本金额试算，再做独立复核")
        gaps = self._reread_gaps(set())
        return {"status": "FAIL" if gaps else "PASS", "gaps": gaps,
                "by": self.reread.get("by", ""), "validation": self.validation_report()}

    def blocker_frontier(self, *, construction_receipts=None) -> set[str]:
        """No model calls and no full recalculation; stable unresolved work survives history pruning."""
        if not self.results:
            if self.staged:
                from bonus_agent.construction import TaskBoard
                stage, scheme = self._flow().stage()
                if stage == 2:
                    saved = self.workflow.get('data_report', {})
                    if saved.get('version') != self._flow().version('data'):
                        return set()  # first-time data construction is not a failed repair check
                    return {'data:' + str(x).split('next',1)[0] for x in saved.get('report', {}).get('issues', [])}
                if stage == 3:
                    board = TaskBoard(self)
                    statuses = board.refresh()
                    summary = board.summary(statuses=statuses)
                    active = summary['active']
                    if gap := summary.get('planning_gap'):
                        out = {f'construction.plan:{gap["scheme"]}:{gap["target"]}'}
                    else:
                        out = {f'construction:{active["id"]}:{active["target"]}'} if active else {summary['next']}
                    if construction_receipts is not None:
                        phase = board.phase()
                        for task in board.required(phase):
                            spec = board.state['tasks'][task]
                            if spec['target'] == '/pool' and not (gap and gap.get('kind') == 'pool_inputs' and gap.get('task') == task):
                                construction_receipts.add(json.dumps(['planned', phase, spec['scheme'], '/pool'], ensure_ascii=False))
                            if statuses[task]['status'] == 'PASS':
                                construction_receipts.add(json.dumps([phase, spec['scheme'], spec['target']], ensure_ascii=False))
                    from bonus_agent.progress import compile_objects
                    saved = self.workflow.get('formula_report', {}).get('report', {})
                    report = self._flow().compile_feedback(saved.get('phase', 'basis'))
                    out.update(compile_objects(report, (f.name for f in self.facts)))
                    return out
                return set()
            return set()
        bindings = self._binding_gaps()
        table_gaps = {m.group() for g in bindings if (m := re.search(r'/tables/\S+?(?==)', g))}
        if table_gaps:
            return table_gaps  # renaming/removing unrelated facts cannot masquerade as a fixed cell
        out = {g.split('：', 1)[0] for g in bindings}
        for scheme, rep in self.lint.items():
            open_gates = self._open_gates(rep)
            out.update(f"{scheme}:{key}" for g, key in zip(rep.gates, rep.keys)
                       if any(o.startswith(g) for o in open_gates))
        if not out:
            if self.reread and not self.untested:
                from bonus_agent.reread import calc_gaps
                out.update(key for key,_ in calc_gaps(self,self.reread))
        if not out:
            out.update('独立验算 ' + g.split('（', 1)[0].split(' 之前', 1)[0] for g in self._verify_gaps())
        return out

    def preview_repair(self, parts: dict, reason: str, scheme: str | None = None) -> dict:
        from bonus_agent import repair
        return repair.preview(self, self._scheme(scheme), parts, reason)

    def verify_repair(self, candidate: str, node: str, expr: str, basis: str,
                      at: str | None = None, scheme: str | None = None, amount: str = "应得", helpers: dict | None = None):
        from bonus_agent import repair
        if candidate not in self.repairs:
            raise ToolError("修复候选不存在")
        return repair.verify(self, candidate, node=node, expr=expr, basis=basis, at=at, scheme=scheme, amount=amount, helpers=helpers)

    def apply_repair(self, candidate: str):
        from bonus_agent import repair
        if candidate not in self.repairs:
            raise ToolError("修复候选不存在")
        return repair.apply(self, candidate)

    def _tidy_text(self) -> str:
        """所有方案都没用上的数据表，和各方案里没用上的变量。"""
        idle_ds: set[str] | None = None
        idle_vars = []
        for s in self.schemes:
            try:
                ds, vs = lint.idle_parts(self._ruleset(s))
            except Exception:
                return ""
            idle_ds = set(ds) if idle_ds is None else idle_ds & set(ds)
            idle_vars += [f"{s}.{v}" if len(self.schemes) > 1 else v for v in vs]
        parts = []
        if idle_ds:
            parts.append(f"数据表 {'、'.join(sorted(idle_ds))} 没有被任何方案用到")
        if idle_vars:
            parts.append(f"变量 {'、'.join(idle_vars[:15])}{' 等' if len(idle_vars) > 15 else ''} 没有接进奖金池、分配、发放或汇总核算")
        return "；".join(parts)

    def _rules_print(self) -> str:
        """规则草稿和数据表定义的指纹：用来判断某个时点之后有没有改过。"""
        import hashlib
        body = json.dumps({"drafts": self.drafts, "datasets": {n: d.model_dump(mode="json") for n, d in self.datasets.items()},
                           "mapping": {n: m.model_dump(mode="json") for n, m in self.mapping.items()},
                           "scheme_inputs": {s: sorted(self._scheme_datasets(s)) for s in self.schemes}},
                          ensure_ascii=False, sort_keys=True, default=str)
        return hashlib.sha1(body.encode("utf-8")).hexdigest()

    def reply(self, text: str, ignored: list[dict] | None = None) -> str:
        if not self.chat_by:
            raise ToolError("现在不是对话，请用 finish 结束")
        if failure.vague(text):
            raise ToolError('回复缺少具体原因。请说明涉及的项目或指标、已经核对并识别的事实、具体缺少的证据及影响。')
        refs = {str(i.get("ref", "")) for i in [*self.ignored, *(ignored or [])] if isinstance(i, dict)}
        now = self._rules_print()
        stale = [(qid, a, b) for qid, a, b, fp in self._corrections if fp == now and f"更正 {qid}" not in refs]
        if stale:
            raise ToolError("财务更正了之前的答复，但更正之后规则和数据表都没有改过：\n"
                            + "\n".join(f"- {qid}：原来「{a[:80]}」，现在「{b[:80]}」" for qid, a, b in stale)
                            + "\n按最新的说法逐项找出受影响的数据表、筛选、变量和参数，改过来再试算核对；"
                              "确实不影响规则（如只是措辞不同），在 reply 的 ignored 里写 ref「更正 编号」并说明原因")
        if self.changed and self.schemes:
            if any(s in self.untested or s not in self.results for s in self.schemes):
                out = self.trial_run()
                if any(s in self.untested or s not in self.results for s in self.schemes):
                    raise ToolError("修改后试算没有通过，请修正后再回复：\n" + out[:2000])
            self.finish(self.summary or "对话中修改", ignored, review=False)     # 财务直接要求的修改，不再整体自查
        self.reply_text, self.done = text.strip(), True
        return "已回复"

    def remove_facts(self, name: str) -> str:
        """删掉某个参数名下的全部登记（登记错了时用）；依据它的、还没答复的冲突问题由程序撤回。"""
        before = len(self.facts)
        self.facts = [f for f in self.facts if f.name.strip() != name.strip()]
        if len(self.facts) == before:
            raise ToolError(f"台账里没有「{name}」，已有：{'、'.join(dict.fromkeys(f.name for f in self.facts))[:800]}")
        gone = fx.withdraw_stale(self.facts, self.conflicts, self.questions)
        return (f"已删除「{name}」的 {before - len(self.facts)} 条登记" +
                (f"，撤回问题 {'、'.join(q.id for q in gone)}" if gone else "") + "。请按正确的名字重新登记")

    def answer_question(self, id: str, answer: str, file: str = "", quote: str = "") -> str:
        """对话时记录财务的原话；不在对话时，只能引用材料原文（如后来补充的答复文件）关闭问题，程序核对原文确实在材料里。"""
        done = next((q for q in self.questions if q.id == id and q.answer and not q.withdrawn), None)
        if done is not None and not self.chat_by:
            # 财务已在网页“问题”里答复过：不用再记，以前这里会报“不能替财务回答”，模型以为答复没生效
            return (f"{id} 已有财务答复：{done.answer}（{done.answered_by or '财务'}），不用再记录。"
                    "直接按这个答复修改规则（set_rules），再试算")
        if not self.chat_by and (not file or not quote.strip()):
            raise ToolError("现在不是和财务对话，你不能替财务回答。材料里（如后来补充的答复文件）已经有这个问题的答复时，"
                            "file 写那个文件、quote 逐字复制答复原文，程序核对后关闭问题；材料里没有就继续等财务答复。"
                            "如果是程序因为你登记错了而误报的冲突（如把阶梯几档登记成同一个名字），用 remove_facts 删掉那个名字的登记、"
                            "按正确的名字重新登记，程序会自动撤回问题")
        q = next((q for q in self.questions if q.id == id), None)
        if q is None or q.withdrawn:
            raise ToolError(f"没有待答复的问题 {id}")
        from datetime import datetime
        if self.chat_by:
            old = str(q.answer or "").strip()
            if old and old != answer.strip():      # 财务更正了之前的答复：之后规则和数据表要跟着改
                self._corrections.append((q.id, old, answer.strip(), self._rules_print()))
            q.answer, q.answered_by = answer.strip(), f"{self.chat_by}（对话）"
        else:
            bad = fx.check_fact(fx.Fact(name=f"问题 {id} 的答复", value=quote, file=file, quote=quote),
                                self._corpus())
            if bad:
                raise ToolError(f"引用核对没通过：{bad}")
            q.answer = f"{answer.strip()}（依据《{file}》原文：{quote.strip()}）"
            q.answered_by = f"材料《{file}》"
        q.answered_at = datetime.now().isoformat(timespec="seconds")
        return f"已记录 {id} 的答复：{q.answer}。请按答复修改规则"

    def phase(self) -> int:
        """程序按工作区判断现在处在第几个阶段（0 起，见 PHASES）。规则改动后会退回前面的阶段。"""
        if self.staged:
            return self._flow().stage()[0]
        skipped = {str(i.get("ref", "")) for i in self.ignored}
        if self.schemes and not self.dirty and not self._clause_gaps(skipped) and not self._binding_gaps():
            return 2 if self._verify_gaps() else 3
        docs = [f.name for f in self.inv.files if f.suffix.lower() in RULE_SUFFIXES and f.name not in skipped]
        read = all(any(f.file == d for f in self.facts) and any(c.file == d for c in self.clauses) for d in docs) \
            if docs else bool(self.clauses or self.datasets or self.drafts)
        return 1 if read and not self._page_gaps(skipped) else 0

    def next_hint(self) -> str:
        """程序根据工作区判断的下一步（模型原地打转或步数用得多时提示）。"""
        if self.staged:
            if self._flow().stage()[0] < 8:
                return self._flow().hint()
        docs = [f.name for f in self.inv.files if f.suffix.lower() in RULE_SUFFIXES]
        bare = [d for d in docs if not any(f.file == d for f in self.facts)
                and d not in {str(i.get("ref", "")) for i in self.ignored}]
        pg = self._page_gaps({str(i.get("ref", "")) for i in self.ignored}) if self.facts else []
        if pg:
            step = "规则文档里有成组参数的页还没登记（多半漏了，逐页核对后 record_facts / record_clauses 并在规则里用上）：" + "；".join(pg[:3])
        elif not self.datasets:
            step = f"用 define_dataset 定义数据表（数据文件：{'、'.join(f.name for f in self.data_files) or '无'}）"
        elif not self.schemes:
            step = ("共用部分已保存，接着用 set_rules(scheme=方案名) 写每个方案自己的 pool（和需要的 allocation、payout），"
                    "不要再重复提交共用部分" if SHARED in self.drafts else
                    "用 set_rules 写入规则（笔记和参数台账里已有的内容不必重读）")
        elif any(f.targets and fx.numeric(f) is None and fx.interval(f.value) is not None for f in self.facts):
            step = "先用 validate_parameters 局部诊断/修复参数类型；不重跑金额，不重复绑定原文区间"
        elif bindings := self._binding_gaps():
            step = "先用 validate_parameters 查看具体缺口，再修正来源、类型或目标；不重复试算：" + "；".join(bindings[:3])
        elif any(s in self.untested or s not in self.results for s in self.schemes):
            step = "用 trial_run 试算"
        elif bare:
            step = f"用 record_facts 登记这些文档的参数：{'、'.join(bare)}"
        elif self._clause_gaps({str(i.get("ref", "")) for i in self.ignored}):
            step = "用 record_clauses / cover_clauses 把条款清单逐条落实"
        elif self._verify_gaps():
            step = "用 verify 独立验算：" + "；".join(self._verify_gaps()[:3])
        else:
            step = "核对后调用 finish"
        return step + (f"；还没登记参数的规则文档：{'、'.join(bare)}" if bare and "record_facts" not in step else "")

    def state(self, *, card=None) -> str:
        """每轮附在请求末尾的工作区摘要。"""
        if self.staged:
            from bonus_agent.context import task_card
            return '【当前任务卡】'+task_card(self, data=card)
        lines = ["【当前工作区状态】" + (f"（{self.budget}）" if self.budget else "")]
        k = self.phase()
        lines.append(f"- 当前阶段 {k + 1}/{len(PHASES)}：{PHASES[k][0]}。要做：{PHASES[k][1]}。完成标准：{PHASES[k][2]}")
        used, limit = self.progress
        if limit and used >= limit * 0.3:
            lines.append(f"- 已用 {used}/{limit} 步，下一步（程序判断）：{self.next_hint()}")
        if self.notes:
            lines.append("- 笔记：")
            lines += [f"  · {k}：{v}" for k, v in self.notes.items()]
        if self.datasets:
            for n, d in self.datasets.items():
                m = self.mapping[n]
                kind = (f"key={d.key}" + (f", link={d.link}" if d.link else "")) if d.key else f"link={d.link}" if d.link else "公司级"
                flt = f" 筛选 {m.filter}" if m.filter else ""
                lines.append(f"- 数据表「{n}」← {m.file}/{m.sheet}{flt}（{kind}）字段：{', '.join(d.fields)}")
        else:
            lines.append("- 尚未定义数据表")
        if self.drafts:
            for s, text in _rules_briefs(self.drafts).items():
                title = "共用部分（合并进每个方案）" if s == SHARED else f"方案「{s}」"
                lines.append(f"- {title}规则摘要（不含出处；修改时按名字只传要改的部分）：\n" + text)
        else:
            lines.append("- 尚未写入规则")
        if self.facts:
            by = {}
            for f in self.facts:      # 带上取值：清空对话后不用为了看数值重读材料
                by.setdefault(f.file, []).append(f"{f.name}={str(f.value)[:40]}" if len(self.facts) <= 150 else f.name)
            lines.append(f"- 参数台账 {len(self.facts)} 条（再登记同一参数请用相同的名字）：")
            lines += [f"  · {k}：{'、'.join(dict.fromkeys(v))}" for k, v in by.items()]
        if self.clauses:
            left = sum(1 for c in self.clauses if not c.where)
            lines.append(f"- 条款清单 {len(self.clauses)} 条" + (f"（{left} 条还没落实）" if left else "") + "，逐条对照，不要遗漏：")
            done = [c for c in self.clauses if c.where]
            if left and done:      # 已落实的只列位置（原文和要点在 cover_clauses 的核对结果里看过），没落实的列全
                lines.append("  已落实：" + "；".join(f"{c.id}→{c.where[:40]}" for c in done))
                lines += [f"  · {c.id} [{c.file}] {c.point} → 未落实" for c in self.clauses if not c.where]
            elif left:
                lines += [f"  · {c.id} [{c.file}] {c.point} → 未落实" for c in self.clauses]
            else:
                lines += [f"  · {c.id} {c.point[:40]} → {c.where[:40]}" for c in self.clauses]
        else:
            lines.append("- 条款清单：还没有。读完每份规则文档就用 record_clauses 逐条摘出计算条款")
        if self.questions:
            lines.append("- 问题：")
            lines += [f"  · {q.id} {q.text} → " + (f"财务答复：{q.answer}" if q.answer else f"已撤回：{q.withdrawn}" if q.withdrawn
                                          else "等待答复" if q.blocking else "提示")
                      for q in self.questions]
        if self.transcripts:
            names = list(self.transcripts)
            lines.append(f"- 已查看图片：{', '.join(names)}" if len(names) <= 12
                         else f"- 已查看图片 {len(names)} 张（{', '.join(names[:6])} 等）")
        for s in self.schemes:
            r = self.results.get(s, {})
            lines.append(f"- 试算「{s}」：" + ("最近修改后尚未试算" if s in self.untested or not r else
                                             f"已试算，奖金池 {fmt(Decimal(r['R0'].pool))}" + (f"，修订 {list(r)[1:]}" if len(r) > 1 else "")))
        if self.schemes and all(s not in self.untested and s in self.results for s in self.schemes):
            left = self._verify_gaps()
            lines.append("- 待独立验算（程序指定，全部通过才能 finish）：" + ("；".join(left[:12]) if left else "全部通过"))
        if self.check_vars:
            pending = bool(self.schemes) and bool(self._verify_gaps())
            lines.append("- 验算辅助变量（已定义，verify 里直接引用，不必再写进 helpers；要改哪个就在 helpers 里重写哪个）："
                         + ("\n" + "\n".join(f"  · {k}[{v.get('scope', 'global')}] = {_clip(v.get('expr', ''), 160)}"
                                              for k, v in self.check_vars.items()) if pending
                            else "、".join(self.check_vars)))
        return "\n".join(lines)


def _tier_text(name: str, t: dict) -> str:
    """把阶梯表翻译成一句话，便于和材料原文对照（如第一档误写成 [0, 0] 时能看出来）。"""
    try:
        steps = [(Decimal(str(a)), Decimal(str(b))) for a, b in t.get("steps") or []]
    except (InvalidOperation, TypeError, ValueError):
        return ""
    excess = t.get("mode") == "excess"
    parts = []
    for i, (lo, r) in enumerate(steps):
        hi = steps[i + 1][0] if i + 1 < len(steps) else None
        num = lambda x: f"{x:,.0f}" if x == x.to_integral_value() else f"{x.normalize():f}"   # noqa: E731  比例档（0.15）不能显示成 0
        rng = f"{num(lo)} 至 {num(hi)}" if hi is not None else f"{num(lo)} 以上"
        parts.append(f"{rng}{'的部分' if excess else '时全部金额'}按 {(r * 100).normalize():f}%")
    if t.get("below_first") == "first" and steps:
        parts.insert(0, f"低于 {num(steps[0][0])} 的按第一档比例 {(steps[0][1] * 100).normalize():f}% 照算")
    return f"{name}（{'超额累进' if excess else '全额累进'}）：" + "；".join(parts)


def _strip_tags(text: str, name: str) -> str:
    """材料包里每段前的 [文件名 · text] 标记去掉文件名（标题已写明）；只剩 text 的整行删掉，页码和表格、图片标记保留。"""
    def sub(m):
        rest = m.group(1).removeprefix(name).strip()
        kind = m.group(2)
        label = " · ".join(x for x in (rest, "" if kind == "text" else kind) if x)
        return f"[{label}]\n" if label else ""
    return re.sub(r"^\[([^\]\n]*?) · (\w+)\]\n", sub, text, flags=re.M)


def _json_data_summary(path: Path) -> str:
    """大 JSON 数据文件的结构摘要：各数组的条数、字段和第一条记录。不是 JSON 或不是数据时返回空。"""
    if path.suffix.lower() != ".json":
        return ""
    try:
        obj = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    arrays = (
        {k: v for k, v in obj.items() if isinstance(v, list)}
        if isinstance(obj, dict)
        else {"（顶层）": obj} if isinstance(obj, list) else {}
    )
    if not arrays:
        return ""
    lines = ["结构摘要（程序生成）："]
    for k, v in arrays.items():
        first = v[0] if v else None
        cols = list(first) if isinstance(first, dict) else []
        lines.append(f"- {k}：{len(v)} 条" + (f"，字段 {cols}" if cols else "")
                     + (f"，第一条 {json.dumps(first, ensure_ascii=False)[:300]}" if first is not None else ""))
    return "\n".join(lines)


def _revisions(revs, strict: bool = False) -> list[dict]:
    """修订版本：[{"name": "R1", "adjust": [{"node": "团队:T01", "amount": 900000, "reason": ...}]}, ...]。
    后一个修订包含前面所有修订的调整（逐步累加），R0 是不做调整的基准。
    没有调整的修订和 R0 一样：strict（set_rules 校验）时报错，否则（旧案卷里存的）直接跳过。"""
    out = []
    for r in revs or []:
        if not isinstance(r, dict) or not r.get("name") or not isinstance(r.get("adjust"), list):
            raise ValueError('revisions 的每一项应为 {"name": "R1", "adjust": [{"node": "团队:T01", "amount": 900000}]}')
        if r["name"] == "R0":
            raise ValueError("R0 是不做调整的基准结果，修订从 R1 开始命名")
        if not r["adjust"]:
            if not strict:
                continue
            raise ValueError(f"修订 {r['name']} 没有任何调整，和 R0 完全一样。只有材料里写了签批调整（某个节点改成多少）"
                             "才建修订；没有调整就不要传 revisions，结果就是 R0")
        for a in r["adjust"]:
            if not isinstance(a, dict) or "node" not in a or "amount" not in a:
                raise ValueError(f"修订 {r['name']} 的调整项应为 {{\"node\": 节点 id, \"amount\": 金额}}，得到 {a}")
        out.append(r)
    return out


def _rules_lines(draft: dict) -> list[tuple[str, str]]:
    """规则摘要的每一行：(规则元素位置, 行)。位置就是 cover_clauses 里写的那个（如 variables.x、payout.y）。"""
    out = []
    for n, t in (draft.get("tables") or {}).items():
        if not isinstance(t, dict):
            continue
        if t.get("kind") == "tier":
            text = _tier_text(n, t) or f"{n}：阶梯 {json.dumps(t.get('steps'), ensure_ascii=False)}"
        else:
            text = f"{n}：查找表 {json.dumps(t.get('mapping'), ensure_ascii=False)}" + (
                f"，查不到时取 {t.get('default')}" if t.get("default") is not None else "，查不到时报错")
        out.append((f"tables.{n}", text))
    for n, v in (draft.get("variables") or {}).items():
        out.append((f"variables.{n}", f"{n}[{(v or {}).get('scope', 'global')}] = {(v or {}).get('expr')}"))
    if draft.get("pool"):
        p = draft["pool"]
        out.append(("pool", f"奖金池[{p.get('scope', 'global')}] = {p.get('expr')}"))
    for lv in draft.get("allocation") or []:
        if isinstance(lv, dict):
            out.append((f"allocation.{lv.get('level')}", f"分配层 {lv.get('level')}（key={lv.get('key')}, parent_key={lv.get('parent_key')}）"
                                                         f"权重 = {lv.get('weight') or '（奖金包所在层，不需要）'}"))
    for p in draft.get("payout") or []:
        if isinstance(p, dict):
            what = f"可发比例 = {p['pay_ratio']}" if p.get("pay_ratio") else f"暂缓比例 = {p.get('hold_ratio')}"
            out.append((f"payout.{p.get('id')}", f"发放 {p.get('id')}[{p.get('scope')}] {what}"))
    for o in draft.get("offsets") or []:
        if isinstance(o, dict):
            out.append((f"offsets.{o.get('id')}", f"抵扣 {o.get('id')}[{o.get('scope')}] 已发金额 = {o.get('expr')}"))
    for c in draft.get("checks") or []:
        if isinstance(c, dict):
            out.append((f"checks.{c.get('id')}", f"校验 {c.get('id')}[{c.get('scope', 'global')}]：{c.get('expr')}"))
    for x in draft.get("patches") or []:
        if isinstance(x, dict):
            body = {k: v for k, v in x.items() if k not in ("source", "desc", "sources") and v}
            out.append((f"patches.{x.get('source')}", f"数据修订 {x.get('source')}：{json.dumps(body, ensure_ascii=False)}"))
    for r in draft.get("revisions") or []:
        if isinstance(r, dict):
            out.append((f"revisions.{r.get('name')}", f"修订 {r.get('name')}："
                        + "，".join(f"{a.get('node')}={a.get('amount')}" for a in r.get("adjust") or [] if isinstance(a, dict))))
    return [(k, f"  {k}  {t}") for k, t in out]


def _rules_briefs(drafts: dict, limit: int = 6000) -> dict[str, str]:
    """各方案的规则摘要；和前面某个方案完全相同的行只列名字，不重复全文（每轮都附在状态里，省 tokens）。"""
    seen: dict[str, str] = {}
    out = {}
    for s, d in drafts.items():
        keep, same = [], {}
        for key, line in _rules_lines(d):
            if s != SHARED and seen.get(line, s) != s:
                same.setdefault(seen[line], []).append(key)
            else:
                seen.setdefault(line, s)
                keep.append(line)
        keep += [f"  与「{x}」相同（不重复列出）：{'、'.join(names)}" for x, names in same.items()]
        text = "\n".join(keep)
        out[s] = text if len(text) <= limit else text[:limit] + "……"
    return out


# ---------------- 主循环 ----------------
def system_prompt() -> str:
    dsl = prompt("extract_rules")
    dsl = dsl[dsl.index("# 规则 DSL") + len("# 规则 DSL"):dsl.index("# 数据字典")]
    dsl = dsl.replace("数据字典（datasets）已固定，见下文，你**只能引用其中的字段名**，不能自造字段。你需要输出：",
                      "表达式只能引用你用 define_dataset 定义过的字段名。规则包括：")
    dsl = dsl.replace("{functions}", describe_functions())
    return prompt("agent").replace("{dsl}", dsl.strip())


JSON_PROTOCOL = """
# 回复格式（本模型不使用原生工具调用）
每次只输出一个 JSON 对象，不要输出其他文字：{"thought": "简短的思考（1～3 句）", "tool": "工具名", "args": {参数}}
可用工具（JSON Schema）：
"""

FORMULA_FOCUS_TOOLS = {'submit_formula_task', 'submit_construction_repair', 'check_formula_task', 'plan_formula_tasks', 'update_dataset',
                       'define_dataset', 'record_facts', 'record_clauses', 'record_parameter_cells', 'bind_facts',
                       'compile_coefficient_table', 'compile_table',
                       'read_workspace', 'query_dataset', 'read_sheet', 'read_document',
                       'read_parameter_table', 'diagnose_datasets', 'view_image', 'ask_question'}
FORMULA_PLAN_TOOLS = {'plan_formula_tasks', 'read_workspace', 'read_document', 'read_sheet', 'read_parameter_table',
                      'record_facts', 'record_parameter_cells', 'record_clauses', 'query_dataset', 'view_image', 'ask_question'}
PARAMETER_TABLE_TOOLS = FORMULA_PLAN_TOOLS | {'compile_table', 'compile_coefficient_table', 'check_formula_task',
                                              'submit_formula_task', 'bind_facts', 'validate_parameters'}
PERSONNEL_FOCUS_TOOLS = FORMULA_FOCUS_TOOLS | {'plan_calculation', 'set_scheme_datasets', 'set_rules',
                                             'cover_clauses'}


def formula_plan_focus_prompt():
    return ('按当前的财务答复、材料、数据映射和交付要求规划公式任务。'
            '按参数表、基础指标、金额、奖金池、分配和报表确定依赖，每项提供现有方案、唯一任务 ID 和目标。'
            '奖金池依赖金额及适用规则，分配和报表使用各自的上游。'
            'facts 填 planning_facts 中逐字匹配的参数名，clauses 填已登记的条款 ID。'
            '没有对应参数时省略 facts；确需补查再按 read_call 读取。'
            '已有数据字段可直接引用，变量和表的名称须与字段及其他构件名称互不冲突。'
            '根据材料给变量填 expected_scope 和已证明的数据前置条件；金额计算在各任务通过后进行。'
            '任务已存在时复用其 ID。收到参数名反例，核对原名、原文和单位后按原任务修正。')


def parameter_table_focus_prompt():
    return ('按当前任务卡、表标题和原文坐标编译当前参数表。'
            'PPT 先读本页表格，用 record_parameter_cells 登记原格，然后用 compile_table 引用这些格或台账原名。'
            '按原文确定金额累进算法、单位、边界和适用对象。区间取系数时使用 compile_coefficient_table。'
            '保留已核原文与原边界，先修本次反馈指定的档位或参数。'
            '适用条件用实际字段和公式表达式。已有表只改条件时用 submit_formula_task 的 changes。'
            '同一表的不同适用列分别登记任务。核对原件后提交下一项可验证的操作。')


def formula_focus_prompt():
    return ('你在编译当前核算方案中的一个公式。财务答复和材料原文决定口径。'
            '任务卡 checked_inputs 中 definition 是已通过局部检查的上游可执行定义，包含适用条件、'
            '档位边界与系数。若任务卡有 runtime_repair，先用其中的 task 修复引起反例的上游构件，再复验奖金池。'
            '先复现有原始行的直接反例，再沿该金额的依赖优先核查证据薄弱的指标，'
            '对照其可信度缺口、规则原文和实际分组。只有得到可复验的差异才能修改规则；保留其他分支。'
            '涉及同一口径的关联键、累计数据及公式一起变更时，用 submit_construction_repair 原子提交，'
            '按 scope_repair 中的原文、已绑定的表列和真实覆盖修复。scope_repair 内 REVIEW 是待核线索。'
            'aggregate_evidence 区分参与聚合的行和实际取值的源表，并给出已建立实体到核算对象的关联数。'
            'field_conflict 给出同名字段实际关联到的源表及原始行，按条款选定来源并显式绑定。'
            'table_applicability 给出费率表条件及失败对象的实际取值，结合原文和原表分类修正分支。'
            '按原文选择分组及字段，依据未匹配数核对缺失口径。'
            'global 只计算一次。按对象分组的公式应使用材料支持的主键、实体和明细关联。'
            '直接按已给的表名引用这些定义。确需补查缺失证据时，'
            '一次读取具体条款、字段或用 read_call 读取完整构件。'
            '任务卡的 input_failures 或 input_preflight 指向取数缺口时，先补声明的表、字段、期间和关联。'
            '累计要求须按对应期间的原始行验证。'
            '公式引用不存在的表时，先按原格编制该表。区间取系数用 compile_coefficient_table，金额档位用 compile_table。'
            '证据齐全时调用 submit_formula_task(task,value,bindings,facts) 原子提交。变量 value 使用 scope、expr、'
            'sources=[{doc,quote}]。原表空值政策须由原文或财务答复支持，按证据修正字段映射后再提交。'
            '问题影响金额且材料无法裁决时用 ask_question 并提供例子。局部公式通过后仍有独立核验和总额确认。'
            '\n可用 DSL 函数\n' + describe_functions())


def basis_report_focus_prompt():
    return ('按当前任务卡构建本期基础金额报表。按 report_task.outputs 的报表位置和指定名称逐项填写。'
            'checked_inputs 给出已核过的金额公式，report_task.scope_keys 给出可用的对象层。'
            '按 current_task_evidence 的原文决定每行金额及对账关系。基础报表在人员分配前提交。'
            '调用 submit_formula_task，task 填当前任务 ID。新报表用 value，已有报表用 changes 更新具体字段。'
            'details 和 totals 的每行填写 name、level、expr、sources=[{doc,quote}]，stage 使用 basis。'
            'details 按对象逐行输出。totals 逐对象求值再合计，level 为 global 时只在全局求值一次。'
            '材料规定总额与多个组成项必须闭合时，balances 每行填写 name、level、total、parts、sources，按原文选舍入时点。'
            '更新列表字段时提交该字段的完整列表，保留仍有效的行。人员及待分配去向在财务确认总额后构建。'
            '证据齐全就直接提交，报错按失败对象和报表位置修正。确需补查时，按 read_call 或原文位置读取具体证据。'
            '\n可用 DSL 函数\n' + describe_functions())


def personnel_focus_prompt():
    return (
        '构建已确认总额后的人员分配。任务卡 personnel_task 给出原文、财务答复、已核对的角色参数表、'
        '已确认资金的对象层和已有项目报表。保留已确认项目范围、公式和汇总，提交下一个有原文支持的配置。'
        '从完整项目键关联名单，按原文选择姓名与比例列。同格多条姓名比例须展开，姓名比例分列时用 unpivot.share_columns。'
        '按原文明确姓名缺失、比例为空和无人领取的去向，计算项目金额乘角色比例和个人份额的原值。'
        '要求逐人汇总后才舍入时，若确认的资金对象不是人员，计划独立的人员方案。'
        '资金方案保留项目键和核算报表，用 scheme_paid 引用精确到分的项目资金，由人员方案对关联份额先求和再舍入。'
        '人员方案以人员为奖金池及末层，逐项目核对角色原值、待分配及资金闭合，'
        '用 report.distributions 的 after_sum 记录舍入尾差。'
        '资金方案可以保留实体奖金池与完整项目报表，无须把项目转成人员分配层。'
        '跨方案对账用 source_funding={scheme,level,allocated}。level 为来源实体表，'
        'allocated 在该实体计算实名份额原值，所列 pending 也按同样的来源实体逐个计算。'
        '项目分配树逐记录分摊到分会改变该舍入规则。'
        '每个实名或待分配去向都要有名单或规则依据，项目键不能用作人名。'
        '如果具备合适的方案和名单映射，直接为当前任务提交公式。'
        '若须新增有依赖方案，先用 plan_calculation 保留当前文件用途和输出、增补方案与实际报表位置。'
        '新增人员数据宜另定义，已有资金方案继续读取确认时的数据集。必要时 set_scheme_datasets 声明各方案的完整输入。'
        '如原件有影响金额或人员的歧义，提供原件实例后提问。'
        '\n可用 DSL 函数\n' + describe_functions()
    )


@dataclass
class AgentResult:
    ws: Workspace
    steps: list[Step]
    ruleset: RuleSet | None
    result: Result | None
    error: str = ""
    outputs: dict[str, Path] = field(default_factory=dict)
    quote_hits: int = 0
    quote_total: int = 0
    recheck: str = ""
    rulesets: dict[str, RuleSet] = field(default_factory=dict)          # 方案 -> 规则
    pending: list[dict] = field(default_factory=list)                   # 尚未答复的问题
    draft_results: dict[str, dict[str, Result]] = field(default_factory=dict)   # 有问题未答复时的试算结果（不输出）
    round: int = 1
    changes: dict | None = None                                         # 本轮相对上一轮的文件变化
    diff_rows: list[list] = field(default_factory=list)                 # 与上一轮逐个对象的金额对比
    rule_changes: list[str] = field(default_factory=list)
    compared: bool = False                                              # 上一轮有结果，做了金额对比
    results: dict[str, dict[str, Result]] = field(default_factory=dict)  # 方案 -> 修订 -> 结果
    reply: str = ""                                                      # 对话时给财务的回复
    deep_steps: int = 0                                                  # 本轮用了几步深度思考
    usage: dict = field(default_factory=dict)                            # 本轮用时、步数、模型调用次数和 tokens（含预筛、复读等额外调用）
    failure_context: dict = field(default_factory=dict)

    @property
    def single(self) -> bool:
        """只有一个默认方案、没有修订：输出文件和以前一样（rules.yaml、result.xlsx）。"""
        return list(self.results) == [DEFAULT_SCHEME] and list(self.results[DEFAULT_SCHEME]) == ["R0"]

    @property
    def ok(self) -> bool:
        return not self.error and self.ws.done and self.result is not None

    @property
    def questions(self) -> list[Question]:
        return self.ws.questions

    @property
    def status(self) -> str:
        """OK：已算出，可交财务复核；NEEDS_CONFIRMATION：有问题等财务答复，本轮不出结果；FAILED：未完成。"""
        if fixed := self.ws.workflow.get('fixed_commission'):
            return fixed.get('status','FAILED')
        if self.ws.done and self.pending:
            return "NEEDS_CONFIRMATION"
        if self.ws.staged and self.ws.done and self.ws._flow().stage()[0]==6:
            return 'AWAITING_TOTAL_CONFIRMATION'
        if self.ws.staged and self.ws.done and self.ws.workflow.get('review_error',{}).get('version')==self.ws._flow().version():
            return 'AWAITING_REVIEW'
        return "OK" if self.ok else "FAILED"


def _size(ms: list[dict]) -> int:
    return sum(len(json.dumps(m, ensure_ascii=False)) for m in ms)


def _is_result(m: dict) -> bool:
    return m["role"] == "tool" or (m["role"] == "user" and str(m.get("content", "")).startswith("【") and "的结果】" in
                                   str(m.get("content", "")).split("\n", 1)[0])


def _shrink(history: list[dict], max_chars: int, keep: int = KEEP_FULL_RESULTS) -> bool:
    """历史超过 max_chars 时整理一次（原地修改），返回是否整理过。

    先把较早的工具结果改成摘要、较早的长参数省略；仍超过上限的一半，就从最早的一轮开始丢弃，
    直到不超过一半，留出空间让之后多轮只追加不改动（前缀不变，缓存可以命中）。
    丢弃时保证剩下的历史以 assistant 消息开头（工具结果不落单）。"""
    if _size(history) <= max_chars:
        return False
    results = [i for i, m in enumerate(history) if _is_result(m)]
    signed_turns = [m for m in history if m.get('_responses_items') or m.get('extra_content') or any(c.get('extra_content') for c in m.get('tool_calls') or [])]
    signed_ids = {c['id'] for m in signed_turns for c in m.get('tool_calls') or []}
    cut = results[-keep] if len(results) >= keep else 0
    for i in results[:-keep] if len(results) > keep else []:
        if history[i].get('tool_call_id') in signed_ids:
            continue
        c = history[i]["content"]
        if len(c) > BRIEF_CHARS + 60:
            history[i] = {**history[i], "content": c[:BRIEF_CHARS] + "\n……（较早的结果已省略。关键信息应已记在笔记里，确需原文可重新调用）"}
    for i, m in enumerate(history[:cut]):
        if any(tc.get('id') in signed_ids for tc in m.get('tool_calls') or []):
            continue
        for tc in m.get("tool_calls") or []:
            if len(tc["function"]["arguments"]) > 600:
                tc["function"]["arguments"] = json.dumps({"省略": "较早的参数已省略，当前规则见工作区状态"}, ensure_ascii=False)
    starts = [i for i, m in enumerate(history) if m["role"] == "assistant"]
    for i in starts:
        if _size(history[i:]) <= max_chars // 2:
            del history[:i]
            return True
    if starts:
        del history[:starts[-1]]
    return True


def _answers_text(answers: list[dict] | None) -> str:
    done = [a for a in answers or [] if a.get("answer") not in (None, "")]
    if not done:
        return ""
    lines = ["\n财务已确认的答复（必须按此处理，不要再就这些问题提问）："]
    for a in done:
        ans = a["answer"]
        if isinstance(ans, int) and 0 <= ans < len(a.get("options") or []):
            ans = a["options"][ans]
        lines.append(f"- {a.get('text', '')} → {ans}")
    return "\n".join(lines)


def _run_agent(llm: LLM, paths: list[str | Path], out_dir: str | Path | None = None, *,
              answers: list[dict] | None = None, max_steps: int = DEFAULT_MODEL_STEPS, max_history_chars: int | None = None,
              max_files: int = MAX_FILES, max_tokens: int | None = 4_000_000, exclude: list[str | Path] = (),
              on_step: Callable[[int, Step], None] | None = None, resume: bool = True,
              should_stop: Callable[[], bool] | None = None, instruction: str | None = None,
              message: str | None = None, by: str = "", chat: list[dict] | None = None,
              reflect: int = MAX_REFLECT, deep: int = DEEP_LIMIT, scenario=None, period: str | None = None,
              run_budget=None, settlement_source_amendment=None) -> AgentResult:
    """max_steps 和 max_tokens 都是安全上限：模型调用 finish 就结束，正常不会用满。
    run_budget：自动接续须传同一对象；max_tokens 只会进一步收紧作业总额，续轮不重置用量或时限。
    reflect：卡住时在本轮内反思、换做法的次数上限（清掉打转的对话历史，带上卡在哪、试过什么，工作区保留），用完再停下。
    deep：按需深度思考的步数上限。平时不思考；上一步出错、被拦下、原样重复或停下来反思后，下一步先分析错在哪、
    该怎么改（附一段分析提示，模型支持时同时打开思考），成功了就切回普通模式。0 表示不用。

    out_dir 是案卷目录：里面已有上一轮的 case.json 时（resume=True），从上一轮的工作区接着做，
    财务答复默认读取案卷里的 questions.yaml。
    scenario：场景（scenarios.context.AgentScenario）。场景说明作为材料一起读，场景信息（输入模板检查、场景记忆）放进任务说明。
    period：核算期间（如 "2026-09"、"2026Q3"、"2026-07~2026-09"）。不写时沿用上一轮的期间；都没有就不按期间筛选。"""
    from bonus_core.data.period import Period, PeriodError
    from bonus_agent.context import ContextBudgetError, guard_messages, task_card_data
    try:
        period_obj = Period.parse(period)
    except PeriodError as e:
        raise ToolError(str(e)) from None
    if scenario is not None:
        paths = list(paths) + list(scenario.files)
    try:
        files = collect_files(paths, exclude=([out_dir] if out_dir else []) + list(exclude), max_files=max_files)
    except (TooManyFiles, FileNotFoundError) as e:
        raise ToolError(str(e)) from None
    if not files:
        raise ToolError("没有找到可处理的文件（支持 .docx .pptx .pdf .xlsx .xlsm .png .jpg .txt .md .json .csv）")
    used0 = llm.usage.prompt_tokens + llm.usage.completion_tokens
    from bonus_agent.recovery import RecoveryJournal, RunBudget, dataset_patch_envelope, local_advice
    run_budget = run_budget or RunBudget(used0, max_tokens)
    run_budget.tighten(max_tokens)
    run_budget.bind(llm)
    u0, t0 = (llm.usage.calls, llm.usage.prompt_tokens, llm.usage.completion_tokens, getattr(llm.usage, "cached_tokens", 0)), time.time()
    ws = Workspace(llm, build_inventory(files))
    out = Path(out_dir) if out_dir is not None else None
    case = cs.load_case(out) if out is not None else None      # --new 也保留历次记录，只是不接着上一轮的工作区
    resumed = bool(case and resume and case.get("workspace"))
    prints = cs.fingerprint(files)
    rnd = cs.new_round(case, prints)
    ws.round = rnd["n"]
    if period_obj is None and case and case.get("rounds"):
        period_obj = Period.parse(case["rounds"][-1].get("period"))
    ws.period = period_obj
    ws.report_required = bool(scenario is not None and getattr(scenario, "outputs", ""))
    ws.repair_regressions = list(getattr(scenario, "regressions", [])) if scenario is not None else []
    if period_obj is not None:
        rnd["period"] = period_obj.label
    rnd["model"] = getattr(llm, "name", "") or ""
    rnd["code"] = _code_version()
    # 上一轮没存下工作区（如中途崩溃）时，财务在 questions.yaml 里填的答复也要带上，不能丢
    if answers is None and out is not None and (out / "questions.yaml").exists():
        answers = yaml.safe_load((out / "questions.yaml").read_text(encoding="utf-8")) or []
    last = case["rounds"][-1] if case and case.get("rounds") else None
    changes = None
    if resumed:
        cs.restore(ws, case["workspace"])
        if last and isinstance(last.get('n'), int) and last['n'] < ws.round:
            # Trusted saved-case provenance for bounded recovery of legacy
            # technical review failures; never a financial answer or approval.
            ws._resumed_from_round = last['n']
        if restored := case.pop('_recovery', None):
            rnd['recovery']=restored
            ws.notes['案卷恢复']=f'当前工作区从{restored["source"]}恢复；原快照损坏位置：{restored["damaged_path"]}。本轮重新核算后才能确认结果。'
        changes = cs.file_changes(last["files"] if last else {}, prints)
        ws._review_archive_unchanged = bool(case.get('rounds')) and all(
            entry.get('files') == prints and entry.get('period') == rnd.get('period') for entry in case['rounds'])
        gone = set(changes["修改"]) | set(changes["删除"])
        ws.facts = [f for f in ws.facts if f.file not in gone and (f.unit_basis or {}).get('file') not in gone]
        ws.clauses = [c for c in ws.clauses if c.file not in gone]   # 条款也按新内容重新摘
        withdrawn = fx.withdraw_stale(ws.facts, ws.conflicts, ws.questions, answers)
        if ws.workflow.get('material_scope_reviews'):
            from bonus_agent.review_population import withdraw_stale_material_scope_answers

            answers = withdraw_stale_material_scope_answers(ws, answers)
        if ws.workflow.get('settlement_questions') or ws.workflow.get('applicability_questions'):
            answers = ws._flow().withdraw_stale_settlement_answers(answers)
        if (last and last.get('status') in ('AWAITING_REVIEW', 'NEEDS_CONFIRMATION') and not any(changes.values())
                and last.get('period') == rnd.get('period')):
            for scheme, review in ws.workflow.get('references', {}).items():
                ws._flow().record_applicability_questions(scheme, review)
    else:   # 首轮就带了答复（如上一次单轮运行的 questions.yaml）：作为已答复的问题放进工作区
        ws.questions = [Question(id=a.get("id") or f"q{i + 1}", text=a["text"], options=a.get("options") or [])
                        for i, a in enumerate(answers or []) if a.get("text") and a.get("answer") not in (None, "")]
    unanswered = {q.id for q in ws._unanswered_questions()}
    fresh = [q for q in cs.apply_answers(ws.questions, answers) if not q.withdrawn]
    if scenario is not None:
        from bonus_agent.source_cells import scenario_unit_defaults
        ws._unit_defaults = scenario_unit_defaults(map(Path, scenario.files), ws._source_version)
    ws.workflow['enabled']=getattr(llm,'workflow_mode','legacy')=='staged'
    if resumed:
        cs.restore_confirmed_basis(out, case, ws)
    if ws.staged and scenario is not None:
        from bonus_agent.source_coverage import scenario_contract
        previous_contract = ws.workflow.get('source_contract', {})
        contract = scenario_contract(scenario)
        ws.workflow['source_contract'] = contract
        # A newly materialized authoritative supplement has a known role.
        # Preserve an existing plan only if every prior input is unchanged
        # and its output contract is unchanged. The new sources still require
        # clause registration and construction/data receipts are revalidated.
        added = set((changes or {}).get('新增', ()))
        plan = ws.workflow.get('plan', {})
        if (resumed and last and added and not changes['修改'] and not changes['删除']
                and last.get('period') == rnd.get('period')
                and added <= set(contract.get('supplement_sources', ()))
                and set(plan.get('files', {})) == set(last['files'])
                and {k: v for k, v in previous_contract.items() if k != 'supplement_sources'}
                    == {k: v for k, v in contract.items() if k != 'supplement_sources'}):
            ws.plan_calculation(plan['summary'], plan['outputs'],
                                {**plan['files'], **{n: 'rule' for n in sorted(added)}},
                                plan['schemes'], plan['ignored'], plan.get('output_targets'))
            ws.notes['本批新增确认依据'] = '已按实际材料版本加入：' + '、'.join(sorted(added)) + '；须登记条款并复验受影响任务。'
    ws.said = _said(chat, message, instruction, previous=ws.said)
    resumed_question_reviews = []
    if (ws.staged and resumed and last and not fresh
            and not any((changes or {}).values()) and last.get('period') == rnd.get('period')
            and not (should_stop and should_stop()) and not run_budget.check(llm)):
        from bonus_agent.question_review import review_disputed_question
        for question in ws.pending:
            pending_review = ws.workflow.get('question_reviews', {}).get(question.id, {})
            if last.get('status') != 'NEEDS_CONFIRMATION' and not pending_review.get('initial_request_pending'):
                continue
            result = review_disputed_question(ws, question)
            if result and result.get('outcome') == 'COMPLETED':
                resumed_question_reviews.append((question.id, result['status']))
                if result['status'] == 'KEEP' and pending_review.get('initial_request_pending'):
                    ws.done = True
    from bonus_agent.stuck_question import UNIT_RELATED
    for q in ws.questions:
        if q.related.startswith(UNIT_RELATED) and not q.answer and not q.withdrawn and q.evidence:
            source = q.evidence[0]
            if source.get('source_hash') != prints.get(source.get('file')):
                q.withdrawn = '原表版本已变化，需要重新核对单元格'
    if (resumed and not message and not instruction and not fresh and not any((changes or {}).values())
            and any(q.related.startswith(UNIT_RELATED) for q in ws.pending)):
        ws.done = True
    if ws.staged and resumed and fresh and all(q.id in unanswered for q in fresh):
        from bonus_agent.question_review import retain_unaffected_withdrawals

        retain_unaffected_withdrawals(ws, fresh)
    if settlement_source_amendment:
        if (not resumed or out is None or not ws.staged
                or cs.sha256(out / cs.CASE_FILE) != settlement_source_amendment.get('case_sha256')):
            raise ToolError('定向更正必须对应精确的案卷续跑检查点')
        ws._settlement_source_amendment = settlement_source_amendment
    if ws.staged and ((not settlement_source_amendment and ws._pause_unresolved_review()) or ws._flow().stage()[0] == 6):
        ws.done = True
    try:
        ctx = None if ws.done or run_budget.check(llm) else llm.context_window()
    except RunBudgetError:
        ctx = None  # Save the stopped job through the ordinary case/result path below.
    if not ws.staged and ctx is not None and ctx < MIN_CONTEXT:
        raise ToolError(f"模型服务的上下文长度只有 {ctx} tokens（max_model_len），智能体每一步的输入就有约 4～5 万 tokens，"
                        f"至少要 {MIN_CONTEXT}，建议 131072。请管理员调大模型服务的上下文长度（vLLM 启动参数 --max-model-len；"
                        "超过模型原生长度的要同时开 YaRN），再重试")
    recovery_context = {'files': prints, 'period': period_obj.label if period_obj else None,
                        'answers': [(q.id, q.answer) for q in ws.questions if q.answer is not None],
                        'code': rnd['code'], 'financial_context': ws.said}
    if ws.staged:
        from bonus_agent.workflow import _EXECUTION_PROFILE
        # A local deployment can change the compiler without changing git HEAD.
        # Use the same executable fingerprint as the staged verification receipts.
        rnd['execution_profile'] = recovery_context['execution_profile'] = _EXECUTION_PROFILE
    previous_build = ({k: last.get(k) for k in ('code', 'execution_profile')}
                      if ws.staged and resumed and last and last.get('execution_profile') else None)
    recovery = RecoveryJournal(out / 'recovery.json' if out else None, recovery_context, previous_build=previous_build)
    if ws.staged and recovery.path:
        recovery.restore_basis_parts(ws.workflow, ws.round, resume=resume)
        ws._save_basis_part = recovery.save_basis_part
    if ws.staged and resumed and not ws.pending and ws._flow().stage()[0] == 2 and not recovery.state.get('native_repairs'):
        from bonus_agent.data_profile import archived_unpivot_failure
        if previous_unpivot := archived_unpivot_failure(ws, out, last):
            recovery.observe_native_feedback(*previous_unpivot, False)
    from bonus_agent.progress import ConstructionReadBudget, RepairReadBudget, repair_scope
    repair_reads = RepairReadBudget(recovery.state.setdefault('repair_reads', {}))
    construction_reads = ConstructionReadBudget(recovery.state.setdefault('construction_reads', {}))

    def construction_focus(**observation):
        from bonus_agent.construction import TaskBoard
        from bonus_agent.funding_plan import pool_input_gap
        if not ws.staged or ws.pending:
            return None
        stage, scheme = ws._flow().stage()
        if stage != 3:
            return None
        board = TaskBoard(ws)
        if gap := pool_input_gap(board):
            return {**construction_reads.observe([gap], **observation), 'planning_gap': True}
        if repair_reads.active:
            return None
        obligations = board.output_obligations('all' if scheme else 'basis')
        if board.state['tasks'] and (missing := board.pool_plan_gap()):
            pool = [row for row in obligations if row['scheme'] == missing and row['target'] == '/pool']
            if pool:
                focus = construction_reads.observe(pool, **observation)
                return {**focus, 'planning_gap': True}
        summary = board.summary()
        if (gap := summary.get('planning_gap')) and gap.get('kind') in ('clause_owners', 'parameter_owners'):
            return {**construction_reads.observe([gap], **observation), 'planning_gap': True}
        active = summary['active']
        blocked = summary.get('runtime_repair')
        if not blocked and active and (active.get('confidence_level') == 'CONFLICT'
                or any(issue.startswith('construction.coefficient_input') for issue in active.get('last_issues', ()))):
            blocked = {**active, 'task': active['id']}
        if blocked:
            focus = {'kind': 'blocked_formula', 'scheme': blocked['scheme'], 'target': blocked['target'],
                     'task': blocked['task']}
            return construction_reads.observe([focus], **observation)
        if any(row['kind'] == 'missing_component' for row in obligations):
            if active is not None:
                ready = [row for row in obligations if row['kind'] == 'missing_task'
                         or (row['scheme'], row['task_target']) == (active['scheme'], active['target'])]
                # The report still has to be built, but reads for an unrelated
                # prerequisite cannot spend its repair allowance.
                if not ready:
                    return None
                obligations = ready
        return construction_reads.observe(obligations, **observation)

    def construction_stop(focus):
        if focus and focus['halt']:
            return '公式构建停滞，已停止自动接续。' + focus['message']
        return ''

    recovery.set_repair_scope(repair_scope(ws))
    same_inputs = resumed and not fresh and not message and not instruction and not any((changes or {}).values())
    same_period = bool(same_inputs and last and last.get('period') == rnd.get('period'))
    resumed_entity = None
    if (same_period and ws.staged and not ws.pending and not ws.done and not run_budget.check(llm)
            and not (should_stop and should_stop())):
        resumed_entity = recovery.resume_entity_definition(ws, out, last)
    resumed_dataset_patch = (recovery.revalidate_saved_dataset_patches(ws, out, last)
                             if ws.staged and resumed and not ws.pending and not ws.done else None)
    if same_period and not ws.done:
        recovery.restore_table_origins(ws, out, last)
    table_stop = recovery.error
    resumed_table_checks = recovery.revalidate_saved_tables(ws) if resumed and not ws.done else []
    resolved_table_stop = bool(table_stop and last and table_stop == last.get('error')
                               and resumed_table_checks and not recovery.error)
    if recovery.resume_after_construction(ws):
        ws.notes.pop('纠错进度', None)
    resumed_read_budget = repair_reads.observe([], recovery.state.get('native_repairs', {}), None, READ_ONLY,
                                             scope=recovery.state['repair_scope'])
    if resumed_read_budget['halt']:
        recovery.halt(resumed_read_budget['message'], repair_read=resumed_read_budget)
    previous_construction_focus = (construction_focus()
                                   if (construction_reads.state.get('reads', 0) >= construction_reads.LIMIT
                                       or construction_reads.state.get('joint_rejections', 0) >= construction_reads.REPAIR_LIMIT)
                                   else None)
    previous_construction_stop = construction_stop(previous_construction_focus)
    ws.notes.pop(ANSWER_NOTE, None)          # 上一轮的回答不带到这一轮
    handlers = {t["name"]: getattr(ws, t["name"]) for t in TOOLS}
    if not ws.done and not run_budget.check(llm) and not recovery.error and not previous_construction_stop:
        ws.transcribe_all()
        ws.triage_all()
    pack = '' if ws.staged else ("\n\n【材料包】以下是本批次材料的内容（程序读取，图片已转写），每轮都附在这里、不会被裁剪。"
            "标了“全文 / 整表”的不要再用工具读；数据表只附了前几行，define_dataset 会读取全部行。\n\n" + ws.briefing())
    if message:             # 对话：财务的一条消息。先按现有规则试算一遍，便于回答和查算式
        ws.chat_by = by or "财务"
        for s in ws._order(ws.schemes):
            try:
                ws._trial(s)
            except Exception:
                pass
        task = _chat_task(ws, message, chat, fresh, (changes if resumed else None))
    elif resumed:
        task = _resume_task(ws, last, changes, fresh, withdrawn, data_repair=resumed_entity,
                            question_reviews=resumed_question_reviews, resolved_table_stop=resolved_table_stop)
    else:
        task = ("请完成本批次的奖金计算。文件清单：\n" + ws.list_files() + _answers_text(answers)
                + "\n\n完成后调用 finish。")
    if instruction and not message:      # 上传材料时附带的说明
        task += (f"\n\n财务附的说明（必须照做；不明确或与材料冲突时用 ask_question 提问）：{instruction}"
                 f"\n说明里如果有向你提的问题：先查清楚（金额和算式来自 explain / evaluate，不要自己算），"
                 f"用 note 记下回答，topic 写「{ANSWER_NOTE}」，text 写给财务看的回答；然后接着完成这一轮。没有提问就不用记")
    if scenario is not None and scenario.brief:
        task += "\n\n" + scenario.brief
    if period_obj is not None:
        task += (f"\n\n【核算期间】本次算 {period_obj.label}（{period_obj.start} 至 {period_obj.end}）。期间在计算时选，规则里不要写死月份或日期："
                 "业务明细表（销售、回款、出货等）有日期或月份列的，define_dataset 时写 period 指向那一列的字段，程序只取期间里的行；"
                  "名单、系数表也要检查月份和关联粒度：按月保存且挂到当期项目的记录，应声明 period；"
                  "全年宽表预算或跨期有效的固定规则不按行筛月，取当期值时在表达式里用 period_start() / period_end()。"
                  "材料要求累计时使用相应 window，不能为消除报错而擅自丢历史记录。建树失败先 diagnose_datasets，"
                  "看原始编号及期间覆盖，用 update_dataset 局部修改 fields/combine/period 后再试算。口径拿不准就提问")
    task += pack
    mode = llm.tool_mode
    sys = system_prompt()
    if ws.staged:
        sys += '\n\n'+prompt('workflow')
    if not max_history_chars:      # 没指定就按模型配置（网页入口不传）；长上下文模型配得大，台账、条款读一遍就能留住
        configured = getattr(llm, "max_history_chars", None)
        max_history_chars = configured if isinstance(configured, int) and configured > 0 else DEFAULT_HISTORY_CHARS
    carry_chars = max(CARRY_CHARS, max_history_chars // 4)
    history: list[dict] = []
    steps: list[Step] = []

    def record_table_checks(checks):
        for report in checks:
            note = ('已按原任务、原文费率格和区间复验更名后的表，归档旧表的对应错误。'
                    if report.get('verified_replacements') else '同一参数表复验通过，已归档对应原文参数错误。')
            text = json.dumps({**report, 'message': note},
                              ensure_ascii=False, default=str)
            steps.append(Step('（自动复核）', {'tool': 'check_formula_task', 'task': report['task'], 'automatic': True}, text, True))
            if on_step:
                on_step(len(steps), steps[-1])

    if resumed_entity:
        steps.append(Step('（数据修复）', {'tool': resumed_entity['tool'], 'name': resumed_entity['target'],
                                      'automatic': True}, json.dumps(resumed_entity, ensure_ascii=False), True))
        if on_step:
            on_step(len(steps), steps[-1])
    if resumed_dataset_patch:
        text = json.dumps({**resumed_dataset_patch, 'message': '已复验之前保存的更新，原参数错误已归档。'},
                          ensure_ascii=False)
        steps.append(Step('（自动复核）', {'tool': 'update_dataset', 'automatic': True,
                                        'name': resumed_dataset_patch['dataset']}, text, True))
        if on_step:
            on_step(len(steps), steps[-1])
    record_table_checks(resumed_table_checks)
    error = run_budget.check(llm) or recovery.error or previous_construction_stop
    nudges = 0
    seen: dict[str, int] = {}          # 只读工具的调用 -> 第几步，用来发现原地打转
    recent_reads: dict[str, tuple] = {}  # 上次清空对话以来读过的工作区内容，清空时仍没变的附在说明里
    carried: dict[str, str] = {}         # 已附在说明里的读取 -> 内容；原样再读、内容没变就只回一句
    repeats = 0
    last_write: tuple[str, str] | None = None
    fails: dict[str, int] = {}         # 工具 -> 连续失败次数
    fail_why: dict[str, str | None] = {}   # 工具 -> 上次失败的原因（报错第一行的开头）
    fail_issues: dict[str, frozenset] = {}  # 工具 -> 上次失败时列出的问题（一次报一串问题的检查）
    stuck = ""
    undo: dict[tuple[str, str], int] = {}
    # 同一个调用（参数、结果都一样）自上次有新进展以来出现了几次：几个调用轮流原样重复（如 4 个验算轮流提交、每次同样报错）时，
    # 相邻两次并不相同，上面按“连续”计的检测都发现不了，按次数认
    again: dict[tuple[str, str], int] = {}
    same_block, prev_full, long_block, prev_block = 0, set(), 0, set()
    reflected = 0
    idle = 0                           # 连续只查询、没有改动工作区的次数（参数每次不同，上面的重复检测发现不了）
    reads = 0                          # 连续只读材料（读表、读文档、看图）、没有落下任何东西的次数
    rereads: dict[str, int] = {}       # 只读调用（不计 limit）自上次写入以来的次数；历史整理时不清空
    quiet = 0                          # 连续成功的只读调用（含读工作区、查数），任何成功写入清零
    reached = ws.phase()               # 本轮到过的最远阶段：往前推进到新阶段时清空对话历史；改规则退回前面的阶段再回来不清
    reached_focus=ws._flow().stage() if ws.staged else None
    deep_why, deep_used = "", 0        # 下一步要深度思考的原因（空：普通模式）；本轮已用的深度思考步数
    from bonus_agent.progress import ProgressWatch, discover, fingerprint
    saved_progress = recovery.state.get('progress', {})
    progress_watch = ProgressWatch(set(saved_progress.get('previous', [])), saved_progress.get('stagnant', 0),
                                   saved_progress.get('compile', {}))
    discovered_reads = set(saved_progress.get('reads', []))
    runtime_focus_version, runtime_focus_text = None, ''

    def current_compile_report():
        if not ws.staged:
            return None
        saved = ws.workflow.get('formula_report', {}).get('report', {})
        return saved if saved and ws._flow().compile_feedback(saved.get('phase', 'all')) else None
    highest_stage = reached_focus[0] if reached_focus else 0
    context_retries = 0
    def compact_local_context(msgs, body, tail, definitions, output_tokens=8192):
        # Check the immutable floor first. Trimming history cannot fix an oversized floor.
        guard_messages(msgs[:1]+body[:1]+tail,llm,tools=definitions,output_tokens=output_tokens)
        before=_size(history)
        if not before:
            return False
        _shrink(history,max(1500,before//2),keep=2)
        if _size(history) >= before:
            history.clear()
        return _size(history)<before

    settlement_reviews, terminal_reviews = set(), set()
    supervisor = getattr(llm, 'repair_llm', None) if ws.staged and not message and llm.recovery_mode == 'supervisor' else None
    primary_plan_handoff = None

    def apply_supervision(reason, recent=(), *, focus=None):
        nonlocal deep_used, primary_plan_handoff
        if (not supervisor or not reason or not max_steps or deep_used >= deep or ws.done or ws.pending
                or recovery.error or run_budget.check(llm) or (should_stop and should_stop())):
            return None
        if (focus and primary_plan_handoff and focus['scheme'] == primary_plan_handoff['scheme']
                and focus.get('task_target', focus['target']) == primary_plan_handoff['target']):
            return None
        from bonus_agent.supervision import run as supervise

        started = time.monotonic()
        before = llm.usage.prompt_tokens, llm.usage.completion_tokens
        result = supervise(ws, recovery, supervisor, recent, reason, focus=focus, should_stop=should_stop)
        if result is None:
            return None
        if not result.get('replayed'):
            deep_used += 1
        if result['saved']:
            summary = {'status': 'PASS', 'focus': result['focus'],
                       'validated_targets': result['report']['validated_targets']}
            history.append({'role': 'user', 'content': '【监督计划已由程序校验保存】'
                            + json.dumps(summary, ensure_ascii=False)})
        elif result['status'] == 'DEFERRED':
            history.append({'role': 'user', 'content': '监督请求读取超时，候选未返回。程序已保留预估用量。'
                            '执行模型根据当前阶段的证据和任务缺口继续。'})
            if result.get('next_tool') == 'plan_formula_tasks':
                scheme, target = result['focus']
                primary_plan_handoff = {'scheme': scheme, 'target': target}
        elif (focus or {}).get('kind') in ('pool_inputs', 'clause_owners', 'parameter_owners') and result['status'] == 'FAIL':
            history.append({'role': 'user', 'content': '【程序拒绝的依赖候选】'
                            + json.dumps(result.get('issues', ()), ensure_ascii=False)})
        args = {'tool': 'model_supervision', 'model': result['model'], 'stage': result['stage'],
                'scheme': result['scheme'], 'saved': bool(result.get('saved')),
                **({'replayed': True} if result.get('replayed') else {})}
        step = Step('（案卷监督）', args, json.dumps(result, ensure_ascii=False, default=str),
                    result['status'] in ('PASS', 'GUIDED'), deep=True,
                    model_secs=round(time.monotonic() - started, 2),
                    tokens_in=llm.usage.prompt_tokens - before[0], tokens_out=llm.usage.completion_tokens - before[1],
                    request=dict(supervisor.last_call))
        steps.append(step)
        if on_step:
            on_step(len(steps), step)
        return result

    def apply_model_repair(reason, failed_steps=()):
        alternate = getattr(llm, 'repair_llm', None)
        if alternate is None or not max_steps or ws.pending or ws.done or (should_stop and should_stop()):
            return None
        if run_budget.check(llm):
            return None
        from bonus_agent.model_repair import run as run_model_repair

        started = time.monotonic()
        before = llm.usage.prompt_tokens, llm.usage.completion_tokens
        stopped_on = recovery.error
        result = run_model_repair(ws, recovery, alternate, failed_steps, reason)
        if result is None:
            return None
        saved = bool(result.get('saved') and result['status'] == 'PASS')
        content = json.dumps(result, ensure_ascii=False, default=str)
        args = {'tool': 'model_repair', 'model': result['model'], 'executor': result['executor'],
                'task': result['task'], 'scheme': result['scheme']}
        if saved:
            repair_args = {key: args[key] for key in ('task', 'scheme')}
            recovery.observe_native_feedback('submit_construction_repair', repair_args, content, True)
            if stopped_on and recovery.error == stopped_on and not recovery.resume_after_construction(ws):
                feedback = failure._recorded_feedback(stopped_on)
                if feedback.get('task') == result['task'] and feedback.get('target') == result['target']:
                    recovery.state.setdefault('resolved_model_halts', {})[fingerprint(stopped_on)] = {
                        'model': result['model'], 'task': result['task'], 'target': result['target'],
                        'checks': result.get('checked', []),
                    }
                    recovery.state['halted'] = ''
                    recovery.save()
            ws.notes.pop('纠错进度', None)
        note = (f'{result["model"]} 已通过程序校验，交回 {llm.model} 继续。' if saved
                else f'修复请求读取超时，候选未返回，交回 {llm.model} 处理原反例。' if result.get('status') == 'DEFERRED'
                else f'{result["model"]} 的修复未通过程序校验。')
        history.append({'role': 'user', 'content': '【修复模型】' + note + content})
        st = Step('（修复模型）', args, note + '\n' + content, saved,
                  model_secs=round(time.monotonic() - started, 2), tokens_in=llm.usage.prompt_tokens - before[0],
                  tokens_out=llm.usage.completion_tokens - before[1], request=dict(alternate.last_call))
        steps.append(st)
        if on_step:
            on_step(len(steps), st)
        return result

    def automatic_recheck(*, replay_budget=False, local_only=False):
        """Run ready checks before paying the main model to select a tool."""
        if not ws.staged or ws.done:
            return []
        flow = ws._flow()
        focus = flow.stage()
        regressed = bool(reached_focus and focus[0] < reached_focus[0])

        def record(name, phase, scheme, ok, issues, report, *, checker=False):
            if name in ('calculate_basis', 'review_basis'):
                report = {'scheme': scheme, 'phase': phase,
                          **{key: report[key] for key in ('basis_digest', 'digest', 'objects', 'checked_objects',
                                                        'confirmation_reused', 'revalidated_from_profile',
                                                        'confirmed_funding', 'reused_settlement_scopes',
                                                        'source_binding') if key in report}}
            payload = {**report, 'status': 'PASS' if ok else 'FAIL', 'issues': issues[:6],
                       'message': f"{name} {'通过' if ok else '未通过'}",
                       'next': flow.hint()}
            text = json.dumps(payload, ensure_ascii=False, default=str)
            recovery.observe_native_feedback(name, {}, text, ok)
            label = '自动独立复核' if checker else '自动复核'
            args = {'tool': name, 'automatic': True, 'phase': report.get('phase')}
            if ok and report.get('saved') is True:
                args['saved'] = True
            if checker:
                args['scheme'] = scheme
            steps.append(Step(f'（{label}）', args, text, ok))
            prefix = '【程序调度独立复核】' if checker else '【程序自动检查，未调用模型】'
            history.append({'role': 'user', 'content': prefix + text})
            if on_step:
                on_step(len(steps), steps[-1])

        linked = (flow.answered_settlement_schemes() if resumed and getattr(llm, 'checker_llm', None)
                  and getattr(llm, 'checker_required', False) else {})
        options = {'resumed_settlements': linked} if linked else {}
        checked = [] if local_only else flow.recheck(initial_compile=not regressed, on_result=record, **options)
        if not ws.pending and not ws.done and flow.stage()[0] == 3:
            from bonus_agent.funding_plan import prepare_pool_inputs

            if pool_report := prepare_pool_inputs(ws):
                flow = ws._flow()
                ok = pool_report['status'] == 'PASS' and pool_report['saved']
                issues = pool_report.get('issues', [])
                record('prepare_pool_inputs', 'basis', pool_report['scheme'], ok, issues, pool_report)
                checked.append(('prepare_pool_inputs', ok, issues))
        if not ws.pending and not ws.done and flow.stage()[0] == 3:
            from bonus_agent.funding_components import prepare_funding_components

            if component_report := prepare_funding_components(ws):
                flow = ws._flow()
                ok = component_report['status'] == 'PASS' and component_report['saved']
                issues = component_report.get('issues', [])
                record('prepare_funding_components', 'basis', component_report['scheme'], ok, issues, component_report)
                checked.append(('prepare_funding_components', ok, issues))
                if ok:
                    recovery.resume_after_funding_plan(ws, component_report)
        if replay_budget and not local_only and not ws.pending and not ws.done and flow.stage()[0] == 3:
            from bonus_agent.rule_package import resume_grouped_budget

            if repaired := resume_grouped_budget(ws, out, last):
                flow = ws._flow()
                ok = repaired['status'] == 'PASS'
                issues = repaired.get('issues', [])
                record('submit_construction_repair', 'basis', repaired['scheme'], ok, issues,
                       {**repaired, 'source_round': last['n']})
                checked.append(('submit_construction_repair', ok, issues))
        if not ws.pending and not ws.done and flow.stage()[0] == 3:
            from bonus_agent.rule_package import prepare_formula_inputs

            while flow.stage()[0] == 3 and not ws.pending and not ws.done and not (should_stop and should_stop()):
                if not (input_report := prepare_formula_inputs(ws)):
                    break
                flow = ws._flow()
                ok = input_report['status'] == 'PASS'
                issues = input_report.get('issues', [])
                record('prepare_formula_inputs', 'basis', input_report['scheme'], ok, issues, input_report)
                checked.append(('prepare_formula_inputs', ok, issues))
                if not ok or not input_report.get('saved'):
                    break
                record_table_checks(recovery.revalidate_saved_tables(ws))
        if local_only:
            recovery.resume_after_construction(ws)
            return checked
        stage, scheme = flow.stage()
        if (not ws.done and stage == 5 and scheme in linked and flow.current('approved:' + linked[scheme])
                and flow.current('allocation_formulas') and not run_budget.check(llm)
                and not (should_stop and should_stop())):
            key = (scheme, flow.version('basis'))
            if key not in settlement_reviews:
                settlement_reviews.add(key)
                try:
                    result = ws.review_basis(scheme)
                    ok = result.get('status') == 'PASS'
                    issues = result.get('issues') or ([result['error']] if result.get('error') else [])
                except ToolError as exc:
                    result, ok, issues = {}, False, [str(exc)]
                record('review_basis', 'basis', scheme, ok, issues, result, checker=True)
                checked.append(('review_basis', ok, issues))
                if ok:
                    checked.extend(flow.recheck(on_result=record, **options))
        if linked and not ws.done and flow.stage()[0] == 8 and not (should_stop and should_stop()):
            from bonus_agent import reread
            terminal = reread.bound_settlement_review(ws)
            if terminal and terminal['sig'] not in terminal_reviews:
                terminal_reviews.add(terminal['sig'])
                ws.reread = terminal
                result = ws.review_calculation()
                ok = result['status'] == 'PASS'
                issues = [text for _, text in result.get('gaps', [])]
                record('review_calculation', 'terminal', None, ok, issues, {'phase': 'terminal'})
                checked.append(('review_calculation', ok, issues))
                if ok:
                    count = ws._record_terminal_samples()
                    try:
                        ws.finish('已完成已确认资金的人员分配、逐人金额和角色原值独立核对')
                    except ToolError as exc:
                        ok, issues = False, [str(exc)]
                    else:
                        ok, issues = True, []
                    record('finish', 'terminal', None, ok, issues, {'phase': 'terminal', 'samples': count})
                    checked.append(('finish', ok, issues))
        return checked

    initial_checks = []
    stopped_pool = bool(error and error == previous_construction_stop and not recovery.error and not run_budget.error
                        and previous_construction_focus['obligation']['kind'] == 'pool_inputs')
    stopped_construction = bool(error and error == recovery.error and not run_budget.error
                                and recovery.stopped_construction_targets())
    local_recovery = stopped_pool or stopped_construction
    if ws.staged and (not error or local_recovery) and not ws.done and not (should_stop and should_stop()):
        initial_checks = automatic_recheck(replay_budget=same_period, local_only=local_recovery)
    planning_repaired = any(name in ('prepare_pool_inputs', 'prepare_funding_components') and ok
                            for name, ok, _ in initial_checks)
    recovered_locally = local_recovery and not recovery.error and (
        stopped_construction or planning_repaired)
    if recovered_locally:
        error = run_budget.check(llm) or recovery.error or construction_stop(construction_focus())
        if not error:
            initial_checks.extend(automatic_recheck())
    inherited_repair = None
    if (same_period and last.get('status') == 'FAILED' and not ws.done and not ws.pending and not recovery.error
            and not run_budget.check(llm) and (not error or error == previous_construction_stop)
            and not (should_stop and should_stop())):
        from bonus_agent.supervision import archived_empty_plan
        if archived_empty_plan(ws, last, out, construction_focus()):
            try:
                registered = ws.plan_formula_tasks([])
            except ToolError:
                registered = None
            if registered and registered.get('saved'):
                planning_repaired = True
                step = Step('（自动规划）', {'tool': 'plan_formula_tasks', 'automatic': True, 'saved': True},
                            json.dumps(registered, ensure_ascii=False, default=str), True)
                steps.append(step)
                if on_step:
                    on_step(len(steps), step)
                error = run_budget.check(llm) or recovery.error or construction_stop(construction_focus())
                if not error:
                    initial_checks.extend(automatic_recheck())
    if same_period and supervisor and not error and not ws.done and not ws.pending and last.get('status') == 'FAILED':
        from bonus_agent.supervision import archived_planning_timeout
        primary_plan_handoff = archived_planning_timeout(ws, last, out, supervisor, construction_focus())
        if primary_plan_handoff:
            step = Step('（接续规划）', {'tool': 'plan_formula_tasks', 'automatic': True, 'saved': False},
                        '已核对上轮监督超时请求，原有预留继续计入额度。由执行模型提交当前计划。'
                        + json.dumps(primary_plan_handoff, ensure_ascii=False), True)
            steps.append(step)
            if on_step:
                on_step(len(steps), step)
    if (same_period and last.get('status') == 'FAILED' and not ws.done
            and not (primary_plan_handoff or resumed_entity or resumed_question_reviews or planning_repaired
                     or recovered_locally or resolved_table_stop)):
        inherited_repair = apply_model_repair(error or last.get('error', ''))
        if inherited_repair is None and supervisor:
            from bonus_agent.supervision import planning_focus

            if gap := planning_focus(ws, construction_focus(), archived_error=last.get('error', '')):
                inherited_repair = apply_supervision(last.get('error', ''), focus=gap)
                if (gap['kind'] == 'missing_task' and not primary_plan_handoff
                        and not (inherited_repair and inherited_repair.get('saved'))):
                    error = error or last.get('error', '')
        if inherited_repair and inherited_repair.get('saved'):
            error = run_budget.check(llm) or recovery.error or construction_stop(construction_focus())
            if not error:
                initial_checks.extend(automatic_recheck())
    if resumed_entity or initial_checks or (inherited_repair and inherited_repair.get('saved')):
        discovery = bool(resumed_entity or (inherited_repair and inherited_repair.get('saved')))
        for st in steps:
            discovery = discover(st, discovered_reads) or discovery
        progress_watch.observe_workspace(ws, discovery=discovery, compile_report=current_compile_report())
        recovery.state['progress'] = {'previous': sorted(progress_watch.previous), 'stagnant': progress_watch.stagnant,
                                      'reads': sorted(discovered_reads), 'compile': progress_watch.compile_state}
        recovery.save()
        reached, reached_focus = ws.phase(), ws._flow().stage()
        highest_stage = max(highest_stage, reached_focus[0])
    recovery.set_repair_scope(repair_scope(ws))
    initial_read_budget = repair_reads.observe([], recovery.state.get('native_repairs', {}), current_compile_report(), READ_ONLY,
                                             scope=recovery.state['repair_scope'])
    if initial_read_budget['halt']:
        recovery.halt(initial_read_budget['message'], repair_read=initial_read_budget)
        error = recovery.error  # enforce a persisted exhausted allowance before a new request
    recovery.save()
    from bonus_agent.data_profile import archived_category_probe, repeated_category_probe, category_handoff
    resumed_probe = (archived_category_probe(out, last) if ws.staged and resumed and not error and not ws.done
                     and not fresh and not message and not instruction and not any((changes or {}).values())
                     and last and last.get('period') == rnd.get('period') else None)
    if ws.staged and resumed and not error and not ws.done and not fresh and not message and not instruction \
            and not any((changes or {}).values()) and last and last.get('period') == rnd.get('period'):
        from bonus_agent.rule_package import archived_tier_candidate
        ws._resume_tier_candidate = archived_tier_candidate(out, last)
    category_focus = None
    for turn in range(max_steps if not error else 0):
        if ws.done:
            break
        if should_stop and should_stop():
            error = f"已手动停止（第 {len(steps)} 步）"
            break
        used = llm.usage.prompt_tokens + llm.usage.completion_tokens - used0     # 只算本轮的用量
        if error := run_budget.check(llm):
            break
        if max_tokens and used >= max_tokens:
            error = f"tokens 用量 {used} 达到上限 {max_tokens}，已停止"
            break
        construction = construction_focus()
        if error := construction_stop(construction):
            break
        ws.progress = (len(steps), max_steps)
        ws.budget = f"已用 {len(steps)} 步，上限 {max_steps} 步" + (f"；tokens 已用 {used}，上限 {max_tokens}" if max_tokens else "")
        if _shrink(history, max_history_chars):
            seen.clear()       # 较早的结果已省略，重新读取是合理的
        prior_focus, category_focus = category_focus, None
        if ws.staged and not repair_reads.active and not recovery.native_guidance:
            probe = resumed_probe if turn == 0 and resumed_probe else repeated_category_probe(
                [s.args if s.tool == 'query_dataset' and s.ok else None for s in steps[-2:]])
            category_focus = prior_focus
            if probe and (not prior_focus or probe != (prior_focus['dataset'], prior_focus['field_evidence']['field'])):
                category_focus = category_handoff(ws, probe, prior_error=last['error'] if turn == 0 and resumed_probe else None)
        think = bool(deep_why) and deep_used < deep
        if category_focus or (construction and (construction['warn'] or construction.get('planning_gap'))):
            think, deep_why = False, ''
        if recovery.native_guidance:
            ws.notes['程序修复指引'] = recovery.native_guidance
            think, deep_why = False, ''
        else:
            ws.notes.pop('程序修复指引', None)
        guidance = None
        if supervisor:
            # The primary model keeps the tool session. The supervisor sees a small
            # case checkpoint when the program detects an unresolved issue.
            think = False
            reason = deep_why or (stuck if repeats >= MAX_STUCK else '')
            obligation = (construction or {}).get('obligation')
            if obligation and construction['warn']:
                reason = construction['message']
            if not reason and quiet >= QUIET_WARN:
                reason = f'连续 {quiet} 次只读，当前阶段尚未取得新的写入回执'
            if not reason and nudges >= 2:
                reason = '连续两次没有收到可执行工具，当前阶段未推进'
            if obligation and obligation['kind'] in ('pool_inputs', 'clause_owners', 'parameter_owners'):
                planned = apply_supervision(construction['message'], steps[-6:], focus=obligation)
                if planned and planned.get('saved'):
                    automatic_recheck()
                    progress_watch.observe_workspace(ws, discovery=True, compile_report=current_compile_report())
                    recovery.state['progress'] = {'previous': sorted(progress_watch.previous),
                                                  'stagnant': progress_watch.stagnant, 'reads': sorted(discovered_reads),
                                                  'compile': progress_watch.compile_state}
                    recovery.save()
                    construction = construction_focus()
            elif not obligation or obligation['kind'] != 'missing_task':
                guidance = apply_supervision(reason, steps[-6:], focus=obligation)
            deep_why = ''
            if error := run_budget.check(llm):
                break
            if should_stop and should_stop():
                error = f'已手动停止（第 {len(steps)} 步）'
                break
        if think and llm.recovery_mode in ('advisor', 'supervisor') and llm.think_llm is not None:
            # Counter changes and reworded stagnation notices are not new problems.
            blockers = sorted(ws.blocker_frontier())
            advice_issue = {'blockers': blockers} if blockers else deep_why
            if blockers and ws.staged:
                phase = (ws.workflow.get('formula_report', {}).get('report') or {}).get('phase')
                current_report = ws._flow().compile_feedback(phase) if phase in ('basis', 'all') else None
                advice_issue['issues'] = (current_report or {}).get('issues', [])
            if recovery.claim_advice(advice_issue):
                deep_used += 1
                started_advice = time.time()
                before_advice = (llm.usage.prompt_tokens, llm.usage.completion_tokens)
                try:
                    from bonus_agent.advice_context import build_advice_context
                    context = build_advice_context(ws, steps, current_compile_report())
                    advice = local_advice(llm.think_llm, deep_why, steps, ws.facts, ws.next_hint(), context=context)
                    content = json.dumps(advice, ensure_ascii=False)
                    history.append({'role': 'user', 'content': '【只读纠错建议，必须经原文和程序验证后应用】' + content})
                    advice_ok = True
                except (LLMError, ValueError) as exc:
                    if isinstance(exc, ValueError):
                        recovery.disable_advice(exc)
                    content, advice_ok = f'局部顾问不可用：{exc}；未应用建议，改按确定性诊断继续。关键独立复核仍须通过。下一步：{ws.next_hint()}', False
                    if isinstance(exc, ValueError):
                        content += '；本作业停止后续可选顾问调用，避免重复消耗'
                    history.append({'role':'user','content':content})
                st = Step('（局部诊断）', {'reason': deep_why}, content, advice_ok, deep=True,
                          model_secs=round(time.time() - started_advice, 2),
                          tokens_in=llm.usage.prompt_tokens-before_advice[0],
                          tokens_out=llm.usage.completion_tokens-before_advice[1],
                          request=dict(llm.think_llm.last_call))
                steps.append(st)
                if on_step:
                    on_step(len(steps), st)
                if error := run_budget.check(llm):
                    break
                if should_stop and should_stop():
                    error = f'已手动停止（第 {len(steps)} 步）'
                    break
            think = False  # advice never inherits primary tools or the full conversation
        if think:
            deep_used += 1
        request_think = think or bool(getattr(llm, 'tools_thinking', False))
        request_output = max(8192, llm.think_max_tokens) if request_think else 8192
        card = task_card_data(ws) if ws.staged else {}
        state_text = ws.state(card=card)
        tail = [{"role": "user", "content": state_text + (_deep_note(deep_why, steps) if think else "")}]
        if construction and construction['warn']:
            tail[0]['content'] += '\n【当前缺失的构建任务】' + construction['message']
        if category_focus:
            tail.append({'role': 'user', 'content': '【已核实的字段取值与当前公式】' +
                         json.dumps(category_focus, ensure_ascii=False)})
        focus_report = current_compile_report()
        work = (card.get('workflow') or {}).get('construction') or {}
        if focus_report or runtime_focus_text or category_focus or work.get('runtime_repair'):
            try:
                ws._check_source_version()
            except ToolError as exc:
                error = f'当前运行失败证据已失效：{exc}；未发送本次模型请求。'
                break
        focus_version = fingerprint((focus_report, ws.workflow.get('formula_report', {}).get('phase_version'),
                                     ws.workflow.get('formula_report', {}).get('version')))
        if focus_version != runtime_focus_version:
            from bonus_agent.advice_context import build_runtime_focus_context
            try:
                focus_packet = build_runtime_focus_context(ws, focus_report) if focus_report else None
            except (ToolError, ValueError) as exc:
                error = f'当前运行失败证据包无法安全构建：{exc}；未发送本次模型请求。'
                break
            runtime_focus_text = ('【当前运行失败聚焦包；程序附加，不计工具读取】'
                                  + json.dumps(focus_packet, ensure_ascii=False, default=str)) if focus_packet else ''
            runtime_focus_version = focus_version
        if runtime_focus_text:
            # One current packet per request, outside growing history. Reads do
            # not append duplicates, and compaction cannot discard the only
            # copy of the failed component and its existing repair task IDs.
            tail.append({'role': 'user', 'content': runtime_focus_text})
        # 缓存标记：系统提示 + 任务固定不变；历史在两次整理之间只追加，标在历史最后一条上
        body = [{"role": "user", "content": task, "_cache": True}] + history[:-1] \
            + ([{**history[-1], "_cache": True}] if history else [])
        t_model, u_in, u_out = time.time(), llm.usage.prompt_tokens, llm.usage.completion_tokens
        flow=ws._flow() if ws.staged else None
        stage=flow.stage()[0] if flow else None
        available_tools=[t for t in TOOLS if flow is None or flow.allowed(t['name'],stage)]
        request_system = sys
        active_task = {}
        if (stage == 3 and (focus_report or {}).get('status') != 'FAIL'
                and not recovery.native_guidance and not repair_reads.active):
            # Use the same task card that the model receives, including its phase and validated inputs.
            active_task = work.get('runtime_repair') or work.get('active') or {}
        target = active_task.get('target', '')
        focus_prompt = None
        focus_tools = FORMULA_FOCUS_TOOLS
        if not ws.pending:
            if stage == 3 and (construction or {}).get('obligation', {}).get('kind') == 'pool_inputs':
                focus_prompt = formula_plan_focus_prompt
                focus_tools = FORMULA_PLAN_TOOLS
            elif stage == 3 and work.get('planning_facts') and not recovery.native_guidance and not repair_reads.active:
                focus_prompt = formula_plan_focus_prompt
                focus_tools = FORMULA_PLAN_TOOLS
            elif target.startswith('/tables/'):
                focus_prompt = parameter_table_focus_prompt
                focus_tools = PARAMETER_TABLE_TOOLS
            elif target.startswith('/variables/'):
                focus_prompt = formula_focus_prompt
            elif target == '/report' and work.get('report_task', {}).get('phase') == 'basis':
                focus_prompt = basis_report_focus_prompt
            elif card.get('personnel_task') and target in ('/allocation', '/report'):
                focus_prompt = personnel_focus_prompt
                focus_tools = PERSONNEL_FOCUS_TOOLS
        if focus_prompt:
            request_system = focus_prompt()
            available_tools = [t for t in available_tools if t['name'] in focus_tools]
            proposal = card.get('personnel_task', {}).get('scheme_proposal')
            if focus_prompt is personnel_focus_prompt and proposal:
                request_system = ('当前只确定资金方案与人员方案的归属。已确认资金按对象计算，'
                                  '原文明确先汇总每个人的份额，再四舍五入。现场给出这条原文及完整 plan_calculation 候选。'
                                  '核对后直接提交该候选，保留文件用途、确认的资金来源和原输出。'
                                  '此动作只规划报表归属，分配名单和公式会在下一步继续。'
                                  '若原文或财务答复确有矛盾并影响金额，才提出一个含例子的业务问题。')
                available_tools = [t for t in available_tools if t['name'] in ('plan_calculation', 'ask_question')]
                body = [{'role': 'user', 'content': '本批已有独立复核总额和真实财务确认，继续规划人员分配。'}]
                tail = [{'role': 'user', 'content': json.dumps(
                    {'proposal': proposal, 'confirmed_scope': card['personnel_task']['basis_scope']},
                    ensure_ascii=False)}]
            if active_task.get('scope_reference', {}).get('candidate_call'):
                request_system += ('\n程序已按原文核对相同的缺行系数，并量测当前对象的实际命中。'
                                   'scope_reference.candidate_call 是一条可执行的局部修复，保留其余计算项。'
                                   '按当前原文确认后直接提交或局部修正该候选。首次请求先验证这个写入。')
                available_tools = [t for t in available_tools if t['name'] in ('submit_formula_task', 'ask_question', 'update_dataset')]
        data_preflight = work.get('input_failures') or work.get('input_preflight', {}).get('stage') == 'data'
        if data_preflight and not ws.pending and stage == 3:
            request_system = formula_focus_prompt() + (
                '\n先修当前任务的数据及原文前置条件。input_preflight.input_failures 中的 evidence_candidates '
                '给出实际材料中可核对的条款。缺少登记时用 record_clauses，'
                '用 plan_formula_tasks 补充当前任务的条款 ID，随后等待程序复验。'
                '按报错中的窗口和关联键定位原表，'
                '使用 define_dataset、update_dataset 或 submit_construction_repair 补齐；'
                '只有原始证据仍无法区分影响金额的口径时才提问。')
            data_tools = {'define_dataset', 'update_dataset', 'submit_construction_repair', 'plan_formula_tasks',
                          'record_clauses', 'submit_formula_task', 'check_formula_task',
                          'read_workspace', 'read_sheet', 'read_document', 'query_dataset', 'diagnose_datasets', 'ask_question'}
            available_tools = [t for t in available_tools if t['name'] in data_tools]
        elif work.get('scope_repair') and not ws.pending and stage == 3:
            # A real grouped counterexample already supplies the source clauses,
            # mapped fields and historical candidates. This request must propose
            # a testable write so it cannot spend the repair allowance rereading.
            request_system = formula_focus_prompt() + (
                '\n针对 scope_repair 提交一次联合候选。方案用 scheme，直接反例用 anchor。'
                '用原文确定应该按哪个现有或新建实体计算。'
                '本期群体从业务主表分组，跨期累计从符合口径的历史原表关联，避免以当前项目编号筛掉往期。'
                '已有项目仍按原项目键计算。相关系数更换作用域时，同步更新引用它的守卫和分母。'
                '用 changes 保留已核原文和其他条件。尽量同时修复证据充分的相关范围问题。'
                '程序会全量试算；直接提交候选即可。原件确实矛盾且影响金额才提出业务问题。')
            if work['scope_repair'].get('candidate_call'):
                request_system += ('\nscope_repair.candidate_call 已定位前置输入的原文、分组键和实际源表。'
                                   '先按其完整 args 提交一次，再按返回的反例推进。')
            available_tools = [t for t in available_tools if t['name'] in ('submit_construction_repair', 'ask_question')]
            # A complete structured packet can be submitted by the normal
            # executor. Independent review keeps its configured thinking route.
            request_think = bool(getattr(llm, 'tools_thinking', False))
            request_output = max(8192, llm.think_max_tokens) if request_think else 8192
        elif work.get('tier_repair') and not ws.pending and stage == 3:
            request_system = formula_focus_prompt() + (
                '\n当前是区域阶梯选表修复。tier_repair 给出当前使用的表、原件页码及完整行列。'
                '先根据新旧列及实际分组补齐缺少的档位表任务，复用原格坐标 compile_table。'
                '再用 submit_construction_repair 一次提交选表公式和相关适用条件，保留已有参数及边界。'
                '修复单的 task 必须填写 tier_repair.task 指向的公式任务，勿改写奖金池。'
                '单改选表公式无法改变三张旧表的适用条件，须一并提交表的 applies_when。'
                'variant_candidates 提供按原格登记及编译的缺失列。可复制到 tiers，同时修正 compile.applies_when。'
                '已有同目标的计划任务可直接用 tiers 编译。修改选表分支和适用条件时省略 bindings，原参数绑定沿用。'
                '新旧项目使用各自栏，制度明确始终按新项目的场景沿用新项目栏。'
                '同时执行 tier_repair.routing_clauses 明示的二次归类，别漏掉同一物理区域里的不同费率政策。'
                '实际数据的区域名称在 runtime_repair.table_applicability.field_evidence。'
                '若原件确实支持不同口径才问财务。')
            available_tools = [t for t in TOOLS if t['name'] in (
                'plan_formula_tasks', 'compile_table', 'record_parameter_cells', 'submit_construction_repair',
                'read_parameter_table', 'ask_question')
                and flow.allowed(t['name'], stage)]
            if work['tier_repair']['source_pages']:
                available_tools = [t for t in available_tools if t['name'] != 'read_parameter_table']
            if work['tier_repair'].get('candidate_call'):
                request_system += ('\ntier_repair.candidate_call 补齐了上一轮已提出的分支及对应的原文档位输入。'
                                   '先原样提交，再看程序的逐对象执行结果。')
                available_tools = [t for t in available_tools if t['name'] in ('submit_construction_repair', 'ask_question')]
        elif work.get('runtime_repair', {}).get('policy_candidate') and not ws.pending and stage == 3:
            request_system = ('程序在实际项目发现负值，且 policy_sources 已逐字核对明确的负数计算口径。'
                              '先提交 runtime_repair.policy_candidate，保持原公式并对全部项目复验。')
            available_tools = [t for t in available_tools if t['name'] in ('submit_formula_task', 'ask_question')]
        guided_tool = (guidance or {}).get('next_tool') if stage != 3 else None
        if guidance and guidance.get('next_tool'):
            if guided_tool:
                available_tools = [t for t in TOOLS if t['name'] == guided_tool and flow.allowed(guided_tool, stage)]
                request_system += '\n本次监督已定位下一项工具。核对当前案卷证据，按标准工具协议提交一次。'
            else:
                request_system += '\n核对当前依赖和监督建议。需要先登记、编译或修复前置构件时，使用本阶段提供的对应工具。'
            tail.append({'role': 'user', 'content': '【案卷监督引导】' + json.dumps(
                guidance, ensure_ascii=False, default=str)})
        evidence_focus = (work.get('planning_gap') or {}) if stage == 3 and not ws.pending else {}
        evidence_planning = evidence_focus.get('kind') in ('clause_owners', 'parameter_owners')
        if evidence_planning:
            key = 'clauses' if evidence_focus['kind'] == 'clause_owners' else 'facts'
            request_system = ('依据本次所列原文选择负责实现的任务。直接调用 plan_formula_tasks。'
                              f'已有任务仅提交 id、scheme、target 和 {key}。' + evidence_focus['message'])
            evidence_tools = {'plan_formula_tasks', 'ask_question'}
            # Always offer a source read, including paging for large task boards.
            # Once the supplied packet and two more lookups are available, a
            # further read must resolve genuinely incomplete or truncated input.
            needs_lookup = (evidence_focus['task_count'] > len(evidence_focus['tasks'])
                            or any(row.get('truncated') for row in evidence_focus[key]))
            if needs_lookup or construction_reads.state.get('reads', 0) < 2:
                evidence_tools.update(('read_workspace', 'read_document', 'read_sheet', 'read_parameter_table'))
            available_tools = [t for t in TOOLS if t['name'] in evidence_tools and flow.allowed(t['name'], stage)]
            feedback = []
            for step in steps[-5:]:
                if not step.ok and step.args.get('tool') == 'model_supervision':
                    rejected = json.loads(step.result)
                    if rejected.get('focus') == [evidence_focus['scheme'], evidence_focus['target']]:
                        feedback.append({k: rejected[k] for k in ('issues', 'proposed_owners') if k in rejected})
                elif not step.ok and step.tool == 'plan_formula_tasks':
                    feedback.append(step.result[:1000])
            tail = [{'role': 'user', 'content': json.dumps({'focus': evidence_focus, 'recent_rejections': feedback}, ensure_ascii=False)}]
            # Other phases' instructions in the old history can point to a
            # previously closed fact group. Retain recent evidence for this decision.
            body = [{'role': 'user', 'content': '继续处理当前归属缺项。'}] + [
                {'role': 'user', 'content': st.result[:1600]} for st in steps[-2:] if st.tool in READ_ONLY and st.ok]
        live_gap = (construction or {}).get('obligation') or {}
        if (stage == 3 and not ws.pending and primary_plan_handoff
                and live_gap.get('scheme') == primary_plan_handoff['scheme']
                and live_gap.get('task_target', live_gap.get('target')) == primary_plan_handoff['target']
                and any(t['name'] == 'plan_formula_tasks' for t in available_tools)):
            tail.append({'role': 'user', 'content': '上一次监督没有返回计划。根据本案数据和已登记条款，'
                         '用 plan_formula_tasks 提交覆盖此缺口的任务、依赖与原文归属；回执通过后继续编译。'
                         + json.dumps(live_gap, ensure_ascii=False, default=str)})
            available_tools = [t for t in available_tools if t['name'] in ('plan_formula_tasks', 'ask_question')]
        if mode == "json":
            msgs = [{"role": "system", "content": request_system + JSON_PROTOCOL + json.dumps(available_tools, ensure_ascii=False)}] + body + tail
            try:
                if ws.staged:
                    guard_messages(msgs,llm,output_tokens=request_output)
                text = llm.chat(msgs, json_out=True, temperature=AGENT_TEMPERATURE, **({"think": True} if request_think else {}))
            except ContextBudgetError as e:
                try:
                    compacted=context_retries<2 and compact_local_context(msgs,body,tail,None,request_output)
                except ContextBudgetError as floor:
                    error=f'{floor}；固定系统指令、工具定义与当前任务本身已超过配置预算，未调用模型，也不重试或升级Pro。'
                    break
                if not compacted:
                    error=f'{e}；上下文没有可继续整理的空间，保留案卷，未调用Pro。'
                    break
                context_retries += 1
                deep_why = ''
                seen.clear()
                steps.append(Step('（本地上下文整理）',{},'已按本地预算整理历史；材料仍在文件索引和工作区，不调用顾问判断材料缺失。',True))
                if on_step:
                    on_step(len(steps), steps[-1])
                continue
            except LLMError as e:
                if isinstance(e, RunBudgetError):
                    error = str(e)
                    break
                if _context_overflow(str(e)) and context_retries < 2:
                    context_retries += 1
                    _shrink(history, max(1500, _size(history) // 2), keep=2)
                    deep_why = ''
                    steps.append(Step("（上下文恢复）", {}, '服务返回上下文超限，已由程序整理历史；按工作区和原文引用继续，不升级业务顾问。', False))
                    if on_step:
                        on_step(len(steps), steps[-1])
                    continue
                error = str(e)
                break
            context_retries=0
            reasoning = getattr(llm, "last_reasoning", "") if request_think else ""
            history.append({"role": "assistant", "content": _short_thought(text),
                            **({"reasoning_content": reasoning} if reasoning else {})})
            try:
                act = parse_json(text)
                a = act.get("args") or {}
                if isinstance(a, dict) and act.get("thought") and not a.get("thought"):
                    a = {"thought": act["thought"], **a}
                calls = [{"id": "", "name": act["tool"], "arguments": json.dumps(a, ensure_ascii=False)}]
            except (LLMError, KeyError, TypeError, ValueError):
                history.append({"role": "user", "content": '格式不对：请只输出 {"thought": ..., "tool": ..., "args": {...}}'})
                steps.append(Step("（格式不对）", {"_raw": (text or "")[:20000]}, "回复不是 {thought, tool, args} 格式，未执行", False))
                if on_step:
                    on_step(len(steps), steps[-1])
                continue
        else:
            msgs = [{"role": "system", "content": request_system}] + body + tail
            try:
                if ws.staged:
                    guard_messages(msgs,llm,tools=openai_tools(available_tools),output_tokens=request_output)
                reply = llm.chat_tools(msgs, openai_tools(available_tools), temperature=AGENT_TEMPERATURE, **({"think": True} if request_think else {}))
            except ContextBudgetError as e:
                try:
                    compacted=context_retries<2 and compact_local_context(msgs,body,tail,openai_tools(available_tools),request_output)
                except ContextBudgetError as floor:
                    error=f'{floor}；固定系统指令、工具定义与当前任务本身已超过配置预算，未调用模型，也不重试或升级Pro。'
                    break
                if not compacted:
                    error=f'{e}；上下文没有可继续整理的空间，保留案卷，未调用Pro。'
                    break
                context_retries += 1
                deep_why = ''
                seen.clear()
                steps.append(Step('（本地上下文整理）',{},'已按本地预算整理历史；材料仍在文件索引和工作区，不调用顾问判断材料缺失。',True))
                if on_step:
                    on_step(len(steps), steps[-1])
                continue
            except LLMError as e:
                if isinstance(e, RunBudgetError):
                    error = str(e)
                    break
                if _context_overflow(str(e)) and context_retries < 2:
                    context_retries += 1
                    _shrink(history, max(1500, _size(history) // 2), keep=2)
                    deep_why = ''
                    steps.append(Step("（上下文恢复）", {}, '服务返回上下文超限，已由程序整理历史；按工作区和原文引用继续，不升级业务顾问。', False))
                    if on_step:
                        on_step(len(steps), steps[-1])
                    continue
                if _context_overflow(str(e)):
                    error = f"上下文恢复已尝试 {context_retries} 次仍超限；保留当前工作区，未通过的结果不能交付：{e}"
                    break
                if turn == 0:  # 模型或服务不支持原生工具调用，改用 JSON 协议
                    mode = "json"
                    continue
                error = str(e)
                break
            context_retries=0
            calls = [{**c, "raw": c["arguments"], "arguments": _fix_arguments(c["arguments"])} for c in reply["tool_calls"]]
            reasoning = (reply.get("reasoning") or "") if request_think else ""
            history.append(reply.get('signed_message') or {"role": "assistant", "content": reply["content"],
                            **({"reasoning_content": reasoning} if reasoning else {}),
                            **({"tool_calls": [{"id": c["id"], "type": "function",
                                                "function": {"name": c["name"], "arguments": _short_thought(c["arguments"])}}
                                               for c in calls]} if calls else {})})
            if not calls and think and (reply.get("content") or reasoning).strip():
                # 深度思考的那一步（可能换了更强的模型）只写了分析、没动手：分析留在历史里，下一步回到平时的模型按分析调用工具，
                # 不算“没调用工具”（否则换模型思考反而让整轮失败）
                if not reply.get('signed_message'):
                    history[-1] = {"role": "assistant", "content": (reply.get("content") or "").strip() or reasoning.strip()[:6000]}
                history.append({"role": "user", "content": "上面是深度思考得出的分析。现在按这个分析调用工具动手改；全部完成后调用 finish。"})
                deep_why = ""
                continue
            if not calls:
                nudges += 1
                if nudges > 3:
                    error = "模型多次没有调用工具"
                    break
                history.append({"role": "user", "content": "请调用工具继续工作；全部完成后调用 finish。"})
                continue
        model_secs = time.time() - t_model
        model_tokens = (llm.usage.prompt_tokens - u_in, llm.usage.completion_tokens - u_out)
        turn_start, skipped = len(history) - 1, 0     # 本轮 assistant 消息的位置；被拦下的重复调用数
        turn_steps = len(steps)                       # 本轮第一步的位置：深度思考的内容记在它上面，并据本轮结果决定下一步是否思考
        failed_now: set[str] = set()                  # 这次回复里已经算过一次失败的工具
        said = "" if mode == "json" else (reply.get("content") or "").strip()     # 原生工具调用时模型写在正文里的思考
        # 上一批参数的拒绝原因已经在工具结果里、并在刚才这一步的任务卡里给过一次：不再每步重发（会引着模型反复重试）
        ws._fact_rejections = []
        for call_index, c in enumerate(calls):
            if call_index and should_stop and should_stop():
                error = f'已手动停止（第 {len(steps)} 步）'
                break
            if recovery.error or ws.done:
                break  # no later write in the same model response may bypass the stop
            tool_response = ({'role': 'tool', 'tool_call_id': c['id'],
                              **({'name': c['name']} if reply.get('signed_message') else {})}
                             if mode != 'json' else None)
            ws._unit_rejections = [] if c['name'] in ('record_facts', 'record_parameter_cells') else None
            args, note, dup = {}, "", False
            thought, bare = _split_thought(c["arguments"])
            thought = thought or said
            renamed = _guess_tool(c["name"], bare, handlers)
            if renamed:                          # 工具名写错（实测把参数名 thought 当成工具名），参数只对得上一个只读工具
                c = {**c, "name": renamed[0]}
            sig = f"{c['name']}:{bare}"          # 思考不同、参数相同，仍是同一个调用
            if c["name"] in READ_ONLY and sig in seen:
                repeats += 1
                stuck = f"反复调用 {c['name']}（参数相同，内容没有变化）"
                result = (f"这次调用与第 {seen[sig]} 步完全相同，内容没有变化，已跳过。不要重复调用；"
                          f"需要更多内容请换参数（如 start_row、offset），否则根据已有信息进行下一步。"
                          f"程序判断的下一步：{ws.next_hint()}")
                try:
                    shown = json.loads(bare)             # 日志里记下被拦下的实际参数，事后能看出重复的是什么
                except json.JSONDecodeError:
                    shown = {}
                steps.append(Step(c["name"], shown if isinstance(shown, dict) else {}, result, False, thought))
                steps[-1]._repair_scope = repair_scope(ws)
                if on_step:
                    on_step(len(steps), steps[-1])
                history.append(
                    {"role": "user", "content": f"【{c['name']} 的结果】\n{result}"}
                    if mode == "json"
                    else {**tool_response, "content": result}
                )
                skipped += 1
                continue
            t_tool = time.time()
            saved_draft = False
            try:
                args = json.loads(c["arguments"] or "{}")
                if not isinstance(args, dict):
                    raise ToolError("参数必须是 JSON 对象")
                if "_invalid_json" in args:
                    raise ToolError(args["_invalid_json"])
                args.pop("thought", None)
                note = args.pop("_note", "")
                if (c['name'] == 'define_dataset' and dataset_patch_envelope(args)
                        and args['name'] in ws.datasets):
                    renamed = ('update_dataset', '已按 name + changes 的更新参数调用 update_dataset。')
                    c = {**c, 'name': renamed[0]}
                    sig = f"{c['name']}:{bare}"
                fn = handlers.get(c["name"])
                args = _coerce_args(c["name"], args)
                note = "\n".join(x for x in (note, args.pop("_fixed", ""), renamed[1] if renamed else "") if x)
                if fn is None:
                    raise ToolError(("thought 不是工具，是每个工具都有的参数：直接调用要用的工具，把思考写在它的 thought 参数里。"
                                     if c["name"] == "thought" else f"没有工具 {c['name']}。")
                                    + f"可用：{list(handlers)}")
                if category_focus and c['name'] == 'query_dataset':
                    from bonus_agent.data_profile import category_probe
                    field = category_focus['field_evidence']['field']
                    if category_probe(args) == (category_focus['dataset'], field):
                        raise ToolError(f'query.category_complete：{category_focus["dataset"]}.{field}的完整取值、'
                                        f'数量和源行已给出。{category_focus["next"]} 当前任务 {category_focus["task"]}')
                if c['name'] not in READ_ONLY:
                    category_focus = None  # A later call in this batch may see new rules or a different mapping.
                if ws.staged and not ws._flow().allowed(c['name']):
                    raise ToolError('workflow.gate：该操作的前置阶段尚未通过。下一步：'+ws._flow().hint())
                if guided_tool and (c['name'] != guided_tool or call_index):
                    raise ToolError(f'监督引导的本次操作限一次 {guided_tool}，按当前证据核对后继续。')
                if evidence_planning:
                    if c['name'] not in evidence_tools:
                        raise ToolError('construction.phase：' + evidence_focus['message'])
                    if c['name'] == 'plan_formula_tasks':
                        from bonus_agent.rule_package import plan_evidence_owners
                        value = plan_evidence_owners(ws, evidence_focus, **args)
                    else:
                        value = fn(**args)
                else:
                    value = fn(**args)
                if c['name'] == 'submit_construction_repair':
                    ws._resume_tier_candidate = None
                if isinstance(value, (dict, list)):
                    from bonus_agent.context import tool_result
                    result = (json.dumps(value, ensure_ascii=False, default=str) if c['name'] == 'read_workspace'
                              else tool_result(ws, c['name'], value))
                else:
                    result = str(value)
                if c["name"] in CARRY_READS:
                    if carried.get(sig) == result:      # 清空对话时已附上、内容没变：不再整段重发
                        result = ("内容和上面说明里【之前读过、内容没变的工作区内容】附的那段完全一样，工作区没有变化，"
                                  f"直接用那里的内容，不用再读。下一步（程序判断）：{ws.next_hint()}")
                    else:
                        recent_reads.pop(sig, None)
                        recent_reads[sig] = (c["name"], dict(args), result)
                result, ok = result + (f"\n{note}" if note else ""), True
                if ws.staged and isinstance(value,dict) and value.get('status') in ('FAIL','ERROR'):
                    ok=False
                if c['name']=='record_facts' and ws._fact_rejections:
                    ok=False  # Preserve accepted rows, but never report a partly rejected batch as success.
                    if result.startswith('已登记 '):
                        ws.changed = True
                if c['name'] == 'record_parameter_cells' and isinstance(value, dict) and value.get('status') == 'PARTIAL':
                    ok = False
                    saved_draft = any(not row.get('reused') for row in value.get('facts', []))
                if c['name'] in ('set_rules', 'compile_table') and getattr(ws, 'last_blocking', None) and 'no-op' not in result:
                    saved_draft, ok = True, False
                    result = '草稿已保存，校验未通过；尚不能计算金额。\n' + result
            except ToolError as e:
                result, ok = f"错误：{e}", False
                if c['name'] in {'evaluate','trial_run','explain'} and any(code in result for code in ('parent_unknown','link_unmatched')):
                    try:
                        diagnostic=json.dumps(ws.diagnose_datasets(),ensure_ascii=False,default=str)
                    except (ToolError,ValueError,KeyError,TypeError) as exc:
                        diagnostic=f'原始表诊断未完成：{exc}；先检查数据定义和原始列。'
                    result=result[:2400]+'\n【原始数据诊断】\n'+_clip(diagnostic,6500)
                    result += '\n下一步按诊断核对期间和父键；用 update_dataset 局部修复后再试算，完整诊断用 diagnose_datasets，不要重复 evaluate。'
            except json.JSONDecodeError as e:
                result, ok = f"错误：参数不是合法 JSON：{e}", False
            except TypeError as e:
                result, ok = f"错误：参数不对：{_missing_args(c['name'], e)}", False
            except ExprError as e:            # 规则里存着解析不了的式子（如老案卷）：指出是哪一条
                broken = _broken_exprs([ws._ruleset(s) for s in ws.schemes]) if ws.schemes else []
                result, ok = ("错误：规则里有式子解析不了，先用 set_rules 改好这一条，其他工具才能用：\n"
                              + ("\n".join(f"- {w}：{m}" for w, m in broken[:6]) if broken else str(e)[:800])), False
            except (AttributeError, KeyError, IndexError, ValueError) as e:     # 参数结构和工具说明不一致（如对象写成了列表）
                result, ok = (f"错误：参数结构不对（{type(e).__name__}: {e}）。请按工具说明的格式重写："
                              "要求对象 {...} 的地方不要写成列表 [...]，反之亦然"), False
            if ws._unit_rejections and not ws.pending:
                from bonus_agent.stuck_question import cell_unit_question
                for rejected, reasons in ws._unit_rejections:
                    question = cell_unit_question(ws, rejected, reasons)
                    if question:
                        q = Question(id=_next_qid(ws.questions), round=ws.round, blocking=True, **question)
                        ws.questions.append(q)
                        ws.summary = f'原表单位待财务确认，答复 {q.id} 后继续核算'
                        ws.done = ws.changed = True
                        result += '\n' + ws.summary
                        break
            ws._unit_rejections = None
            if len(result) > MAX_RESULT_CHARS:
                result = result[:MAX_RESULT_CHARS] + "……（已截断）"
            if not thought:
                result += "\n（提醒：每次调用都先在 thought 里写思考：上一步观察到了什么、为什么做这一步、预期看到什么。）"
            step = Step(c["name"], args if isinstance(args, dict) else {}, result, ok, thought,
                        at=time.strftime("%H:%M:%S", time.localtime(t_tool)), secs=round(time.time() - t_tool, 2),
                        request=dict(llm.last_call))
            step._repair_scope = repair_scope(ws)
            if c['name'] == 'compile_formulas' and ws.staged:
                # Retain the program's complete report at this exact point in a
                # batch. A later tool can replace it; the displayed summary may
                # omit issues and is not proof that omitted objects were fixed.
                step._repair_compile_report = json.loads(json.dumps(
                    current_compile_report() or {}, default=str))
            failed_validation = ok and isinstance(value, dict) and value.get('status') == 'FAIL'
            # 工具名不存在是调用协议的错，与案卷无关：本轮的卡住检测照常计数，但不写进跨轮的纠错记录，
            # 否则下一轮一开始就被“同一问题累计失败”拦停，重新运行也没用
            if (not ok or failed_validation) and not saved_draft and c['name'] in handlers:
                recovery.failure(c['name'], step.args, result, waiting=bool(ws.pending))
            if len(steps) == turn_steps:     # 本次回复的第一个调用：记上模型用时和 tokens
                step.model_secs, (step.tokens_in, step.tokens_out) = round(model_secs, 2), model_tokens
            if c.get("raw") and c["raw"] != c["arguments"]:     # 模型的原文（格式有误、程序改过或没能执行）留档，便于做回放用例
                step.args = {**step.args, "_raw": c["raw"][:20000]}
            if ok and c["name"] in WRITE_TOOLS:
                ws.changed = True
            if (c["name"] not in READ_ONLY or not ok) and (sig, result) != last_write:   # 紧挨着的原样重复下面另有处理
                key = (sig, result[:300])
                if ok and c["name"] not in READ_ONLY and key not in again:
                    again.clear()              # 写入类工具得到了新的结果：有进展，重新计
                again[key] = again.get(key, 0) + 1
                if again[key] >= MAX_STUCK:
                    repeats = MAX_STUCK
                    stuck = (f"同一个 {c['name']} 调用原样提交了 {again[key]} 次（中间夹着别的调用），结果每次都一样："
                             f"{result.removeprefix('错误：')[:300]}")
                elif again[key] == MAX_STUCK - 1:
                    result += (f"\n注意：这个调用和之前的一次完全相同，结果也一样，原样再提交不会有变化。"
                               f"按上面的结果换一种写法或做法；再原样提交一次就算卡住。下一步（程序判断）：{ws.next_hint()}")
                    step.result = result
            if c["name"] in READ_ONLY and ok:
                seen[sig] = len(steps) + 1
            elif c["name"] not in READ_ONLY:
                if (sig, result) == last_write:      # 写入类工具原样重复、结果也一样：同样算原地打转
                    repeats += 1
                    stuck = f"反复提交相同的 {c['name']}，结果：{result[:300]}"
                    dup = ok
                last_write = (sig, result)
                seen.clear()   # 工作区变了，重新读取是合理的
                if ok and not dup and repeats < MAX_STUCK:
                    # 写入有了新结果就是进展：之前零星被拦下的重复读取不再累计。
                    # 实测两次重复读取（第 240、241 步）隔着 6 次成功的定义数据表，第 249 步再重复一次就判成卡住、整轮停下
                    repeats = 0
                if dup:
                    # 成功的一步原样又做了一遍：不把它留在历史里（小模型会照着历史接着重复），改成一句说明和程序判断的下一步
                    result = (f"这一步和上一步的 {c['name']} 完全相同，结果也一样：上一步已经生效，不需要再提交。"
                              f"下一步（程序判断）：{ws.next_hint()}")
                    step.result = result
                    skipped += 1
            # 同一工具因为同一个原因连续失败才算卡住；原因变了说明在往前改（如 finish 先后被不同的检查拦下）
            # 原因相同还要是同一个对象（如同一张表）：先后把三张表各写错一次是三个问题，不是在原地打转；
            # 同一次回复里并排的几个调用，模型还没看到前一个的结果，只算一次
            what = str((args or {}).get("name") or (args or {}).get("node") or (args or {}).get("scheme") or "") \
                if isinstance(args, dict) else ""
            why = re.sub(r"\d+", "", result.removeprefix("错误：").split("\n", 1)[0])[:15] + "|" + what
            # 一批参数里有登记上的、也有被拒的：步骤标为失败（不能当成整批通过），但有进展，不计入连续失败。
            # 否则去掉数字后每批的第一行都是“已登记 条（台账共 条）”，逐批推进也会被当成同一原因连续失败、判为卡住；
            # 同一条反复被拒仍由 recovery.failure 按完整原因计数拦下
            listed = _issue_set(result)
            if listed is not None and not ok:
                # 编译公式、准备数据这类检查一次报一串问题，第一行永远是 {"status": "FAIL"...：只看开头会把逐条改掉的进展当成同一原因。
                # 实测第 4 轮 compile_formulas 的问题从几十条减到 5 条，仍按“连续 3 次失败”停下。上次的问题有改掉的就算在推进
                prev = fail_issues.get(c["name"])
                if prev is not None and not listed >= prev:
                    fail_why[c["name"]] = None
                fail_issues[c["name"]] = listed
            elif ok:
                fail_issues.pop(c["name"], None)
            partial = _partial_facts(c["name"], ok, result) or saved_draft
            if ok or partial:
                fails[c["name"]] = 0
            elif c["name"] not in failed_now:
                fails[c["name"]] = fails.get(c["name"], 0) + 1 if fail_why.get(c["name"]) == why else 1
                failed_now.add(c["name"])
            fail_why[c["name"]] = None if ok or partial else why
            if ok and c["name"] in ("remove_dataset", "remove_facts"):     # 建了又删、删了又建：没有进展的来回改
                what = str((args or {}).get("name", ""))
                undo[(c["name"], what)] = undo.get((c["name"], what), 0) + 1
                if undo[(c["name"], what)] >= MAX_STUCK:
                    repeats = MAX_STUCK
                    stuck = f"「{what}」反复建了又删（{undo[(c['name'], what)]} 次），没有进展"
                elif undo[(c["name"], what)] == MAX_STUCK - 1:
                    result += (f"\n注意：「{what}」已经删了 {MAX_STUCK - 1} 次。先想清楚它该怎么定义再动手，"
                               f"再删一次就算卡住；拿不准就用 ask_question 问财务")
                    step.result = result
            if (ok or saved_draft) and c["name"] == "set_rules" and not (ws.staged and not ws.results):
                # 每次都改掉了几个（阻断问题在减少）是在推进，只是一次没改完，不算卡住；
                # 一个也没改掉才算原地打转。某一个问题一直挂着、别的在改，放宽到两倍次数再停
                now = getattr(ws, "last_blocking", set())
                same_block = same_block + 1 if now and prev_full and not (prev_full - now) else (1 if now else 0)
                stay = now & prev_block if prev_block else now
                long_block = long_block + 1 if now and stay and prev_block else (1 if now else 0)
                prev_full, prev_block = now, (stay if stay and long_block > 1 else now)
                if same_block >= MAX_STUCK or long_block >= 2 * MAX_STUCK:
                    repeats = MAX_STUCK
                    n = same_block if same_block >= MAX_STUCK else long_block
                    stuck = f"set_rules 连续 {n} 次保存后仍有同样的阻断问题，最后一次：{result[:300]}"
                elif same_block == MAX_STUCK - 1 or long_block == 2 * MAX_STUCK - 1:
                    result += ("\n注意：同样的阻断问题已经连续几次没改掉。再出现一次就算卡住；"
                               "如果是规则写法表达不了材料的要求，用 ask_question 问财务或说明卡在哪里")
                    step.result = result
            if fails[c["name"]] >= MAX_STUCK:
                stuck = f"{c['name']} 连续 {fails[c['name']]} 次失败，最后一次：{result[:300]}"
            if c["name"] in QUERY_TOOLS:
                idle += 1
                if idle >= 2 * IDLE_WARN:
                    repeats = MAX_STUCK
                    stuck = f"连续 {idle} 次只用 evaluate / explain 查询，没有改规则、验算或提问，工作区没有进展"
                elif idle == IDLE_WARN:
                    result += (f"\n注意：已经连续 {idle} 次只查询、没有任何改动。根据已查到的信息做决定："
                               "规则错了就 set_rules 改，验算式错了就重写 verify，两边都拿不准就 ask_question 把差异写给财务。"
                               f"再查 {IDLE_WARN} 次仍没有改动就算卡住。下一步（程序判断）：{ws.next_hint()}")
                    step.result = result
            elif c["name"] not in READ_ONLY and ok:
                idle = 0
            if c["name"] in READ_TOOLS:
                reads += 1
                if reads >= READ_WARN and (reads - READ_WARN) % READ_AGAIN == 0:
                    # T4：换了更强的模型后整轮都在逐页读表（120 步里读了 68 次），一条规则没写就把这一轮用完了
                    result += (f"\n注意：已经连续读了 {reads} 次材料，还没有登记参数、定义数据表或写规则，读到的内容不落下来，"
                               "对话变长后会被整理掉。现在先把已经读到的落下来：规则文档里的参数用 record_facts 登记，"
                               "看过表头的数据表用 define_dataset 定义（大表不用逐页读完：定义后用 evaluate 统计行数、取值和合计）。"
                               f"下一步（程序判断）：{ws.next_hint()}")
                    step.result = result
            elif c["name"] not in READ_ONLY and ok:
                reads = 0
            if c["name"] in READ_ONLY and ok:
                # 历史整理会清掉 seen（较早的结果被省略，重读一次是合理的），所以上面的原样重复检测在整理后失效。
                # 同一位置在两次写入之间读到第三次，就是读到后面、前面已被整理掉、又从头再翻：按卡住处理。
                # limit 不同但位置相同算同一次读取（模型会把 50 改成 45 再翻一遍）
                rsig = c["name"] + ":" + json.dumps({k: v for k, v in (args or {}).items() if k != "limit"},
                                                    ensure_ascii=False, sort_keys=True, default=str)
                rereads[rsig] = rereads.get(rsig, 0) + 1
                quiet += 1
                if rereads[rsig] >= MAX_STUCK:
                    repeats = MAX_STUCK
                    stuck = (f"同一内容（{c['name']} {rsig.split(':', 1)[1][:120]}）在没有任何改动的情况下读了 {rereads[rsig]} 次："
                             "读到后面，前面读过的已被整理掉，又从头再读")
                elif quiet >= QUIET_STUCK:
                    repeats = MAX_STUCK
                    stuck = f"连续 {quiet} 步只读取，没有登记、定义数据、写规则或提问，工作区没有进展"
                elif rereads[rsig] == MAX_STUCK - 1 or quiet == QUIET_WARN:
                    result += (f"\n注意：" + (f"这一页在没有任何改动的情况下已经读过 {rereads[rsig]} 次（较早的结果被整理掉了）。"
                                             if rereads[rsig] == MAX_STUCK - 1 else f"已经连续 {quiet} 步只读取、没有任何写入。")
                               + "不要从头通读：台账、条款列表默认是简表，按 name 或 query 只查这一步要用的几项，"
                                 "查到的名字马上用于 compile_table / bind_facts / set_rules，或用 note 记下；"
                                 "同一页再读一次、或再连续只读下去就算卡住。"
                               + f"下一步（程序判断）：{ws.next_hint()}")
                    step.result = result
            elif c["name"] not in READ_ONLY and ok:
                rereads.clear()
                quiet = 0
            steps.append(step)
            if on_step:
                on_step(len(steps), step)
            if mode == "json":
                history.append({"role": "user", "content": f"【{c['name']} 的结果】\n{result}"})
            else:
                history.append({**tool_response, "content": result})
        if request_think:
            for st in steps[turn_steps:]:
                st.deep = True
            if reasoning and len(steps) > turn_steps:
                st = steps[turn_steps]
                st.thought = f"【深度思考】{reasoning.strip()[:DEEP_SHOW]}" + (f"\n{st.thought}" if st.thought else "")
        if len(steps) > turn_steps:       # 模型这次回复的用时和 tokens 记在本次第一个调用上
            first = steps[turn_steps]
            first.model_secs, (first.tokens_in, first.tokens_out) = round(model_secs, 2), model_tokens
        model_steps = steps[turn_steps:]
        native_changed = False
        read_budget_warned = False
        for step_index, st in enumerate(model_steps):
            if st.tool == 'submit_construction_repair' and not st.ok:
                construction_reads.reject_joint(construction)
            recovery.set_repair_scope(st._repair_scope if hasattr(st, '_repair_scope') else repair_scope(ws))
            task_specs = ws.workflow.get('construction', {}).get('tasks', {}).values()
            table_tasks = task_specs if st.tool == 'compile_table' else ()
            native_changed = recovery.observe_native_feedback(st.tool, st.args, st.result, st.ok,
                                                               table_tasks=table_tasks, task_specs=task_specs) or native_changed
            # Native feedback and reads are observed in execution order: reads
            # before the first failed attempt must not spend its new allowance.
            observed_budget = repair_reads.observe([st], recovery.state.get('native_repairs', {}),
                                                   getattr(st, '_repair_compile_report', None), READ_ONLY,
                                                    attempts=model_steps[:step_index + 1], scope=recovery.state['repair_scope'])
            read_budget_warned = read_budget_warned or observed_budget['warn']
        if any(s.tool in ('set_rules', 'compile_table', 'record_parameter_cells', 'bind_facts', 'submit_formula_task',
                          'plan_formula_tasks', 'check_formula_task', 'submit_construction_repair')
               and s.ok for s in model_steps):
            record_table_checks(recovery.revalidate_saved_tables(ws))
        rechecked = automatic_recheck()
        recovery.set_repair_scope(repair_scope(ws))
        read_budget = repair_reads.observe([], recovery.state.get('native_repairs', {}),
                                           current_compile_report(), READ_ONLY, attempts=model_steps,
                                           scope=recovery.state['repair_scope'])
        if read_budget['active'] and (read_budget_warned or read_budget['halt']):
            ws.notes['当前修复读取预算'] = read_budget['message']
            history.append({'role': 'user', 'content': '【当前修复读取预算】' + read_budget['message']})
        elif not read_budget['active']:
            ws.notes.pop('当前修复读取预算', None)
        if read_budget['halt']:
            recovery.halt(read_budget['message'], repair_read=read_budget)
        if construction:
            construction = construction_focus(previous=construction['id'],
                                              reads=sum(st.tool in READ_ONLY for st in model_steps))
        if recovery.native_guidance:
            ws.notes['程序修复指引'] = recovery.native_guidance
            if native_changed:
                history.append({'role': 'user', 'content': '【程序修复指引，未调用顾问】' + recovery.native_guidance})
        else:
            ws.notes.pop('程序修复指引', None)
        deep_why = _deep_reason(model_steps, skipped, ws, fails)
        if any(not ok for _, ok, _ in rechecked):
            # A fresh deterministic counterexample goes back to the primary model first.
            # Required independent monetary review still uses its configured reviewer.
            deep_why = ''
        discovery = False
        stalled_construction = ''
        if ws.staged:
            for st in steps[turn_steps:]:
                discovery = discover(st, discovered_reads) or discovery
        if (ws.staged and ws.drafts) or any(
                st.tool in {"bind_facts", "compile_table", "validate_parameters", "trial_run", "finish", "set_rules", "apply_repair"}
                for st in steps[turn_steps:]):
            stagnant = progress_watch.observe_workspace(ws, discovery=discovery and not read_budget['active'],
                                                        compile_report=current_compile_report())
            frontier = progress_watch.previous  # includes unresolved objects masked by incomplete checks
            if discovery and not read_budget['active']:
                quiet = 0
            recovery.state['progress'] = {'previous': sorted(progress_watch.previous), 'stagnant': stagnant,
                                          'reads': sorted(discovered_reads), 'compile': progress_watch.compile_state}
            recovery.save()
            if stagnant >= 2 and frontier:
                progress_reason = f"连续 {stagnant + 1} 次检查没有消除既有问题；工具返回成功不代表有进展。" + "；".join(sorted(frontier)[:3])
                stalled_construction = progress_reason
                deep_why = '' if recovery.native_guidance or read_budget['active'] else progress_reason
                ws.notes["纠错进度"] = (progress_reason + ('。当前明确动作：' + ws._flow().hint() if ws.staged and not ws.results else
                                      "。先做局部参数预检；金额问题用 review_calculation 定位，"
                                      "按原文修复，已有独立基线时使用 preview_repair / verify_repair / apply_repair。"
                                      "禁止通过改答案、降低校验或把分配池归零消除问题。"))
            elif not stagnant or not frontier:
                ws.notes.pop("纠错进度", None)
            if frontier and stagnant >= (12 if ws.staged and not ws.results else 5):
                if ws.pending:
                    repeats, stuck = MAX_STUCK, progress_reason
                else:
                    recovery.halt(progress_reason)
        elif discovery:
            recovery.state['progress'] = {'previous':sorted(progress_watch.previous), 'stagnant':progress_watch.stagnant,
                                          'reads':sorted(discovered_reads), 'compile':progress_watch.compile_state}
            recovery.save()
        if read_budget['active']:
            deep_why = ''  # the existing program counterexample needs a bounded repair, not another advisor
        recovery.save()
        repair = apply_model_repair(recovery.error or construction_stop(construction) or stalled_construction, steps[turn_steps:])
        if repair is None and supervisor:
            from bonus_agent.supervision import planning_focus

            rejected_plan = bool(stalled_construction and any(st.tool == 'plan_formula_tasks' and not st.ok for st in model_steps))
            if gap := planning_focus(ws, construction, rejected=rejected_plan):
                repair = apply_supervision(construction['message'], steps[turn_steps:], focus=gap)
        if repair:
            deep_why = ''
            if repair.get('saved'):
                if error := run_budget.check(llm) or recovery.error:
                    break
                automatic_recheck()
                progress_watch.observe_workspace(ws, discovery=True, compile_report=current_compile_report())
                recovery.state['progress'] = {'previous': sorted(progress_watch.previous), 'stagnant': progress_watch.stagnant,
                                              'reads': sorted(discovered_reads), 'compile': progress_watch.compile_state}
                recovery.save()
                repeats, stuck, last_write = 0, '', None
                for tracker in (fails, fail_why, fail_issues, seen, again, rereads):
                    tracker.clear()
                continue
        if skipped and skipped == len(calls) and not rechecked:
            # 整轮都是被拦下的重复调用：不把它留在历史里，否则小模型会照着历史接着重复；只留一句说明
            del history[turn_start:]
            history.append({"role": "user", "content": f"（你刚才又原样调用了 {calls[0]['name']}，和之前完全相同，没有任何变化。"
                                                       f"不要再重复；下一步（程序判断）：{ws.next_hint()}）"})
        if recovery.error:
            error = recovery.error
            ws.done = False
            break
        if error := construction_stop(construction):
            break
        if ws.done:
            break
        now = ws.phase() if not message or ws.staged else reached
        focus=ws._flow().stage() if ws.staged else None
        if (ws.staged and focus!=reached_focus) or (not ws.staged and now>reached):
            if ws.staged and focus[0] <= highest_stage:
                reached_focus = focus
                note = '阶段回退或恢复：保留已读证据、任务计划和历史，只处理当前前置缺口。下一步：' + ws._flow().hint()
                history.append({'role':'user','content':note})
                steps.append(Step('（恢复当前任务）', {}, note, True))
                if on_step:
                    on_step(len(steps), steps[-1])
                continue
            if ws.staged:
                highest_stage = max(highest_stage, focus[0])
            # 进入新阶段：上一阶段的结论都已存进工作区（台账、条款、规则、试算、验算），对话历史里的读数、试错不再需要，
            # 清掉腾出上下文，让模型只看材料包和工作区状态专心做这一阶段（小上下文的模型尤其需要）
            reached = now
            reached_focus=focus
            note = _phase_note(ws, now)
            failed = [(n, issues) for n, ok, issues in rechecked if not ok]
            if failed:      # 程序已经替它跑过：直接给出没通过的问题，不必再调用一次才看到
                n, issues = failed[0]
                note += (f"\n\n刚才的修改让前面的检查失效，程序已自动重跑 {n}，没有通过（不用再调用它，先按下面改）：\n"
                         + "\n".join(f"- {str(i)[:400]}" for i in issues[:6]))
            carry, carried = _carry_reads(ws, recent_reads, carry_chars)
            note += carry
            at = max((i for i, m in enumerate(history) if m["role"] == "assistant"), default=len(history))
            keep = history[at:]          # 刚完成的这一步（如试算结果和抽查）留着，接下来要看
            history.clear()
            history += [{"role": "user", "content": note}] + keep
            repeats, last_write, stuck, idle, quiet = 0, None, "", 0, 0
            for d in (fails, fail_why, fail_issues, seen, undo, again, rereads):
                d.clear()
            same_block, prev_full, long_block, prev_block = 0, set(), 0, set()
            deep_why = ""
            steps.append(Step("（进入新阶段）", {}, note, True))
            if on_step:
                on_step(len(steps), steps[-1])
            continue
        if (repeats >= MAX_STUCK or any(n >= MAX_STUCK for n in fails.values())) and ws.pending:
            # 已经向财务提了阻断问题、又卡住了：多半就卡在等答复的地方。本轮到此为止等答复（不算失败），不再试错烧 tokens
            ws.summary = ws.summary or f"本轮停在：{stuck[:200]}。已提的问题答复后接着做"
            ws.done = True
            steps.append(Step("（等答复）", {}, f"已有 {len(ws.pending)} 个问题等财务答复，又卡在：{stuck[:300]}。本轮先停下等答复", True))
            if on_step:
                on_step(len(steps), steps[-1])
            break
        if (repeats >= MAX_STUCK or any(n >= MAX_STUCK for n in fails.values())) and reflected < reflect:
            # 卡住了先不停：清掉原地打转的对话历史（小模型会照着历史接着重复，也白占上下文），
            # 只留卡在哪、试过什么、程序的判断，让智能体回到材料和数据重新想、换一种做法。工作区（数据表、规则、台账）都保留
            reflected += 1
            deep_why = f"卡住了：{stuck[:300]}"       # 反思后的第一步一定深度思考
            note = _reflection(ws, stuck, steps, reflected, reflect)
            carry, carried = _carry_reads(ws, recent_reads, carry_chars)
            note += carry
            history.clear()
            history.append({"role": "user", "content": note})
            repeats, last_write, stuck, idle, quiet = 0, None, "", 0, 0
            for d in (fails, fail_why, fail_issues, seen, undo, again, rereads):
                d.clear()
            same_block, prev_full, long_block, prev_block = 0, set(), 0, set()
            steps.append(Step("（反思）", {}, note, True))
            if on_step:
                on_step(len(steps), steps[-1])
            continue
        if repeats >= MAX_STUCK or any(n >= MAX_STUCK for n in fails.values()):
            error = (f"智能体卡住了，已停止以免继续消耗 tokens：{stuck}。"
                     f"已用 {len(steps)} 步" + (f"，中途停下来反思、换做法 {reflected} 次仍没过去" if reflected else "")
                     + "。请把这条信息反馈给开发，或在对话里告诉智能体怎么处理")
            break
    else:
        if not ws.done:
            if not error and max_steps == 0 and steps:
                error = '程序接续已保存；其他阶段尚未完成：' + (steps[-1].result if not steps[-1].ok else ws.next_hint())
            if not error and not any(st.ok and (st.tool in WRITE_TOOLS or st.args.get('tool') == 'model_repair'
                                               or st.args.get('saved') and (st.args.get('automatic')
                                                                            or st.args.get('tool') == 'model_supervision'))
                                     for st in steps):
                # 整轮只读、没有任何写入：同一任务不自动重试。
                error = f"本轮没有进展（只读取，没有任何写入），不自动接续；达到最大步数 {max_steps} 仍未完成"
            if not error and ws.staged and progress_watch.previous and progress_watch.stagnant >= 2:
                error = '本轮结束时仍未消除既有校验问题，不自动接续；先修复：' + '；'.join(sorted(progress_watch.previous)[:3])
            error = error or f"达到最大步数 {max_steps} 仍未完成"

    if run_budget.error:
        error, ws.done = run_budget.error, False
    elif error and error == recovery.error and recovery.state.get('read_budget_halt') and ws.pending:
        ids = '、'.join(q.id for q in ws.pending)
        message_wait = f'等待财务答复 {ids}。本轮已停止纠错：{error}'
        ws.summary = message_wait
        steps.append(Step("（等答复）", {}, message_wait, True))
        if on_step:
            on_step(len(steps), steps[-1])
        ws.done, error = True, ""
    if error and error.startswith(("纠错预算耗尽", "智能体卡住了")) and not ws.pending:
        # 卡住了不能只说“需要补充材料、明确答复”：把卡点变成一个具体问题（问什么、选项、怎么答）交给财务，
        # 本轮按“等答复”结束。答复会进入纠错记录的上下文，卡住记录随之清除，下一轮接着做。
        # 程序或模型自身的问题不问财务（build 返回 None），仍按失败结束并说明不需要你回答
        from bonus_agent import stuck_question
        asked = stuck_question.build(ws, llm, error, steps)
        if asked:
            details = asked.get('diagnosis', {})
            text = asked['text'] + (f"\n（为什么问：{asked['why']}）" if asked.get('why') and not details else '')
            q = Question(id=_next_qid(ws.questions), text=text, options=asked['options'], blocking=True, round=ws.round,
                         diagnosis=details)
            ws.questions.append(q)
            steps.append(Step("（向财务提问）", {}, f"卡在：{error[:400]}\n已改为向财务提问 {q.id}：{q.text}", True))
            if on_step:
                on_step(len(steps), steps[-1])
            ws.summary = ws.summary or f"卡在一个材料口径问题上，已向财务提问 {q.id}，答复后接着做"
            ws.done, error = True, ""

    if message and not ws.changed and not fresh and not any((changes or {}).values()):
        # 对话里只是问答、没有改动：不算新的一轮，不改案卷和输出
        ar = AgentResult(ws, steps, None, None, error, round=(last or {}).get("n", 0))
        ar.reply = ws.reply_text or (f"（没有完成）{failure.to_text(error)}" if error else "")
        return ar
    tested = {s: ws.results[s] for s in ws.schemes if s in ws.results and s not in ws.untested}
    rss = {s: ws._ruleset(s) for s in tested}
    draft = {}
    if ws.pending or (ws.staged and (not ws.done or error or ws._flow().stage()[0]<8)):
        draft, tested = tested, {}
    first = next(iter(tested), None)
    ar = AgentResult(ws, steps, rss.get(first), tested[first]["R0"] if first else None, error,
                     rulesets={s: rss[s] for s in tested}, results=tested)
    ar.draft_results, ar.round, ar.changes = draft, rnd["n"], changes
    ar.deep_steps = deep_used
    ar.usage = {"secs": round(time.time() - t0), "steps": len(steps), "deep_steps": deep_used,
                "calls": llm.usage.calls - u0[0], "prompt_tokens": llm.usage.prompt_tokens - u0[1],
                "completion_tokens": llm.usage.completion_tokens - u0[2],
                "cached_tokens": getattr(llm.usage, "cached_tokens", 0) - u0[3],
                "budget": run_budget.snapshot()}
    ar.reply = ws.reply_text
    ar.pending = [q.model_dump() for q in ws.pending]
    if last and last.get("digest") is not None and tested:
        ar.diff_rows, ar.compared = cs.diff_results(last["digest"], tested), True
    if last and last.get("drafts") is not None:
        ar.rule_changes = cs.diff_rules(last["drafts"], ws.drafts)
    for rs in rss.values():
        h, t, _ = check_quotes(rs, ws.inv.docs)
        ar.quote_hits, ar.quote_total = ar.quote_hits + h, ar.quote_total + t
    if out is not None:
        try:
            ar.outputs = write_agent_outputs(ar, out, answers)
        except Exception as e:      # 写输出文件出错：本轮的工作区和财务答复照样存下，下一轮接着做，不能整轮白做
            ar.outputs = {}
            error = ar.error = (ar.error + "；" if ar.error else "") + f"写输出文件出错（{type(e).__name__}: {str(e)[:300]}）"
        rnd["inputs"] = [str(f) for f in ws.data_files]
        rnd['source_inputs'] = [{'name':f.name,'path':str(f),'hash':cs.sha256(f)} for f in ws.inv.files]
        rnd["outputs"] = {k: [p.name, cs.sha256(p)] for k, p in ar.outputs.items()
                          if k in ("mapping", "rules", "review", "excel", "results", "engine_results")
                          or k.startswith(("rules:", "adjust:", "excel:"))}
        if message:
            rnd["message"] = {"by": ws.chat_by, "text": message}
        rnd.update(status=ar.status, error=error, usage=ar.usage, pending=[q.id for q in ws.pending], summary=ws.summary,
                   financial_digest=cs.financial_digest(tested) if tested else None,
                   last_request=dict(llm.last_call),
                   answered=[q.id for q in fresh], changes=changes, drafts=json.loads(json.dumps(ws.drafts)),
                   digest=cs.digest(tested) if tested else (last or {}).get("digest"))
        case = case or {"created": rnd["at"], "rounds": []}
        case["rounds"].append(rnd)
        focus = None
        if error and ws.staged and ws._flow().stage()[0] == 3:
            from bonus_agent.construction import TaskBoard

            try:
                board = TaskBoard(ws)
                focus = board.summary(statuses=board.statuses(with_confidence=False)).get('active')
            except (ToolError, ValueError, KeyError):
                pass
        case['workspace'] = cs.snapshot(ws)
        if error:
            ar.failure_context = failure.stop_diagnosis(error, case['workspace'], focus)
            rnd['failure_context'] = ar.failure_context
        ar.outputs["case"] = cs.save_case(out, case)
        cs.archive(out, rnd["n"], ar.outputs)
    return ar


def run_agent(llm: LLM, paths: list[str | Path], out_dir: str | Path | None = None, **kw) -> AgentResult:
    """Serialize writers to the same case across Web workers and CLI processes."""
    out = Path(out_dir) if out_dir is not None else None
    try:
        with cs.case_lock(out):
            notice = out / cs.PROCESSING_NOTICE if out is not None else None
            if notice is not None:
                notice.write_text(
                    f"智能体正在处理本案卷（开始于 {time.strftime('%Y-%m-%d %H:%M:%S')}）。\n\n"
                    "处理结束前请勿修改、替换或删除：\n"
                    "- 本目录里的任何文件（规则、映射、结果、案卷记录）；\n"
                    "- 本次使用的材料文件。\n"
                    "需要补充或更正材料，请等本轮结束（本文件消失）后再上传，下一轮会自动比对变化。\n",
                    encoding="utf-8")
            try:
                from bonus_agent.commission_chain import uses_fixed,run_chain
                if uses_fixed(kw.get('scenario'),out,kw.get('resume',True)):
                    return run_chain(llm,paths,out,**kw)
                return _run_agent(llm, paths, out, **kw)
            finally:
                if notice is not None:
                    notice.unlink(missing_ok=True)
    except cs.CaseBusyError as exc:
        raise ToolError(str(exc)) from exc


def _said(chat: list[dict] | None, message: str | None, instruction: str | None, *, previous: str = '') -> str:
    """Extend the saved source with financial messages in arrival order."""
    out = previous
    for t in [m.get("text", "") for m in chat or [] if m.get("role") == "user"
                                       and not str(m.get("text", "")).startswith("上传了期望结果")] + [message or "", instruction or ""]:
        t = str(t).strip()
        if t and ("\n\n" + t + "\n\n") not in ("\n\n" + out + "\n\n"):
            out = "\n\n".join(part for part in (out, t) if part)
    return out


def _chat_task(ws: Workspace, message: str, chat: list[dict] | None, fresh: list[Question],
               changes: dict | None) -> str:
    lines = ["财务在对话中给你发了一条消息。工作区（数据表、规则、笔记、台账、问题）是上一轮的状态，已按现有规则试算过，"
             "可以直接用 explain / evaluate 查算式和数字。"]
    if chat:
        lines.append("\n之前的对话：")
        lines += [f"- {'财务' if m.get('role') == 'user' else '你'}：{m.get('text', '')[:500]}" for m in chat[-10:]]
    if fresh:
        lines.append("\n财务在问题表里的新答复（必须照做）：" + "；".join(f"{q.id} → {q.answer}" for q in fresh))
    if changes and any(changes.values()):
        lines.append("\n文件变化：" + "；".join(f"{k} {'、'.join(v)}" for k, v in changes.items() if v)
                     + "（新增、修改的规则文档要读并 record_facts 登记参数、record_clauses 摘条款）")
    lines += ["", f"财务的消息：{message}", "",
              "请：",
              "1. 是提问：查清楚后用 reply 回答，金额和算式来自 explain / evaluate，不要自己算；",
              "2. 是要求修改：照做（set_rules、define_dataset 等），他的话本身就是依据；要求不明确、和材料冲突、"
              "或缺信息时不要猜，用 reply 反问；",
              "3. 他明确答复了某个待确认问题：用 answer_question 记下原话，再按答复改规则；",
              "4. 最后调用 reply 结束。改过东西时程序会自动试算并检查，不通过会告诉你原因。",
              "", "当前文件清单：", ws.list_files()]
    return "\n".join(lines)


def _resume_task(ws: Workspace, last: dict | None, changes: dict | None, fresh: list[Question],
                 withdrawn: list[Question] = (), *, data_repair=None, question_reviews=(), resolved_table_stop=False) -> str:
    from bonus_agent.recovery import unacknowledged_read_timeout
    n = ws.round
    lines = [f"这是同一笔奖金的第 {n} 轮处理（上一轮状态：{(last or {}).get('status', '未知')}）。上一轮的数据表、列映射、规则、"
             "笔记和问题都已恢复到工作区（见工作区状态），没有变化的材料不必重读。", "", "本轮变化："]
    if fresh:
        lines.append("- 财务新答复（必须照做）：")
        lines += [f"  · {q.id} {q.text} → {q.answer}" for q in fresh]
    for k, v in (changes or {}).items():
        if v:
            lines.append(f"- {k}文件：{'、'.join(v)}")
    if withdrawn:
        lines.append("- 程序撤回的问题（冲突所依据的材料已修改，请按新内容重新登记参数）：" + "；".join(q.id for q in withdrawn))
    if not fresh and not any((changes or {}).values()):
        lines.append("- 没有新答复，也没有文件变化")
    if data_repair:
        lines.append(f"- 上轮建表阻断已经由程序复验并关闭。当前生效的编号字段 {data_repair['key']} "
                     f"取合成列 {data_repair['combine']}，{data_repair['entities']} 个「{data_repair['dataset']}」"
                     f"已完整关联 {data_repair['detail_rows']} 行「{data_repair['source']}」。保持此映射，"
                     "按材料清单继续建立尚缺的表和来源，然后运行 prepare_data。")
    elif resolved_table_stop:
        lines.append('- 上轮的参数表停止记录已通过当前原件和任务复验。按工作区当前的未完成任务继续。')
    elif question_reviews:
        lines.append('- 本轮已完成待办的独立问题复核：' + '、'.join(f'{qid} {status}' for qid, status in question_reviews)
                     + '。以当前工作区的阶段回执和待答问题为准，继续办理下一步。')
    elif last and unacknowledged_read_timeout(((last.get('usage') or {}).get('budget') or {}).get('request_failure')):
        lines.append('- 上轮的模型请求等待响应超时。使用已保存的工作区回执继续当前待办；'
                     '未返回的模型候选仍须提交并验证。')
    elif last and last.get("status") == "FAILED" and last.get("error"):
        lines += ["", "上一轮没做完，停在这里（这一轮先针对这个原因换做法，不要原样重复上一轮的写法）：",
                  "  " + str(last["error"])[:600]] + [f"  · {t}" for t in _lessons(str(last["error"]))]
    if ws.pending:
        lines.append("- 仍在等待答复：" + "；".join(f"{q.id} {q.text}" for q in ws.pending))
        lines.append("- 若问题由错误映射或核算范围引起，先查原文与程序范围诊断；可用 review_question 提交原文给独立模型复核撤回。"
                     "不能自己选择答案；真正缺失的口径继续等待，撤回也不能替代后续计算验证。")
    lines += ["", "请：",
              "1. 按新答复修改规则（答复只影响它相关的部分，其余保持不变）；",
              "2. 阅读新增、修改的文件，用 record_facts 登记其中的参数（与已有台账同一参数用相同的名字）、record_clauses 摘出条款"
              "（修改过的文件，原来的条款已删除，要重新摘），"
              "取值不一致时程序会自动提问；口径前后矛盾、新增内容不明确时用 ask_question 提问，写明出处，不要自行取舍；",
              "3. 删除的文件如果被数据表用到，改映射或提问；",
              "4. 试算全部方案，确认结果合理后 finish。还有问题等答复时，做完不受影响的部分就 finish 结束本轮。",
              "", "当前文件清单：", ws.list_files()]
    return "\n".join(lines)


def _phase_note(ws: Workspace, k: int) -> str:
    if ws.staged:
        from bonus_agent.workflow import STAGES
        return (f'【当前阶段 {k+1}/{len(STAGES)}：{STAGES[k][0]}】下一步：{ws._flow().hint()}。'
                '前置通过回执和完整证据仍在工作区，按read_workspace检索；只携带当前任务，修改会使后继回执失效。')
    done = "；".join(f"{PHASES[i][0]}（{PHASES[i][2]}）" for i in range(k))
    return (f"【进入第 {k + 1}/{len(PHASES)} 阶段：{PHASES[k][0]}】已完成：{done}。\n"
            "为了腾出上下文，之前的对话已清空（只留下刚完成的最后一步）。材料包仍在任务里；读过的结论在参数台账、条款清单、笔记和规则摘要里（见工作区状态），"
            "直接用，不要从头重读材料。\n"
            f"这一阶段要做：{PHASES[k][1]}。\n完成标准：{PHASES[k][2]}。")


_TEMP_RULE = re.compile(r"临时(?:口径|公式|方案|规则|处理|取值|按)|暂按|假设[为是按]|占位|先凑|凑[出个]")


def _temp_wording(parts: dict, corpus) -> str:
    """规则里（原文摘录 sources 除外）自己写的“临时口径、暂按、假设为”之类：材料原文里没有这个说法时返回它。"""
    texts = []

    def walk(v, key=""):
        if key in ("sources", "quote"):
            return
        if isinstance(v, dict):
            for k, x in v.items():
                walk(x, str(k))
        elif isinstance(v, list):
            for x in v:
                walk(x, key)
        elif isinstance(v, str):
            texts.append(v)
    walk(parts)
    for t in texts:
        m = _TEMP_RULE.search(t)
        if m and not any(fx.norm(m.group()) in c for c in corpus().values()):
            return m.group()
    return ""


CELL_CHARS = 120


def _cell(v) -> str:
    """读表时一个格子的文字。太长的截断，但要标出原长度，免得被当成数据本身就这样（T2：编号截断后看着像对不上）。"""
    if v is None:
        return ""
    t = str(v).replace("\n", " ")
    return t if len(t) <= CELL_CHARS else f"{t[:CELL_CHARS]}…（共{len(t)}字，已截断）"


def _dup_names(headers: list[str]) -> dict[str, str]:
    """同名列：原名 -> 第一列的 Excel 列字母（后面几列已由读表改名为“原名(X列)”）。"""
    from openpyxl.utils import get_column_letter
    out = {}
    for i, h in enumerate(headers):
        if h and any(x.startswith(f"{h}(") and x.endswith("列)") and x[len(h) + 1:-2].isalpha() for x in headers):
            out.setdefault(h, get_column_letter(i + 1))
    return out


_EXCLUDE = re.compile(r"不参与|不计算|不计入|不纳入|不核算|不计提|不算作|不统计|剔除|排除")
_REFERENCE_ABSENT = re.compile(r"未(?:能)?匹配|对不上|找不到|未关联|(?:匹配|关联)不到|无法(?:匹配|关联)|"
                               r"(?:主表|主数据|主名单|销售单|核算范围)(?:里|内|中)?(?:没有|不存在)")


def _broken_exprs(rss) -> list[tuple[str, str]]:
    """解析不了的式子：(位置, 原因)。位置写到变量名、汇总行名，方便直接定位。"""
    out, seen = [], set()
    for rs in rss:
        items = list(lint._exprs(rs)) + [(f"report.totals.{t.name}", t.expr) for t in (rs.report.totals if rs.report else [])]
        for where, src in items:
            if not str(src or "").strip() or where in seen:
                continue
            try:
                parse(src)
            except ExprError as e:
                seen.add(where)
                out.append((where, str(e)[:600]))
    return out


def _resolve_dup_columns(st, fields, combine, unpivot, filter):
    """表里有几列同名时（如两列都叫“客户简称”），只写原名分不清是哪一列，必须写明列：第一列写“原名(N列)”，后面的写“原名(AE列)”。
    T3：只写了“客户简称”，程序默认取了第一列，材料和其他表用的却是最后一列，项目全挂不上。"""
    dup = _dup_names(st.headers)
    if not dup:
        return fields, combine, unpivot, filter
    alias = {f"{h}({c}列)": h for h, c in dup.items()}

    def fix(col):
        c = str(col).strip()
        if c in dup:
            others = [x for x in st.headers if x.startswith(f"{c}(") and x.endswith("列)")]
            raise ToolError(f"未保存：表里有 {1 + len(others)} 列都叫「{c}」：{c}({dup[c]}列)、{'、'.join(others)}。只写「{c}」分不清用哪一列。"
                            "先看材料怎么叫、哪一列的取值和其他表对得上（read_sheet 比一比），再写明列，如"
                            f"「{c}({dup[c]}列)」或「{others[0]}」；拿不准就 ask_question，问题里列出两列不同的取值")
        return alias.get(c, col)
    if isinstance(fields, dict):
        fields = {k: ({**d, "column": fix(d["column"])} if isinstance(d, dict) and d.get("column") is not None else d)
                  for k, d in fields.items()}
    if isinstance(combine, dict):
        combine = {k: [fix(c) for c in v] if isinstance(v, list) else v for k, v in combine.items()}
    if isinstance(unpivot, dict):
        try:
            unpivot = rename_unpivot_columns(unpivot, fix)
        except ToolError as exc:
            raise ToolError(f'unpivot.columns：{exc}') from None
    if isinstance(filter, dict):
        filter = {fix(k): v for k, v in filter.items()}
    return fields, combine, unpivot, filter


def _combine_spec(spec, st, fields=None) -> dict[str, list[str]]:
    """Resolve unambiguous field aliases and persist only original source columns."""
    if not isinstance(spec, dict) or not spec or not all(isinstance(v, list) for v in spec.values()):
        raise ToolError('combine 的格式是 {"新列名": ["列1", "列2"]}，几列合成一个编号列，fields 里用新列名')
    fields = fields if isinstance(fields, dict) else {}
    source_columns = {
        field: definition['column'] for field, definition in fields.items()
        if isinstance(definition, dict) and isinstance(definition.get('column'), str) and definition['column'] in st.headers
    }
    out = {}
    for name, cols in spec.items():
        name, cols = str(name).strip(), [str(c).strip() for c in cols]
        cols = [col if col in st.headers else source_columns.get(col, col) for col in cols]
        bad = [c for c in cols if c not in st.headers]
        if len(cols) < 2 or bad:
            raise ToolError((f"combine 的列「{'、'.join(bad)}」不在表头中，也未通过 fields 绑定到原始单列。可选：{[h for h in st.headers if h]}" if bad
                             else "combine 至少要写 2 列"))
        if not name or name in st.headers:
            raise ToolError(f"combine 的新列名「{name}」和表里已有的列重名，换一个")
        out[name] = cols
    return out


def _unpivot_spec(spec, st) -> dict:
    """校验 define_dataset 的 unpivot：{"columns": [几列], "value": 展开后的列名, "label": 记原列名的列名（可选）}。"""
    if not isinstance(spec, dict) or not isinstance(spec.get("columns"), list) or not spec.get("value"):
        raise ToolError('unpivot 的格式是 {"columns": ["列1", "列2"], "value": "展开后的列名", "label": "记原列名的列名（可选）"}')
    cols = [str(c).strip() for c in spec["columns"]]
    share = str(spec.get('share') or '').strip()
    share_from = str(spec.get("share_from") or "").strip()
    try:
        split_columns = normalize_unpivot_split_columns(spec.get('split_shares_columns'), columns=cols, share=share)
        separate = normalize_unpivot_share_columns(
            spec.get('share_columns'), columns=cols, headers=st.headers, share=share, split_columns=split_columns,
            text_columns=(spec.get('share_from_columns') or cols) if share_from else ())
    except ValueError as exc:
        raise ToolError(str(exc)) from None
    bad = [c for c in cols if c not in st.headers]
    if bad or (len(cols) < 2 and not (split_columns or separate)):
        raise ToolError((f"unpivot 的列「{'、'.join(bad)}」不在表头中，可选：{[h for h in st.headers if h]}" if bad
                         else "unpivot 至少要写 2 列"))
    if len(set(cols)) != len(cols) or any(st.headers.count(c) > 1 for c in cols):
        raise ToolError("unpivot 的列名重复，或表头里有同名的几列，没法区分；先用 header_rows 指定表头或换列")
    value, label = str(spec["value"]).strip(), str(spec.get("label") or "").strip()
    remainder = str(spec.get("remainder") or "").strip()
    blank = str(spec.get("blank") or "").strip()
    allowed = {"columns", "value", "label", "share", "remainder", "blank", "share_from", "blank_except",
               "share_from_columns", "default_share", "split_shares_columns", "share_columns"}
    unknown = sorted(set(spec) - allowed)
    if unknown:
        raise ToolError(f"unpivot 不认识 {unknown}，可以写的是 {'、'.join(sorted(allowed))}")
    default = {}
    if 'default_share' in spec:
        from bonus_core.data.table_detect import normalize_unpivot_default_share
        try:
            ratio = normalize_unpivot_default_share(spec['default_share'], share=share, remainder=remainder)
        except ValueError as exc:
            raise ToolError(str(exc)) from None
        default = {'default_share': str(ratio)}
    if not share_from:
        # 名单里同一角色几个人、各人比例写在另一列的文字里（如“甲80%，乙20%”），展开时没用上这一列：会按平分或全额算错到人
        from bonus_core.data.table_detect import parse_shares, split_name_share
        idx = [st.headers.index(c) for c in cols if c not in split_columns and c not in separate]
        for j, h in enumerate(st.headers):
            if not h or h in cols:
                continue
            hits = []
            for _, v in st.rows:
                txt = v[j] if j < len(v) else None
                shares = parse_shares(txt) if isinstance(txt, str) else {}
                if len(shares) < 2:
                    continue
                names = {str(split_name_share(v[i])[0]).strip() for i in idx if i < len(v) and v[i] not in (None, "")}
                if len(names & set(shares)) >= 2:
                    hits.append(str(txt).strip())
            if hits:
                raise ToolError(f"unpivot 要展开的人名在另一列「{h}」里写了各自的比例（{len(hits)} 行，如「{hits[0]}」），"
                                f"展开时没用上：会按平分或全额算到人。写 \"share_from\": \"{h}\" 并写 share（记比例的列名），"
                                "按名字到这一列取比例；只有部分列的比例写在那一列时，再写 share_from_columns")
    if share_from:
        from bonus_core.data.table_detect import parse_shares, split_name_share
        if share_from not in st.headers or share_from in cols:
            raise ToolError(f"unpivot 的 share_from「{share_from}」要是表里另一列的列名，可选：{[h for h in st.headers if h and h not in cols]}")
        if not share:
            raise ToolError("unpivot 写了 share_from 就要同时写 share（记比例的列名）")
        sfc = [str(c) for c in (spec.get("share_from_columns") or cols)]
        if [c for c in sfc if c not in cols]:
            raise ToolError("unpivot 的 share_from_columns 要是 columns 里的列")
        idx = [st.headers.index(c) for c in sfc if c not in split_columns]
        sf = st.headers.index(share_from)
        bad = []
        for _, v in st.rows:
            txt = v[sf] if sf < len(v) else None
            if txt in (None, "") or (isinstance(txt, str) and not txt.strip()):
                continue
            shares = parse_shares(txt)
            for i in idx:
                if i < len(v) and v[i] not in (None, ""):
                    nm, own = split_name_share(v[i])
                    if own is None and str(nm).strip() not in shares:
                        bad.append(f"「{str(nm).strip()}」对「{str(txt).strip()}」")
        if bad:
            raise ToolError(f"unpivot 有 {len(bad)} 格在「{share_from}」里找不到这个人的比例（如 {bad[0]}）。先看这一列怎么写的、"
                            "名字写法是否和人名格子一致；材料没说的写法用 ask_question 问财务，不要自己猜比例")
    if remainder and not share:
        raise ToolError("unpivot 写了 remainder 就要同时写 share（记比例的列名）")
    if share and not remainder:
        # T2：名单里写了比例但不足 100%，余下的部分没单列，奖金池按覆盖比例缩小，这部分钱直接没了
        from bonus_core.data.table_detect import split_name_share
        idx = [st.headers.index(c) for c in cols if c not in split_columns]
        short = [str(v[i]) for _, v in st.rows for i in idx if i < len(v) and v[i] not in (None, "")
                 and str(v[i]).count('%') + str(v[i]).count('％') <= 1
                 for _, pct in [split_name_share(v[i])] if pct is not None and pct < 1]
        if short:
            raise ToolError(f"unpivot 有 {len(short)} 格比例不足 100%（如「{short[0]}」），余下的部分不能丢：写 remainder"
                            '（如 "{label}未分配"），余下的金额单列一行，结果里看得到、能核对。材料或财务说余下部分怎么处理，就按那个叫法写')
    rest = [h for h in st.headers if h not in cols]
    for n in (value, label, share):
        if n and n in rest:
            raise ToolError(f"unpivot 展开后的列名「{n}」和表里已有的列重名，换一个")
    if len({n for n in (value, label, share) if n}) != len([n for n in (value, label, share) if n]):
        raise ToolError("unpivot 的 value、label、share 要用不同的列名")
    return {"columns": cols, "value": value, **({"label": label} if label else {}), **({"share": share} if share else {}),
            **({"remainder": remainder} if remainder else {}), **({"blank": blank} if blank else {}),
            **({"share_from": share_from} if share_from else {}),
            **({"blank_except": [str(c) for c in spec["blank_except"]]} if spec.get("blank_except") else {}),
            **({"share_from_columns": [str(c) for c in spec["share_from_columns"]]} if spec.get("share_from_columns") else {}),
            **({"split_shares_columns": split_columns} if split_columns else {}),
            **({"share_columns": separate} if separate else {}), **default}


def _code_version() -> str:
    """本次运行的代码版本（git 提交号；不是 git 目录时用安装包版本），记进案卷，事后能查是哪版代码算的。"""
    import subprocess
    root = Path(__file__).resolve().parent.parent
    try:
        out = subprocess.run(["git", "-C", str(root), "rev-parse", "--short", "HEAD"], capture_output=True, text=True, timeout=5)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    try:
        from importlib.metadata import version
        return version("bonus-agent")
    except Exception:
        return ""


def _next_qid(questions) -> str:
    """新问题的编号：接着已有的最大编号往后排（已有的可能来自上一次没存下工作区的运行），不和旧问题撞号。"""
    nums = [int(m.group(1)) for q in questions for m in [re.fullmatch(r"q(\d+)", str(q.id))] if m]
    return f"q{max(nums + [len(questions)]) + 1}"


def _segments_text(st, used: set[int] | None = None) -> str:
    """表中间另一段表头的说明：哪一行、哪几列的列名和上面不同。used 给出时只列用到的列。"""
    out = []
    for j, ch in st.segments:
        diff = [f"第{i + 1}列「{a}」在这一段" + (f"叫「{b}」" if b else "没有列名")
                for i, (a, b) in sorted(ch.items()) if used is None or i in used]
        out.append(f"第 {j} 行是另一段数据的表头（不计入数据）" + ("，" + "、".join(diff[:8]) if diff else "，列名和上面一样"))
    return "；".join(out)


_FIGURE = re.compile(r"\d(?:[\d,.]*)\s*(?:%|％|‰|万|亿|元|倍|pcs|PCS|Kg|kg)|系数|比例|阶梯|[<>≤≥]\s*\d")
_EMPTY_IMAGE = re.compile(r"看不清|无法辨认|无可转写|没有可转写|无文字|无内容|空白|无关|没有.{0,8}(?:内容|文字|信息)|标志|商标|logo|LOGO|Logo|装饰|背景图")


def _has_figures(text: str) -> bool:
    """页里有带单位的数、比例、阶梯这类参数痕迹：不折叠。"""
    return bool(_FIGURE.search(text or ""))


def _empty_transcript(t: str) -> bool:
    """转写不出内容的图片（logo、装饰图、“看不清”）：空的，或只用一两句说看不清、是标志、没有相关内容。
    带数字的一律算有内容；很短但没这些字样的（如流程图里的“按季度发放”）也照常给。"""
    s = re.sub(r"\s+", "", t or "")
    if re.search(r"\d", s):
        return False
    return not s or (len(s) <= 60 and bool(_EMPTY_IMAGE.search(s)))


def _doc_pages(d, transcripts: dict[str, str]) -> dict:
    """文档按页的文字（含有内容的图片转写），页码 -> 文字；没有页码的文档整份算一页。"""
    out: dict = {}
    k = 0
    for b in d.blocks:
        p = b.page if b.page is not None else 1
        if b.kind == "image":
            k += 1
            t = transcripts.get(f"{d.name}#{k}", "")
            text = "" if _empty_transcript(t) else t
        else:
            text = b.text or ""
        if text:
            out[p] = (out.get(p, "") + "\n" + text).strip()
        else:
            out.setdefault(p, "")
    return out


def _repeated_lines(d) -> set[str]:
    """每页都重复的页眉、页脚（如“XX 制度 - 某章节”）：作为页首或页尾一行的短行，至少 3 页、过半的页里都有。
    只看页首页尾，避免把正文里反复出现的小标题（如各奖项都有的“考核方式”）当成页眉去掉。"""
    from collections import Counter
    pages: dict = {}
    for b in d.blocks:
        if b.text and b.kind != "table":
            pages.setdefault(b.page, []).extend(ln.strip() for ln in b.text.split("\n") if ln.strip())
    n = len(pages)
    cnt = Counter(ln for lines in pages.values() for ln in {lines[0], lines[-1]} if len(ln) <= 40)
    return {ln for ln, c in cnt.items() if c >= 3 and c >= 0.5 * n and not re.fullmatch(r"[\d.\s/第页共-]+", ln)}


DEEP_SHOW = 4000                 # 步骤记录里留多少思考内容（全文只在当次请求里）
FORMAT_ERRORS = ("错误：参数", "错误：没有工具")    # 参数格式这类小错：程序已经说清楚怎么改，第一次不用深度思考


def _context_overflow(message: str) -> bool:
    return bool(re.search(r'context[_ ]length|maximum context|context window|too many tokens|上下文.{0,12}(?:超|不足)', message, re.I))


def _issue_set(result: str) -> frozenset | None:
    """一次报一串问题的检查结果（{"status": "FAIL", "issues": [...]}）里的问题集合；别的结果返回 None。"""
    if not result.startswith("{"):
        return None
    try:
        issues = json.JSONDecoder().raw_decode(result)[0].get("issues")   # 结果后面可能还接着程序加的提醒
    except (ValueError, AttributeError):
        return None
    return frozenset(str(i)[:300] for i in issues) if isinstance(issues, list) and issues else None   # 参数名里有数字，不能抹掉



def _partial_facts(tool: str, ok: bool, result: str) -> bool:
    """record_facts 一批里登记上了一部分、另有被拒的：标为失败，但有进展（被拒原因已逐条写明）。"""
    return tool == "record_facts" and not ok and result.startswith("已登记 ")


def _deep_reason(turn: list[Step], skipped: int, ws: Workspace, fails: dict[str, int]) -> str:
    """这一步的结果是否要求下一步深度思考：失败（参数格式小错第一次除外）、被拦下的原样重复、
    程序提醒快要卡住、保存的规则还有阻断问题。返回原因（给模型看的一句话），不需要时返回空。"""
    for st in turn:
        if st.tool.startswith("（"):
            continue
        if st.tool in ('read_workspace','read_parameter_table','read_document','read_sheet'):
            continue  # Read-interface errors have native feedback; Pro cannot repair pagination or a wrong file type.
        from bonus_agent.recovery import native_repair_feedback
        if not st.ok and fails.get(st.tool, 0) < 2 and native_repair_feedback(st.tool, st.args, st.result):
            continue  # Concrete type/binding/tool-contract repairs precede optional advice.
        if not st.ok and st.tool == 'compile_table' and 'next_call=' in st.result:
            continue  # A source-coordinate coefficient repair is already available; no paid guess is needed.
        if not st.ok and st.tool == 'compile_coefficient_table':
            continue  # Ambiguous source boundaries need evidence; the compiler provides the exact counterexample.
        if not st.ok and 'parameter.unit' in st.result:
            continue  # Missing source units need evidence/clarification, not another paid guess.
        if st.result.startswith('草稿已保存，校验未通过'):
            continue  # The explicit blocker list and progress watch decide recovery; a saved draft is not a pass.
        if not st.ok and any(code in st.result for code in ('parameter.ref', 'parameter.order', 'source.scope')):
            continue  # Native registration/compilation feedback already provides the supported correction.
        if not st.ok and st.tool == 'record_parameter_cells':
            continue  # Partial native batches retain valid cells and identify exact rejections; no paid guessing.
        if not st.ok and st.tool == 'define_dataset' and fails.get(st.tool, 0) < 2:
            continue
        if (not st.ok and st.tool == 'plan_formula_tasks'
                and st.result.startswith(('错误：construction.source', '错误：construction.name_clash'))):
            continue  # Exact identifiers and collisions can be corrected from the program feedback.
        if (not st.ok and fails.get(st.tool, 0) < 2
                and ((st.tool == 'plan_formula_tasks' and 'construction.plan' in st.result)
                     or (st.tool == 'update_dataset' and 'unmatched_basis' in st.result))):
            continue  # First fix explicit tool contracts using their deterministic feedback.
        if _partial_facts(st.tool, st.ok, st.result):
            continue  # Rows were registered; each rejection already says what to fix. No paid deep step.
        head = st.result.removeprefix("错误：").split("\n", 1)[0][:300]
        if not st.ok and st.tool in ('prepare_data','compile_formulas','check_formula_task','submit_formula_task') and fails.get(st.tool,0)<2:
            continue  # Program diagnostics already identify the first structural correction.
        if not st.ok and any(x in st.result for x in ('source.cell','source.page','plan.ignore_role','【原始数据诊断】')) and fails.get(st.tool,0)<2:
            continue  # Native table coordinates are a deterministic repair, not an advisory task.
        if not st.ok and (not st.result.startswith(FORMAT_ERRORS) or fails.get(st.tool, 0) >= 2):
            return f"{st.tool} 失败：{head}"
        if st.ok and st.tool == "set_rules" and getattr(ws, "last_blocking", None):
            return f"set_rules 保存了，但还有阻断问题：{head}"
        if st.ok and st.tool == "trial_run" and not ws.reread and "no-op" not in st.result:
            return "首次金额试算完成：现在是关键复核节点，调用 review_calculation 先独立核对原文与全量金额；工具执行完成不等于验收通过"
    if skipped:
        if all(st.tool in READ_ONLY or st.tool.startswith('（') for st in turn):
            return ''  # A repeated read cannot be fixed by another paid advisor.
        return "又原样做了一遍之前做过的操作，结果和之前一样"
    return ""


def _deep_note(why: str, steps: list[Step] = ()) -> str:
    """深度思考那一步附在工作区状态后面的分析要求（通用，不针对具体材料），带上最近试过、没成功的做法。"""
    tried = []
    for st in reversed(steps):
        if st.tool.startswith("（进入新阶段") or len(tried) >= 6:
            break
        if not st.ok:
            head = " ".join(x.strip() for x in st.result.removeprefix("错误：").split("\n")[:2])[:160]
            tried.append(f"\n  · {st.tool}：{head}")
    seen = "".join(dict.fromkeys(reversed(tried)))
    return ("\n\n【这一步先深度思考，再调用工具】上一步没有成功：" + why +
            (f"\n最近试过、没有成功的做法（不要原样再试）：{seen}" if seen else "") +
            "\n先在思考里把下面几件事想清楚，再只做一个最有把握的改动："
            "\n1. 错误或提示具体指向哪里：规则写法、验算式、对数据的理解（列、取值、编号在哪一层），还是材料本身没写清；"
            "\n2. 前几步是不是已经在同一处改过：是的话说明方向不对，回到材料原文和数据重新核对，不要在原写法上小修小补；"
            "\n3. 这次准备怎么改，为什么能解决；能用 explain / evaluate 看一眼中间数就先看，不要凭印象；"
            "\n4. 口径确实拿不准、或材料之间冲突，用 ask_question 把差异写给财务，不要硬凑。")


CARRY_READS = {"read_workspace"}     # 纯读取、重跑一次很便宜，清空对话时能核对内容有没有变
CARRY_CHARS = 8000


def _carry_reads(ws: Workspace, recent: dict, limit: int = CARRY_CHARS) -> tuple[str, dict]:
    """清空对话（进入新阶段、停下来反思）时，把这一段读过、现在内容仍没变的工作区内容附在说明里。
    实测每次清空后模型都把台账、条款、映射原样再读一遍（第 5 轮 51 次 read_workspace），每次重读都是一整步的输入。
    最近读的优先，总共不超过 limit 字（按历史上限的四分之一，至少 CARRY_CHARS）；返回（附加文字，{调用签名: 内容}）。"""
    parts, kept, size = [], {}, 0
    for sig, (name, args, old) in reversed(list(recent.items())):
        try:
            value = getattr(ws, name)(**args)
        except Exception:  # noqa: BLE001 - 读不了就不带，模型需要时自己再读
            continue
        now = json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list)) else str(value)
        if now != old or size + len(now) > limit:
            continue
        shown = json.dumps(args, ensure_ascii=False, sort_keys=True, default=str)
        parts.append(f"▸ {name} {shown}：\n{now}")
        kept[sig] = now
        size += len(now)
    recent.clear()
    if not parts:
        return "", {}
    return ("\n\n【之前读过、内容没变的工作区内容（直接用，不用再读）】\n" + "\n\n".join(reversed(parts))), kept


def _reflection(ws: Workspace, stuck: str, steps: list[Step], n: int, limit: int) -> str:
    """卡住时的反思提示：卡在哪、最近试过什么、程序的判断，要求先想清楚原因再换一种做法。"""
    tried = []
    for st in steps[-8:]:
        if st.tool.startswith("（"):
            continue
        head = st.result.split("\n", 1)[0][:200]
        why = (st.thought or "").replace("\n", " ")[:120]
        tried.append(f"  · {st.tool}{'（失败）' if not st.ok else ''}：{head}" + (f"｜当时的想法：{why}" if why else ""))
    lines = [f"【停下来反思（第 {n} 次，最多 {limit} 次）】你在同一个地方已经连续几次没有进展：{stuck[:600]}",
             "前面的对话已清掉，工作区（数据表、列映射、规则、台账、条款）都保留，见工作区状态。最近几步：", *tried[-5:],
             "", "不要再按原来的写法小修小补。先在 thought 里写清楚：",
             "1. 报错或阻断问题到底在说什么，前几次改了什么、为什么没解决；",
             "2. 回到材料原文和数据核对真正的要求：相关条款怎么说，数据表里实际是什么（列、取值、哪一层的编号），需要就用工具看一眼；",
             "3. 换一种做法（如换一种写法、拆表或换挂靠的层级、删掉不需要的定义、把复杂的算式拆成辅助变量逐步算），"
             "并说明为什么这次能解决；",
             "4. 确实是材料没写清或规则写法表达不了，用 ask_question 说明卡在哪里，不要硬凑。"]
    lines += [f"提示：{t}" for t in _lessons(stuck)]
    lines.append(f"程序判断的下一步：{ws.next_hint()}")
    if n >= limit:
        lines.append("这是最后一次反思机会，再卡住本轮就会停下。")
    return "\n".join(lines)


def _lessons(error: str) -> list[str]:
    """上一轮停下的原因 -> 这一轮该怎么换做法。"""
    out = []
    if "合法 JSON" in error:
        out += ["上一轮是参数格式写错（多为一次写得太长，或把一个对象里的几项写成了 {\"a\": {...}}, {\"b\": {...}}）。"
                "这一轮 set_rules 分几次调用：每次只写几个变量，再单独写 allocation、pool、payout；同一个对象里的几项用逗号隔开，不要多加 }{"]
    if "同样的阻断问题" in error:
        out += ["上一轮同一个阻断问题反复没改掉：先用 explain / evaluate 弄清原因，确实表达不了的用 ask_question 说明卡在哪里"]
    if "反复" in error or "原样调用" in error:
        out += ["上一轮在原地打转：这一轮先看工作区状态里程序判断的下一步，按它推进"]
    if "verify" in error or "独立验算" in error:
        out += ["上一轮独立验算没对上：先用 explain 看引擎的计算链，逐项和自己的验算比（先核对对象属于哪个小组、部门，待验算清单里写了归属）；跨表的中间数用 verify 的 helpers 定义辅助变量，"
                "不要借用规则变量。确认是规则不符合材料就改规则，拿不准就 ask_question"]
    if "连续" in error and "失败" in error and not out:
        out += ["上一轮同一个工具因为同一个原因连续失败：先在思考里写清失败原因，换一种写法再调用"]
    return out


# ---------------- 输出 ----------------
def write_agent_outputs(ar: AgentResult, out: Path, answers: list[dict] | None = None) -> dict[str, Path]:
    out.mkdir(parents=True, exist_ok=True)
    from bonus_agent import review as rv
    for old in [*out.glob("result*.xlsx"), *out.glob("草稿结果*.xlsx"), *out.glob("rules*.yaml"), *out.glob("adjust_*.yaml"),
                out / 'results.json', out / 'engine_results.json', out / 'workflow.json', out / '总额预核算.xlsx',
                out / "待确认问题.xlsx", out / "expected_check.txt", out / rv.FILE]:
        old.unlink(missing_ok=True)       # 上一轮的输出已存档在 history/，不能留在顶层被误用
    ws, paths = ar.ws, {}
    if ws.staged:
        paths['workflow']=out/'workflow.json'
        from bonus_agent.recovery import fingerprint
        paths['workflow'].write_text(json.dumps({'state':ws._flow().summary(),'basis':ws.workflow.get('basis',{}),
            'digests':{s:fingerprint(b) for s,b in ws.workflow.get('basis',{}).items()}},ensure_ascii=False,indent=2),encoding='utf-8')
        current={s:b for s,b in ws.workflow.get('basis',{}).items() if ws._flow().current('basis:'+s)}
        if current:
            import openpyxl
            wb = openpyxl.Workbook()
            sheet = wb.active
            sheet.title = '预核算总额'
            sheet.append(['方案','核算项','金额','状态'])
            detail=wb.create_sheet('逐对象底稿');detail.append(['方案','报告','对象','原值或金额','舍入后'])
            trace_sheet=wb.create_sheet('公式与来源');trace_sheet.append(['方案','计算节点','公式','代入过程','值','来源行'])
            for s,b in current.items():
                status='已独立复核，待确认' if ws._flow().current('review:'+s) else '尚未通过独立复核'
                if ws._flow().current('approved:' + s):
                    status = '总额已确认；人员金额仍须独立终检'
                for k, v in {'奖金池': b['pool'], **b['totals']}.items():
                    sheet.append([s, k, v, status])
                for n, v in b['objects'].items():
                    detail.append([s, '奖金池', n, v['raw'], v['amount']])
                for report,rows in b['details'].items():
                    for n, v in rows.items():
                        trace = b.get('traces', {}).get(detail_trace_id(n, report), {})
                        detail.append([s, report, n, trace.get('value'), v['amount']])
                for key, t in b.get('traces', {}).items():
                    trace_sheet.append([s, key, t['expr'], t['rendered'], t['value'], '\n'.join(t['rows'])])
            paths['basis']=out/'总额预核算.xlsx';wb.save(paths['basis']);wb.close()
    if ws.mapping:
        paths["mapping"] = out / "mapping.yaml"
        paths["mapping"].write_text(yaml.safe_dump({k: v.model_dump(exclude_none=True, exclude_defaults=True)
                                                    for k, v in ws.mapping.items()}, allow_unicode=True, sort_keys=False),
                                    encoding="utf-8")
    for name, rs in ar.rulesets.items():
        key = "rules" if ar.single else f"rules:{name}"
        paths[key] = out / ("rules.yaml" if ar.single else f"rules_{_safe(name)}.yaml")
        paths[key].write_text(rs.dump_yaml(), encoding="utf-8")
        done = []
        for rev in _revisions(ws._merged(name).get("revisions")):
            done += [{"node_id": a["node"], "amount": str(a["amount"]), "reason": a.get("reason", ""), "id": a.get("id", ""),
                      "created_at": f"{len(done) + i:06d}"} for i, a in enumerate(rev["adjust"])]
            paths[f"adjust:{name}:{rev['name']}"] = out / f"adjust_{_safe(name)}_{_safe(rev['name'])}.yaml"
            paths[f"adjust:{name}:{rev['name']}"].write_text(yaml.safe_dump(list(done), allow_unicode=True, sort_keys=False),
                                                             encoding="utf-8")
    qrows = [{"id": q.id, "round": q.round, "text": q.text, "options": q.options, "suggested": q.suggested,
              "related": q.related, "blocking": q.blocking, "answer": q.answer,
              **({"withdrawn": q.withdrawn} if q.withdrawn else {}),
              **({"evidence": q.evidence} if q.evidence else {}),
              **({"answered_by": q.answered_by, "answered_at": q.answered_at} if q.answered_by else {})}
             for q in ws.questions]
    paths["questions"] = out / "questions.yaml"
    paths["questions"].write_text(
        "# 财务答复：在 answer 里填选项序号（从 0 开始）或直接写文字；有补充材料放进材料文件夹，\n"
        "# 然后用同一个输出目录再运行一次，智能体会从这一轮接着做（不用 --answers）\n"
        + yaml.safe_dump(qrows, allow_unicode=True, sort_keys=False), encoding="utf-8")
    paths["log"] = out / "agent_log.json"
    paths["validation"] = out / "validation.json"
    try:
        audit = ws.validation_report()
    except Exception as e:
        audit = {"status": "ERROR", "checks": [{"id": "validation.execution", "status": "ERROR", "message": str(e)}]}
    paths["validation"].write_text(json.dumps(audit, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
    paths["log"].write_text(json.dumps({"summary": ws.summary, "error": ar.error, "transcripts": ws.transcripts,
                                        "triage": ws.triage, "usage": ar.usage, "steps": [vars(s) for s in ar.steps]}, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    if ar.status == "FAILED":       # 没做完（没通过检查或独立验算）：不出正式结果文件，免得被当成结果用；过程在 agent_log 里
        # 本轮有过成功的试算（如做到一半 tokens 用完）：另存一份草稿，标明未完成，财务能看到做到哪了，重试时接着做
        for name, revs in ar.results.items():
            if "R0" not in revs:
                continue
            k = f"draft:{name}"
            paths[k] = out / (f"草稿结果（未完成）_{_safe(name)}.xlsx" if len(ar.results) > 1 else "草稿结果（未完成）.xlsx")
            note = [("说明", ["项目", "值"], [["状态", "本轮没有完成，这是最近一次成功试算的草稿，没有通过程序检查和独立验算，不能作为结果使用"],
                                             ["原因", ar.error[:500]]], {"项目": 10, "值": 100})]
            try:
                write_excel(ar.rulesets[name], revs["R0"], paths[k], extra_sheets=note)
            except Exception:
                paths.pop(k, None)
        return paths
    if not ar.results:
        if ar.pending or ws.questions:     # 本轮不出结果：把问题、规划和工作记录给财务看
            import openpyxl
            from bonus_core.report.excel import _sheet
            wb = openpyxl.Workbook()
            wb.remove(wb.active)
            for title, headers, data, widths in _sheets(ar, qrows):
                _sheet(wb, title, headers, data, widths=widths)
            paths["pending"] = out / "待确认问题.xlsx"
            wb.save(paths["pending"])
        return paths
    ar.recheck = "；".join(_recheck(ar, paths, name, rev) for name, revs in ar.results.items() for rev in revs)
    with TemporaryDirectory(prefix='.results-', dir=out) as pending:
        prepared = _write_amount_files(ar, Path(pending), qrows)
        paths['review'] = rv.write(ws, out, ar.results)
        published = {}
        try:
            for key, source in prepared.items():
                published[key] = source.replace(out / source.name)
        except OSError:
            for target in published.values():
                target.unlink(missing_ok=True)
            raise
        paths.update(published)
    return paths


def _write_amount_files(ar: AgentResult, out: Path, qrows: list[dict]) -> dict[str, Path]:
    paths = {'results': out / 'results.json', 'engine_results': out / 'engine_results.json'}
    paths["results"].write_text(json.dumps(_results_json(ar.results), ensure_ascii=False, indent=1), encoding="utf-8")
    paths["engine_results"].write_text(json.dumps(
        {name: {rev: result.to_dict() for rev, result in revisions.items()}
         for name, revisions in ar.results.items()}, ensure_ascii=False, indent=1), encoding="utf-8")
    explicit_people_only = ar.ws.report_required
    if len(ar.results) == 1 and list(next(iter(ar.results.values()))) == ["R0"]:     # 一个方案、没有修订：只出一份结果
        name = next(iter(ar.results))
        paths["excel"] = out / "result.xlsx"
        write_excel(ar.rulesets[name], ar.results[name]["R0"], paths["excel"], extra_sheets=_sheets(ar, qrows),
                    explicit_people_only=explicit_people_only)
        return paths
    for name, revs in ar.results.items():
        for rev, res in revs.items():
            k = f"excel:{name}:{rev}"
            paths[k] = out / (f"result_{_safe(name)}.xlsx" if rev == "R0" else f"result_{_safe(name)}_{_safe(rev)}.xlsx")
            write_excel(ar.rulesets[name], res, paths[k], explicit_people_only=explicit_people_only)
    paths["excel"] = out / "result.xlsx"
    _overview(ar, qrows, paths["excel"])
    return paths


def _results_json(results: dict) -> dict:
    """方案 -> 修订 -> {奖金池, 对象: {层级, 名称, 应得, [暂缓, 可发上限, 已发抵扣, 实际抵扣, 超发待核对, 实发]}}；有按人汇总的抵扣时实发取汇总行。
    已发抵扣是已发（预发）全额，和 Excel 发放表同一口径；实际抵扣 = MIN(可发上限, 已发抵扣)，超发待核对 = 已发抵扣 − 实际抵扣。"""
    out = {}
    for s, revs in results.items():
        for rev, r in revs.items():
            objs = {}
            for nid, n in r.nodes.items():
                if n.key:
                    objs[nid] = {"层级": n.level, "名称": n.label, "应得": n.final}
                    if nid in r.funding:
                        objs[nid]["可分配资金"] = r.funding[nid]
            for nid, p in {**r.payouts, **r.rollups}.items():
                objs.setdefault(nid, {"名称": getattr(p, "label", ""), "应得": p.final})
                objs[nid].update({"暂缓": p.held, "可发上限": p.cap or p.final, "已发抵扣": p.offset,
                                  "实际抵扣": p.deducted, "超发待核对": p.overpaid, "实发": p.paid})
            out.setdefault(s, {})[rev] = {"奖金池": r.pool, "对象": objs}
    return out


def _safe(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in s)


def _overview(ar: AgentResult, qrows: list[dict], path: Path):
    """多个方案 / 修订时的总览：每个对象一行，每个方案（修订）一列。修订是同一方案的不同版本，不能相加。"""
    import openpyxl
    from bonus_core.report.excel import MONEY, _sheet, add_consolidated_reports, check_report_sheets
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    expected = add_consolidated_reports(wb, ar.results) if ar.ws.report_required else {}
    cols = [(n, r) for n, revs in ar.results.items() for r in revs]
    heads = [n if r == "R0" else f"{n} {r}" for n, r in cols]
    rows, seen = [], set()
    for n, revs in ar.results.items():
        for node in revs["R0"].nodes.values():
            if node.id in seen:
                continue
            seen.add(node.id)
            rows.append([node.level, node.key or "", node.label]
                        + [float(ar.results[c][r].nodes[node.id].final) if node.id in ar.results[c][r].nodes else None
                           for c, r in cols])
    _sheet(wb, "各方案结果", ["层级", "编号", "名称"] + heads, rows, money_cols=range(4, 4 + len(cols)))
    summary = [[h, float(Decimal(ar.results[c][r].pool)), f"result_{_safe(c)}" + ("" if r == "R0" else f"_{_safe(r)}") + ".xlsx"]
               for h, (c, r) in zip(heads, cols)]
    ws = _sheet(wb, "方案汇总", ["方案", "奖金池", "明细文件（含计算链）"], summary, money_cols=[2])
    ws.append([])
    ws.append(["说明：同一方案的 R1、R2 是人工调整后的修订版本，与 R0 是同一笔奖金的不同版本，不能相加。"])
    for title, headers, data, widths in _sheets(ar, qrows):
        _sheet(wb, title, headers, data, widths=widths)
    for w in wb.worksheets:
        for row in w.iter_rows(min_row=2):
            for c in row:
                if isinstance(c.value, float):
                    c.number_format = MONEY
    wb.save(path)
    if expected:
        check_report_sheets(path, expected)


def _recheck(ar: AgentResult, paths: dict[str, Path], name: str, rev: str) -> str:
    """Recompute every financial view from the files before publishing results."""
    from bonus_core.data.mapping import load_mapping
    label = "" if ar.single else f"{name}{'' if rev == 'R0' else ' ' + rev}："
    want = ar.results[name][rev]
    try:
        rs = RuleSet.load(paths["rules" if ar.single else f"rules:{name}"])
        data, _ = apply_mapping(rs, ar.ws.data_files, load_mapping(paths["mapping"]), ar.ws.period)
        adj = []
        if rev != "R0":
            adj = [Adjustment(**a) for a in yaml.safe_load(paths[f"adjust:{name}:{rev}"].read_text(encoding="utf-8"))]
        refs = {f"{s}/{r}": res for s, revs in ar.results.items() for r, res in revs.items() if s != name}
        again = compute(rs, data, adj, refs=refs, period=ar.ws.period)
        raw_agrees = again.detail_raw_amounts() == want.detail_raw_amounts()
    except Exception as e:
        raise ToolError(f"{label}使用导出的规则、映射和调整复算失败。{e}") from e
    expected = cs.financial_digest({name: {rev: want}})[name][rev]
    actual = cs.financial_digest({name: {rev: again}})[name][rev]
    labels = {'nodes': '对象金额', 'payouts': '发放金额', 'rollups': '汇总发放',
              'people': '人员及待分配', 'totals': '汇总', 'details': '明细',
              'rounding': '舍入对账', 'pool': '奖金池', 'pool_exact': '舍入前奖金池'}
    diff = [labels[key] for key in expected if expected[key] != actual[key]]
    if not raw_agrees:
        diff.append('明细原值')
    if diff:
        raise ToolError(f"{label}复算未通过，金额有差异的部分为{'、'.join(diff)}")
    files = "rules.yaml + mapping.yaml" if ar.single else f"规则、映射{'和调整' if rev != 'R0' else ''}文件"
    return f"{label}一致。按 {files} 复算了奖金池、{len(again.nodes)} 个对象和全部报表金额"


def _sheets(ar: AgentResult, qrows: list[dict]):
    ws = ar.ws
    status = ("待财务答复（NEEDS_CONFIRMATION）：本轮不出结果。请在 questions.yaml 填写答复（或补充材料）后，"
              "用同一个输出目录再运行一次。问题：" + "；".join(f"{r['id']} {r['text']}" for r in ar.pending)
              if ar.status == "NEEDS_CONFIRMATION" else f"未完成：{ar.error}" if not ar.ok else
              "智能体草稿：规则和数据映射由大模型生成，尚未经财务确认。请核对后再发放。")
    plan = [["状态", status], ["轮次", f"第 {ar.round} 轮"],
            ["方案概述", ws.summary],
            ["计算方案", "、".join(f"{n}（{'、'.join(r)}）" for n, r in ar.results.items()) or "无"],
            ["规则来源", "、".join(d.name for d in ws.inv.docs)]]
    for n, d in ws.datasets.items():
        m = ws.mapping[n]
        kind = f"实体表，主键 {d.key}" if d.key else f"明细表，关联 {d.link}" if d.link else "公司级表"
        plan.append([f"数据表：{n}", f"{m.file}/{m.sheet}" + (f"，筛选 {m.filter}" if m.filter else "") + f"（{kind}）"])
        plan += [[f"  {f}", f"← 「{c}」 {d.fields[f].type}" + (f"，{d.fields[f].unit}" if d.fields[f].unit else "")]
                 for f, c in m.columns.items()]
    plan += [["已忽略", f"{i.get('ref')}：{i.get('reason', '')}"] for i in ws.ignored]
    plan.append(["原文引用命中", f"{ar.quote_hits}/{ar.quote_total}"])
    plan.append(["复算核对", ar.recheck])
    if ar.changes is not None:
        plan.append(["本轮文件变化", "；".join(f"{k}：{'、'.join(v)}" for k, v in ar.changes.items() if v) or "无"])
    if ar.round > 1:
        plan.append(["规则改动（与上一轮比）", "；".join(ar.rule_changes) or "无"])
    q = [[r["id"], r.get("round", 1), r["text"], " / ".join(r.get("options") or []),
          (r["options"][r["suggested"]] if isinstance(r.get("suggested"), int)
           and 0 <= r["suggested"] < len(r.get("options") or []) else ""),
          f"（已撤回：{r['withdrawn']}）" if r.get("withdrawn") else "" if r.get("answer") is None else str(r["answer"]),
          "\n".join(f"《{x.get('file', '')}》{x.get('quote', '')}" + ("" if x.get("ok") else "（原文里没核对上）")
                    for x in r.get("evidence") or [])]
         for r in qrows]
    log = [[i, s.tool, json.dumps(s.args, ensure_ascii=False)[:300], ("" if s.ok else "失败：") + s.result[:500]]
           for i, s in enumerate(ar.steps, start=1)]
    out = [("待确认问题", ["编号", "提出轮次", "问题", "选项", "智能体建议（未采用）", "财务答复", "依据原文"], q,
            {"问题": 60, "选项": 40, "智能体建议（未采用）": 20, "依据原文": 60})]
    if ws.facts:
        conflicted = {c.name: c.question for c in ws.conflicts.values()}
        out.append(
            (
                "参数台账",
                ["参数", "原文取值", "换算", "文件", "原文", "登记轮次", "冲突问题"],
                [
                    [
                        f.name,
                        fx.label(f),
                        fx.same_value(f) if fx.numeric(f) is not None else "",
                        f.file,
                        f.quote,
                        f.round,
                        conflicted.get(f.name, "以此为准（原文明确修改）" if f.override else ""),
                    ]
                    for f in sorted(ws.facts, key=lambda f: f.name)
                ],
                {"参数": 30, "原文": 60},
            )
        )
    if ar.compared:
        out.append(("与上一轮对比", ["方案", "修订", "对象", "名称", "上一轮应得", "本轮应得", "差额", "上一轮实发", "本轮实发"],
                    ar.diff_rows or [["（所有对象金额与上一轮相同）"]], {"对象": 16, "名称": 14}))
    if ar.results:
        from bonus_agent import review as rv
        out.append(rv.sheet(rows=rv.build(ws, ar.results)))
    return out + [
            ("智能体规划", ["项目", "内容"], plan, {"项目": 22, "内容": 100}),
            ("智能体工作记录", ["步骤", "工具", "参数", "结果"], log, {"参数": 60, "结果": 90})]
