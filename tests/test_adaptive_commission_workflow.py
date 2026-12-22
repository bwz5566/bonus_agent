"""Formal-entry, two-stage acceptance for a genuinely different business shape.

The simulated models provide only source bindings and rule contracts. The
same production runner, approval checks, compiler and workbook writer are
used as in a real run. No reference amounts are included in model input.
"""
from copy import deepcopy
from decimal import Decimal as D
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from openpyxl import Workbook,load_workbook

from bonus_agent.agent import run_agent
from bonus_agent import case as cs,commission_revision as rv
from bonus_agent.llm import FakeLLM
from bonus_agent.commission_chain import ADAPTIVE_MODE,SCHEME
from bonus_agent.recovery import fingerprint
from test_adaptive_program import fixture,op,ref,fld,key,param,query


def _write_sources(directory):
    directory.mkdir()
    c,ds,params,plan,roster=fixture()
    paths=[]
    for sid,s in c.sheets.items():
        path=directory/s.file;paths.append(path)
        if path.suffix=='.csv':
            import csv
            with path.open('w',newline='',encoding='utf8') as f:csv.writer(f).writerows(s.rows)
        else:
            wb=Workbook();ws=wb.active;ws.title=s.name
            for row in s.rows:ws.append(row)
            wb.save(path);wb.close()
    policy=directory/'entirely_new_rules.md'
    policy.write_text('\n'.join([
        '项目由办事处与合同编号组成，仅本核算期交易参与。',
        '回款及时率按合同关联，实际回款数据每合同唯一。',
        '净销售额等于本期交易的净收入求和；提成费率取制度费率表。',
        '回款及时率系数取该合同实际回款比例。',
        '奖金总额=净销售额×提成率×回款及时率系数',
        '履约暂扣=奖金总额×暂扣率',
        '正常可分配=奖金总额-履约暂扣',
        '项目分配金额=ROUND(正常可分配,2)',
        '合作伙伴角色占60%，售后服务角色占40%。人员名单按合同和角色、员工编号精确匹配。',
        '未指定实名的份额保留待分配；员工按编号汇总后四舍五入2位。',
        '输出项目核算底稿和实名人员及待分配汇总。',
    ]),encoding='utf8');paths.append(policy)
    return paths


class Contracts:
    def __init__(self):
        _,self.ds,self.params,self.plan,self.roster=fixture();self.rules={};self.units={};self.bad_gross=True;self.corrections=0;self.gross_multiplier=None

    def handle_units(self,data):
        decisions={}
        for uid,source in data['units'].items():
            txt=source['text'];self.units[uid]=source
            # Real original contents, not known expected money. A model in
            # production does this interpretation for the supplied clauses.
            settings=[]
            if txt.startswith('项目由'):settings=[('scope','scope_mapping','policy',txt)]
            elif txt.startswith('回款及时率按'):settings=[('ref','reference_mapping','policy',txt)]
            elif txt.startswith('净销售额等于'):settings=[('sales','project_policy','policy',txt)]
            elif txt.startswith('回款及时率系数取'):settings=[('coeff','coefficient_policy','policy',txt)]
            elif txt.startswith('奖金总额='):
                settings=[('gross','hold_policy','formula',txt)]
                self.gross_multiplier='0.5' if txt.endswith('×0.5') else None
            elif txt.startswith('履约暂扣='):settings=[('hold','hold_policy','formula',txt)]
            elif txt.startswith('正常可分配='):settings=[('net','hold_policy','formula',txt)]
            elif txt.startswith('项目分配金额='):settings=[('pay','hold_policy','formula',txt)]
            elif txt.startswith('合作伙伴角色'):settings=[('roles','roster','policy',txt)]
            elif txt.startswith('未指定实名'):settings=[('round','roster','policy',txt)]
            elif txt.startswith('输出项目'):settings=[('output','export','output',txt)]
            elif 'Service' in txt and '10%' in txt and '20%' in txt:settings=[('rate','project_policy','table','10%'),('reserve','hold_policy','table','20%')]
            clauses=[]
            for i,(name,phase,kind,quote) in enumerate(settings,1):
                self.rules[name]=(f'{uid}:{i}',uid,quote);clauses.append({'quote':quote,'meaning':name,'phase':phase,'kind':kind})
            decisions[uid]={'disposition':('output' if settings and settings[0][2]=='output' else 'operative' if settings else 'context'),
                            'reason':'实际制度条款' if settings else '字段标题','clauses':clauses}
        return {'units':decisions}

    def rid(self,name):return self.rules[name][0]
    def _fragment(self,metrics,params=None,formulas=None):
        return {'metrics':metrics,'parameters':params or {},'schedules':{},'checks':[],'formula_bindings':formulas or {}}

    def reply(self,msg):
        payload=json.loads(msg[-1]['content']);node=payload['current_node'];data=payload['input']
        if node=='adaptive/source_inventory':
            return {'sheets':{s['id']:{'kind':'rule' if s['file']=='rate.xlsx' else 'data','reason':'费率原表' if s['file']=='rate.xlsx' else '业务数据','rule_ranges':[]} for s in data['sheets']},'unreadable':{}}
        if node.startswith('adaptive/rules/'):return self.handle_units(data)
        if node=='scope_mapping':
            d=deepcopy(self.ds['orders']);d['rules']=[self.rid('scope')];p=deepcopy(self.plan['population']);p['rules']=[self.rid('scope')]
            return {'datasets':{'orders':d},'population':p}
        if node=='reference_mapping':
            d=deepcopy(self.ds['collection']);d['rules']=[self.rid('ref')];d['grain']['rules']=[self.rid('ref')]
            return {'datasets':{'collection':d},'checks':[]}
        if node=='adaptive/project_policy/outline':return {'groups':[{'id':'base','purpose':'销售基数和费率','rules':[self.rid('sales'),self.rid('rate')],'metrics':{'sales_net':'净销售额'}}]}
        if node=='adaptive/project_policy/group/base':
            m=deepcopy(self.plan['metrics']['sales_net']);m['rules']=[self.rid('sales')]
            p=deepcopy(self.params['commission']);p['rules']=[self.rid('rate')]
            return self._fragment({'sales_net':m},{'commission':p})
        if node=='adaptive/coefficient_policy/outline':return {'groups':[{'id':'collection','purpose':'新增回款指标','rules':[self.rid('coeff')],'metrics':{'collect_factor':'回款系数'}}]}
        if node=='adaptive/coefficient_policy/group/collection':
            m=deepcopy(self.plan['metrics']['collect_factor']);m['rules']=[self.rid('coeff')];return self._fragment({'collect_factor':m})
        if node=='adaptive/hold_policy/outline':return {'groups':[{'id':'amounts','purpose':'资金去向','rules':[self.rid(x) for x in ('gross','hold','net','pay','reserve')],
            'metrics':{k:self.plan['metrics'][k]['label'] for k in ('gross','reserve','net','pay')}}]}
        if node=='adaptive/hold_policy/group/amounts':
            m={k:deepcopy(self.plan['metrics'][k]) for k in ('gross','reserve','net','pay')}
            for k,r in [('gross','gross'),('reserve','hold'),('net','net'),('pay','pay')]:m[k]['rules']=[self.rid(r)]
            p=deepcopy(self.params['reserve']);p['rules']=[self.rid('reserve')]
            formulas={self.rid('gross'):{'target':'gross','symbols':{'净销售额':ref('sales_net'),'提成率':param('commission'),'回款及时率系数':ref('collect_factor')}},
                self.rid('hold'):{'target':'reserve','symbols':{'奖金总额':ref('gross'),'暂扣率':param('reserve')}},
                self.rid('net'):{'target':'net','symbols':{'奖金总额':ref('gross'),'履约暂扣':ref('reserve')}},
                self.rid('pay'):{'target':'pay','symbols':{'正常可分配':ref('net')}}}
            if self.bad_gross:
                m['gross']['expr']=op('mul',ref('sales_net'),param('commission'))  # deliberate material-coverage counterexample
            elif self.gross_multiplier:m['gross']['expr']=op('mul',ref('sales_net'),param('commission'),ref('collect_factor'),{'num':self.gross_multiplier})
            return self._fragment(m,{'reserve':p},formulas)
        if node=='adaptive/hold_policy/funding':
            f=deepcopy(self.plan['funding']);f['rules']=[self.rid(x) for x in ('gross','hold','net','pay')];return f
        if node=='adaptive/roster/mapping':
            d=deepcopy(self.ds['staff']);d['rules']=[self.rid('roles')];return {'datasets':{'staff':d}}
        if node=='roster':
            r=deepcopy(self.roster);rule,uid,quote=self.rules['roles']
            params={}
            for role,value in [('partner','60%'),('service','40%')]:
                params[role+'_rate']={'source':{'block':uid,'quote':quote,'value':value},'kind':'ratio','unit':'raw','rules':[rule]}
                r['roles'][role]['rate']=param(role+'_rate');r['roles'][role]['rules']=[rule];r['roles'][role]['recipients']['rules']=[self.rid('round')]
            r['rounding']['rules']=[self.rid('round')];r['rules']=[rule,self.rid('round')];r.update(parameters=params,schedules={},formula_bindings={});return r
        if node=='adaptive/export/layout':
            return {'columns':[{'label':'合同号','source':key('agreement'),'rules':[self.rid('output')]}],
                    'sections':{'summary':{'rules':[self.rid('output')]},'project':{'rules':[self.rid('output')]}},'rules':[],'formula_bindings':{},'groups':[]}
        raise AssertionError(f'Unexpected primary request {node}')

    def primary(self,msg):return json.dumps(self.reply(msg),ensure_ascii=False)
    def reviewer(self,msg):
        payload=json.loads(msg[-1]['content']);node=payload['current_node']
        if node=='adaptive/roster/mapping' and payload.get('candidate_validation',{}).get('status')=='PASS':
            evidence=payload['input']['program_verified_candidate_evidence']
            full=deepcopy(payload['candidate'])
            if projection:=payload.get('program_owned_candidate_fields'):
                assert fingerprint(full)==projection['editable_candidate_digest']
                for field in projection['fields']:
                    if field.get('mode')=='required_prefix':continue
                    parent=full
                    for part in field['path'][:-1]:parent=parent[part]
                    assert field['path'][-1] not in parent
                    parent[field['path'][-1]]=deepcopy(field['value'])
                assert fingerprint(full)==projection['full_candidate_digest']
            assert evidence['candidate_digest']==fingerprint(full)
            assert evidence['complete_actual_material_disposition']['complete_material_disposition']
            assert evidence['independent_review_still_required']
        if node.startswith('adaptive/source_obligation_audit/'):
            # Source-first reviewer receives actual source units, but not the
            # primary candidate. The fixture has its own source interpretation.
            assert 'candidate' not in payload
            return json.dumps(self.handle_units(payload['input']),ensure_ascii=False)
        if node=='adaptive/hold_policy/group/amounts' and 'specific_counterexample' in payload and self.bad_gross:
            assert '计算树不同' in payload['specific_counterexample']
            self.bad_gross=False;self.corrections+=1
            return json.dumps({'status':'REVISE','reason':'原文回款因子没有参与公式','replacement':self.reply(msg)},ensure_ascii=False)
        revision=payload['input'].get('financial_revision',{})
        reply={'status':'PASS','reason':'fixture independent contract review'}
        if node in ('basis_review','settlement_review') and revision.get('requests'):
            sources=revision['source_evidence'];sid=next((k for k in sources if k.startswith('Rrev_')),next(iter(sources)))
            must=revision.get('required_evidence_ids',{})
            reply['feedback_findings']=[{'id':r['id'],'identified':r['description'],'checked':'实际来源及逐项计算','disposition':'corrected','conclusion':'按明确的新规则或名单处理，原始记录保留','evidence':[{'id':group[0]} for group in must.get(r['id'],[[sid]])]} for r in revision['requests']]
        return json.dumps(reply,ensure_ascii=False)


def test_adaptive_model_step_allowance_preserves_receipts_and_does_not_retry_budget(tmp_path):
    from bonus_agent.failure import retryable
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=Contracts();c.bad_gross=False
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    first=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=2)
    assert first.status=='FAILED' and first.error.startswith('达到最大步数 2'),first.error
    assert retryable(first.error) and '三次局部候选校验' not in first.error
    case=cs.load_case(out);state=rv.state_of(case);usage=case['rounds'][-1]['usage']
    assert usage['model_request_progress']=={'used':2,'limit':2}
    assert usage['steps']>usage['model_request_progress']['used']
    assert first.failure_context['failure_code']=='step_budget'
    receipt=state['receipts']['adaptive/source_inventory'];assert receipt['status']=='PASS'
    second=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    assert rv.state_of(cs.load_case(out))['receipts']['adaptive/source_inventory']==receipt


