"""Real, isolated model comparison using fictional data and a deterministic checker.

This is a focused tool/repair capability test, not a full financial acceptance.
Credentials are read from environment variables; no business files are loaded.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import json
import time
from dataclasses import asdict
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path

from bonus_agent.llm import DEFAULT_CONFIG, LLM, parse_json
from bonus_agent.recovery import RunBudget


MODELS = ('gpt-6.1-terra', 'gpt-6.2-sol', 'gemini-4-hydrogen')
POLICY = '''虚构测试制度：订单号关联回款，履行期为2026-09，以已审批回款净额（负数退款也参与）计奖。
每笔基数=max(0,min(合同额,当月已审批净回款))。费率表的单位固定为百分数，裸数2=2%。
订单提成四舍五入到分。按员工编号汇总，同名不同编号不可合并；人员汇总按订单已舍入金额相加。
订单号和员工编号必须保留前导零；没有符合条件的回款时金额为零。'''
ORDERS = [dict(order='001', employee='A01', name='甲', contract='1000', rate='2'),
          dict(order='002', employee='A02', name='甲', contract='600', rate='3'),
          dict(order='003', employee='A01', name='甲', contract='250', rate='2'),
          dict(order='004', employee='A03', name='乙', contract='90', rate='5')]
RECEIPTS = [dict(order='001', month='2026-09', approved=True, amount='900'),
            dict(order='001', month='2026-09', approved=True, amount='-100'),
            dict(order='001', month='2026-09', approved=False, amount='500'),
            dict(order='002', month='2026-09', approved=True, amount='800'),
            dict(order='003', month='2026-08', approved=True, amount='250')]


def tool(name, description, fields):
    return {'type':'function','function':{'name':name,'description':description,
        'parameters':{'type':'object','properties':fields,'required':list(fields)}}}


TOOLS = [tool('read_source', '读取真实虚构制度、订单或回款原件。',
              {'source':{'type':'string','enum':['policy','orders','receipts']}}),
         tool('validate_contract','提交候选订单金额和人员金额，逐键返回未通过原因。',
              {'orders':{'type':'object','additionalProperties':{'type':'string'}},
               'people':{'type':'object','additionalProperties':{'type':'string'}}}),
         tool('finish','仅当最新候选通过检查时结束。', {})]


def expected():
    orders, people = {}, {}
    for order in ORDERS:
        key = order['order']
        net = sum((Decimal(r['amount']) for r in RECEIPTS if r['order']==key and
                   r['month']=='2026-09' and r['approved']), Decimal(0))
        amount = (max(Decimal(0), min(Decimal(order['contract']), net)) * Decimal(order['rate']) / 100).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)
        orders[key] = amount
        emp = order['employee']
        people[emp] = people.get(emp, Decimal(0)) + amount
    return {'orders': orders, 'people': people}


def validate(candidate):
    errors = []
    for kind, target in expected().items():
        values = candidate.get(kind, {})
        if not isinstance(values, dict):
            errors.append(f'{kind} 须为对象'); continue
        if set(values) != set(target):
            errors.append(f'{kind} 键范围不符，缺少 {sorted(set(target)-set(values))}，多出 {sorted(set(values)-set(target))}')
        for key in set(values) & set(target):
            try: ok = Decimal(str(values[key])) == target[key]
            except Exception: ok = False
            if not ok:
                errors.append(f'{kind} {key} 金额 {values[key]} 未通过。请核对适用期、审批状态、退款、封顶、百分数单位与人员编号。')
    return errors


def compare(name, out):
    started = time.monotonic(); events=[]; status='NOT_FINISHED'; candidate=None; error=None
    # Load only built-in configuration; do not merge local business credentials
    # or endpoint overrides. Temporary keys must be provided in the environment.
    import yaml
    cfg = yaml.safe_load(DEFAULT_CONFIG.read_text(encoding='utf-8'))
    llm = LLM.from_config(name, cfg)
    budget = RunBudget(0, 100_000, 600).bind(llm)
    initial = {'orders':{'001':'2600.00','002':'24.00','003':'5.00'},'people':{'甲':'2629.00'}}
    messages = [{'role':'system','content':'你正在独立修复一份虚构奖金计算。只依据 read_source 返回的原件。不要猜答案。使用 validate_contract 检查，逐步更正，检查成功后调用 finish。'},
                {'role':'user','content':'已有错误草稿：'+json.dumps(initial,ensure_ascii=False)+'\n程序反馈：'+json.dumps(validate(initial),ensure_ascii=False)+'\n请独立读原件并修复，不需要询问用户。'}]
    passed=False
    try:
        # The real provider's JSON protocol is used by the production compiler.
        probe=llm.chat_json([{'role':'user','content':'返回 JSON 对象 {"ready": true}，只返回这个对象。'}],max_tokens=1024)
        if probe != {'ready':True}:raise ValueError('JSON protocol returned unexpected value')
        events.append({'type':'json_protocol','ok':True})
        for turn in range(12):
            reply=llm.chat_tools(messages,TOOLS,max_tokens=4096,think=turn>=4)
            calls=reply['tool_calls']
            messages.append(reply.get('signed_message') or {'role':'assistant','content':reply['content'],
                'tool_calls':[{'id':c['id'],'type':'function','function':{'name':c['name'],'arguments':c['arguments']}} for c in calls]})
            if not calls:
                messages.append({'role':'user','content':'请调用工具完成检查，成功后调用 finish。'});continue
            for call in calls:
                args=parse_json(call['arguments']);action=call['name']
                if action=='read_source':
                    result={'policy':POLICY,'orders':ORDERS,'receipts':RECEIPTS}[args['source']]
                elif action=='validate_contract':
                    candidate=args;errors=validate(args);passed=not errors
                    result={'pass':passed,'errors':errors}
                elif action=='finish':
                    result={'pass':passed,'message':'通过' if passed else '仍有错误，继续验证'}
                    if passed:status='PASS'
                else:result={'error':'unknown tool'}
                events.append({'turn':turn+1,'tool':action,'args':args,'result':result})
                messages.append({'role':'tool','tool_call_id':call['id'],'name':action,
                                 'content':json.dumps(result,ensure_ascii=False)})
            if status=='PASS':break
    except Exception as exc:
        status='ERROR';error=str(exc)
    result={'model':name,'status':status,'error':error,'seconds':round(time.monotonic()-started,2),
            'usage':asdict(llm.usage),'budget':budget.snapshot(),'events':events,'candidate':candidate,
            'last_call':llm.last_call}
    (out/(name+'.json')).write_text(json.dumps(result,ensure_ascii=False,indent=2,default=str),encoding='utf-8')
    print(json.dumps({k:result[k] for k in ('model','status','error','seconds','usage')},ensure_ascii=False),flush=True)
    return result


def main():
    p=argparse.ArgumentParser();p.add_argument('--out',type=Path,required=True)
    p.add_argument('--models',nargs='+',choices=MODELS,default=MODELS);a=p.parse_args()
    a.out.mkdir(parents=True,exist_ok=False)
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(a.models)) as executor:
        list(executor.map(lambda name:compare(name,a.out),a.models))


if __name__=='__main__':main()
