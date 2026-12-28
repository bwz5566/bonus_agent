"""Read-only, version-bound access to the actual result and its Excel projection."""
from __future__ import annotations

from decimal import Decimal
from hashlib import sha256
from io import BytesIO
from datetime import date
from .calculation_run import TechnicalStop, fingerprint


class Evidence:
    def __init__(self, content, proof, objects, records=None, people=None):
        from openpyxl import load_workbook
        if not proof.get("result_id") or sha256(content).hexdigest()!=proof["sha256"]:
            raise TechnicalStop("工作簿和复核版本不一致。")
        self.content=content
        self.tables={"objects":objects}
        if records is not None and people is not None:
            self.tables.update(records=records,people=people)
        book=load_workbook(BytesIO(content),read_only=True,data_only=True)
        try:
            if book["汇总"]["B4"].value!=proof["result_id"]:
                raise TechnicalStop("工作簿不是本次复核版本。")
            self.sizes={s.title:[s.max_row,s.max_column] for s in book}
        finally:
            book.close()
        self.index=dict(result_id=proof["result_id"],sha256=proof["sha256"],sheets=self.sizes,
                        views={k:dict(count=len(rows),fields=list(rows[0]) if rows else [],
                                      fingerprint=fingerprint(rows)) for k,rows in self.tables.items()})

    def cells(self, name, area, charge):
        from openpyxl import load_workbook
        from openpyxl.utils import range_boundaries, get_column_letter
        if name not in self.sizes or not isinstance(area,str):
            raise ValueError("请选择本版报表中列出的工作表及矩形区域。")
        a,b,c,d=range_boundaries(area)
        if (not all((a,b,c,d)) or not 1<=a<=c<=self.sizes[name][1]
                or not 1<=b<=d<=self.sizes[name][0]):
            raise ValueError(f"请在工作表实际范围 {self.sizes[name]} 内读取，例如 A1:B2。")
        n=(c-a+1)*(d-b+1)
        charge(10000+d+n,space=300*n)
        data=[]
        left=load_workbook(BytesIO(self.content),read_only=True,data_only=True)
        right=load_workbook(BytesIO(self.content),read_only=True,data_only=False)
        try:
            def stream(book):
                return book[name].iter_rows(min_row=b,max_row=d,min_col=a,max_col=c)
            for i,(values,formulas) in enumerate(zip(stream(left),stream(right),strict=True),b):
                for j,(cell,expr) in enumerate(zip(values,formulas,strict=True),a):
                    value=cell.value
                    if isinstance(value,date):
                        value=value.isoformat()
                    if type(value) is float:
                        value=Decimal(str(value))
                    formula=expr.value if expr.data_type=="f" else None
                    charge(space=4*(len(str(value))+len(str(formula))))
                    data.append(dict(cell=get_column_letter(j)+str(i),value=value,formula=formula,
                                     error=cell.data_type=="e"))
        finally:
            left.close()
            right.close()
        if len(data)!=n:
            raise TechnicalStop("未能按给定坐标完整回读工作表。")
        return data


def check_display(work,tests):
    from .calculation_python import Inspector
    meter=Inspector({}, {}, None)
    reports=[]
    for test in tests:
        address=test["cell"]
        value,=work.cells(test["sheet"],address,meter.cost)
        expected=test["expected"]
        actual=value["value"]
        same=not value["error"] and actual is not None and str(actual)==str(expected)
        if type(actual) in (int,Decimal):
            try:
                same=not value["error"] and Decimal(str(expected))==actual
            except ArithmeticError:
                same=False
        reports.append(dict(sheet=test["sheet"],cell=address,actual=str(actual),formula=value["formula"],
                            expected=expected,matched=same))
    return dict(status="matched" if reports and all(x["matched"] for x in reports) else "different",
                result_id=work.index["result_id"],sha256=work.index["sha256"],reports=reports)


