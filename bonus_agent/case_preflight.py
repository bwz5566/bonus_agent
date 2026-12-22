"""Local, source-backed checks of a user's calculation settings.

Only explicit declarations of the requested accounting period count here.
The months present in a ledger, a file name, or a rule's validity window
are not evidence that the user selected the wrong calculation period.
"""
from __future__ import annotations

import hashlib
from functools import lru_cache
import logging
from pathlib import Path
import re

from bonus_core.data.period import Period, parse_declared_period
from bonus_agent.recovery import fingerprint
from bonus_agent.commission_sources import ChainError
from bonus_agent.parsing.docs import parse_any


def _line_declarations(text):
    for part in re.split(r'[。；;，,\n]', text):
        # Do not confuse examples, prior accounting windows or conditional
        # instructions with a declaration of this job's intended period.
        if re.search(r'示例|例如|举例|上期|旧版|原核算期间|假设|如果|若|不得|不按', part):
            continue
        if m := re.search(r'(?:核算|计算|结算)期间\s*(?:为|是|[:：])\s*(.+?)\s*$', part):
            if period := parse_declared_period(m[1]):
                yield period.label, part.strip().strip('-* ')


class PeriodMaterialChanged(ChainError):
    """Do not cache declarations under the fingerprint of a different file."""
    def __init__(self, message):
        super().__init__(message, owner="scope_mapping", finance=True)


@lru_cache(maxsize=128)
def _declared_periods(path: Path, digest: str):
    """Cache only successful scans and only under a verified content identity."""
    from bonus_agent.case import sha256
    result = []
    if path.suffix.lower() in ('.xlsx', '.xlsm'):
        # Only explicit metadata in the header area, never date data rows.
        from bonus_agent.source_workbook import open_bounded_workbook
        wb, _ = open_bounded_workbook(path)
        try:
            for sheet in wb:
                for row in sheet.iter_rows(min_row=1, max_row=8, max_col=40):
                    for i, cell in enumerate(row):
                        if cell.data_type == 'f' or not isinstance(cell.value, str):
                            continue
                        label = cell.value.strip()
                        where, original = f'{sheet.title}!{cell.coordinate}', None
                        if label in ('核算期间', '计算期间', '结算期间') and i + 1 < len(row):
                            other = row[i + 1]
                            if other.data_type != 'f' and other.value not in (None, ''):
                                where += ':' + other.coordinate
                                original = f'{cell.value} | {other.value}'
                                label += '：' + str(other.value)
                        for period, quote in _line_declarations(label):
                            result.append({'file': path.name, 'where': where, 'period': period, 'quote': original or quote})
        finally:
            wb.close()
    elif path.suffix.lower() in ('.md', '.txt', '.docx', '.pptx', '.pdf'):
        doc = parse_any(path)
        for index, block in enumerate(doc.blocks, 1):
            if block.kind not in ('text', 'table'):
                continue
            lines = block.text.splitlines() if block.kind == 'text' else [': '.join(str(c or '') for c in row).rstrip(': ') for row in (block.cells or [])]
            for line, content in enumerate(lines, 1):
                if path.suffix.lower() in ('.md', '.txt'):
                    where = f'第{line}行'
                elif block.page:
                    where = f'第{block.page}页，第{line}行'
                else:
                    where = f'内容第{index}段，第{line}行'
                for period, quote in _line_declarations(content):
                    result.append({'file': path.name, 'where': where, 'period': period, 'quote': quote})
    if sha256(path) != digest:
        raise PeriodMaterialChanged(f'《{path.name}》在核对期间时被替换，请等文件保存完成后再继续。')
    return tuple(result)


def _read_periods(path):
    from bonus_agent.case import sha256
    for attempt in range(2):
        digest = None
        try:
            digest = sha256(path)
            # Return fresh evidence. A caller may edit the displayed report.
            return digest, [dict(item) for item in _declared_periods(path, digest)]
        except PeriodMaterialChanged:
            if attempt:
                raise
        except Exception as exc:
            # Best-effort discovery cannot infer a period from an unreadable
            # file. Leave the normal reader to report the material error.
            logging.getLogger(__name__).warning('期间设置预检未能读取 %s: %s', path.name, type(exc).__name__)
            return digest, []


