"""Add declared empty categories to the calculator summaries, without touching its ledger."""
from __future__ import annotations
import re
from io import BytesIO
from xml.dom.minidom import parseString
from zipfile import ZipFile, ZipInfo, ZIP_STORED, ZIP_DEFLATED
from openpyxl.utils import get_column_letter


def check(ok):
    if not ok:
        from .calculation_run import TechnicalStop
        raise TechnicalStop("无法核对展示行所需报表结构，未改动分配金额。")


def node(parent,name,attrs=None,value=None):
    x=parent.ownerDocument.createElement(name)
    for k,v in (attrs or {}).items():
        x.setAttribute(k,str(v))
    if value is not None:
        x.appendChild(parent.ownerDocument.createTextNode(str(value)))
    parent.appendChild(x)
    return x


def add(block,idx,names,expressions,template):
    row=node(block,"row",dict(r=idx))
    for j,name in enumerate(names,1):
        c=node(row,"c",dict(r=get_column_letter(j)+str(idx),t="inlineStr"))
        node(node(c,"is"),"t",value=name)
    for j,expr in enumerate(expressions,len(names)+1):
        style=template[j-1].getAttribute("s") or "0"
        cell=node(row,"c",dict(r=get_column_letter(j)+str(idx),s=style))
        node(cell,"f",value=expr)
        node(cell,"v",value=0)
    return row


def extend(doc,old,new):
    for tag in ("dimension","autoFilter"):
        for el in doc.getElementsByTagName(tag):
            ref=el.getAttribute("ref")
            check(re.fullmatch(r"[A-Z]+1:[A-Z]+"+str(old),ref))
            el.setAttribute("ref",ref[:-len(str(old))]+str(new))


def period_rows(doc,labels,last,end):
    if not any("SUMIFS('分配明细'!" in x.firstChild.data for x in doc.getElementsByTagName("f")):
        return
    block=doc.getElementsByTagName("sheetData")[0]
    prev,total,delta=block.getElementsByTagName("row")[-3:]
    template=prev.getElementsByTagName("c")
    j=int(total.getAttribute("r"))
    header=j-last
    count=len(labels)
    check(header>0 and len(template)>=5 and int(delta.getAttribute("r"))==j+1
          and j+count+1<=1048576 and len(total.getElementsByTagName("f"))==len(template)-2)
    for n,label in enumerate(labels):
        pos=last+n+1
        expr=[]
        for col in range(3,len(template)-1):
            letter=get_column_letter(col)
            expr.append(f"SUMIFS('分配明细'!$G$2:$G${end},'分配明细'!$K$2:$K${end},{pos},"
                        f"'分配明细'!$M$2:$M${end},{letter}${header})")
        expr.extend([f"'人员汇总'!D{pos}",f"'人员汇总'!E{pos}"])
        block.insertBefore(add(block,j+n,[label,"待分配"],expr,template),total)
    for row,num in ((total,j),(delta,j+1)):
        row.setAttribute("r",str(num+count))
        for cell in row.getElementsByTagName("c"):
            letter=re.fullmatch(r"([A-Z]+)\d+",cell.getAttribute("r"))[1]
            cell.setAttribute("r",letter+str(num+count))
            for f in cell.getElementsByTagName("f"):
                src=f.firstChild.data
                if row is total:
                    check(src==f"SUM({letter}{header+1}:{letter}{j-1})")
                    f.firstChild.data=f"SUM({letter}{header+1}:{letter}{j+count-1})"
                else:
                    check(f"-{letter}{j}," in src)
                    f.firstChild.data=src.replace(f"-{letter}{j},",f"-{letter}{j+count},")
    extend(doc,j+1,j+count+1)


def render(content,labels,members,records,digits):
    if not labels:
        return content
    check(all(type(n) is str and n.strip() and len(n)<32768 for n in labels)
          and len(set(labels))==len(labels) and members>0 and records>0
          and (digits is None or type(digits) is int and 0<=digits<=20) and members+len(labels)+1<=1048576)
    last,end=members+1,records+1
    final=last+len(labels)
    with ZipFile(BytesIO(content)) as original:
        wb=parseString(original.read("xl/workbook.xml"))
        sheets={s.getAttribute("name"):"xl/worksheets/sheet"+s.getAttribute("sheetId")+".xml"
                for s in wb.getElementsByTagName("sheet")}
        parts={k:parseString(original.read(sheets[k])) for k in ("人员汇总","核算汇总","汇总") if k in sheets}
        people=parts["人员汇总"]
        block=people.getElementsByTagName("sheetData")[0]
        lines=block.getElementsByTagName("row")
        check(len(lines)==last and int(lines[-1].getAttribute("r"))==last)
        template=lines[-1].getElementsByTagName("c")
        check(len(template)==5)
        for pos,label in enumerate(labels,last+1):
            add(block,pos,[label,label,"pending"],
                [f"SUMIF('分配明细'!K2:K{end},ROW(),'分配明细'!L2:L{end})",
                 f"D{pos}" if digits is None else f"ROUND(D{pos},{digits})"],template)
        extend(people,last,final)
        for el in wb.getElementsByTagName("definedName"):
            if el.firstChild and el.firstChild.data in (f"人员汇总!$A$1:$E${last}",f"'人员汇总'!$A$1:$E${last}"):
                el.firstChild.data=el.firstChild.data.rsplit("$",1)[0]+"$"+str(final)
        for f in parts["汇总"].getElementsByTagName("f"):
            for l in "CE":
                f.firstChild.data=re.sub(f"('人员汇总'!{l}2:{l}){last}(?=[,)])",lambda m:m[1]+str(final),f.firstChild.data)
        if "核算汇总" in parts:
            period_rows(parts["核算汇总"],labels,last,end)
        updated={sheets[k]:v.toxml(encoding="UTF-8") for k,v in parts.items()}
        updated["xl/workbook.xml"]=wb.toxml(encoding="UTF-8")
        target=BytesIO()
        with ZipFile(target,"w") as dst:
            for item in original.infolist():
                name=item.filename
                if name in updated:
                    info=ZipInfo(name)
                    info.create_system=0
                    dst.writestr(info,updated[name],compress_type=ZIP_STORED)
                else:
                    dst.writestr(item,original.read(name),compress_type=ZIP_DEFLATED)
    return target.getvalue()