def pending_labels(roster):
    labels=[]
    for role in roster["roles"].values():
        rec=role["recipients"]
        name=rec.get("label") if rec.get("kind")=="pending" else (
            rec.get("pending_label") if rec.get("missing")=="pending" else None)
        if isinstance(name,str) and name.strip() and name not in labels:
            labels.append(name)
    return labels


def pending_inventory(people, records, roster):
    """Never infer zero from a rounded amount or add a missing ledger record."""
    labels=pending_labels(roster)
    actual={x["name"]:x for x in people if x["destination"]=="pending"}
    if len(actual)!=sum(p["destination"]=="pending" for p in people):
        raise TechnicalStop("同名待分配去向无法唯一核对。")
    assigned={r["name"] for r in records if r["destination"]=="pending"}
    if assigned!=set(actual):
        raise TechnicalStop("分配明细与人员表的待分配去向不一致，不能补零。")
    missing=[n for n in labels if n not in actual]
    return dict(declared=labels,absent=missing,actual={n:dict(raw=v["raw"],amount=v["amount"])
                                                      for n,v in actual.items()})


async def prepare_display(model, inv, journal, rec, roster, people, records, data):
    """Only modify presentation after an explicit layout decision supported by actual source."""
    from .calculation_director import review_evidence
    from .calculation_display import render
    proof=pending_inventory(people,records,roster)
    source=sha256(data).hexdigest()
    policy=dict(mode="observed")
    if proof["absent"]:
        packet=dict(scope=inv["scope"],categories=proof,
                    evidence=review_evidence(model,inv,"报表 汇总 各角色 未分配 待分配 空白 零金额 各占一行",18,
                                             stage="allocation"))
        async def choose():
            return await model.request("report_layout",
                '仅判断报表列示。actual 是分配账本实际出现的待分配类别。absent 是制度已定义但本期没有明细的类别。'
                '若原文要求逐类列出所有去向、每个角色各占一行等，即使本期无余额也用 declared。'
                '若只列发生项、排除零值或没有逐类要求，用 observed。只返回 {"mode":"declared或observed",'
                '"ref":"原文编号或空串","quote":"逐字依据或空串"}。declared 必须引证，不能修改金额、份额或去向。',
                packet,review=False,maximum=1200)
        policy=await journal.step("display-policy",[rec["result_id"],packet,source],choose)
    extra=proof["absent"] if policy["mode"]=="declared" else []
    rounding=roster.get("rounding",{})
    digits=None if rounding.get("when")=="none" else rounding.get("digits")
    projected=render(data,extra,len(people),len(records),digits) if extra else data
    trace=dict(source_sha256=source,sha256=sha256(projected).hexdigest(),result_id=rec["result_id"],
               policy=policy,categories=proof,display_only=extra)
    journal.capture("display",trace)
    return projected,trace


def period_layout(blocks,plan,objects,records,member_count):
    """A sheet may have multiple grids. Its outer width is not a table boundary."""
    from bonus_core.calculator.excel_projection import month_key
    from collections import defaultdict
    from decimal import localcontext
    starts=[i for i,row in enumerate(blocks) if row[:2]==("姓名或去向","类型")]
    key=month_key(plan,objects[0]["key_values"]) if plan and objects else None
    if not starts:
        if key and records:
            n=len({o["key_values"][key] for o in objects})
            # Excel projection can intentionally omit an oversized matrix.
            if n<=16378 and n+member_count+8<1048576 and n*member_count<=1000000:
                raise TechnicalStop("已有分月归属明细，找不到核算汇总的人员表头。")
        return None,[],{}
    if len(starts)!=1 or not key:
        raise TechnicalStop("无法唯一确定人员分月表头或项目的月份键。")
    start=starts[0]
    by_key={o["key"]:o["key_values"][key] for o in objects}
    months=sorted(set(by_key.values()))
    header=("姓名或去向","类型",*months,"全期原值","归属金额")
    if blocks[start][:len(header)]!=header or any(v is not None for v in blocks[start][len(header):]):
        raise TechnicalStop("分月人员表头的期间或金额列与本次核算范围不一致。")
    totals=defaultdict(Decimal)
    with localcontext() as ctx:
        ctx.prec=50
        for item in records:
            if item["project"] not in by_key:
                raise TechnicalStop("分配明细找不到对应项目，无法核对归属月份。")
            totals[item["destination"],item["person_id"],by_key[item["project"]]]+=Decimal(str(item["raw"]))
    return start,months,totals


