"""Read-only, zero-provider acceptance check for the monthly commission operator.

python -m tools.verify_monthly_commission --case PATH_TO_OUTPUT
"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from decimal import Decimal, ROUND_HALF_UP, localcontext
import json
from pathlib import Path

from openpyxl import load_workbook

from bonus_agent import case as cs, commission_revision as revision
from bonus_agent.adaptive_audit import deep_receipt
from bonus_agent.adaptive_export import can_reuse_basis_report
from bonus_agent.commission_chain import execution_profile
from bonus_agent.commission_grid import VERSION
from bonus_agent.commission_grid_review import replay_basis, replay_settlement
from bonus_agent.commission_sources import Catalog
from bonus_agent.recovery import fingerprint


def require(test, message):
    if not test:
        raise ValueError(message)


def project_rounding(basis):
    """Bridge the unrounded net to the project pool, before paying anyone."""
    with localcontext() as context:
        context.prec = max(context.prec, 70)
        net = allocated = Decimal(0)
        for key, row in basis['projects'].items():
            raw = row['payable']
            require(abs(row['total']-row['hold']-row['debt']-raw) < Decimal('1e-12'),
                    f'{key} 的提成减两项暂扣后与未舍入金额不符')
            require(abs(row['alloc']-raw-row['round_delta']) < Decimal('1e-12'),
                    f'{key} 的项目舍入差额与分配前后金额不符')
            net += raw
            allocated += row['alloc']
        cent = Decimal('0.01')
        require(allocated.quantize(cent, rounding=ROUND_HALF_UP) == basis['pool'],
                '项目分配合计与可分配总额不一致')
        before = net.quantize(cent, rounding=ROUND_HALF_UP)
        return before, basis['pool']-before


def check_book(path, basis, settlement):
    """Cross-check the actual published cells and the role ledger, not just totals."""
    wb = load_workbook(path, data_only=True, read_only=True)
    try:
        fields = {'提成总额':'total', '呆滞+逾期暂扣':'hold', '应发提成总额':'payable',
                  '欠款不发放':'debt', '分配提成金额':'alloc', '项目舍入差额':'round_delta'}
        seen = set()
        rows = iter(wb['提成奖核算底稿'].values)
        header = next(rows)
        for row in rows:
            key = row[0]
            require(key in basis['projects'] and key not in seen, f'Excel 多出项目或重复行 {key}')
            seen.add(key)
            for label, field in fields.items():
                cell = row[header.index(label)]
                expected = basis['projects'][key][field]
                # Excel stores floating point numbers, including pre-rounding fields.
                # The workbook's 应发 is after risk deductions and before debt.
                # The engine's payable is net of both, before project rounding.
                require(type(cell) in (float, int), f'{key} 的{label}缺少数值')
                actual=Decimal(str(cell))
                if field=='payable':
                    actual-=Decimal(str(row[header.index('欠款不发放')]))
                require(abs(actual-expected)<Decimal('0.0000001'),
                        f'{key} 的{label}与原件重算结果不同')
        require(len(seen)==len(basis['projects']), 'Excel 缺少项目')
        rows = list(wb['核算汇总'].values)
        def check_delta(label, expected):
            values = [r[1] for r in rows if r[0] == label]
            require(len(values)==1 and type(values[0]) in (float,int)
                    and abs(Decimal(str(values[0]))-expected) < Decimal('1e-7'),
                    f'Excel 汇总的{label}缺失、重复或与逐项计算不符')

        check_delta('项目舍入原值差额', sum((p['round_delta'] for p in basis['projects'].values()), Decimal(0)))
        for label, value in basis['totals'].items():
            require([Decimal(str(r[1])) for r in rows[1:5] if r[0]==label]==[value],
                    f'Excel 总额中的{label}与分项不符')
        if settlement:
            check_delta('舍入尾差（不转加个人）', settlement['residual'])
            expected = Counter((p['name'],p['amount'],p['destination']) for p in settlement['people'])
            actual = Counter((r[0],Decimal(str(r[1])),{'实名人员':'person','待分配':'pending'}[r[2]])
                             for r in rows[8:] if r[2] in ('实名人员','待分配'))
            require(actual==expected, 'Excel 人员或待分配明细有缺少、重复、去向错误或金额差异')
            roles=defaultdict(Decimal)
            for r in settlement['rows']:
                roles[r['project']]+=r['raw']
            for key,p in basis['projects'].items():
                require(roles[key]==p['alloc'],f'{key} 的各角色金额之和不等于项目可分配金额')
            require(sum(p['amount'] for p in settlement['people'])+settlement['residual']==basis['pool'],
                    '人员、待分配与舍入尾差没有对平')
        return len(seen)*len(fields)
    finally:
        wb.close()


def verify(out):
    case=cs.load_case(out)
    require(case and case.get('rounds'), '该目录没有有效案卷')
    state=revision.state_of(case) or {}
    saved=state.get('adaptive_basis_contract') or {}
    require(saved.get('native')==VERSION,'仅支持已绑定按月销售提成的案卷')
    status=state.get('status')
    final=status=='OK'
    require(final or status=='AWAITING_TOTAL_CONFIRMATION','请先完成总额复核或最终报表')
    revision.validate_current(out,case,final=final)
    require(state['profile']==execution_profile(state['mode']), '执行代码版本变化，请用原版本核验或重新计算')
    names=['project_policy','coefficient_policy','hold_policy','basis_review']
    if final:
        names.extend(['roster','settlement_review'])
    for n in names:
        require(deep_receipt(state['receipts'].get(n)),f'{n} 缺少实际独立复核回执')
    last=case['rounds'][-1]
    paths=[Path(x['path']) for x in last['source_inputs']]
    require(cs.fingerprint(paths)==state['files'],'原件已经改变')
    catalog=Catalog.for_saved_contract(paths,state)
    from bonus_agent.adaptive_rules import attach_authorized_rules, attach_image_authority
    from bonus_agent.adaptive_questions import attach_question_authority
    from bonus_agent.adaptive_images import attach_reviewed_images
    attach_authorized_rules(catalog,state.get('active_rules',[]))
    attach_image_authority(catalog,state.get('questions',[]),state.get('question_scope'))
    attach_question_authority(catalog,state.get('questions',[]),state.get('question_scope'))
    attach_reviewed_images(catalog,state)
    if final:
        _,basis,settlement,_=replay_settlement(catalog,saved,state['adaptive_roster_contract'],state['period'],
                                               overrides=revision.recipient_overrides(revision.load(out),state['period']))
        details=out/'commission_details.json'
        require(last['outputs']['details'][1]==cs.sha256(details),'正式计算明细文件已改变')
        payload=json.loads(details.read_text('utf8'))
        require(fingerprint(settlement)==fingerprint(payload['settlement']) and fingerprint(basis)==fingerprint(payload['basis']),
                '正式明细与原件重算结果不同')
        path=out/'result.xlsx'
        require(last['outputs']['excel'][1]==cs.sha256(path),'正式报表已改变')
    else:
        _,basis,*_=replay_basis(catalog,saved,state['period'])
        settlement=None
        path=out/'总额预核算.xlsx'
        require(can_reuse_basis_report(path,state), '预核算文件与复核版本不同')
    require(fingerprint(basis)==state['basis_digest'], '本次复算没有复现整份项目金额证据')
    before, delta = project_rounding(basis)
    fields=check_book(path,basis,settlement)
    require(cs.fingerprint(paths)==state['files'],'复算期间原件发生变化')
    return {'核验':'通过','阶段':'正式报表' if final else '总额待确认','期间':state['period'],
            '项目数':len(basis['projects']),'项目金额核对项数':fields,'金额':basis['totals'],
            '扣减后原值合计到分':before,'逐项目舍入对可分配的影响':delta,
            '人员汇总舍入尾差（未转加个人）':settlement['residual'] if settlement else None,
            '人员及待分配项':len(settlement['people']) if settlement else None,
            '角色明细数':len(settlement['rows']) if settlement else None,'模型调用':0}


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--case',required=True,type=Path)
    args=parser.parse_args()
    try:
        result=verify(args.case)
    except (ValueError,KeyError,IndexError,TypeError,OSError,cs.ConfirmError) as exc:
        parser.exit(1,'核验未通过，请检查案卷和材料版本。'+str(exc)+'\n')
    print(json.dumps(result,ensure_ascii=False,default=str,indent=2))


if __name__=='__main__':
    main()
