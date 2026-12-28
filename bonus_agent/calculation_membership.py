"""Verify MCP population semantics against this case's originals, without a financial decision."""
from __future__ import annotations

from collections import Counter
from datetime import date
from decimal import localcontext

from bonus_core.calculator.membership import PROTOCOL, Selection, signature
from bonus_core.engine.adaptive import Context
from .calculation_run import TechnicalStop


DEFINITION = (
    "先在主表绑定范围内跳过整行空白，再对每个物理行执行 effective.where（含实际期间约束）。"
    "仅入选行进入分组，按 effective.keys 建对象。$project 仅含当前对象的入选行，"
    "$population 含所有对象的入选行。两者再按各自 match、where 取子集，均不会恢复已排除行。"
    "显式表名读取其绑定原表，即使名称与主表相同，也不自动继承入选范围。"
    "保留物理位置不同的同值行。$row 为绑定后筛选前的行序，$all 为全体一组。"
)
HELP = (
    " selection 已按本版方案和原件核对 MCP 入选指纹，说明本次执行范围，不证明业务规则正确。"
    "查证可在 evidence_request 的 code 中用 population('all','字段代号',...)，"
    "首参数也可为 'included' 或 'excluded'。返回列表，每行含选定列和 _loc(原件行号)、"
    "_included(布尔)、_group(项目键JSON或空值)。只给首参数时返回全部可见列。"
    "普通 rows 读绑定原始数据。请自行核验，不要求用户提供引擎实现、执行顺序或系统生成的行号。"
)


def sources(plan, inv, registered, read):
    """No filenames, tables or file contents can be introduced by a probe."""
    authorized = {}
    for code, src in registered.items():
        sheet = inv["sheets"][code]
        if src["sheet"] != sheet["sheet"]:
            raise TechnicalStop("原件工作表已变化，未复用选表记录。")
        authorized[src["source_id"],src["sheet"]] = (code,sheet["name"])
    files = {}
    for table in plan["tables"].values():
        for part in table.get("parts",[table]):
            if "rows" in part:
                continue
            pair = (part.get("source_id"),part.get("sheet"))
            if pair not in authorized:
                raise TechnicalStop("方案使用了本案未绑定的原件，未执行范围复查。")
            code,name = authorized[pair]
            file = files.setdefault(pair[0],dict(name=name,sheets={}))
            if file["name"] != name:
                raise TechnicalStop("原件名称与材料指纹不一致。")
            file["sheets"][pair[1]] = read(code)
    return files.__getitem__


def query_sources(plan):
    """Distinguish the implicit filtered relation from an explicit unfiltered table."""
    found = {}
    def visit(name, x):
        if isinstance(x, list):
            for child in x:
                visit(name,child)
        elif isinstance(x,dict):
            if "query" in x:
                bucket = found.setdefault(x["query"]["dataset"],[])
                if name not in bucket:
                    bucket.append(name)
            for child in x.values():
                visit(name,child)
    for name, expr in plan["metrics"].items():
        visit(name,expr)
    return found