def read_people(content,people,records,trace,*,plan=None,objects=None):
    """Verify the actual ledger plus explicitly marked display-only rows, including per-period values."""
    from openpyxl import load_workbook
    if trace["sha256"]!=sha256(content).hexdigest():
        raise TechnicalStop("列示记录与所审工作簿不一致。")
    book=load_workbook(BytesIO(content),read_only=True,data_only=True)
    try:
        lines=list(book["人员汇总"].values)
        blocks=list(book["核算汇总"].values) if "核算汇总" in book else []
        if book["分配明细"].max_row!=len(records)+1:
            raise TechnicalStop("工作簿分配明细行数与本次计算不一致。")
    finally:
        book.close()
    start,months,totals=period_layout(blocks,plan,objects,records,len(people))
    labels=trace["display_only"]
    if (len(set(labels))!=len(labels) or not set(labels)<=set(trace["categories"]["declared"])
            or set(labels)&{x["name"] for x in [*people,*records] if x["destination"]=="pending"}):
        raise TechnicalStop("展示类别重复、未声明或已在账本中，不能作为空行。")
    if len(lines)!=len(people)+1+len(labels):
        raise TechnicalStop("工作簿人员清单行数与实际去向及展示项不一致。")
    extra=[dict(id=n,name=n,destination="pending",raw="0",amount="0") for n in labels]
    observed=[]
    for idx,(person,row) in enumerate(zip(list(people)+extra,lines[1:],strict=True),2):
        zero=idx>len(people)+1
        def equal(a,b):
            if type(a) not in (int,float):
                return False
            value=Decimal(str(b))
            return abs(Decimal(str(a))-value)<=max(abs(value)*Decimal("1e-14"),Decimal("1e-14")) if value else a==0
        if (list(row[:3])!=[person[k] for k in ("id","name","destination")]
                or not equal(row[3],person["raw"]) or not equal(row[4],person["amount"])):
            raise TechnicalStop(f"人员汇总第 {idx} 行与本版原值或到分金额不一致。")
        if start is not None:
            if start+idx>len(blocks):
                raise TechnicalStop(f"分月人员表缺少第 {start+idx} 行。")
            current=blocks[start+idx-1][:len(months)+4]
            label="个人" if person["destination"]=="person" else "待分配"
            if (current[:2]!=(person["name"],label) or not equal(current[-2],person["raw"])
                    or not equal(current[-1],person["amount"])):
                raise TechnicalStop(f"核算汇总第 {start+idx} 行的人员、全期原值或归属金额与账本不一致。")
            for m,v in zip(months,current[2:-2],strict=True):
                if not equal(v,totals.get((person["destination"],person["id"],m),0)):
                    raise TechnicalStop(f"核算汇总第 {start+idx} 行的 {m} 原值与该月逐笔分配不一致。")
        if person["destination"]!="pending":
            continue
        item=dict(name=row[1],row=idx,raw=person["raw"],amount=person["amount"],display_only=zero)
        if start is not None:
            item.update(period_row=start+idx,months=list(current[2:-2]))
        observed.append(item)
    return dict(ledger_count=len(people),display_count=len(lines)-1,months=months,rows=observed,
                layout=trace["policy"],declared=trace["categories"]["declared"],
                meaning="待分配全表回读。display_only 表示没有对应分配明细的展示行，金额为零，永不增加账本人数和分配金额。")
