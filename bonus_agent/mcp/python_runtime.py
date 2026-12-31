"""One CPython/WASI store per evaluation. No native Python fallback or host imports."""

import atexit
import io
import json
from time import thread_time
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Timer
from zipfile import ZipFile

from .calculator import digest, encode

URL = "https://github.com/brettcannon/cpython-wasi-build/releases/download/v3.15.3/python-3.15.3-wasi_sdk-33.zip"
SHA = "5c16423350e8ea3fc91d197ba17a3bff79e3ff17e4378c8e47f8f69be277ae09"
_LOCK = Lock()
_vm = None

# This program is passed as argv to the *guest* interpreter only. The guest
# receives JSON over stdin, never a host path or a model credential.
_BOOT = r"""
import sys, json, io, traceback, contextlib, decimal
from decimal import Decimal, ROUND_HALF_UP
packet = json.loads(sys.stdin.buffer.read())
sources = packet['sources']
tables = {k:x['sheets'] for k,x in sources.items() if x['sheets']}
for tabs in tables.values():
    for rows in tabs.values():
        for row in rows:
            for col,cell in enumerate(row):
                if isinstance(cell,dict) and 'excel_ratio' in cell:
                    row[col]=cell['excel_ratio']
docs = {k:x['blocks'] for k,x in sources.items() if 'blocks' in x}
def table(source, sheet=None):
    tabs=tables[source]
    if sheet is None:
        if len(tabs)!=1:
            raise ValueError(f"{source}: choose a sheet from {list(tabs)}")
        sheet=next(iter(tabs))
    return tabs[sheet]
def D(x):
    s=str(x).strip()
    if ',' in s:
        import re
        if not re.fullmatch(r'[+-]?\d{1,3}(,\d{3})+(\.\d+)?',s):
            raise ValueError('Invalid numeric separators: '+s[:80])
    val=Decimal(s.replace(',',''))
    if not val.is_finite(): raise ValueError('Non-finite number')
    return val
def money(x,digits=2):
    return D(x).quantize(Decimal(1).scaleb(-digits),rounding=ROUND_HALF_UP)
decimal.getcontext().prec=48
blind=packet.get('recount',False)
reviewing=blind or 'review_report' in packet
access=set()
class ReadMap(dict):
    def __init__(self,data,kind):
        super().__init__(data)
        self.kind=kind
    def __getitem__(self,key):
        value=super().__getitem__(key)
        if self.kind=='source' or key in packet['review_fields']:
            access.add(self.kind)
        return value
    def get(self,key,default=None):
        return self[key] if key in self else default
    def items(self):
        if self and self.kind=='source':access.add(self.kind)
        return super().items()
    def values(self):
        if self and self.kind=='source':access.add(self.kind)
        return super().values()
if reviewing:
    tables=ReadMap(tables,'source')
    docs=ReadMap(docs,'source')
env=dict(D=D,Decimal=Decimal,money=money,docs=docs,tables=tables,table=table,files=packet['files'],__name__='__main__')
if blind:
    # The guest never receives a candidate report during an amount recount.
    estimates=[]
    def expect(key,amount):
        if not access:
            raise ValueError("请从 table 或 docs 读取原件后再逐项 expect(key, amount)。")
        if not isinstance(key,str) or not key.strip() or len(key)>512:
            raise ValueError("expect 首个参数必须是项目 key 字符串。")
        if len(estimates)>=100000:
            raise ValueError("最多复算 100000 个项目，请先按项目归集。")
        num=D(amount)
        if len(str(num))>100 or num.copy_abs()>=Decimal("1e14") or num.as_tuple().exponent < -95:
            raise ValueError(f"{key[:80]} 复算金额超出支持范围。")
        estimates.append([key,str(num)])
    env['expect']=expect
elif reviewing:
    env['report']=ReadMap(packet['review_report'],'report')
def plain(o):
    if isinstance(o, Decimal):
        if not o.is_finite(): raise ValueError("non-finite decimal")
        return str(o)
    if hasattr(o,'isoformat'):return o.isoformat()
    raise TypeError(f"Cannot export {type(o).__name__}; convert it to a scalar")
out=io.StringIO()
response={}
loc=None
def bindings():
    # Return shape only. Do not repr a whole workbook or invoke user-defined __len__.
    return {k:(type(v).__name__,len(v) if type(v) in (list,dict,set,tuple) else None,id(v))
            for k,v in env.items() if type(k) is str and not k.startswith('_')}
try:
    with contextlib.redirect_stdout(out),contextlib.redirect_stderr(out):
        for name,code in packet['cells'].items():
            loc=name
            start=out.tell()
            if name in packet['changed']:
                before=bindings()
            exec(compile(code,'cell:'+name,'exec'),env)
            if name not in packet['changed']:
                out.seek(start);out.truncate()
            else:
                delta={k:list(v[:2]) for k,v in bindings().items()
                       if before.get(k)!=v and len(k)<=90}
                response['bindings']=dict(list(delta.items())[:60])
        if packet['probe']:
            loc='probe'
            exec(compile(packet['probe'],'probe','exec'),env)
        if not packet['probe'] and 'report' in env and not reviewing:
            response['report']=json.loads(json.dumps(env['report'],default=plain,allow_nan=False))
        if packet['audit']:
            loc='audit'
            import ast
            tree=ast.parse(packet['audit'],'audit')
            if reviewing:
                if not blind:
                    original=json.dumps(packet['review_report'],ensure_ascii=False)
                response['proof']=ast.dump(ast.Module(body=[s for s in tree.body if not (
                    isinstance(s,ast.Expr) and isinstance(s.value,ast.Call)
                    and isinstance(s.value.func,ast.Name) and s.value.func.id=='print')],type_ignores=[]))
            def evidence():
                return not reviewing or access=={'source','report'}
            class Proof(ast.NodeTransformer):
                def visit_Assert(self,node):
                    if reviewing and not any(isinstance(n,ast.Name)for n in ast.walk(node.test)):
                        return node
                    log=ast.parse("if _evidence(): _passed.append(1)").body[0]
                    return [node,ast.copy_location(log,node)]
            env['_passed']=[]
            env['_evidence']=evidence
            exec(compile(ast.fix_missing_locations(Proof().visit(tree)),'audit','exec'),env)
            if blind:
                if access!={'source'}:
                    raise ValueError("未按原件提交复算结果。请对每个项目调用 expect(key, amount)，包括金额为零的项目。")
                response['estimates']=estimates
            elif not env['_passed']:
                raise ValueError('请先读取原件和 report 中本项字段 '+str(packet.get('review_fields',[]))+'，再用实际数据执行 assert 对比。')
            if reviewing and not blind and original!=json.dumps(env.get('report'),ensure_ascii=False,default=plain,allow_nan=False):
                raise ValueError('audit changed the report')
            if not reviewing and response.get('report')!=json.loads(json.dumps(env.get('report'),default=plain,allow_nan=False)):
                raise ValueError('audit changed the report')
except BaseException as e:
    response={'failed':loc,'error':traceback.format_exc(limit=-6)[-1800:]}
    if reviewing and not blind and isinstance(e,AssertionError) and access=={'source','report'}:
        response['rejected_by_assertion']=True
    if blind and isinstance(e,NameError) and e.name=='report':
        response['error']="金额独立复算不提供 report。请从 table 或 docs 重新计算，每个项目调用一次 expect(key, amount)。"
text=out.getvalue()
response['output']=text if len(text)<=9500 else text[:6500]+'\n... omitted; select a smaller range ...\n'+text[-2500:]
print(json.dumps(response,ensure_ascii=False,allow_nan=False))
"""