def material_digest(materials: Path) -> str:
    hashes = {}
    for path in sorted(materials.rglob('*')):
        if path.is_file():
            h = hashlib.sha256()
            with path.open('rb') as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b''):
                    h.update(chunk)
            hashes[path.relative_to(materials).as_posix()] = h.hexdigest()
    return fingerprint(hashes)


def check_period_files(files, meta: dict, *, require_period=False, hashes=None) -> dict | None:
    """Return an evidence-bound settings warning, not a financial conclusion."""
    if meta.get('mode') == 'compute':
        return None
    selected = Period.parse(meta.get('period'))
    sources = []
    observed = {}
    files=sorted((Path(p) for p in files),key=lambda p:(p.name,str(p)))
    for path in files:
        if not path.is_file():
            if hashes is not None:
                raise PeriodMaterialChanged(f'《{path.name}》已不在原位置，请检查本批上传材料。')
            continue
        digest, evidence = _read_periods(path)
        if digest is not None:
            observed[path.name] = digest
        if hashes is not None and (not digest or hashes.get(path.name) != digest):
            raise PeriodMaterialChanged(f'《{path.name}》无法读取或与本轮原件记录不一致，请重新核对本批材料。')
        sources.extend(evidence)
    if not sources and (selected or not require_period):
        return None
    declared = sorted({s['period'] for s in sources})
    if selected and declared == [selected.label]:
        return None
    if hashes is None:
        from bonus_agent.case import fingerprint as file_fingerprint
        hashes=file_fingerprint([p for p in files if p.is_file()])
        for name, digest in observed.items():
            if hashes.get(name) != digest:
                raise PeriodMaterialChanged(f'《{name}》在核对期间时发生变化。请等文件保存完成后刷新，重新核对本批材料。')
    report = {'selected': selected.label if selected else '', 'declared': declared, 'sources': sources,
              'memory': bool(meta.get('scenario') and meta.get('memory', True)), 'materials_digest': fingerprint(hashes)}
    report['signature'] = fingerprint(report)
    return report


def check_period_settings(materials: Path, meta: dict, *, require_period=False) -> dict | None:
    return check_period_files((p for p in materials.rglob('*') if p.is_file()),meta,require_period=require_period)


def settings_explanation(report: dict) -> str:
    actual = report['selected'] or '未填写'
    intended = '、'.join(report['declared'])
    lines = [('发现操作设置问题：尚未填写核算期间。' if not report['selected'] else
              '发现可能的操作设置问题：案卷的核算期间与材料明确写出的期间不一致。'),
             f'你当前选择的是：{actual}。',
             f'材料写明的是：{intended}。' if intended else '材料中未找到明确的本次核算期间。']
    lines += [f'《{s["file"]}》{s["where"]}：{s["quote"]}' for s in report['sources']]
    if len(report['declared']) > 1:
        lines.append('几份材料写出的本次核算期间也不相同，需要明确这次到底算哪一段时间。')
    elif report['selected']:
        lines.append(f'照当前设置，本次奖金核算范围是 {actual}，不是材料写的 {intended}。如果只打算算所选期间，多月明细可以继续作为历史计算依据；如果要算整段期间，就是本次期间选错了。')
    else:
        lines.append('本次到底算哪一段时间尚未在案卷里设置。')
    lines.append('这需要确认的是核算范围，不是更改奖金公式。系统不会替你决定期间。')
    if report['memory']:
        lines.append('本案已开启场景记忆。若本次是全新独立自测，这与关闭记忆的测试条件不同；开启本身不是错误，也不代表已经引用某条历史规则。')
    return '\n'.join(lines)


def possible_reference_outputs(files):
    """High-confidence misplaced acceptance answer candidates, checked locally.

    A file name alone is not enough: require actual output-like sheet names or
    physical header cells. Ordinary historical payment/offset inputs remain
    available. The program never sends a probable acceptance answer for the
    model to reverse-engineer.
    """
    from bonus_agent.material_roles import reference_file_report
    return [report for path in files if (report:=reference_file_report(path))]
