"""Independent scalar Excel evaluation for the adaptive report exporter.

Keep this extra function subset out of the source workbook parser: adding a
display capability must not change how the frozen financial inputs are read.
"""
from datetime import date,datetime
from decimal import Decimal,ROUND_UP
from openpyxl.utils.datetime import from_excel
from bonus_core.report.xlcalc import Book,Unsupported,XlErr,_num,_text


class ReportFormulaBook(Book):
    def call(self,fn,args,sheet):
        if fn not in ('AND','OR','ISTEXT','ISNUMBER','ISLOGICAL','ISBLANK','TYPE','EXACT',
                      'LEN','LEFT','RIGHT','VALUE','YEAR','MONTH','TEXT','ROUNDUP'):
            return super().call(fn,args,sheet)
        vals=[self.ev(a,sheet) for a in args]
        if fn in ('AND','OR'):
            logical=[bool(_num(v)) for v in vals]
            return all(logical) if fn=='AND' else any(logical)
        if fn=='ISTEXT':return isinstance(vals[0],str)
        if fn=='ISNUMBER':return isinstance(vals[0],(int,float)) and not isinstance(vals[0],bool)
        if fn=='ISLOGICAL':return isinstance(vals[0],bool)
        if fn=='ISBLANK':return vals[0] is None
        if fn=='TYPE':
            v=vals[0]
            return 16.0 if isinstance(v,XlErr) else 4.0 if isinstance(v,bool) else 2.0 if isinstance(v,str) else 1.0
        if fn=='EXACT':return _text(vals[0])==_text(vals[1])
        if fn=='LEN':return float(len(_text(vals[0])))
        if fn in ('LEFT','RIGHT'):
            v=_text(vals[0]);n=int(_num(vals[1])) if len(vals)>1 else 1
            if n<0:raise XlErr('#VALUE!')
            return v[:n] if fn=='LEFT' else v[-n:] if n else ''
        if fn=='VALUE':
            try:return float(_text(vals[0]).strip())
            except (TypeError,ValueError):raise XlErr('#VALUE!')
        if fn in ('YEAR','MONTH','TEXT'):
            try:
                d=from_excel(_num(vals[0]))
                if not isinstance(d,(date,datetime)):raise ValueError()
            except (TypeError,ValueError,OverflowError):raise XlErr('#VALUE!')
            if fn=='YEAR':return float(d.year)
            if fn=='MONTH':return float(d.month)
            if str(vals[1]).lower()=='yyyymm':return d.strftime('%Y%m')
            raise Unsupported('仅支持当前报表的年月格式 TEXT(...,"yyyymm")')
        if fn=='ROUNDUP':
            return float(Decimal(format(_num(vals[0]),'.15g')).quantize(Decimal(1).scaleb(-int(_num(vals[1]))),ROUND_UP))
        raise Unsupported(fn)