def test_adaptive_formal_entry_full_cold_run_with_local_repair(tmp_path):
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=Contracts()
    primary=FakeLLM(c.primary,name='fixture-flash');checker=FakeLLM(c.reviewer,name='fixture-pro');primary.checker_llm=checker
    scenario=SimpleNamespace(execution='sales_commission_v1',files=[],rule_store=None)  # existing local scenario migrates fresh cases
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    case=cs.load_case(out);state=rv.state_of(case);assert state['mode']==ADAPTIVE_MODE
    workflow=json.loads((out/'workflow.json').read_text(encoding='utf8'))
    assert workflow['mode']==ADAPTIVE_MODE and all('四键' not in n['name'] for n in workflow['nodes'])
    assert c.corrections==1 and D(state['basis_view']['pool'])==D('108.8')
    assert not (out/'result.xlsx').exists()
    token=rv.receipt_token(state);pretotal=out/'总额预核算.xlsx';original=pretotal.read_bytes();original_hash=cs.sha256(pretotal)
    from bonus_agent.adaptive_export import can_reuse_basis_report
    assert can_reuse_basis_report(pretotal,state)
    for field,value in [('profile','other executable'),('identity','other case'),('basis_digest','other amounts'),('basis_revision','new decision epoch')]:
        changed=deepcopy(state);changed[field]=value
        assert not can_reuse_basis_report(pretotal,changed)
    # A displayed workpaper changed after independent verification must not
    # be approved just because its old financial fingerprint still matches.
    import pytest
    pretotal.write_bytes(original+b'tampered report')
    assert not can_reuse_basis_report(pretotal,state)
    with pytest.raises(cs.ConfirmError,match='预核算Excel'):
        cs.confirm_totals(out,SCHEME,token,'测试财务（虚构用例）')
    pretotal.write_bytes(original)
    cs.confirm_totals(out,SCHEME,token,'测试财务（虚构用例）')
    from bonus_agent.commission_chain import retained_complete_basis,replay_retained_basis
    retained=retained_complete_basis(state,primary.checker_llm.name)
    assert retained is not None
    changed=deepcopy(state);changed['questions'].append({'id':'new-answer','answer':'新的业务决定','withdrawn':False})
    assert replay_retained_basis(None,changed,retained,'2027-01',primary.checker_llm.name,None) is None
    edited=deepcopy(state);edited['adaptive_basis_contract']['parts']['hold_policy']['metrics']['gross']['label']='被改动的结果'
    assert retained_complete_basis(edited,primary.checker_llm.name) is None
    calls=len(primary.calls)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='OK',ar.error
    events=rv.state_of(cs.load_case(out))['events']
    assert any(e['node']=='adaptive/complete_basis_replay' and e['status']=='PASS' for e in events)
    assert any(e['node']=='basis_workbook/reuse' and e['status']=='PASS' for e in events)
    assert cs.sha256(pretotal)==original_hash
    assert len(primary.calls)-calls==3  # roster mapping, roster, report layout; basis contracts reused
    result=json.loads((out/'commission_details.json').read_text(encoding='utf8'))
    people={(x['destination'],x['id']):D(x['amount']) for x in result['settlement']['people']}
    assert people=={('person','A001'):D('65.28'),('person','B001'):D('30.72'),('pending','售后服务待分配'):D('12.80')}
    assert D(result['settlement']['residual'])==0
    cs._checked_round(out)
    wb=load_workbook(out/'result.xlsx',data_only=False,read_only=True)
    try:
        labels=[x.value for x in next(wb['提成奖核算底稿'].iter_rows())];assert '合同号' in labels and '合作伙伴金额' in labels and '售后服务金额' in labels
        assert labels[-1]=='各角色金额合计核对（差额）'
        assert wb['角色分配']['H2'].data_type=='f'
    finally:wb.close()


def test_rebind_three_real_data_columns_only_before_review(tmp_path):
    # Change only physical representations. The simulated author keeps the
    # old bindings, including one field spanning a CSV in yuan and XLSX in 万元.
    paths = _write_sources(tmp_path / "materials")
    for filename, cells in {
        "different.xlsx": {"A2":"净收入（万元）", "A3":.02, "A4":.0999},
        "quality.xlsx": {"B1":"回款及时率（%）", "B2":80, "B3":"50%"},
        "people.xlsx": {"E1":"个人比例（‰）", "E2":1000, "E3":100, "E4":"=10/10"},
    }.items():
        path = next(p for p in paths if p.name == filename)
        book = load_workbook(path)
        for cell, value in cells.items():
            book.active[cell] = value
        if filename == "people.xlsx":
            book.active["E3"].number_format = '0"%"'
            book.active["E4"].number_format = "0.00%"
        book.save(path)
        book.close()

    positions = {"scope_mapping": ("orders",1,"revenue","A","wan"),
                 "reference_mapping": ("collection",0,"ratio","B","percent"),
                 "adaptive/roster/mapping": ("staff",0,"share","E","permille")}
    offered, reviewed = [], []

    class ChangedForms(Contracts):
        def primary(self, msg):
            node = json.loads(msg[-1]["content"])["current_node"]
            result = super().primary(msg)
            if node in positions:
                name, view, field, column, _ = positions[node]
                assert json.loads(result)["datasets"][name]["sources"][view]["columns"][field] == column
                offered.append(node)
            return result

        def reviewer(self, msg):
            body = json.loads(msg[-1]["content"])
            node, draft = body["current_node"], body.get("candidate", {})
            if node in positions and "datasets" in draft:
                name, view, field, column, unit = positions[node]
                dataset = draft["datasets"][name]
                assert dataset["sources"][view]["columns"][field] == dict(column=column, unit=unit)
                if name == "orders":
                    assert dataset["sources"][0]["columns"]["revenue"] == "D"
                reviewed.append(node)
            return super().reviewer(msg)

    script = ChangedForms()
    script.bad_gross = False
    out = tmp_path / "out"
    model = FakeLLM(script.primary, name="fixture-author")
    model.checker_llm = FakeLLM(script.reviewer, name="fixture-checker")
    scenario = SimpleNamespace(execution=ADAPTIVE_MODE, files=[], rule_store=None)
    def run():
        return run_agent(model, paths, out, scenario=scenario, period="2027-01", max_steps=250)

    first = run()
    assert first.status == "AWAITING_TOTAL_CONFIRMATION", first.error
    state = rv.state_of(cs.load_case(out))
    assert D(state["basis_view"]["pool"]) == D("108.80")
    assert not (out / "result.xlsx").exists()
    cs.confirm_totals(out, SCHEME, rv.receipt_token(state), "虚构测试确认")
    final = run()
    assert final.status == "OK", final.error
    state = rv.state_of(cs.load_case(out))
    assert offered == list(positions) and set(reviewed) == set(positions)
    repairs = [e["node"] for e in state["events"] if e["node"].endswith("/actual_column_unit_repair")]
    assert repairs == [n+"/actual_column_unit_repair" for n in positions]
    cs._checked_round(out)
    book = load_workbook(out / "result.xlsx", read_only=True, data_only=True)
    try:
        paid = {recipient:D(str(value)) for _,value,recipient,kind in book["核算汇总"].values
                if kind in ("person","pending")}
        assert paid == {"A001":D("65.28"),"B001":D("30.72"),"售后服务待分配":D("12.80")}
    finally:
        book.close()


def test_real_sheet_bare_rate_is_rebound_before_review_and_rechecked_after_approval(tmp_path):
    # The author proposes 'raw' for an unformatted 10 in a column labelled %.
    # The reviewer receives the exact repaired candidate before the simulated approval.
    class BareRate(Contracts):
        def __init__(self):
            super().__init__()
            self.bad_gross = False
            self.offered = []
            self.reviewed = []

        def handle_units(self, data):
            decisions = super().handle_units(data)
            for uid, source in data["units"].items():
                if "Service" not in source["text"] or "20%" not in source["text"]:
                    continue
                clauses = []
                for idx, (key, phase, quote) in enumerate(
                        [("rate", "project_policy", "10"), ("reserve", "hold_policy", "20%")], 1):
                    self.rules[key] = (f"{uid}:{idx}", uid, quote)
                    clauses.append(dict(quote=quote, meaning=key, phase=phase, kind="table"))
                decisions["units"][uid] = dict(disposition="operative", reason="制度费率及暂扣比例", clauses=clauses)
            return decisions

        def primary(self, msg):
            content = super().primary(msg)
            if json.loads(msg[-1]["content"])["current_node"] == "adaptive/project_policy/group/base":
                self.offered.append(json.loads(content)["parameters"]["commission"]["unit"])
            return content

        def reviewer(self, msg):
            payload = json.loads(msg[-1]["content"])
            if payload["current_node"] == "adaptive/project_policy/group/base" and "candidate" in payload:
                self.reviewed.append(payload["candidate"]["parameters"]["commission"]["unit"])
            return super().reviewer(msg)

    paths = _write_sources(tmp_path / "materials")
    rate = next(p for p in paths if p.name == "rate.xlsx")
    workbook = load_workbook(rate)
    workbook.active["B1"] = "提成率（%）"
    workbook.active["B2"] = 10
    workbook.save(rate)
    workbook.close()
    out = tmp_path / "out"
    script = BareRate()
    model = FakeLLM(script.primary, name="fixture-author")
    model.checker_llm = FakeLLM(script.reviewer, name="fixture-checker")
    scenario = SimpleNamespace(execution=ADAPTIVE_MODE, files=[], rule_store=None)

    def run():
        return run_agent(model, paths, out, scenario=scenario, period="2027-01", max_steps=250)

    first = run()
    assert first.status == "AWAITING_TOTAL_CONFIRMATION", first.error
    state = rv.state_of(cs.load_case(out))
    assert script.offered == ["raw"] and script.reviewed == ["percent"], (script.offered, script.reviewed)
    assert D(state["basis_view"]["pool"]) == D("108.80")
    assert any(e["node"].endswith("/physical_binding") for e in state["events"])
    assert not (out / "result.xlsx").exists()
    cs.confirm_totals(out, SCHEME, rv.receipt_token(state), "虚构测试确认")
    final = run()
    assert final.status == "OK", final.error
    assert script.offered == ["raw"] and script.reviewed == ["percent"]
    cs._checked_round(out)
    people = json.loads((out / "commission_details.json").read_bytes())["settlement"]["people"]
    assert {p["id"]: D(p["amount"]) for p in people} == {
        "A001": D("65.28"), "B001": D("30.72"), "售后服务待分配": D("12.80")}
    book = load_workbook(out / "result.xlsx", read_only=True, data_only=True)
    try:
        rows = list(book["核算汇总"].values)
        paid = [(recipient, kind, D(str(value))) for _, value, recipient, kind in rows
                if kind in ("person", "pending")]
        assert sorted(paid) == [("A001", "person", D("65.28")), ("B001", "person", D("30.72")),
                                ("售后服务待分配", "pending", D("12.80"))]
        assert sum(value for _, _, value in paid) == D("108.80")
    finally:
        book.close()


def test_adaptive_failure_shows_specific_original_rule_and_responsibility(tmp_path):
    class InvalidSource(Contracts):
        def handle_units(self,data):
            proposals=super().handle_units(data)
            for uid, unit in data['units'].items():
                if unit['text'].startswith('项目由'):
                    proposals['units'][uid]['clauses'][0]['quote']='并不存在于原件的引用'
            return proposals
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=InvalidSource()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='FAILED' and not (out/'result.xlsx').exists()
    case=cs.load_case(out);state=rv.state_of(case)
    detail=state['adaptive_diagnostic'];diagnosis=ar.failure_context
    assert detail['rules'] and 'entirely_new_rules.md' in str(detail['location'])
    assert 'entirely_new_rules.md' in diagnosis['item'] and '项目由办事处与合同编号组成' in diagnosis['identified']
    assert '并不存在于原件的引用' in diagnosis['missing'] and '总额' in diagnosis['impact']
    assert case['rounds'][-1]['failure_context']==diagnosis
    validation=json.loads((out/'validation.json').read_text(encoding='utf8'))
    assert validation['diagnostic']==detail and validation['failure_context']==diagnosis