class VerifiedSelection:
    def __init__(self, local, plan, receipt):
        if signature(receipt) != signature(dict(local.proof,result_id=receipt.get("result_id"))):
            raise TechnicalStop("MCP 和原件复演的筛选条件、行位置、值或分组不一致，已阻止发布。")
        self.local = local
        self.receipt = receipt
        self.program = local.program
        selected = Counter()
        excluded = Counter()
        for row in self.program.sales.rows:
            dest = selected if id(row) in local.members else excluded
            dest[row.source.rsplit("!",1)[0]] += 1
        self.index = dict(receipt=receipt, effective=self.program.population,semantics=DEFINITION,
                          fields=list(self.program.sales.fields), query_sources=query_sources(plan),
                          by_source={k:dict(included=selected[k],excluded=excluded[k])
                                     for k in sorted(set(selected)|set(excluded))})

    def rows(self, view, fields, charge):
        if view not in ("all","included","excluded"):
            raise ValueError("请选择 all、included 或 excluded。")
        if len(fields)==1 and type(fields[0]) in (list,tuple):
            fields=tuple(fields[0])
        fields = fields or tuple(self.index["fields"])
        if not all(isinstance(x,str) and x in self.index["fields"]
                   and x not in {"_loc","_included","_group"} for x in fields):
            raise ValueError("请按 selection.fields 指定主表字段代号。")
        items=[]
        for r in self.program.sales.rows:
            group=self.local.members.get(id(r))
            yes=group is not None
            charge()
            if view!="all" and (view=="included")!=yes:
                continue
            charge(len(fields),space=192+40*len(fields))
            values={k:r.values[k].isoformat() if isinstance(r.values[k],date) else r.values[k] for k in fields}
            items.append(dict(values,_loc=r.source,_included=yes,_group=group))
        return items

    def compare(self,tests):
        """Validate every row using the independent reviewer's predicate, including exclusions."""
        from .calculation_expression import expression
        program=self.program
        reports=[]
        for test in tests:
            predicate=expression(test["include"])
            program._validate_expr(predicate,set(),set(),program.sales.fields,owner="scope_mapping")
            missing=extra=count=0
            example=None
            with localcontext() as ctx:
                ctx.prec=40
                for row in program.sales.rows:
                    expected=program._bool(program.eval(predicate,Context(row=row)))
                    actual=id(row) in self.local.members
                    count+=1
                    if expected!=actual:
                        missing+=int(expected)
                        extra+=int(actual)
                        if not example:
                            example=dict(source=row.source,expected=expected,actual=actual)
            reports.append(dict(tested=count,missing=missing,extra=extra,example=example,
                                matched=bool(count and not (missing or extra))))
        passed=bool(reports and all(x["matched"] for x in reports))
        return dict(status="matched" if passed else "different",reports=reports,receipt=self.receipt)


async def verify_selection(model, inv, plan, *, result_id=None, receipt=None, objects=None):
    from .calculation_materials import source_reader
    from .agent_transport import TransportError
    key=signature(plan)
    if getattr(model,"_prepared_selection",None) and model._prepared_selection[0]==key:
        local=model._prepared_selection[1]
    else:
        read=source_reader(model.original_files,inv)
        j=getattr(model,"finding_source",None) or model.journal
        fetch=sources(plan,inv,j.read("sources"),read)
        try:
            local=Selection(plan,fetch)
        except (ValueError, KeyError, ArithmeticError, TypeError) as exc:
            raise TechnicalStop("复演主表筛选失败。"+str(exc)) from exc
        model._prepared_selection=(key,local)
    params=dict(result_id=result_id) if result_id else dict(plan=plan)
    try:
        actual=await model.client.call("bonus_check_claims",claims=[],view="population",**params)
    except TransportError as exc:
        raise TechnicalStop("MCP 范围查证不可用。请核对服务版本、连接及工具缓存。"+str(exc)) from exc
    if not isinstance(actual,dict) or actual.get("protocol")!=PROTOCOL or actual.get("result_id")!=result_id:
        detail=str(actual.get("error",{}).get("message","")) if isinstance(actual,dict) and isinstance(actual.get("error"),dict) else ""
        raise TechnicalStop("MCP 范围查证未返回本次方案或结果的凭证。"+detail)
    verified=VerifiedSelection(local,plan,actual)
    if result_id:
        checks=receipt["checks"]
        if (receipt["result_id"]!=result_id or signature(receipt["effective_population"])!=actual["effective"]
            or (checks["population_rows"],checks["excluded"],checks["projects"])!=
               (actual["included"],actual["excluded"],actual["groups"])
            or len(objects)!=len(local.groups) or {r["key"] for r in objects}!=set(local.groups)):
            raise TechnicalStop("正式对象清单或范围与复演结果不同。")
    model.journal.capture("membership-"+(result_id or "preview"),actual)
    if model.dialogue:
        model.dialogue.announce("主表范围核对",f"核对 {actual['input_rows']} 行，入选 {actual['included']} 行，"
                                f"排除 {actual['excluded']} 行，分成 {actual['groups']} 组，MCP 与原件复演一致。")
    return verified
