"""Settlement and read-back for a goal-directed award."""
from __future__ import annotations

from datetime import date
from decimal import Decimal
import json

from openpyxl import load_workbook
import xlsxwriter

from bonus_agent.adaptive_export import FORMAT
from bonus_core.engine.adaptive import Dataset, Record, ProgramError
from bonus_core.engine.award_plan import require


def settle(program,basis,formula,overrides):
    person=formula.get('person')
    if not person:
        require(not overrides,'当前仅核算合计，不能忽略已提交的个人修订。',owner='roster')
        return dict(summary_only=True,components=basis['components'],allocated=Decimal(0),pending=Decimal(0),
                    residual=basis['checks']['component_rounding'],rows=[],people=[],
                    checks={'projects':len(basis['projects']),'people':0,'role_rows':0})
    rules=formula['metrics'][person]['sources']
    # Reuse the existing exact roster engine and recipient revision ledger.
    people={}
    for row in basis['projects'].values():
        name=row['metrics'][person]
        people[name]=Record({'recipient':name},row['sources'][0],{'recipient':row['sources'][0]})
    program.inputs.datasets['$direct']=Dataset({'recipient':{'label':'直接归属人','kind':'text'}},tuple(people.values()))
    spec=dict(kind='rows',dataset='$direct',match={'recipient':{'ref':person}},
              pairs=[{'name':'recipient'}],missing_share='single',default_share=1,missing='error',
              duplicates='error',rules=rules)
    role=dict(label='直接归属',rate=1,recipients=spec,rules=rules)
    rounding=dict(when='after_sum',digits=formula['digits'],rules=formula['sources'])
    return program.settlement(dict(roles={'direct':role},rounding=rounding,rules=rules),
                              basis=basis,overrides=overrides,exact_records=True)


def tables(ev,state,basis,settlement):
    parts=state['adaptive_basis_contract']['parts']
    plan=parts['formula']
    digits=plan['digits']
    report=[['核算项目','金额或说明'],['奖项',ev.target],['期间',ev.period],
            ['状态','已确认总额，正式核算' if settlement is not None else '总额待确认'],
            ['交付范围','合计及奖金组成，不分配到个人' if parts['goal']['mode']=='summary' else '金额及人员归属'],
            ['本次依据',parts['goal']['reason']],['纳入明细数',basis['checks']['population_rows']],
            ['排除明细数',len(basis['checks']['excluded'])],['核算对象数',len(basis['projects'])],
            *[[name,value] for name,value in basis['totals'].items()],
            ['合计与分项分别舍入差额',basis['checks']['component_rounding']],['金额版本',state['basis_digest']]]
    if settlement and not settlement.get('summary_only'):
        report.extend([['个人归属合计',settlement['allocated']],['待分配',settlement['pending']],['未转加尾差',settlement['residual']]])
    yield '核算汇总',report,digits
    fields=[k for k in basis['metric_fields'] if k!='_sum']
    detail=[['核算对象','主表来源',*[basis['metric_fields'][k]+' ('+k+')' for k in fields],'本行合计']]
    for key,row in basis['projects'].items():
        detail.append([key,'\n'.join(row['sources']),*[row['metrics'][k] for k in fields],row['alloc']])
    yield '计算明细',detail,None
    if settlement and not settlement.get('summary_only'):
        yield '人员汇总',[['人员标识','姓名','累计原值','归属金额','去向'],
            *[[p['id'],p['name'],p['raw'],p['amount'],p['destination']] for p in settlement['people']]],digits
        yield '逐笔归属',[['核算对象','人员标识','姓名','份额','原值','依据'],
            *[[r[k] for k in ('project','person_id','name','share','raw','source')] for r in settlement['rows']]],None
    yield '规则和公式',[['编号','名称','表达式','依据编号'],['where','纳入条件',plan['where'],', '.join(plan['sources'])],
        *[[k,v['label'],v['expr'],', '.join(v['sources'])] for k,v in plan['metrics'].items()],
        *[['check',v['message'],v['expr'],', '.join(v['sources'])] for v in plan.get('checks',[])]],None
    sources=[['依据编号','文件与位置','实际内容']]
    for k in parts['refs']:
        if k in ev.answers:value=ev.answers[k]['question']+'\n'+ev.answers[k]['answer']
        elif k in ev.sources:value=ev.sources[k]
        elif k in ev.tables:value=json.dumps(ev.tables[k]['rows'],ensure_ascii=False)
        else:value=json.dumps(parts['binding']['bindings'][k],ensure_ascii=False)
        for start in range(0,len(value),16000):
            sources.append([k,ev.where[k],value[start:start+16000]])
    yield '原文和字段',sources,None
    if basis['checks']['excluded']:
        yield '排除明细',[['原始位置','筛选条件'],*[[k,plan['where']] for k in basis['checks']['excluded']]],None


def _cell(value):
    if isinstance(value,Decimal):
        # Never silently truncate high precision inputs in a spreadsheet.
        return float(value) if Decimal(str(float(value)))==value and len(value.normalize().as_tuple().digits)<=15 else str(value)
    if isinstance(value,date):return value.isoformat()
    if value=='':return None
    return value


def workbook(path,ev,state,basis,settlement):
    data={}
    with xlsxwriter.Workbook(str(path),{'strings_to_formulas':False,'strings_to_urls':False}) as book:
        head=book.add_format({'bold':True,'bg_color':'#135059','font_color':'#FFFFFF','valign':'vcenter'})
        for title,rows,digits in tables(ev,state,basis,settlement):
            sheet=book.add_worksheet(title)
            sheet.freeze_panes(1,1)
            sheet.set_row(0,26)
            sheet.set_column(0,len(rows[0])-1,23)
            sheet.set_column(0,0,32)
            if title in ('核算汇总','计算明细','原文和字段','规则和公式','排除明细'):sheet.set_column(1,1,56)
            if title in ('原文和字段','规则和公式'):sheet.set_column(2,2,88)
            fmt=book.add_format({'num_format':'#,##0'+('.'+'0'*digits if digits else '')}) if digits is not None else None
            data[title]=[]
            for i,row in enumerate(rows):
                actual=[_cell(x) for x in row]
                data[title].append(actual)
                for j,value in enumerate(actual):
                    style=head if i==0 else fmt if isinstance(row[j],Decimal) else None
                    if sheet.write(i,j,value,style)!=0:
                        raise ProgramError(f'{title}第{i+1}行第{j+1}列超出 Excel 可写范围。',owner='export')
            if len(rows)>1 and title!='核算汇总':sheet.autofilter(0,0,len(rows)-1,len(rows[0])-1)
    book=load_workbook(path,read_only=True,data_only=False)
    cells=0
    try:
        require(book.sheetnames==list(data),'报表页签与实际交付清单不符。',owner='export')
        for title,rows in data.items():
            sheet=book[title]
            require((sheet.max_row,sheet.max_column)==(len(rows),len(rows[0])),title+' 回读行列数不一致。',owner='export')
            for i,(got,want) in enumerate(zip(sheet.rows,rows),1):
                for j,(cell,expected) in enumerate(zip(got,want),1):
                    if cell.data_type=='f' or cell.value!=expected:
                        raise ProgramError(f'{title} 第{i}行第{j}列与核算值不一致，未发布。',owner='export')
                    cells+=1
    finally:
        book.close()
    return {'format':FORMAT,'projects':len(basis['projects']),'people':len(settlement['people']) if settlement else 0,
            'verified_cells':cells,'sheets':list(data),'mode':state['adaptive_basis_contract']['parts']['goal']['mode']}