def test_group_contract_error_uses_real_failed_rule_location_even_if_error_has_no_rule_ids():
    from bonus_agent.commission_chain import _adaptive_failure_context, workflow_manifest, ADAPTIVE_MODE
    from bonus_agent.failure import to_text
    error="聚合表达式 缺字段 ['match']；未知字段 []"
    diagnostic={'identified':error,'owner':'project_policy','kind':'contract','rules':[],
                'details':{'failed_group':{'rules':['R9:2']},'ownership_candidates':['R9:2']}}
    original='按客户截至订单月累计计算平均金额。不得使用全期平均。'
    state={'adaptive_rule_sources':{'R9':{'file':'口径.md','where':'第12行','text':original}}}
    diagnosis=_adaptive_failure_context(diagnostic,state,workflow_manifest(ADAPTIVE_MODE))
    text=to_text(error,diagnosis=diagnosis)
    assert '口径.md' in text and '第12行' in text and original in text
    assert '关联条件' in text and '不需要你' in text and '缺字段' not in text
    # Legacy generic outline failures are still technical, not new finance
    # questions; the original diagnostic remains available for developers.
    from bonus_agent.failure import explain
    old='分组结构未通过程序校验：{"identified":"指标组引用非本阶段条款"}'
    shown=explain(old,diagnosis={'item':'调节指标与计算依赖','failure_kind':'contract'})
    assert not shown['ask'] and shown['diagnosis']['category']=='program'
    assert '原始材料有错' in shown['diagnosis']['missing'] and shown['detail']==old


def test_bounded_outline_failure_replans_actual_remaining_rules_without_erasing_counterexample(tmp_path):
    class BadOutline(Contracts):
        def __init__(self):
            super().__init__();self.bad_gross=False;self.attempts=0;self.residual_calls=0
        def reply(self,msg):
            payload=json.loads(msg[-1]['content']);node=payload['current_node'];data=payload['input']
            if node=='adaptive/coefficient_policy/outline':
                self.attempts+=1
                assert data['remaining_rule_ids']==[self.rid('coeff')]
                return {'groups':[{'id':f'bad_{self.attempts}','purpose':'错误的阶段引用','rules':[self.rid('gross')],'metrics':{'wrong':'尚未产生的金额'}}]}
            if node.startswith('adaptive/coefficient_policy/group/remaining_'):
                self.residual_calls+=1
                assert data['group']['rules']==[self.rid('coeff')] and data['group']['metrics']=={}
                metric=deepcopy(self.plan['metrics']['collect_factor']);metric['rules']=[self.rid('coeff')]
                return self._fragment({'collect_factor':metric})
            return super().reply(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=BadOutline()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    assert c.attempts==3 and c.residual_calls==1
    state=rv.state_of(cs.load_case(out))
    failures=[e['result']['diagnostic'] for e in state['events'] if e['node']=='adaptive/coefficient_policy/outline' and e['status']=='FAIL']
    assert len(failures)==3
    for error in failures:
        assert error['rules']==[c.rid('gross')]
        assert error['details']['invalid_rule_ids'][c.rid('gross')]['actual_owner']=='hold_policy'
        assert error['details']['remaining_rule_ids']==[c.rid('coeff')]
    assert any(e['node']=='adaptive/coefficient_policy/outline/local_replan' and e['status']=='PASS' for e in state['events'])
    assert any(k.startswith('adaptive/coefficient_policy/group/remaining_') and r['status']=='PASS' and r['reviewer']=='fixture-pro' for k,r in state['receipts'].items())
    assert any(e['node']=='coefficient_policy' and e['status']=='PASS' for e in state['events'])


def test_answer_for_corrected_rule_reaches_new_responsible_stage_without_changing_history():
    from bonus_agent.adaptive_compiler import answer_owner_overrides
    questions=[{'id':'q1','related':'coefficient_policy','text':'R8:2 原文“项目舍入差额单列”，如何记录？','answer':'按已有规则，舍入后减舍入前。'},
               {'id':'q2','related':'coefficient_policy','text':'R80:2 的业务政策如何确定？','answer':'实际答复'},
               {'id':'q3','related':'coefficient_policy','text':'R8:2 与 R9:1 的组合规则如何处理？','answer':'实际答复'},
               {'id':'q4','related':'coefficient_policy','text':'R8:2 项目舍入差额单列','answer':'旧答复','withdrawn':'已撤回'},
               {'id':'q5','related':'coefficient_policy','text':'R8:2 原先的交通补贴规则如何处理？','answer':'另一版的旧业务答复'}]
    rules={'R8:2':{'phase':'hold_policy','quote':'项目舍入差额单列。'},'R80:2':{'phase':'coefficient_policy','quote':'业务系数规则'},'R9:1':{'phase':'roster','quote':'人员规则'}}
    before=deepcopy(questions)
    assert answer_owner_overrides(questions,rules)=={'q1':'hold_policy'}
    assert questions==before


def test_global_money_units_are_enforced_before_total_confirmation(tmp_path):
    class UnitPolicy(Contracts):
        def __init__(self,scale):super().__init__();self.scale=scale;self.bad_gross=False
        def handle_units(self,data):
            result=super().handle_units(data)
            for uid,unit in data['units'].items():
                if unit['text'].startswith('输入数据金额单位统一'):
                    self.rules['amount_unit']=(uid+':1',uid,unit['text'])
                    result['units'][uid]={'disposition':'operative','reason':'实际金额单位','clauses':[{'quote':unit['text'],'meaning':'万元金额','phase':'scope_mapping','kind':'policy'}]}
            return result
        def reply(self,msg):
            v=super().reply(msg);node=json.loads(msg[-1]['content'])['current_node']
            if node=='scope_mapping':
                v['datasets']['orders']['rules'].append(self.rid('amount_unit'))
                if self.scale:v['datasets']['orders']['fields']['revenue']['unit']='wan'
            if node=='reference_mapping' and self.scale:v['datasets']['staff']=deepcopy(self.ds['staff'])
            if node=='adaptive/roster/mapping' and self.scale:v['datasets']={}
            return v
    paths=_write_sources(tmp_path/'materials');policy=next(p for p in paths if p.suffix=='.md')
    with policy.open('a',encoding='utf8') as f:f.write('\n输入数据金额单位统一为万元。')
    c=UnitPolicy(False);primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='FAILED' and '金额单位' in ar.error and '万元' in ar.error
    assert not (out/'总额预核算.xlsx').exists()
    c=UnitPolicy(True);primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    out=tmp_path/'correctly-scaled'
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    state=rv.state_of(cs.load_case(out));assert D(state['basis_view']['pool'])==D('1088000')
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'测试财务')
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='OK',ar.error


def test_cross_stage_foreign_key_is_repaired_before_metric_requests(tmp_path):
    class EarlyMaster(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.fixed=False;self.checked_at_ref=False
        def reply(self,msg):
            v=super().reply(msg);node=json.loads(msg[-1]['content'])['current_node']
            if node=='scope_mapping':
                v['datasets']['orders']['relationships']=[{'fields':['agreement'],'target':'staff','target_fields':['agreement'],'cardinality':'at_least_one','rules':[self.rid('scope')]}]
            if node=='reference_mapping' and self.fixed:v['datasets']['staff']=deepcopy(self.ds['staff'])
            if node=='adaptive/roster/mapping' and self.fixed:v['datasets']={}
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content']);node=data['current_node']
            if node=='reference_mapping' and 'specific_counterexample' in data and '尚未绑定' in data['specific_counterexample']:
                self.fixed=True;self.checked_at_ref=True
                return json.dumps({'status':'REVISE','reason':'实际外键目标必须在计算前绑定','replacement':self.reply(msg)},ensure_ascii=False)
            if node.startswith('adaptive/project_policy/'):
                assert self.checked_at_ref, '模型不应先编公式再发现原始主表尚未绑定'
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=EarlyMaster()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION' and c.checked_at_ref,ar.error
    state=rv.state_of(cs.load_case(out));assert state['basis_view']['data_bindings']['orders']['relationships'][0]['target']=='staff'
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'测试财务')
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='OK',ar.error