class _Starved(ValueError):
    """The thread barely ran before the wall timer fired. No output is reusable."""


def _starved(elapsed_cpu, interrupted, received):
    return interrupted and elapsed_cpu < 2 and not received


class _VM:
    def __init__(self):
        import wasmtime as w

        data = Path(os.environ["BONUS_PYTHON_WASI"]).read_bytes()
        if digest(data) != SHA:
            raise ValueError("CPython WASI 发行包与固定版本不符，拒绝运行。")
        cfg = w.Config()
        cfg.consume_fuel = True
        cfg.epoch_interruption = True
        self.engine = w.Engine(cfg)
        self.lib = TemporaryDirectory()
        with ZipFile(io.BytesIO(data)) as archive:
            self.module = w.Module(self.engine, archive.read("python.wasm"))
            prefix = "lib/python3.15/"
            with ZipFile(Path(self.lib.name) / "python315.zip", "w") as std:
                for name in archive.namelist():
                    if name.startswith(prefix) and name.endswith(".py"):
                        std.writestr(name[len(prefix) :], archive.read(name))

    def evaluate(self, payload):
        import wasmtime as w

        if len(payload) > 48 * 1024**2:
            raise ValueError("案卷展开超过 48 MiB。请先缩小本次核算的文件范围。")
        buf = bytearray()
        limit = 12 * 1024**2

        def receive(b):
            if len(buf) <= limit:
                buf.extend(b[: limit + 1 - len(buf)])
            return len(b)

        with TemporaryDirectory() as tmp, w.Store(self.engine) as store, w.Linker(self.engine) as linker:
            source = Path(tmp) / "input.json"
            source.write_bytes(payload)
            store.set_limits(memory_size=512 * 1024**2)
            store.set_fuel(180_000_000_000)
            store.set_epoch_deadline(1)
            wasi = w.WasiConfig()
            wasi.env = [("PYTHONHOME", "/opt"), ("PYTHONUTF8", "1"), ("PYTHONHASHSEED", "0")]
            wasi.argv = ["/opt/python.wasm", "-B", "-S", "-c", _BOOT]
            wasi.preopen_dir(self.lib.name, "/opt/lib", fs_mutable=False)
            wasi.stdin_file = str(source)
            wasi.stdout_custom = receive
            wasi.stderr_custom = lambda b: len(b)
            store.set_wasi(wasi)
            linker.define_wasi()
            alarm = Timer(60, self.engine.increment_epoch)
            started = thread_time()
            alarm.start()
            try:
                linker.instantiate(store, self.module).exports(store)["_start"](store)
            except (w.Trap, w.ExitTrap, w.WasmtimeError) as exc:
                interrupted = isinstance(exc, w.Trap) and exc.trap_code == w.TrapCode.INTERRUPT
                cpu = thread_time() - started
                if _starved(cpu, interrupted, buf):
                    raise _Starved("本机繁忙，等待 60 秒后仍未获得足够的计算时间。") from None
                if interrupted:
                    raise ValueError("隔离 Python 执行超过 60 秒，请检查循环和重复扫描，按组建立索引。") from None
                raise ValueError(
                    "隔离 Python 已中断，请检查退出语句、内存、指令数或循环。" + str(exc)[-160:]
                ) from None
            finally:
                alarm.cancel()
                alarm.join()
        if len(buf) > limit:
            raise ValueError("报表内容超过 12 MiB。请减少重复列。")
        try:
            value = json.loads(buf)
            if not isinstance(value, dict) or not isinstance(value.get("output"), str):
                raise ValueError
            return value
        except (UnicodeError, ValueError):
            raise ValueError("隔离计算没有返回完整结果。请勿直接操作标准流。") from None


def evaluate(**packet):
    global _vm
    with _LOCK:
        if _vm is None:
            _vm = _VM()
        payload = encode(packet)
        try:
            return _vm.evaluate(payload)
        except _Starved:
            # Read-only inputs and no external side effects. Keep the same per-run
            # fuel, memory and wall limits. Never repeat a model request here.
            return _vm.evaluate(payload)


@atexit.register
def _release():
    global _vm
    if _LOCK.acquire(blocking=False):
        try:
            if _vm is not None:
                _vm.module.close()
                _vm.engine.close()
                _vm.lib.cleanup()
                _vm = None
        finally:
            _LOCK.release()