def test_reference_rules_reuse_real_scope_contract_without_duplicate_datasets(tmp_path):
    class BoundOnce(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.fixed=False
        def reply(self,msg):
            data=json.loads(msg[-1]['content']);node=data['current_node'];v=super().reply(msg)
            if node=='scope_mapping':
                d=deepcopy(self.ds['collection']);d['rules']=[self.rid('ref')];d['grain']['rules']=[self.rid('ref')];v['datasets']['collection']=d
                v['datasets']['orders']['relationships']=[{'fields':['agreement'],'target':'collection','target_fields':['agreement'],'cardinality':'exactly_one','rules':[self.rid('ref')]}]
            if node=='reference_mapping':
                existing=data['input']['already_bound']
                # The independent reviewer must see actual physical bindings and relationships,
                # not only name/field summaries that appear to omit real constraints.
                assert existing['orders']['relationships'][0]['target']=='collection'
                assert existing['collection']['physical_bindings'][0]['header_row']==1
                v={'datasets':{},'checks':[] if self.fixed else [{'id':'fake','expr':'orders.A subset collection.A','message':'invalid prose check','rules':[self.rid('ref')]}]}
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content']);node=data['current_node']
            if node=='reference_mapping' and 'specific_counterexample' in data and '布尔表达式' in data['specific_counterexample']:
                self.fixed=True
                return json.dumps({'status':'REVISE','reason':'使用既有真实外键检查而非伪表达式','replacement':self.reply(msg)},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=BoundOnce()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION' and c.fixed,ar.error
    state=rv.state_of(cs.load_case(out));assert state['specs']['reference_mapping']=={'datasets':{},'checks':[]}
    proof=state['basis_view']['rule_coverage'][c.rid('ref')]
    assert any(x['phase']=='scope_mapping' and x['path'][0]=='datasets' for x in proof['components'])
    assert D(state['basis_view']['pool'])==D('108.8')


def test_reference_retry_revalidates_original_model_draft_then_requires_new_review(tmp_path,monkeypatch):
    from bonus_agent import commission_chain as chain
    class RejectedReference(Contracts):
        def __init__(self):
            super().__init__();self.bad_gross=False;self.reject=True;self.reference_compiles=0;self.reference_reviews=0
        def reply(self,msg):
            if json.loads(msg[-1]['content'])['current_node']=='reference_mapping':self.reference_compiles+=1
            return super().reply(msg)
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='reference_mapping':
                self.reference_reviews+=1
                assert p['candidate_validation']['status']=='PASS'
                assert p['candidate']['datasets']['collection']['grain']['keys']==['agreement']
                if self.reject:
                    return json.dumps({'status':'REVISE','reason':'错误的旧粒度修改','patches':[{'op':'set','path':['datasets','collection','grain','keys'],'value':['missing_key']}]},ensure_ascii=False)
                assert 'specific_counterexample' not in p and 'rejected_previous_review' not in p
                return json.dumps({'status':'PASS','reason':'本次独立审核真实来源绑定'},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=RejectedReference()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    first=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert first.status=='FAILED',first.error
    failed=rv.state_of(cs.load_case(out));assert 'reference_mapping' not in failed['receipts']
    assert c.reference_compiles==1 and c.reference_reviews>=1
    previous_reviews=c.reference_reviews;old_profile=chain.execution_profile
    monkeypatch.setattr(chain,'execution_profile',lambda mode=chain.MODE:old_profile(mode)+'-technical-upgrade')
    c.reject=False
    second=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    state=rv.state_of(cs.load_case(out));assert c.reference_compiles==1 and c.reference_reviews==previous_reviews+1
    recovered=next(e for e in state['events'] if e['node']=='reference_mapping/archived_binding_revalidation')
    assert recovered['result']['review_status']=='PENDING' and recovered['result']['original_round']==1
    accepted=state['receipts']['reference_mapping']
    assert accepted['review']=='本次独立审核真实来源绑定' and accepted['confidence']=='source_verified+independent_model+local_validation'


def test_technical_upgrade_of_checkpoint_only_preserves_reviewed_prefix(tmp_path,monkeypatch):
    """A process may stop before the very first case.json is persisted."""
    from bonus_agent import commission_chain as chain
    from copy import deepcopy
    c=Contracts();c.bad_gross=False;calls=[]
    def primary(messages):
        calls.append(json.loads(messages[-1]['content'])['current_node'])
        return c.primary(messages)
    llm=FakeLLM(primary,name='fixture-flash');llm.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    paths=_write_sources(tmp_path/'materials');first_out=tmp_path/'first'
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    first=run_agent(llm,paths,first_out,scenario=scenario,period='2027-01',max_steps=250)
    assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    s=deepcopy(rv.state_of(cs.load_case(first_out)));first_pool=str(s['basis_view']['pool'])
    # Use actual generated fixture contracts, but simulate interruption before
    # a fully compiled basis or any formal case/approval was committed.
    for key in ('adaptive_basis_contract','basis_digest','basis_view','basis_view_ref','basis_view_preview','basis_report_receipt','approval','confirmation_version'):
        s.pop(key,None)
    s['receipts'].pop('basis_review',None);s['status']='RUNNING'
    out=tmp_path/'checkpoint_only';out.mkdir()
    (out/chain.CHECKPOINT).write_text(json.dumps(s,ensure_ascii=False,default=str),encoding='utf8')
    assert cs.load_case(out) is None
    calls.clear();old_profile=chain.execution_profile
    monkeypatch.setattr(chain,'execution_profile',lambda mode=chain.MODE:old_profile(mode)+'-technical-upgrade')
    resumed=run_agent(llm,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert resumed.status=='AWAITING_TOTAL_CONFIRMATION',resumed.error
    assert not set(calls)&{'adaptive/source_inventory','scope_mapping','reference_mapping'}
    restored=rv.state_of(cs.load_case(out))
    assert 'approval' not in restored and restored['receipts']['reference_mapping']['status']=='PASS'
    assert str(restored['basis_view']['pool'])==first_pool


def test_archived_raw_binding_excludes_stale_versions_and_already_tried_candidates():
    from bonus_agent.commission_chain import revalidate_archived_binding_draft
    from bonus_agent.recovery import fingerprint
    def ev(raw,epoch):return {'node':'reference_mapping/解析','status':'PASS','model':'flash','round':1,'result':raw,'source_binding_epoch':epoch}
    good={'datasets':{'actual':{}},'checks':[]};legacy=ev(good,None)
    events=[ev(good,'old-financial'),legacy,ev({'datasets':{},'checks':[]},'current'),ev(good,'current')]
    def validate(v):
        if not v['datasets']:raise ValueError('原始绑定缺失')
        v['checked']=True
    draft,proof=revalidate_archived_binding_draft(events,'reference_mapping',validate,epoch='current')
    assert draft['checked'] and proof['raw_candidate_digest']==fingerprint(good) and 'checked' not in good
    assert revalidate_archived_binding_draft(events[:-1],'reference_mapping',validate,epoch='current')==(None,None)
    assert revalidate_archived_binding_draft(events,'reference_mapping',validate,epoch='current',excluded=[fingerprint(good)])==(None,None)


def test_actual_mapping_can_repair_three_different_compiler_errors_in_one_run(tmp_path):
    class DistinctFailures(Contracts):
        def __init__(self):super().__init__();self.attempts=0;self.real_feedback=0
        def reply(self,msg):
            payload=json.loads(msg[-1]['content']);v=super().reply(msg)
            if payload['current_node']=='reference_mapping':
                self.attempts+=1;d=v['datasets']['collection']
                if self.attempts>1:
                    assert payload.get('specific_counterexample') and payload.get('candidate');self.real_feedback+=1
                if self.attempts==1:d['sources'][0]['columns']['ratio']='A'
                elif self.attempts==2:d['sources'][0]['columns']['ratio']='ZZ'
                elif self.attempts==3:d['fields']['ratio']['kind']='not_a_real_kind'
            return v
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=DistinctFailures()
    flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    a=run_agent(flash,paths,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    state=rv.state_of(cs.load_case(out));assert c.attempts==4 and c.real_feedback==3
    assert state['node_receipts']['reference_mapping']['status']=='PASS' and 'reference_mapping' not in state.get('adaptive_rejected_candidates',{})
    assert D(state['basis_view']['pool'])==D('108.80')


def test_root_reviewer_can_return_to_the_rejected_consumer_itself(tmp_path):
    class LocateRejected(Contracts):
        def __init__(self):super().__init__();self.located=False;self.repaired=False
        def reply(self,msg):
            payload=json.loads(msg[-1]['content']);v=super().reply(msg)
            if payload['current_node']=='reference_mapping':
                if not self.located:v['datasets']['collection']['sources'][0]['columns']['ratio']='A'
                else:
                    assert payload['candidate']['datasets']['collection']['sources'][0]['columns']['ratio']=='A'
                    self.repaired=True
            return v
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node'].startswith('adaptive/repair_root/'):
                actual=p['input']['actual_producers']['reference_mapping'];assert actual['status']=='REJECTED'
                assert actual['contract']['datasets']['collection']['sources'][0]['columns']['ratio']=='A'
                self.located=True
                return json.dumps({'status':'ROOT','task':'reference_mapping','path':['datasets','collection','sources',0,'columns','ratio'],'actual':'A','reason':'实际重复列位置，应恢复原始比例列',
                    'repair_advice':{'cause':'当前实际绑定读到A列而不是原件回款比例列','change':'重新绑定该数据集比例字段到材料实际回款比例列','checks':['核对每个合同的回款比例及其真实原件坐标']}})
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=LocateRejected()
    flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    a=run_agent(flash,paths,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=300)
    assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    state=rv.state_of(cs.load_case(out));assert c.located and c.repaired
    assert state['node_receipts']['reference_mapping']['status']=='PASS' and D(state['basis_view']['pool'])==D('108.80')


def test_supporting_old_workbook_can_be_independently_disposed_without_importing_amounts(tmp_path):
    paths=_write_sources(tmp_path/'materials');policy=next(p for p in paths if p.suffix=='.md')
    source=next(p for p in paths if p.name=='quality.xlsx')
    policy.write_text(policy.read_text(encoding='utf8').replace('回款及时率按合同关联','回款及时率按《quality.xlsx》合同关联'),encoding='utf8')
    extra=tmp_path/'materials'/'old_quality.xlsx';w=load_workbook(source);w.active['B2']='1%';w.save(extra);w.close();paths.append(extra)
    class Supporting(Contracts):
        def __init__(self):super().__init__();self.sid=None;self.checked=False
        def reply(self,msg):
            p=json.loads(msg[-1]['content']);v=super().reply(msg)
            if p['current_node']=='adaptive/source_inventory':self.sid=next(x['id'] for x in p['input']['sheets'] if x['file']==extra.name)
            if p['current_node']=='adaptive/roster/mapping':
                assert self.sid in p['input']['unbound_material_purpose_options']
                v['context_sources']={self.sid:{'reason':'真实原文指定quality.xlsx为当前回款率；旧表仅供追溯，不宣称金额相等','covered_by':['collection'],'rule_ids':[self.rid('ref')]}}
            return v
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='settlement_review':
                assert self.sid in p['input']['actual_supporting_source_dispositions'];self.checked=True
            return super().reviewer(msg)
    c=Supporting();flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro');out=tmp_path/'case'
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    a=run_agent(flash,paths,out,scenario=scenario,period='2027-01',max_steps=300)
    assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    state=rv.state_of(cs.load_case(out));cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'测试财务')
    a=run_agent(flash,paths,out,scenario=scenario,period='2027-01',max_steps=300)
    assert a.status=='OK',a.error
    assert c.checked
    details=json.loads((out/'commission_details.json').read_text(encoding='utf8'))
    assert c.sid in details['settlement']['source_dispositions'] and D(details['basis']['pool'])==D('108.80')


def test_missing_coverage_reassigns_actual_rule_and_recompiles_dependents_without_human(tmp_path):
    """A misclassified real calculation rule cannot be repaired by inventing
    another source binding. The formal runner must revisit only its owner."""
    class WrongOwner(Contracts):
        def __init__(self,move=True):super().__init__();self.bad_gross=False;self.move=move;self.route_calls=0
        def handle_units(self,data):
            v=super().handle_units(data)
            for uid,unit in data['units'].items():
                if unit['text'].startswith('净销售额等于'):
                    v['units'][uid]['clauses'][0].update(phase='reference_mapping',level='primary',operation='binding')
            return v
        def reply(self,msg):
            data=json.loads(msg[-1]['content']);node=data['current_node']
            if node.startswith('adaptive/rule_ownership/'):
                self.route_calls+=1
                missing=data['input']['missing_rules']
                assert set(missing)=={self.rid('sales')}
                assert '净销售额' in missing[self.rid('sales')]['quote']
                return {'assignments':{rid:{'level':'primary','operation':'calculation' if self.move else 'binding',
                    'reason':'这是实际主对象的计算指标' if self.move else '仍认为是原始字段关联'} for rid in missing}}
            return super().reply(msg)
    paths=_write_sources(tmp_path/'materials');scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    c=WrongOwner();out=tmp_path/'case'
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    state=rv.state_of(cs.load_case(out))
    assert c.route_calls==1
    override=state['adaptive_rule_route_overrides'][c.rid('sales')]
    assert override['new_phase']=='project_policy'
    assert state['receipts'][override['task']]['status']=='PASS'
    from bonus_agent.commission_chain import retained_ownership_routes,ownership_route_epoch
    from bonus_agent.adaptive_compiler import AdaptiveCompiler
    from bonus_agent.commission_sources import Catalog
    retained=retained_ownership_routes(state,primary.checker_llm.name);assert c.rid('sales') in retained['records']
    reused={**state,'identity':'technical-update','specs':{},'receipts':{},'adaptive_rule_route_overrides':{},'prior_rule_route_overrides':retained}
    uid=c.rid('sales').rsplit(':',1)[0];unit=deepcopy(c.units[uid]);assert fingerprint(unit)==override['source_digest']
    previous=deepcopy(state['adaptive_basis_contract']['clause_proposals'][uid]);previous['clauses'][0].update(level='primary',operation='binding',phase='reference_mapping')
    actual=AdaptiveCompiler(Catalog([]),'2027-01',None,lambda *a:None,reused)._apply_rule_ownership_overrides({uid:unit},{uid:previous},override['answer_key'])
    assert actual[uid]['clauses'][0]['operation']=='calculation' and reused['adaptive_revalidated_routes'][c.rid('sales')]['new_phase']=='project_policy'
    other={**reused,'business_scope':{'organization':'其他部门','award':'提成奖','mode':'configured'}}
    assert ownership_route_epoch(other)!=retained['epoch']
    assert AdaptiveCompiler(Catalog([]),'2027-01',None,lambda *a:None,other)._apply_rule_ownership_overrides({uid:unit},{uid:previous},override['answer_key'])=={uid:previous}
    assert AdaptiveCompiler(Catalog([]),'2027-01',None,lambda *a:None,reused)._apply_rule_ownership_overrides({uid:unit},{uid:previous},'different-answer')=={uid:previous}
    later=deepcopy(reused);later['questions']=[*later.get('questions',[]),{'id':'q-later','answer':'仅确认另一个实际输出字段'}]
    updated=AdaptiveCompiler(Catalog([]),'2027-01',None,lambda *a:None,later)._apply_rule_ownership_overrides({uid:unit},{uid:previous},'different-answer')
    assert updated[uid]['clauses'][0]['operation']=='calculation'
    changed=deepcopy(unit);changed['text']+='更改原文'
    assert AdaptiveCompiler(Catalog([]),'2027-01',None,lambda *a:None,later)._apply_rule_ownership_overrides({uid:changed},{uid:previous},'different-answer')=={uid:previous}
    assert not retained_ownership_routes(state,'different-reviewer')
    assert D(state['basis_view']['pool'])==D('108.8')
    cs.confirm_totals(out,SCHEME,rv.receipt_token(state),'测试财务')
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='OK',ar.error
    assert c.route_calls==1  # no duplicate repair or hand-supplied financial data
    c=WrongOwner(move=False);out=tmp_path/'unchanged-wrong-owner'
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    failed=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert failed.status=='FAILED' and c.route_calls==1
    assert not (out/'总额预核算.xlsx').exists()


def test_effect_enum_in_independent_ownership_patch_is_an_executable_route(tmp_path):
    """The semantic effect shown to the reviewer is not a fourth grain.

    A real incident returned derived_classification in the level path.  Test
    a different semantic effect and retain the real formula and approval.
    """
    class EffectReview(Contracts):
        def __init__(self):super().__init__();self.route_reviews=0
        def handle_units(self,data):
            v=super().handle_units(data)
            for uid,unit in data['units'].items():
                if unit['text'].startswith('净销售额等于'):
                    v['units'][uid]['clauses'][0].update(phase='reference_mapping',level='primary',operation='binding')
            return v
        def reply(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node'].startswith('adaptive/rule_ownership/'):
                return {'assignments':{rid:{'level':'primary','operation':'binding','reason':'暂按原字段关联'} for rid in p['input']['missing_rules']}}
            return super().reply(msg)
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node'].startswith('adaptive/rule_ownership/'):
                self.route_reviews+=1
                if self.route_reviews>1:return super().reviewer(msg)
                rid=next(iter(p['input']['missing_rules']))
                return json.dumps({'status':'REVISE','reason':'真实汇总计算，不是物理字段绑定','patches':[
                    {'op':'set','path':['assignments',rid,'level'],'value':'metric'},
                    {'op':'set','path':['assignments',rid,'operation'],'value':'calculation'},
                    {'op':'set','path':['assignments',rid,'reason'],'value':'原文明示主对象金额指标'}]})
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=EffectReview()
    flash=FakeLLM(c.primary,name='fixture-flash');flash.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    a=run_agent(flash,paths,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=250)
    assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    state=rv.state_of(cs.load_case(out));override=state['adaptive_rule_route_overrides'][c.rid('sales')]
    assert override['assignment']['level']=='primary' and override['new_phase']=='project_policy'
    assert c.route_reviews==2 and D(state['basis_view']['pool'])==D('108.80')


def test_bad_independent_replacement_rechecks_valid_candidate_without_restarting_flash(tmp_path):
    class ReviewFailsOnce(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.compiles=0;self.reviews=0
        def reply(self,msg):
            v=super().reply(msg)
            if json.loads(msg[-1]['content'])['current_node']=='adaptive/hold_policy/funding':self.compiles+=1
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content'])
            if data['current_node']=='adaptive/hold_policy/funding':
                self.reviews+=1
                if self.reviews==1:
                    return json.dumps({'status':'REVISE','reason':'错误跨层建议','patches':[{'op':'set','path':['total'],'value':'future_person_amount'}]},ensure_ascii=False)
                assert 'future_person_amount' in json.dumps(data['rejected_previous_review'],ensure_ascii=False)
                assert data['candidate_validation']['status']=='PASS' and data['candidate']['total']=='gross'
                assert 'specific_counterexample' not in data
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=ReviewFailsOnce()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    assert c.compiles==1 and c.reviews==2


def test_review_protocol_recovers_truncation_then_empty_patch_on_same_candidate(tmp_path):
    """A real-style transport error followed by REVISE with no changes.

    Neither is a new business-rule proposal, so the independently reviewed
    candidate must stay identical and no additional Flash compilation occurs.
    """
    from bonus_agent.llm import LLMError
    class ProtocolRepair(Contracts):
        def __init__(self):
            super().__init__();self.bad_gross=False;self.compiles=0;self.reviews=[]
        def reply(self,msg):
            v=super().reply(msg)
            if json.loads(msg[-1]['content'])['current_node']=='reference_mapping':self.compiles+=1
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content'])
            if data['current_node']=='reference_mapping':
                self.reviews.append(deepcopy(data['candidate']))
                if len(self.reviews)==1:raise LLMError('独立审核输出未完成（finish_reason=length）')
                if len(self.reviews)==2:return json.dumps({'status':'REVISE','reason':'逐字段检查均正确，没有发现反例','patches':[]},ensure_ascii=False)
                assert data.get('review_protocol_error'),data
                assert self.reviews[-1]==self.reviews[0]
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=ProtocolRepair()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    assert c.compiles==1 and len(c.reviews)==3
    state=rv.state_of(cs.load_case(out))
    assert sum(e['node']=='reference_mapping/协议恢复' for e in state['events'])==2
    assert state['receipts']['reference_mapping']['status']=='PASS'


def test_mapping_length_recovery_splits_actual_contract_and_rereviews_real_patch(tmp_path):
    from bonus_agent.llm import LLMError
    class Facets(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.changed=False;self.scope_calls=0;self.field_reviews=[]
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content']);node=data['current_node']
            if node=='scope_mapping':
                self.scope_calls+=1;raise LLMError('完整审核输出未完成（finish_reason=length）')
            if node.startswith('scope_mapping/review_facets/'):
                facet=data['review_facet'];candidate=data['candidate']
                assert '"complete":true,"findings":[]' in msg[0]['content']
                if facet['kind']=='fields':
                    self.field_reviews.append(deepcopy(candidate));ds=next(iter(candidate['datasets']));field=next(iter(candidate['datasets'][ds]['fields']))
                    if not self.changed:
                        self.changed=True
                        return json.dumps({'complete':True,'assessment':'核对已绑定实际字段和对应材料列，显示标签需要统一','findings':[{'reason':'实际列显示标签需要统一','patches':[{'op':'set','path':['datasets',ds,'fields',field,'label'],'value':'已核对实际字段'}]}]},ensure_ascii=False)
                return json.dumps({'complete':True,'findings':[],'assessment':'已逐项核对真实片段的字段、物理列和业务键，当前绑定成立'},ensure_ascii=False)
            return super().reviewer(msg)
    class CapRecorder(FakeLLM):
        def __init__(self,responder):super().__init__(responder,name='fixture-pro');self.outputs=[]
        def chat(self,messages,**kw):
            self.outputs.append((json.loads(messages[-1]['content'])['current_node'],kw.get('max_tokens')))
            return super().chat(messages,**kw)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=Facets()
    primary=FakeLLM(c.primary,name='fixture-flash');checker=CapRecorder(c.reviewer);primary.checker_llm=checker
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    assert c.scope_calls==2 and [cap for n,cap in checker.outputs if n=='scope_mapping']==[32768,65536]
    assert c.changed and len(c.field_reviews)>=2 and c.field_reviews[0]!=c.field_reviews[-1]
    state=rv.state_of(cs.load_case(out));proof=state['adaptive_mapping_reviews']['scope_mapping']
    assert state['receipts']['scope_mapping']['facet_review_digest']==proof['digest'] and proof['candidate_digest']==fingerprint(state['specs']['scope_mapping'])
    for f in proof['facets']:
        assert any(e['node']==f['task']+'/独立复核' and e.get('result',{}).get('status')=='PASS' and fingerprint(e['result'])==f['response_digest'] and e.get('task_input_fingerprint')==f['input'] for e in state['events'])
        assert any(e['node']==f['task']+'/独立复核' and e.get('result',{}).get('actual_observation')=={'complete':True,'findings':[],'assessment':'已逐项核对真实片段的字段、物理列和业务键，当前绑定成立'} and fingerprint(e['result'])==f['response_digest'] for e in state['events'])
    assert D(state['basis_view']['pool'])==D('108.8')


def test_contradictory_review_changes_protocol_and_obtains_real_independent_verdict(tmp_path):
    class Contradiction(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.scope_calls=0
        def reviewer(self,msg):
            payload=json.loads(msg[-1]['content'])
            if payload['current_node']=='scope_mapping':
                self.scope_calls+=1
                if self.scope_calls==1:return json.dumps({'status':'REVISE','reason':'当前来源全部正确，无需修订','patches':[]},ensure_ascii=False)
                assert 'review_protocol_error' in payload and '"complete":true,"findings":[]' in msg[0]['content']
                return json.dumps({'complete':True,'findings':[],'assessment':'已核对本期原始字段和实际业务键，当前合同没有缺项'})
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=Contradiction()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION' and c.scope_calls==2,ar.error
    state=rv.state_of(cs.load_case(out));events=state['events'];rejected=next(e for e in events if e['node']=='scope_mapping/协议恢复')
    assert rejected['status']=='FAIL' and rejected['result']['response']['patches']==[]
    real=next(e for e in events if e['node']=='scope_mapping/独立复核' and e['result'].get('status')=='PASS')
    assert real['result']['actual_observation']=={'complete':True,'findings':[],'assessment':'已核对本期原始字段和实际业务键，当前合同没有缺项'} and D(state['basis_view']['pool'])==D('108.8')


@pytest.mark.parametrize('with_old_feedback',[False,True])
def test_interrupted_mapping_facets_resume_latest_verified_candidate_without_recompiling(tmp_path,with_old_feedback):
    from bonus_agent.llm import LLMError
    class Interrupted(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.changed=False;self.interrupted=False;self.allow_retry=False
        def reviewer(self,msg):
            payload=json.loads(msg[-1]['content']);node=payload['current_node']
            if node=='scope_mapping':raise LLMError('完整审核输出未完成（finish_reason=length）')
            if node.startswith('scope_mapping/review_facets/'):
                if payload['review_facet']['kind']=='fields':
                    candidate=payload['candidate'];ds=next(iter(candidate['datasets']));field=next(iter(candidate['datasets'][ds]['fields']))
                    if not self.changed:
                        self.changed=True
                        return json.dumps({'status':'REVISE','reason':'核对实际列标签','patches':[{'op':'set','path':['datasets',ds,'fields',field,'label'],'value':'已核对的字段'}]},ensure_ascii=False)
                    if not self.allow_retry:
                        self.interrupted=True;self.interrupted_task=node;raise LLMError('模拟实际连接中断')
                return json.dumps({'status':'PASS','reason':'实际片段核验通过'},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=Interrupted()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    ar=run();assert ar.status=='FAILED' and c.interrupted,ar.error
    before_case=cs.load_case(out);before=rv.state_of(before_case);pending=before['adaptive_mapping_pending']['scope_mapping']
    assert pending['revisions']==1 and 'scope_mapping' not in before['receipts']
    assert pending['digest']==fingerprint(pending['candidate'])
    if with_old_feedback:
        # Reproduce the real observed persisted state of a provider-outcome
        # interruption after earlier candidate feedback was superseded.
        old={'identified':'先前候选漏绑字段','owner':'scope_mapping','kind':'binding','details':{'task':'scope_mapping'}}
        before.setdefault('feedback',{})['scope_mapping']=json.dumps(old,ensure_ascii=False)
        stop=next(e for e in reversed(before['events']) if e['node']=='stop')
        stop['result']={'category':'provider','failure_code':'provider_outcome_unknown','item':c.interrupted_task,
                        'identified':'模拟接口连接中断，保留已预留预算'}
        before_case['rounds'][-1]['failure_context']=deepcopy(stop['result'])
        cs.save_case(out,before_case)
    c.allow_retry=True
    ar=run();assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    after=rv.state_of(cs.load_case(out));assert after['receipts']['scope_mapping']['output']==pending['digest']
    assert 'scope_mapping' not in after['adaptive_mapping_pending']
    assert any(e['round']==2 and e['node']=='scope_mapping/分片接续' for e in after['events'])
    if with_old_feedback:
        assert any(e['round']==2 and e['node']=='scope_mapping/分片接续' and e['result'].get('actual_provider_interruption') is True for e in after['events'])
    assert not any(e['round']==2 and e['node'] in ('scope_mapping/解析','scope_mapping/独立复核') for e in after['events'])
    assert any(e['round']==2 and e['node'].startswith('scope_mapping/review_facets/') and e['node'].endswith('/重验') for e in after['events'])
    assert D(after['basis_view']['pool'])==D('108.8')


@pytest.mark.parametrize('persistent',[False,True])
def test_invalid_independent_mapping_patch_rechecks_same_facet_without_recompiling(tmp_path,persistent):
    from bonus_agent.llm import LLMError
    class WrongPatch(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.patch_calls=0;self.first_facet=None
        def reviewer(self,msg):
            payload=json.loads(msg[-1]['content']);node=payload['current_node']
            if node=='scope_mapping':raise LLMError('完整审核输出未完成（finish_reason=length）')
            if node.startswith('scope_mapping/review_facets/'):
                if payload['review_facet']['kind']=='fields' and (self.first_facet is None or self.first_facet==node):
                    self.first_facet=node;self.patch_calls+=1
                    if self.patch_calls==1 or persistent:
                        ds=next(iter(payload['candidate']['datasets']));field=next(iter(payload['candidate']['datasets'][ds]['fields']))
                        return json.dumps({'status':'REVISE','reason':'该字段类型需要修改','patches':[{'op':'set','path':['datasets',ds,'fields',field,'kind'],'value':'invalid-kind'}],
                            'repair_advice':{'cause':'示例错误审核','change':'修改字段类型','checks':['实际完整字段合同通过']}},ensure_ascii=False)
                    assert self.patch_calls==2
                    assert '未通过' in json.dumps(payload,ensure_ascii=False) or '未通过' in json.dumps(msg,ensure_ascii=False)
                return json.dumps({'status':'PASS','reason':'实际候选字段与原件一致，撤销错误补丁'},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=WrongPatch();primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    ar=run_agent(primary,paths,out,scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None),period='2027-01',max_steps=250)
    state=rv.state_of(cs.load_case(out));assert c.patch_calls==2
    assert sum(e['node']=='scope_mapping/解析' for e in state['events'])==1
    assert any(e['node']==c.first_facet+'/修订反例重验' for e in state['events'])
    if persistent:assert ar.status=='FAILED' and state.get('receipts',{}).get('scope_mapping',{}).get('status')!='PASS'
    else:assert ar.status=='AWAITING_TOTAL_CONFIRMATION' and D(state['basis_view']['pool'])==D('108.8'),ar.error


def test_formal_registered_document_boundary_closes_with_actual_source_receipt(tmp_path):
    import yaml
    from bonus_agent.scenarios import Registry
    from bonus_agent.scenarios.context import prepare_author_case
    from bonus_agent.adaptive_compiler import replay_basis
    from bonus_agent.commission_sources import Catalog
    from bonus_agent.commission_chain import basis_contract_digest
    inputs=_write_sources(tmp_path/'materials');home=tmp_path/'scenarios';p=home/'sales_commission';p.mkdir(parents=True)
    base={'id':'sales_commission','name':'虚构提成奖','execution':'adaptive','organization_scope':'第二事业群/工程部','award_name':'提成奖'}
    cfg=p/'scenario.yaml';cfg.write_text(yaml.safe_dump(base,allow_unicode=True),'utf8')
    (p/'guide.md').write_text('# 核算说明\n','utf8');reg=Registry([home]);out=tmp_path/'case'
    original=prepare_author_case(reg,'sales_commission',inputs,out,period='2027-01',use_memory=False)
    guide=next(x for x in original.files if x.name.startswith('场景说明'))
    doc=p/'confirmed.md';quote=(f'仅适用于核算期间2027-01，且本批{len(inputs)}份原始上传材料和场景说明的文件指纹全部与登记版本一致的案卷。'
        '其他期间、制度修订、原始数据变动时重新核对适用范围。本文件整理此前已收到的财务答复和已核对的原文定位，不是参考答案，不确认任何本期核算结果，也不替代本案总额确认或独立复核。')
    doc.write_text('# 适用范围\n\n'+quote,'utf8')
    base['confirmed_batches']=[{'period':'2027-01','material_hashes':cs.fingerprint(inputs+[guide]),'document':doc.name,'document_sha256':cs.sha256(doc)}]
    cfg.write_text(yaml.safe_dump(base,allow_unicode=True),'utf8');scene=prepare_author_case(reg,'sales_commission',inputs,out,period='2027-01',use_memory=False)
    class WithBoundary(Contracts):
        def handle_units(self,data):
            res=super().handle_units(data)
            for uid,u in data['units'].items():
                if u['text']==quote:
                    assert u['registered_confirmation_proof']['business_scope']==scene.business_scope
                    res['units'][uid]={'disposition':'operative','reason':'文档适用范围','clauses':[{'quote':quote,'meaning':quote,'phase':'reference_mapping','kind':'validation'}]}
            return res
        def reply(self,msg):
            payload=json.loads(msg[-1]['content']);data=payload['input']
            if payload['current_node']=='reference_mapping':
                guard,=data['program_verified_authority_requirements'].values();assert guard['requirement']['quote'].rstrip('。')==quote.rstrip('。')
                assert guard['does_not_approve_amounts'] and guard['rules'][0] not in data['rules']
            return super().reply(msg)
    c=WithBoundary();c.bad_gross=False;llm=FakeLLM(c.primary,name='fixture-flash');llm.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    ar=run_agent(llm,inputs,out,scenario=scene,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    state=rv.state_of(cs.load_case(out));saved=state['adaptive_basis_contract']
    assert state['business_scope']==scene.business_scope and D(state['basis_view']['pool'])==D('108.8') and not state.get('approval')
    assert saved['registered_confirmation_proofs'][doc.name]['document_sha256']==cs.sha256(doc)
    restored=Catalog([next(x for x in inputs+scene.files if x.name==name) for name in state['source_order']]);assert replay_basis(restored,saved,state['period'])[1]['pool']==D('108.8')
    tampered=deepcopy(state);tampered['adaptive_basis_contract']['registered_confirmation_proofs'][doc.name]['document_sha256']='0'*64
    assert basis_contract_digest(tampered)!=basis_contract_digest(state)
    assert not prepare_author_case(reg,'sales_commission',inputs,tmp_path/'new',period='2027-02',use_memory=False).registered_confirmations


def test_answer_only_invalidates_source_evidence_with_actual_question_reference(tmp_path):
    class QuestionOnce(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.asked=False
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content']);node=data['current_node']
            if node.startswith('adaptive/source_obligation_audit/') and not self.asked:
                found=next(((uid,u) for uid,u in data['input']['units'].items() if u['text'].startswith('未指定实名')),None)
                if found:
                    self.asked=True;uid,u=found
                    return json.dumps({'questions':[{'text':'未指定实名的份额是否保留待分配？','identified':'实际制度描述未指定实名的份额','missing':'是否按此现行规则处理','impact':'影响人员归属','decision_type':'policy','example':'例如未指定实名的10元按当前规则保留待分配','options':['确认','另有规定'],'source':[{'id':uid,'quote':u['text']}]}]},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=QuestionOnce()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    first=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert first.status=='NEEDS_CONFIRMATION',first.error
    old=rv.state_of(cs.load_case(out));assert old['adaptive_rule_unit_proofs']
    unaffected={u:p for u,p in old['adaptive_rule_unit_proofs'].items() if p.get('answer_ids')==[]}
    assert unaffected;old_tasks={p['task'] for p in unaffected.values()}
    q=old['questions'][0];second=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250,answers=[{'id':q['id'],'answer':'确认'}])
    assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    new=rv.state_of(cs.load_case(out));assert all(new['adaptive_rule_unit_proofs'][u]==p for u,p in unaffected.items())
    assert not any(e['round']==2 and e['node'].removesuffix('/解析') in old_tasks and e['node'].endswith('/解析') for e in new['events'])
    assert not any(e['round']==2 and e['node']=='adaptive/source_inventory/解析' for e in new['events'])


def test_rejected_reviewer_metadata_is_not_a_defect_of_restored_valid_candidate(tmp_path):
    """A rejected reviewer patch must never masquerade as the current error."""
    class InventoryPatch(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.compiles=0;self.reviews=0
        def reply(self,msg):
            v=super().reply(msg)
            if json.loads(msg[-1]['content'])['current_node']=='adaptive/source_inventory':self.compiles+=1
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content'])
            if data['current_node']=='adaptive/source_inventory':
                self.reviews+=1
                sheet=next(iter(data['candidate']['sheets']))
                assert 'all_rows' not in data['candidate']['sheets'][sheet]
                if self.reviews==1:
                    return json.dumps({'status':'REVISE','reason':'把输入预览误认为候选字段',
                        'patches':[{'op':'set','path':['sheets',sheet,'all_rows'],'value':[]}]},ensure_ascii=False)
                assert data['candidate_validation']['status']=='PASS'
                assert 'all_rows' in json.dumps(data['rejected_previous_review'],ensure_ascii=False)
                assert 'specific_counterexample' not in data
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=InventoryPatch()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    assert c.compiles==1 and c.reviews==2


def test_historical_patch_confusion_recovers_with_one_fresh_review_of_same_candidate(tmp_path):
    class HistoricalConfusion(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.reviews=[];self.compiles=0
        def reply(self,msg):
            v=super().reply(msg)
            if json.loads(msg[-1]['content'])['current_node']=='adaptive/source_inventory':self.compiles+=1
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content'])
            if data['current_node']=='adaptive/source_inventory':
                candidate=deepcopy(data['candidate']);self.reviews.append(candidate)
                sheet=next(iter(candidate['sheets']));n=len(self.reviews)
                if n==1:
                    return json.dumps({'status':'REVISE','reason':'误把输入观察值加进合同','patches':[
                        {'op':'set','path':['sheets',sheet,'all_rows'],'value':[]}]},ensure_ascii=False)
                assert candidate==self.reviews[0] and 'all_rows' not in candidate['sheets'][sheet]
                if n in (2,3):
                    assert data['rejected_previous_review']['status']=='REJECTED_NOT_APPLIED'
                    if n==3:
                        evidence=data['review_protocol_error']['actual_path_evidence']['details']
                        assert 'all_rows' not in evidence['actual_available_fields_or_indices']
                    return json.dumps({'status':'REVISE','reason':'仍误以为现合同有历史字段','patches':[
                        {'op':'remove','path':['sheets',sheet,'all_rows']}]},ensure_ascii=False)
                assert data['candidate_validation']['status']=='PASS'
                assert 'rejected_previous_review' not in data and 'specific_counterexample' not in data
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=HistoricalConfusion()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    assert c.compiles==1 and len(c.reviews)==4


def test_incoherent_review_of_actual_invalid_candidate_keeps_business_repair_available(tmp_path):
    class InvalidAndBadReview(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.compiles=0;self.reviews=0
        def reply(self,msg):
            v=super().reply(msg);data=json.loads(msg[-1]['content'])
            if data['current_node']=='reference_mapping':
                self.compiles+=1
                if self.compiles==1:v['datasets']['collection']['grain']['keys']=['not_a_real_field']
                else:assert '粒度键' in data['specific_counterexample']
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content'])
            if data['current_node']=='reference_mapping':
                self.reviews+=1
                if self.reviews<=2:
                    assert data.get('candidate_validation',{}).get('status')=='FAIL'
                    return json.dumps({'status':'REVISE','reason':'缺少执行补丁','patches':[]},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=InvalidAndBadReview()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    assert c.compiles==2 and c.reviews==3


def test_repeated_incoherent_review_does_not_become_pass_or_recompile(tmp_path):
    class ProtocolStuck(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.compiles=0;self.reviews=0
        def reply(self,msg):
            v=super().reply(msg)
            if json.loads(msg[-1]['content'])['current_node']=='reference_mapping':self.compiles+=1
            return v
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content'])
            if data['current_node']=='reference_mapping':
                self.reviews+=1
                return json.dumps({'status':'REVISE','reason':'未找到实际错误','patches':[]},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=ProtocolStuck()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='FAILED' and '独立复核协议' in ar.error,ar.error
    assert c.compiles==1 and c.reviews==2
    state=rv.state_of(cs.load_case(out))
    assert 'reference_mapping' not in state['receipts'] and not (out/'总额预核算.xlsx').exists()
    handoff=state['local_repair_handoffs']['reference_mapping']
    assert handoff['failure_code']=='review_protocol' and handoff['repeat_count']==1
    retry=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert retry.status=='FAILED',retry.error
    # The actual source-valid first proposal gets a fresh independent
    # review; its compile cost is not paid again because Pro was incoherent.
    assert c.compiles==1 and c.reviews==4
    state=rv.state_of(cs.load_case(out));assert state['local_repair_handoffs']['reference_mapping']['repeat_count']==2
    calls=(len(primary.calls),len(primary.checker_llm.calls))
    again=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert again.status=='FAILED' and (len(primary.calls),len(primary.checker_llm.calls))==calls
    state=rv.state_of(cs.load_case(out))
    assert state['adaptive_diagnostic']['details']['blocked_without_request'] and again.failure_context['retry_blocked']


def test_same_input_retry_supplies_actual_prior_counterexample_and_repair_plan(tmp_path):
    class RetryWithEvidence(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.resume=False;self.saw_handoff=False
        def reply(self,msg):
            v=super().reply(msg);p=json.loads(msg[-1]['content'])
            if p['current_node']=='reference_mapping':
                if not self.resume:v['datasets']['collection']['grain']['keys']=['not_a_real_field']
                else:
                    card=p['repair_plan'];assert card['previous_failed_round']==1 and card['repair_steps']
                    assert '粒度' in p['specific_counterexample'];self.saw_handoff=True
            return v
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=RetryWithEvidence()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    first=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert first.status=='FAILED',first.error
    failed=rv.state_of(cs.load_case(out));assert 'reference_mapping' in failed['local_repair_handoffs']
    c.resume=True;second=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert second.status=='AWAITING_TOTAL_CONFIRMATION' and c.saw_handoff,second.error
    state=rv.state_of(cs.load_case(out));assert 'reference_mapping' not in state.get('local_repair_handoffs',{})


def test_final_review_protocol_failure_keeps_verified_contracts_and_stops_across_rounds(tmp_path):
    class FinalProtocolStuck(Contracts):
        def __init__(self):super().__init__();self.bad_gross=False;self.final_reviews=0;self.saw_retry=False
        def reviewer(self,msg):
            p=json.loads(msg[-1]['content'])
            if p['current_node']=='basis_review':
                self.final_reviews+=1
                if self.final_reviews==3:
                    assert p['repair_plan']['previous_failed_round']==1
                    self.saw_retry=True
                # A deliberately invalid rejection has no observable object
                # or quoted discrepancy. It must neither erase the amounts
                # nor consume repeated compiler calls in later rounds.
                return json.dumps({'status':'REVISE','owner':'hold_policy','reason':'感觉规则有遗漏'},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=FinalProtocolStuck()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    first=run();assert first.status=='FAILED' and first.failure_context['failure_code']=='review_protocol',first.error
    state=rv.state_of(cs.load_case(out));before=fingerprint(state['adaptive_basis_contract'])
    compiler_calls=len(primary.calls);assert c.final_reviews==2
    second=run();assert second.status=='FAILED' and c.saw_retry,second.error
    state=rv.state_of(cs.load_case(out))
    assert state['local_repair_handoffs']['basis_review']['repeat_count']==2
    assert fingerprint(state['adaptive_basis_contract'])==before and len(primary.calls)==compiler_calls and c.final_reviews==4
    third=run();assert third.status=='FAILED' and third.failure_context['retry_blocked'],third.error
    assert len(primary.calls)==compiler_calls and c.final_reviews==4
    assert not (out/'总额预核算.xlsx').exists()


def test_adaptive_revision_new_formula_and_dynamic_identity_roundtrip(tmp_path):
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=Contracts();c.bad_gross=False
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert run().status=='AWAITING_TOTAL_CONFIRMATION'
    state=rv.state_of(cs.load_case(out));old_token=rv.receipt_token(state)
    cs.confirm_totals(out,SCHEME,old_token,'测试财务');assert run().status=='OK'
    original=cs.sha256(out/'result.xlsx');state=rv.state_of(cs.load_case(out));project=next(k for k,v in state['basis_view']['projects'].items() if v['key_values']['agreement']=='0007')
    r=rv.submit(out,by='测试财务',kind='recipient_change',description='合作伙伴真实更换',project_keys=[project],role='partner',shares='A003:新伙伴100%',approver=True)
    assert not r['basis_changed'];a=run();assert a.status=='OK',a.error
    assert rv.receipt_token(rv.state_of(cs.load_case(out)))==old_token
    details=json.loads((out/'commission_details.json').read_text(encoding='utf8'));assert any(x['id']=='A003' and D(x['amount'])==D('46.08') for x in details['settlement']['people'])
    assert cs.sha256(out/'revisions'/r['snapshot']/'result.xlsx')==original
    state=rv.state_of(cs.load_case(out));rule_field=next(k for k,v in rv.adaptive_rule_fields(state).items() if v['old'].startswith('奖金总额='))
    r2=rv.submit(out,by='测试财务',kind='rule_change',description='正式确认本期总额按新制度乘50%',field=rule_field,
                 value='奖金总额=净销售额×提成率×回款及时率系数×0.5',approver=True)
    assert r2['basis_changed'];a=run();assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    st=rv.state_of(cs.load_case(out));assert D(st['basis_view']['pool'])==D('54.4') and rv.receipt_token(st)!=old_token
    assert not (out/'result.xlsx').exists()
    import pytest
    with pytest.raises(cs.ConfirmError):cs.confirm_totals(out,SCHEME,old_token,'测试财务')
    cs.confirm_totals(out,SCHEME,rv.receipt_token(st),'测试财务');a=run();assert a.status=='OK',a.error
    from bonus_agent.commission_report import reexport_fixed_case
    before=cs.sha256(out/'case.json');report,meta=reexport_fixed_case(out,'测试财务');assert report.is_file() and meta['source_recomputed_exactly'] and meta['provider_calls']==0
    assert cs.sha256(out/'case.json')==before


def test_rule_reviewer_local_metadata_patch_keeps_all_units_and_executable_contract(tmp_path):
    from bonus_agent.adaptive_recovery import candidate_progress
    class ScopedReview(Contracts):
        def __init__(self):super().__init__();self.corrected=None
        def reviewer(self,msg):
            data=json.loads(msg[-1]['content'])
            if data['current_node'].startswith('adaptive/rules/') and not self.corrected:
                full=deepcopy(data['candidate'])
                for field in data.get('program_owned_candidate_fields',{}).get('fields',[]):
                    if field.get('mode')=='required_prefix':continue
                    parent=full
                    for part in field['path'][:-1]:parent=parent[part]
                    parent[field['path'][-1]]=deepcopy(field['value'])
                original=full['units'];uid=next(k for k,v in original.items() if v['clauses'])
                assert len(original)>1
                self.corrected=(data['current_node'],uid,deepcopy(original))
                # The current review protocol is local patches on editable
                # paths, while exact source-derived fields stay read-only.
                # A reason-only edit is not a change to the calculation.
                return json.dumps({'status':'REVISE','reason':'仅修改这个单元的非执行说明','patches':[{'op':'set','path':['units',uid,'reason'],'value':'独立逐条核对该原文'}]},ensure_ascii=False)
            return super().reviewer(msg)
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=ScopedReview()
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    ar=run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=250)
    assert ar.status=='AWAITING_TOTAL_CONFIRMATION',ar.error
    task,uid,original=c.corrected;state=rv.state_of(cs.load_case(out));accepted=state['specs'][task]['units']
    assert set(accepted)==set(original) and candidate_progress(accepted)==candidate_progress(original)
    assert state['receipts'][task]['status']=='PASS'


def test_corrected_business_material_reuses_only_unchanged_reviewed_rule_units(tmp_path):
    paths=_write_sources(tmp_path/'materials');out=tmp_path/'case';c=Contracts();c.bad_gross=False
    primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=300)
    first=run();assert first.status=='AWAITING_TOTAL_CONFIRMATION',first.error
    before=rv.state_of(cs.load_case(out));old_token=rv.receipt_token(before);old_amount=D(before['basis_view']['pool'])
    old_rules=sum(json.loads(m[-1]['content'])['current_node'].startswith('adaptive/rules/') for m in primary.calls)
    data=next(p for p in paths if p.name=='transactions.csv');original=data.read_text(encoding='utf8');assert ',1000' in original
    data.write_text(original.replace(',1000',',1200',1),encoding='utf8')
    rv.submit(out,by='测试财务（虚构材料修正）',kind='material_correction',description='修改实际销售明细中的一笔交易',source_changes=[data],approver=True)
    second=run();assert second.status=='AWAITING_TOTAL_CONFIRMATION',second.error
    after=rv.state_of(cs.load_case(out));assert D(after['basis_view']['pool'])>old_amount and rv.receipt_token(after)!=old_token
    assert not after.get('approval') and sum(json.loads(m[-1]['content'])['current_node'].startswith('adaptive/rules/') for m in primary.calls)==old_rules
    assert any(e['node']=='adaptive/rules/材料更正后原文重验' and e['status']=='PASS' for e in after['events'])
    # Changed policy sources cannot inherit old unit reviews just because the
    # row happens to share an identical-looking prefix.
    from bonus_agent.commission_chain import unchanged_rule_candidates
    files=deepcopy(after['files']);policy=next(k for k in files if k.endswith('.md'));files[policy]='changed'
    assert all(x['file']!=policy for x in unchanged_rule_candidates(after,files,'fixture-pro').values())


def test_table_review_reuse_carries_full_unit_digest_not_reduced_display_index():
    from bonus_agent.commission_chain import unchanged_rule_candidates
    from bonus_agent.recovery import fingerprint
    source={'file':'actual-policy.pptx','where':'P2.T1.R2.C1','text':'服务 | 20%','table':'T1','row':2,'title':'服务费率'}
    candidate={'units':{'T1R2':{'disposition':'operative','reason':'费率','clauses':[{'quote':'服务 | 20%','meaning':'实际制度费率','kind':'table','level':'primary','operation':'parameter'}]}}}
    receipt={'status':'PASS','reviewer':'fixture-pro','output':fingerprint(candidate)}
    stored={'files':{source['file']:'same-source-version'},'adaptive_rule_sources':{'T1R2':{k:source[k] for k in ('file','where','text')}},
            'adaptive_rule_unit_proofs':{'T1R2':{'task':'review','digest':fingerprint(source),'receipt':receipt,'proposal':candidate['units']['T1R2'],'answer_key':fingerprint([])}},'specs':{'review':candidate}}
    assert fingerprint(source) in unchanged_rule_candidates(stored,stored['files'],'fixture-pro')
    assert not unchanged_rule_candidates(stored,{source['file']:'changed'},'fixture-pro')


class PersonalContracts(Contracts):
    """A different layer graph: direct attribution, then employee calculation."""
    def __init__(self):
        super().__init__();self.bad_gross=False

    def handle_units(self,data):
        result=super().handle_units(data)
        for uid,u in data['units'].items():
            txt=u['text'];name=None;kind='policy'
            prefixes={'每笔项目':'direct','人员主表':'master','人员应得=':'due','实际抵扣=':'applied','本次实发=':'paid','超预发=':'over','预发按':'advance'}
            for prefix,n in prefixes.items():
                if txt.startswith(prefix):name=n;kind='formula' if '=' in prefix else 'policy';break
            if name:
                self.rules[name]=(uid+':1',uid,txt)
                result['units'][uid]={'disposition':'operative','reason':'人员层实际规则','clauses':[{'quote':txt,'meaning':name,'phase':'roster','kind':kind}]}
        return result

    def reply(self,msg):
        payload=json.loads(msg[-1]['content']);node=payload['current_node'];data=payload['input']
        if node=='adaptive/primary_grain':
            # This fixture states an order/project first, then named employee
            # earnings. The new source-grain audit must not merge the two.
            return {'mode':'object_primary','reason':'实际制度写明每笔项目先核算后归属，人员主表汇总属于独立后置计算','evidence':{}}
        if node=='adaptive/roster/mapping':
            def dataset(label,sid,fields,cols,key_,rule):
                return {'label':label,'fields':{k:{'kind':v,'nullable':False} for k,v in fields.items()},'sources':[{'sheet':sid,'header_row':1,'columns':cols}],
                        'grain':{'kind':'unique','keys':[key_],'duplicates':'error','rules':[rule]},'rules':[rule]}
            staff=deepcopy(self.ds['staff']);staff['rules']=[self.rid('direct')]
            return {'datasets':{'staff':staff,
                'employees':dataset('人员全集','S6',{'id':'id','name':'text','factor':'ratio'},{'id':'A','name':'B','factor':'C'},'id',self.rid('master')),
                'advances':dataset('预发明细','S7',{'record':'id','id':'id','amount':'money'},{'record':'A','id':'B','amount':'C'},'record',self.rid('advance'))}}
        if node=='roster':
            rid=self.rid('direct');return {'roles':{'direct':{'label':'直接归属','rate':1,'rules':[rid],
                'recipients':{'kind':'rows','dataset':'staff','match':{'agreement':key('agreement')},'where':op('eq',fld('role'),'partner'),
                  'pairs':[{'name':'name','id':'employee'}],'missing_share':'single','default_share':1,'missing':'error','duplicates':'error','pending_label':'无','rules':[rid]}}},
                 'rounding':{'when':'none','digits':2,'rules':[rid]},'rules':[rid],'distribution_kind':'direct','person_program_required':True,'parameters':{},'schedules':{},'formula_bindings':{}}
        if node=='adaptive/roster/person_plan':
            def m(label,expr,rule):return {'label':label,'expr':expr,'rules':[self.rid(rule)]}
            metrics={'name':m('姓名',query('$project','unique',fld('name')),'master'),
              'factor':m('个人计奖系数',query('$project','unique',fld('factor')),'master'),
              'order_sum':m('归属合计',query('approved_contributions','sum',fld('raw'),match={'person_id':key('id')},empty='zero'),'master'),
              'due':m('人员应得',op('round',op('mul',ref('order_sum'),ref('factor')),2),'due'),
              'advance':m('预发合计',query('advances','sum',fld('amount'),match={'id':key('id')},empty='zero'),'advance'),
              'applied':m('实际抵扣',op('min',ref('due'),ref('advance')),'applied'),
              'paid':m('本次实发',op('max',op('sub',ref('due'),ref('advance')),0),'paid'),
              'over':m('超预发',op('max',op('sub',ref('advance'),ref('due')),0),'over')}
            forms={self.rid('due'):{'target':'person:due','symbols':{'归属合计':ref('order_sum'),'个人计奖系数':ref('factor')}},
               self.rid('applied'):{'target':'person:applied','symbols':{'人员应得':ref('due'),'预发合计':ref('advance')}},
               self.rid('paid'):{'target':'person:paid','symbols':{'人员应得':ref('due'),'预发合计':ref('advance')}},
               self.rid('over'):{'target':'person:over','symbols':{'人员应得':ref('due'),'预发合计':ref('advance')}}}
            return {'program':{'population':{'dataset':'employees','keys':['id'],'where':True,'rules':[self.rid('master')]},'metrics':metrics,'checks':[],
               'funding':{'total':'due','payable':'paid','alloc':'paid','destinations':{'applied':'实际抵扣'},'labels':{'total':'应得','alloc':'实发'},'summary_digits':2,'rules':[self.rid('paid'),self.rid('applied')]}},
                'identity_key':'id','name_metric':'name','attributed_metric':'order_sum','contribution_amount':'raw','rules':[self.rid('master')],
                'parameters':{},'schedules':{},'formula_bindings':forms}
        if node=='adaptive/export/layout':
            rid=self.rid('output');return {'columns':[{'label':'净销售额','source':ref('sales_net'),'rules':[rid]}],
                'person_columns':[{'label':'员工编号','source':key('id'),'rules':[rid]},{'label':'预发合计','source':ref('advance'),'rules':[rid]},{'label':'个人计奖系数','source':ref('factor'),'rules':[rid]}],
                'groups':[{'label':'合同','by':[key('agreement')],'metrics':['pay'],'rules':[rid]},
                          {'label':'员工','layer':'person','by':[{'source':key('id')}],'metrics':['paid','over'],'rules':[rid]}],
                'person_totals':[{'label':'超预发合计','metric':'over','rules':[rid]}],'sections':{'person':{'rules':[rid]},'project':{'rules':[rid]}},'rules':[],'formula_bindings':{}}
        return super().reply(msg)


def test_formal_person_stage_includes_zero_master_and_prepaid(tmp_path):
    paths=_write_sources(tmp_path/'materials');policy=paths[-1]
    original=policy.read_text(encoding='utf8').splitlines()[:8]
    policy.write_text('\n'.join(original+[
        '每笔项目仅归属合作伙伴登记的员工，按唯一编号直接归属，不分权重。',
        '人员主表全员输出，按人员编号汇总实际归属，读取姓名和个人计奖系数。',
        '人员应得=ROUND(归属合计×个人计奖系数,2)',
        '预发按唯一预发记录及人员编号汇总，多条累加，无记录为零。',
        '实际抵扣=min(人员应得,预发合计)',
        '本次实发=max(人员应得-预发合计,0)',
        '超预发=max(预发合计-人员应得,0)',
        '输出项目底稿：净销售额、agreement；输出人员核算底稿：员工编号、预发合计、个人计奖系数，并汇总各金额列。',
    ]),encoding='utf8')
    employees=policy.parent/'employees.csv';employees.write_text('ID,Name,Factor\nA001,同名甲,0.5\nB001,同名甲,1\nC001,无订单,1\n',encoding='utf8')
    advances=policy.parent/'advances.csv';advances.write_text('Record,ID,Amount\nR1,A001,20\nR2,A001,5\nR3,B001,3\n',encoding='utf8');paths += [employees,advances]
    out=tmp_path/'case';c=PersonalContracts();primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=300)
    a=run();assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    cs.confirm_totals(out,SCHEME,rv.receipt_token(rv.state_of(cs.load_case(out))),'测试财务（虚构数据）')
    a=run();assert a.status=='OK',a.error
    details=json.loads((out/'commission_details.json').read_text(encoding='utf8'));s=details['settlement'];people={p['id']:p for p in s['people']}
    assert len(people)==3 and D(people['A001']['amount'])==D('29.4') and D(people['B001']['metrics']['over'])==3 and D(people['C001']['amount'])==0
    assert D(s['funding_bridge']['entitled'])==D('54.4') and D(s['residual'])==0
    wb=load_workbook(out/'result.xlsx',read_only=True,data_only=True)
    try:
        pr=list(wb['人员核算底稿'].values);assert len(pr)==4 and len(set(pr[0]))==len(pr[0])
        groups={(g,json.loads(v)[0],m):D(str(a)) for g,v,m,a in list(wb['分组汇总'].values)[1:]}
        assert groups['员工','A001','paid']==D('29.4') and groups['员工','B001','over']==3 and groups['员工','C001','paid']==0
        assert sum(a for (g,_,m),a in groups.items() if g=='合同' and m=='pay')==D('108.8')
        totals={r[0]:r[1] for r in wb['核算汇总'].values if r[0]}
        assert '项目字段汇总：净销售额' in totals and D(str(totals['人员字段汇总：预发合计']))==28
        assert '人员字段汇总：个人计奖系数' not in totals
    finally:wb.close()


def test_report_group_cannot_mix_or_guess_calculation_layers():
    import pytest
    from bonus_agent.adaptive_export import validate_layout,default_layout
    from bonus_core.engine.adaptive import ProgramError
    basis={'key_fields':['id'],'metric_fields':{'project_amount':'金额','shared':'共同字段'}}
    settlement={'person_basis':{'key_fields':['id'],'metric_fields':{'person_amount':'金额','shared':'共同字段'}}}
    layout=default_layout();layout['groups']=[{'label':'人员','by':[{'source':key('id')}],'metrics':['person_amount'],'rules':[]}]
    assert validate_layout(layout,basis,settlement)['groups'][0]['layer']=='person'
    g=layout['groups'][0];g['metrics']=['project_amount']
    with pytest.raises(ProgramError,match='其它层级'):validate_layout(layout,basis,settlement)
    g.pop('layer');g['metrics']=['shared']
    with pytest.raises(ProgramError,match='未唯一指向'):validate_layout(layout,basis,settlement)


class GroupedContracts(Contracts):
    def __init__(self):super().__init__();self.bad_gross=False;self.extra=[]

    def handle_units(self,data):
        reply=super().handle_units(data)
        for uid,u in data['units'].items():
            if u['text'].startswith('共享角色政策'):
                rid=uid+':1';self.extra.append(rid)
                reply['units'][uid]={'disposition':'operative','reason':'共享角色口径','clauses':[{'quote':u['text'],'meaning':'实际名单份额守恒','phase':'roster','kind':'policy'}]}
        self.extra=list(dict.fromkeys(self.extra));return reply

    def reply(self,msg):
        payload=json.loads(msg[-1]['content']);node=payload['current_node']
        if node=='adaptive/roster/outline':
            return {'groups':[{'id':k,'roles':{k:v['label']},'rules':[self.rid('roles')],'purpose':'独立角色合同'} for k,v in self.roster['roles'].items()],
                'global_rules':[self.rid('round'),*self.extra],'distribution_kind':'roles','person_program_required':False}
        if node.startswith('adaptive/roster/role_group/'):
            role=node.split('/')[-1];payload['current_node']='roster';local=[*msg[:-1],{'role':'user','content':json.dumps(payload,ensure_ascii=False)}]
            whole=super().reply(local);return {'roles':{role:whole['roles'][role]},'parameters':{role+'_rate':whole['parameters'][role+'_rate']},'schedules':{},'formula_bindings':{}}
        if node=='roster':return {'rounding':{'when':'after_sum','digits':2,'rules':[self.rid('round')]},'rules':[self.rid('round'),*self.extra], 'formula_bindings':{}}
        return super().reply(msg)


def test_large_role_rules_are_compiled_as_separate_role_groups(tmp_path):
    paths=_write_sources(tmp_path/'materials');p=paths[-1]
    p.write_text(p.read_text(encoding='utf8')+'\n'+'\n'.join(f'共享角色政策附项{i}：实名按实际名单，未分配资金单列。' for i in range(22)),encoding='utf8')
    c=GroupedContracts();primary=FakeLLM(c.primary,name='fixture-flash');primary.checker_llm=FakeLLM(c.reviewer,name='fixture-pro')
    out=tmp_path/'case';scenario=SimpleNamespace(execution=ADAPTIVE_MODE,files=[],rule_store=None)
    def run():return run_agent(primary,paths,out,scenario=scenario,period='2027-01',max_steps=300)
    a=run();assert a.status=='AWAITING_TOTAL_CONFIRMATION',a.error
    cs.confirm_totals(out,SCHEME,rv.receipt_token(rv.state_of(cs.load_case(out))),'测试财务');a=run();assert a.status=='OK',a.error
    calls=[json.loads(m[-1]['content'])['current_node'] for m in primary.calls]
    assert 'adaptive/roster/role_group/partner' in calls and 'adaptive/roster/role_group/service' in calls


def test_early_inventory_failure_does_not_discard_retained_original_rule_proofs():
    from bonus_agent.commission_chain import unchanged_rule_candidates
    from bonus_agent.recovery import fingerprint
    digest=fingerprint({'file':'policy.docx','where':'p2','text':'实际制度'})
    selected={'disposition':'operative','reason':'原件','clauses':[]}
    record={'file':'policy.docx','sha256':'unchanged','answer_key':fingerprint([]),'proposal':selected,
            'reviewer':'pro','review_receipt':{'status':'PASS','reviewer':'pro','output':fingerprint(selected)},
            'historical_task':'real-rule-review','historical_unit':'R1'}
    failed={'files':{'policy.docx':'unchanged'},'status':'FAILED','unchanged_rule_candidates':{digest:record},'adaptive_rule_unit_proofs':{}}
    assert unchanged_rule_candidates(failed,failed['files'],'pro')=={digest:record}
    assert unchanged_rule_candidates(failed,{'policy.docx':'changed'},'pro')=={}
    assert unchanged_rule_candidates(failed,failed['files'],'other-pro')=={}


def test_source_binding_epoch_is_independent_of_code_but_not_financial_revision():
    from bonus_agent.commission_chain import source_binding_epoch
    a={'files':{'data':'hash'},'source_order':['data'],'period':'2027-01','revision_id':'v1','active_rules':[{'id':'rule1'}],
       'questions':[{'id':'q','answer':'actual answer'}],'profile':'old code'}
    b=deepcopy(a);b['profile']='new code'
    assert source_binding_epoch(a)==source_binding_epoch(b)
    b['revision_id']='v2';assert source_binding_epoch(a)!=source_binding_epoch(b)
    b=deepcopy(a);b['questions'][0]['answer']='new decision';assert source_binding_epoch(a)!=source_binding_epoch(b)


def test_actual_authority_rule_proof_reuse_requires_the_same_financial_version():
    from bonus_agent.commission_chain import unchanged_rule_candidates
    from bonus_agent.recovery import fingerprint
    v={'id':'real-revision','field':'adaptive:r','statement':'本批实际新规则','owner':'scope_mapping'}
    source={'file':'财务正式规则修订','where':v['id'],'text':v['statement']}
    selected={'disposition':'operative','reason':'真实财务原文','clauses':[]}
    uid='Rrev_'+v['id'];candidate={'units':{uid:selected}}
    digest=fingerprint({**source,'authority':v,'phase':v['owner']})
    receipt={'status':'PASS','reviewer':'pro','output':fingerprint(candidate)}
    state={'files':{},'active_rules':[v],'adaptive_rule_sources':{uid:source},'specs':{'rule-task':candidate},
           'adaptive_rule_unit_proofs':{uid:{'task':'rule-task','digest':digest,'receipt':receipt,'proposal':selected,'answer_key':fingerprint([])}}}
    recovered=unchanged_rule_candidates(state,{},'pro')
    assert recovered[digest]['authority_id']==v['id'] and recovered[digest]['sha256']==fingerprint(v)
    stale={'files':{},'active_rules':[dict(v,statement='不同的确认')],'unchanged_rule_candidates':recovered}
    assert unchanged_rule_candidates(stale,{},'pro')=={}
