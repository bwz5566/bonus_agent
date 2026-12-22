"""内网网页服务：登录、角色、防伪码、上传、答复、多轮运行、确认、按模板计算、下载和操作记录。"""
import os
import json
from pathlib import Path

import pytest
import yaml

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from bonus_agent.llm import FakeLLM  # noqa: E402
from bonus_agent.web import create_app, safe_name  # noqa: E402
from tests.test_conflicts import CLAUSES, DATASET, F5, F6, _materials, rules  # noqa: E402

PW = "password-123"



def test_unreadable_comparison_does_not_hide_case_actions(env, monkeypatch):
    _, store, _, client, _ = env
    cid = store.create("核对附件", "alice")
    login(client, "alice")
    path = store.dir(cid) / "out" / "expected_check.txt"
    path.write_text("fictional data", encoding="utf8")
    original = Path.open
    def busy(p, *args, **kwargs):
        if p == path:
            raise PermissionError("private location")
        return original(p, *args, **kwargs)
    monkeypatch.setattr(Path, "open", busy)
    page = client.get(f"/cases/{cid}")
    assert page.status_code == 200 and "暂时无法读取" in page.text
    assert "private location" not in page.text and "fictional data" not in page.text


def test_candidate_and_temporary_reports_are_never_downloads(env):
    _, store, _, client, _ = env
    cid = store.create("交付核对", "alice")
    out = store.dir(cid) / "out"
    login(client, "alice")
    for rel in (".bonus-publish-test.tmp", ".basis_candidate_test/book.xlsx",
                "history/.bonus-archive-test/result.xlsx",
                ".result_candidate_tmp/details.json", ".results-temp/results.json"):
        path = out / rel
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(b"synthetic not approved")
        assert client.get(f"/cases/{cid}/dl/out/{rel}").status_code == 404
    assert ".bonus-publish-test.tmp" not in client.get(f"/cases/{cid}").text


def test_scheme_scoped_confirmation_requires_current_global_opinion_and_matching_receipts():
    from bonus_agent.recovery import fingerprint
    from bonus_agent.web import pending_basis_confirmations

    basis = {'pool': '50.00'}
    digest = fingerprint(basis)
    opinion = {'status': 'PASS', 'basis_digest': digest}
    reference = {'version': 'global', 'spec_state': 'valid', 'report': dict(opinion)}
    flow = {'enabled': True, 'waiting': 'S', 'basis': {'S': basis}, 'view_basis_version': 'global',
            'references': {'S': reference}, 'receipts': {
                'basis:S': {'version': 'scheme', 'payload': {'digest': digest}},
                'review:S': {'version': 'scheme', 'payload': dict(opinion)}}}
    record = {'rounds': [{'status': 'AWAITING_TOTAL_CONFIRMATION'}], 'workspace': {'workflow': flow}}
    assert list(pending_basis_confirmations(record)) == [('S', basis, digest)]
    for obj, field in ((reference, 'version'), (reference, 'spec_state'), (reference['report'], 'basis_digest'),
                       (flow, 'waiting'), (flow['receipts']['basis:S'], 'version'), (record['rounds'][0], 'status')):
        original = obj[field]
        obj[field] = 'stale'
        assert list(pending_basis_confirmations(record)) == []
        obj[field] = original


def test_external_pending_service_receipt_prevents_web_approval_and_launch(env):
    import json
    from tests.test_staged_workflow import make_workspace, reviewed, save_staged_case
    from bonus_agent.recovery import fingerprint
    from bonus_agent import case

    app, store, _, client, _ = env
    response = post(client, store, '/cases', {'name':'待核对用量','scenario':'other_bonus','award_target':'季度奖'})
    cid = response.headers['location'].split('/')[-1].split('?')[0]
    store.save_meta(cid, dict(store.meta(cid), controller='external'))
    directory = store.dir(cid)
    workspace = reviewed(make_workspace(directory / 'materials'))
    save_staged_case(workspace, directory / 'out')
    ledger = directory / '.model_budget' / 'usage.json'
    ledger.parent.mkdir(exist_ok=True)
    ledger.write_text(json.dumps(dict(version=1, actual_used_tokens=600, inflight_reserved_tokens=0,
                                      unconfirmed_reserved_tokens=2100)), encoding='utf8')
    page = as_(client, 'bob').get(f'/cases/{cid}').text
    assert '2,100' in page and '账单' in page and '确认本版本总额并继续人员分配' not in page
    args = {'scheme':'S','digest':fingerprint(workspace.workflow['basis']['S'])}
    reply = post(client, store, f'/cases/{cid}/confirm-totals', args, user='bob')
    assert reply.status_code == 409 and '核算服务' in reply.text
    assert not app.state.runner.jobs and not case.load_case(directory / 'out').get('total_confirmations')


@pytest.mark.parametrize('saved_wait', [False, True])
def test_staged_total_confirmation_requires_role_csrf_and_current_digest(env, monkeypatch, saved_wait):
    from tests.test_staged_workflow import make_workspace,reviewed,save_staged_case
    from bonus_agent.recovery import fingerprint
    from bonus_agent import case
    app,store,scripts,c,_=env
    response=post(c,store,'/cases',{'name':'分阶段核算','scenario':'other_bonus','award_target':'季度奖'})
    cid=response.headers['location'].split('/')[-1].split('?')[0]
    ws=reviewed(make_workspace(store.dir(cid)/'materials'));out=store.dir(cid)/'out'
    save_staged_case(ws,out)
    url=f'/cases/{cid}/confirm-totals'
    args={'scheme':'S','digest':fingerprint(ws.workflow['basis']['S'])}
    if saved_wait:
        record = case.load_case(out)
        flow = record['workspace']['workflow']
        flow['view_version'] = ws._flow().version()
        flow.pop('view_basis_version')
        flow['waiting'] = 'S'
        assert flow['view_version'] != flow['receipts']['review:S']['version']
        payload = flow['receipts']['review:S']['payload']
        payload['basis_digest'] = 'stale'
        case.save_case(out, record)
        assert '确认本版本总额并继续人员分配' not in as_(c, 'bob').get(f'/cases/{cid}').text
        payload['basis_digest'] = args['digest']
        case.save_case(out, record)
    assert post(c,store,url,args,user='alice').status_code==403
    as_(c,'bob')
    assert c.post(url,data={**args,'csrf':'invalid'}).status_code==403
    page=c.get(f'/cases/{cid}').text
    assert '确认本版本总额并继续人员分配' in page
    assert post(c,store,url,{**args,'digest':'stale'},user='bob').status_code==303
    assert wait(app,cid).status=='failed'
    assert 'approved:S' not in case.load_case(out)['workspace']['workflow']['receipts']
    starts=[]
    def run_after_approval(job,new=False,**kwargs):
        starts.append((job.cid,job.by,new))
        job.status='done'
    monkeypatch.setattr(app.state.runner,'_run',run_after_approval)
    assert post(c,store,url,args,user='bob').status_code==303
    assert wait(app,cid).status=='done'
    assert post(c,store,url,args,user='bob').status_code==303
    assert wait(app,cid).status=='done'
    assert len(starts)==1
    saved = case.load_case(out)
    assert saved['workspace']['workflow']['receipts']['approved:S']['payload']['by']=='李经理'
    assert len(saved['total_confirmations']) == 1
    assert sum(entry['action'] == '确认核算总额' for entry in store.audit_log(cid)) == 1


@pytest.fixture
def env(tmp_path):
    scripts = []
    app = create_app(tmp_path / "data", lambda: FakeLLM(scripts.pop(0)))
    store = app.state.store
    store.users.add("alice", PW, ["editor"], "张会计")
    store.users.add("bob", PW, ["approver"], "李经理")
    store.users.add("carol", PW, [])
    c = TestClient(app)
    c.sids = {}
    return app, store, scripts, c, _materials(tmp_path / "m")


def login(c, name, pw=PW):
    c.cookies.clear()
    return c.post("/login", data={"username": name, "password": pw}, follow_redirects=False)


def as_(c, name):
    """切换到某个用户（每个用户只登录一次，之后换回它的会话号）。"""
    if name not in c.sids:
        assert login(c, name).status_code == 303
        c.sids[name] = c.cookies.get("bonus_session")
    c.cookies.clear()  # 切换用户时避免同名 cookie 重复
    c.cookies.set("bonus_session", c.sids[name])
    return c


def post(c, store, url, data=None, files=None, user="alice"):
    as_(c, user)
    return c.post(url, data={"csrf": store.csrf(c.sids[user]), **(data or {})}, files=files, follow_redirects=False)


def wait(app, cid):
    app.state.runner.jobs[cid].thread.join(30)
    return app.state.runner.jobs[cid]


def test_new_case_menu_and_creation_use_only_supported_scenarios(env):
    import re
    _, store, _, client, _ = env
    # Unverified packs must not even be parsed when building the menu.
    unused = store.root / "scenarios" / "untested"
    unused.mkdir(parents=True)
    (unused / "scenario.yaml").write_text("bad: [", encoding="utf8")
    home = as_(client, "alice").get("/").text
    choices = re.search(r"<select name='scenario'>(.*?)</select>", home, re.S).group(1)
    allowed = ["sales_commission", "other_bonus"]
    assert re.findall(r"<option value='([^']*)'", choices) == allowed
    assert re.findall(r"href='/scenarios/([^']+)'", home) == allowed
    assert "第三事业群提成奖" in choices and "其他奖金计算（自适应）" in choices
    for sid in ("annual_bonus", "department_commission", "eng_dev_bonus", "untested", "", None):
        data = {"name": "旧页面"}
        if sid is not None:
            data["scenario"] = sid
        response = post(client, store, "/cases", data)
        assert response.status_code == 400 and "重新选择" in response.text
    assert not list((store.root / "cases").iterdir())
    for sid in allowed:
        data = {"scenario": sid, "name": "新建", "mode": "author", "period": "2026Q3", "memory": "1"}
        if sid == "other_bonus":
            data.update(award_target="业绩贡献奖", organization_scope="独立部门")
        response = post(client, store, "/cases", data)
        assert response.status_code == 303
        meta = store.meta(response.headers["location"].rsplit("/", 1)[1])
        assert meta["scenario"] == sid and meta["memory"] == (sid == "sales_commission")
        assert meta["organization_scope"] == ("第三事业群" if sid == "sales_commission" else "独立部门")


def test_retired_scenarios_keep_existing_cases_readable(env):
    _, store, _, client, _ = env
    for sid in ("annual_bonus", "department_commission", "eng_dev_bonus", None):
        cid = store.create("历史案卷", "张会计", sid)
        before = store.meta(cid)
        assert as_(client, "alice").get(f"/cases/{cid}").status_code == 200
        assert store.meta(cid) == before
        assert f"/cases/{cid}" in client.get("/").text


def test_award_in_wrong_scene_shows_the_fix_in_the_browser(env):
    _, store, _, client, _ = env
    as_(client, "alice")
    fields = {"csrf": store.csrf(client.sids["alice"]), "name": "业绩奖励",
              "scenario": "sales_commission", "award_target": "销售额业绩贡献奖"}
    response = client.post("/cases", data=fields, headers={"Accept": "text/html"})
    assert response.status_code == 400 and "text/html" in response.headers["content-type"]
    assert "案卷尚未创建" in response.text and "其他奖金计算（自适应）" in response.text
    assert "编制" in response.text and "清空“本次奖项”" in response.text
    assert not list((store.root / "cases").iterdir())


def test_historical_experience_can_be_searched_and_withdrawn_without_rewriting_financial_history(env):
    from bonus_agent.adaptive_memory import AdaptiveMemory,source_unit_key
    from bonus_agent.recovery import fingerprint
    app,store,_,client,_=env;sid='fictional_history_ui_test';scenario=store.root/'scenarios'/sid;scenario.mkdir(parents=True)
    (scenario/'scenario.yaml').write_text(yaml.safe_dump({'id':sid,'name':'虚构历史核验','execution':'sales_commission_v2'}),encoding='utf8')
    app.state.registry.home=store.root/'scenarios'
    path=scenario/'adaptive_memory.json';unit={'file':'test-policy.docx','where':'第6段','text':'按真实记录计算。'};files={unit['file']:'a'*64};key=source_unit_key(unit,files)
    proposal={'disposition':'operative','clauses':[{'quote':unit['text'],'meaning':'真实口径'}]}
    record={'status':'case_validated','source_sha':files[unit['file']],'proposal':proposal,'proposal_digest':fingerprint(proposal),'review_receipt':'fixture','profile':'fixture','period':'2027-01','at':1,'source_location':{'file':unit['file'],'where':unit['where']}}
    damaged={'status':'case_validated','proposal':None,'source_location':None,'at':'bad historical value'}
    path.write_text(json.dumps({'version':1,'scenario':sid,'sources':{key:record,'broken-entry':damaged},'repairs':{}},ensure_ascii=False),encoding='utf8')
    url=f'/scenarios/{sid}';page=as_(client,'bob').get(url)
    assert page.status_code==200 and '本批不会采用：历史原文解释格式不完整' in page.text
    page=client.get(url,params={'memory_search':'test-policy.docx'})
    assert page.status_code==200 and unit['where'] in page.text and key in page.text
    route=url+'/adaptive-memory/withdraw';payload={'entry':'sources:'+key,'reason':'此前规则理解错误'}
    assert post(client,store,route,payload,user='alice').status_code==403
    assert post(client,store,route,payload,user='bob').status_code==303
    mem=AdaptiveMemory(path,sid);assert mem.source_candidates({'R':unit},files)[0]=={}
    assert mem.data['sources'][key]['proposal']==proposal and mem.data['sources'][key]['withdrawn']['by']=='李经理'
    page=as_(client,'bob').get(url,params={'memory_search':'test-policy.docx'})
    assert '此前规则理解错误' in page.text and '已停用' in page.text


def test_rate_promise_shows_hint_and_does_not_start_or_save(env, monkeypatch):
    from bonus_agent.case import save_case
    app, store, _, client, _ = env
    cid = store.create('待补充', 'alice')
    out = store.dir(cid) / 'out'
    (store.dir(cid) / 'materials' / 'rules.txt').write_text('按名单核算', encoding='utf8')
    qs = [{'id':'a','text':'请选择销售团队的费率','options':['提供S2专项销售费率','按现有档'],
           'diagnosis':{'rate_reference':'按《销售.xlsx》的“费率”表'}}]
    (out/'questions.yaml').write_text(yaml.safe_dump(qs,allow_unicode=True), encoding='utf8')
    save_case(out, {'rounds':[{'n':1,'status':'NEEDS_CONFIRMATION','pending':['a']}],
                    'workspace':{'workflow':{'fixed_commission':{'status':'NEEDS_CONFIRMATION','questions':qs}}}})
    calls=[]
    monkeypatch.setattr(app.state.runner,'start',lambda cid,user,**kw:calls.append(cid))
    path=f'/cases/{cid}'
    client=as_(client,'alice')
    page=client.get(path).text
    assert '需要补充' in page and '<datalist' in page and '按《销售.xlsx》的“费率”表' in page
    for text in ('','稍后提供','S2','稍后提供附件'):
        res=post(client,store,path+'/answers',{'ans_a':'0','text_a':text,'resume':'1'})
        assert '请填写' in client.get(res.headers['location']).text
        assert not calls and not yaml.safe_load((out/'questions.yaml').read_text(encoding='utf8'))[0].get('answer')
    post(client,store,path+'/answers',{'ans_a':'0','text_a':'按《销售.xlsx》的“费率”表','resume':'1'})
    assert calls==[cid]
    saved=yaml.safe_load((out/'questions.yaml').read_text(encoding='utf8'))[0]
    assert saved['answer']=='提供S2专项销售费率；补充说明：按《销售.xlsx》的“费率”表'


def test_progress_distinguishes_approval_from_revision_and_reuse(tmp_path):
    from bonus_agent.web import Job, Runner, running_case_body
    from types import SimpleNamespace
    import json
    j=Job('id','u')
    def step(tool,result,tokens=0):
        Runner._step(j,tmp_path,len(j.steps)+1,SimpleNamespace(tool=tool,ok=True,result=json.dumps(result),
            args={'model_request_progress':{'used':1,'limit':10}},tokens_in=tokens,tokens_out=0,at='00:00:01'))
    step('adaptive/award_scope/1',{'reused':True})
    step('adaptive/rules/plan',{'batches':9,'local_rows':26,'retained':4})
    step('adaptive/rules/abcdef/独立复核',{'status':'REVISE','reason':'空列归属待修正'},1234)
    page=running_case_body('id',j,{'roles':[]})
    assert '待修正' in page and '1,234' in page and '0 / 9' in page
    assert '复用 1 组' in page and '26 行' in page
    step('adaptive/rules/abcdef',{'receipt':{'status':'PASS'}})
    page=running_case_body('id',j,{'roles':[]})
    assert '1 / 9' in page


def test_question_display_uses_the_latest_batch_effect(env):
    from bonus_agent.case import save_case

    _, store, _, client, _ = env
    cid = store.create('未触发事项', 'alice')
    out = store.dir(cid) / 'out'
    out.mkdir(exist_ok=True)
    (out / 'questions.yaml').write_text(yaml.safe_dump([{'id': 'q1', 'text': '端点归属待定'}]), encoding='utf-8')
    scope = {'question': 'identity', 'scheme': 'S'}
    workflow = {'view_basis_version': 'v1', 'applicability_questions': {'q1': scope},
                'batch_question_effects': {'q1': {**scope, 'version': 'v1', 'evidence': {'reason': '当前没有端点命中'}}}}
    rnd = {'n': 1, 'status': 'NEEDS_CONFIRMATION', 'pending': []}
    record = {'rounds': [rnd], 'workspace': {'workflow': workflow}}
    for version, pending, inactive in [('v1', [], True), ('v2', [], False), ('v1', ['q1'], False)]:
        workflow['view_basis_version'], rnd['pending'] = version, pending
        save_case(out, record)
        page = as_(client, 'alice').get(f'/cases/{cid}').text
        assert ('本期未触发' in page) == inactive
        assert ('当前没有端点命中' in page) == inactive
        assert ('等待答复' in page) != inactive


def test_answer_and_continue_waits_for_all_decisions_and_dispatches_only_once(env, monkeypatch):
    from bonus_agent.case import save_case
    app, store, _, client, _ = env
    cid = store.create('两项需要确认', 'alice')
    out = store.dir(cid) / 'out'
    (store.dir(cid) / 'materials' / 'rules.txt').write_text('本期按名单核算', encoding='utf8')
    questions = [{'id': k, 'text': k, 'options': ['采用本期口径']} for k in ['qa', 'qb']]
    (out / 'questions.yaml').write_text(yaml.safe_dump(questions), encoding='utf8')
    state = {'status': 'NEEDS_CONFIRMATION', 'questions': questions}
    save_case(out, {'rounds': [{'n': 1, 'status': 'NEEDS_CONFIRMATION', 'pending': ['qa', 'qb']}],
                    'workspace': {'workflow': {'fixed_commission': state}}})
    calls = []
    monkeypatch.setattr(app.state.runner, 'start', lambda cid, user, **kw: calls.append((cid, user)))
    page = as_(client, 'alice').get(f'/cases/{cid}').text
    assert '保存答复并继续核算' in page and '保存本次答复' in page
    url = f'/cases/{cid}/answers'
    partial = post(client, store, url, {'ans_qa': '0', 'resume': '1'})
    assert '还有 1 个' in client.get(partial.headers['location']).text
    assert not calls
    assert post(client, store, url, {'ans_qb': '0', 'resume': '1'}, user='bob').status_code == 403
    for _ in range(2):
        assert post(client, store, url, {'ans_qb': '0', 'resume': '1'}).status_code == 303
    assert calls == [(cid, '张会计')]
    assert [q['answer'] for q in yaml.safe_load((out / 'questions.yaml').read_text(encoding='utf8'))] == ['采用本期口径'] * 2


def test_newer_unfinished_checkpoint_takes_precedence_over_old_question_status(env):
    from bonus_agent.case import save_case
    _, store, _, client, _ = env
    cid = store.create('恢复核算进度', 'alice')
    out = store.dir(cid) / 'out'
    (store.dir(cid) / 'materials' / 'rules.txt').write_text('奖金规则', encoding='utf8')
    state = {'status': 'NEEDS_CONFIRMATION', 'checkpoint_at': 10, 'period': '202603'}
    save_case(out, {'rounds': [{'n': 1, 'status': 'NEEDS_CONFIRMATION'}],
                    'workspace': {'workflow': {'fixed_commission': state}}})
    cp = dict(state, status='RUNNING', checkpoint_at=20, events=[{'round': 2, 'node': 'reference_mapping'}])
    checkpoint = out / 'commission_checkpoint.json'
    checkpoint.write_text(json.dumps(cp), encoding='utf8')
    page = as_(client, 'alice').get(f'/cases/{cid}').text
    assert '第 2 轮' in page and '有未结束的核算记录' in page and '继续核算' in page
    assert '等财务答复' not in page
    assert '有未结束的核算记录' in client.get('/').text
    checkpoint.write_text(json.dumps(dict(cp, checkpoint_at=9)), encoding='utf8')
    assert '有未结束的核算记录' not in client.get(f'/cases/{cid}').text
    assert '等财务答复' in client.get('/').text


def test_exhausted_model_budget_stays_in_place_after_web_restart(tmp_path, monkeypatch):
    from bonus_agent.case import load_case, save_case
    from bonus_agent.llm import LLM

    requests = []
    monkeypatch.setattr('bonus_agent.llm.openai_client', lambda *args: requests.append(args))

    def llm():
        return LLM('mock', 'mock', 'https://example.invalid/v1', 'not-a-key')

    app = create_app(tmp_path, llm, max_tokens=150)
    store = app.state.store
    store.users.add('alice', PW, ['editor'])
    cid = store.create('旧案卷', 'alice')
    d = store.dir(cid)
    (d / 'materials' / 'policy.txt').write_text('提成奖按核算规则执行。', encoding='utf-8')
    saved = {'rounds': [{'n': 1, 'status': 'FAILED', 'usage': {'prompt_tokens': 130, 'completion_tokens': 20}}]}
    save_case(d / 'out', saved)

    for new in (False, True):
        if new:
            app = create_app(tmp_path, llm, max_tokens=150)
        client = TestClient(app)
        client.sids = {}
        assert post(client, app.state.store, f'/cases/{cid}/run', {'new': str(int(new))}).status_code == 303
        job = wait(app, cid)
        assert job.status == 'failed' and '案卷累计 tokens 用量 150 达到总上限 150' in job.message
        assert load_case(d / 'out') == saved
    assert not requests


def test_unlimited_case_tokens_preserve_the_ledger_and_other_cases(tmp_path):
    import json

    from bonus_agent.case import load_case, save_case
    from bonus_agent.web import Store

    store = Store(tmp_path)
    store.users.add('alice', PW, ['editor'])
    selected = store.create('解除上限的案卷', 'alice')
    ordinary = store.create('普通案卷', 'alice')
    ledger = {'version': 1, 'actual_used_tokens': 150, 'unconfirmed_reserved_tokens': 19, 'inflight_reserved_tokens': 0}
    saved = {'rounds': [{'n': 1, 'status': 'FAILED', 'usage': {'prompt_tokens': 130, 'completion_tokens': 20}}]}
    for cid in (selected, ordinary):
        d = store.dir(cid)
        (d / 'materials' / 'policy.txt').write_text('按季度实际金额核算。', encoding='utf-8')
        (d / '.model_budget').mkdir()
        (d / '.model_budget' / 'usage.json').write_text(json.dumps(ledger), encoding='utf-8')
        save_case(d / 'out', saved)

    app = create_app(tmp_path, lambda: FakeLLM([]), max_steps=0, max_tokens=150,
                     unlimited_case_tokens=[selected])
    client = TestClient(app)
    client.sids = {}
    note = '本案卷当前不设累计 token 上限'
    assert note in as_(client, 'alice').get(f'/cases/{selected}').text
    assert note not in client.get(f'/cases/{ordinary}').text
    for cid in (selected, selected, ordinary):
        assert post(client, store, f'/cases/{cid}/run').status_code == 303
        wait(app, cid)

    continued = load_case(store.dir(selected) / 'out')['rounds'][1:]
    assert len(continued) >= 2
    for rnd in continued:
        budget = rnd['usage']['budget']
        assert budget['max_tokens'] is None and budget['remaining_tokens'] is None
        assert budget['actual_used_tokens'] == 150 and budget['unconfirmed_reserved_tokens'] == 19
    other = app.state.runner.jobs[ordinary]
    assert other.status == 'failed' and '达到总上限 150' in other.message
    assert load_case(store.dir(ordinary) / 'out') == saved
    assert json.loads((store.dir(selected) / '.model_budget' / 'usage.json').read_text(encoding='utf-8')) == ledger


def test_web_rounds_confirm_and_template(env):
    app, store, scripts, c, m = env
    r = c.get("/cases/x", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login?next=/cases/x"     # 没登录先去登录页
    r = login(c, "alice", "wrong-password")
    assert "msg=" in r.headers["location"] and not c.cookies.get("bonus_session")
    assert as_(c, "carol").get("/").status_code == 200                       # 只读用户能看
    assert post(c, store, "/cases", {"name": "Q3"}, user="carol").status_code == 403
    as_(c, "alice")
    assert c.post("/cases", data={"name": "Q3", "csrf": "x"}).status_code == 403   # 防伪码不对
    r = post(c, store, "/cases", {"name": "2026 Q3 季度奖", "scenario": "other_bonus", "award_target": "季度奖"})
    fresh = r.headers["location"].split("/")[-1].split("?")[0]
    assert store.meta(fresh)['execution']=='adaptive'
    # The rest is the legacy-author/confirmed-template compatibility
    # journey; a new public case no longer chooses that historical runner.
    cid = store.create('历史自由编制季度奖','张会计')
    files = [("files", (p.name, p.read_bytes())) for p in sorted(m.iterdir())]
    assert post(c, store, f"/cases/{cid}/materials", files=files).status_code == 303
    assert post(c, store, f"/cases/{cid}/materials", files=[("files", ("a.exe", b"x"))]).status_code == 400
    # 第 1 轮：材料冲突，程序提问，不出结果
    scripts.append([{"tool": "record_facts", "args": {"facts": [F5, F6]}}, *CLAUSES, DATASET,
                    {"tool": "finish", "args": {"summary": "季度奖"}}])
    assert post(c, store, f"/cases/{cid}/run").status_code == 303
    job = wait(app, cid)
    assert job.status == "done" and "等答复" in job.message, job.message
    page = c.get(f"/cases/{cid}").text
    assert "等待答复" in page and "季度奖-计提比例" in page and "运行下一轮" in page
    r = post(c, store, f"/cases/{cid}/confirm", user="bob")      # 没有正式结果不能确认
    assert "不能确认" in c.get(r.headers["location"]).text
    as_(c, "alice")
    # 网页答复：选 6%，记录答复人
    post(c, store, f"/cases/{cid}/answers", {"ans_q1": "1"})
    q = yaml.safe_load((store.dir(cid) / "out" / "questions.yaml").read_text(encoding="utf-8"))
    assert q[0]["answer"].startswith("6%") and q[0]["answered_by"] == "张会计"
    # 第 2 轮：按答复写规则，出结果
    scripts.append([rules("6%"), {"tool": "trial_run"}, {"tool": "finish", "args": {"summary": "季度奖"}}])
    post(c, store, f"/cases/{cid}/run")
    job = wait(app, cid)
    assert "已出结果" in job.message, job.message
    page = c.get(f"/cases/{cid}").text
    assert "result.xlsx" in page and "第 2 轮" in page
    shown = [ln for ln in page.split("最新的在最上面")[1].split("</pre>")[0].splitlines() if ln.startswith("[")]
    assert len(shown) >= 2 and shown[0] > shown[-1]          # 运行记录倒序：最新的一步在最上面（刷新回到顶部也看得到）
    # 只有 approver 能确认；口径单逐条确认之前不能确认结果
    assert post(c, store, f"/cases/{cid}/confirm").status_code == 403
    r = post(c, store, f"/cases/{cid}/confirm", {"note": "已核对"}, user="bob")
    assert "口径单还有" in c.get(r.headers["location"]).text
    from bonus_agent import review as rv
    out = store.dir(cid) / "out"
    rows = rv.load(out)
    assert rows and "口径单" in c.get(f"/cases/{cid}").text
    assert post(c, store, f"/cases/{cid}/review", {f"st_{rows[0]['key']}": rv.OK}).status_code == 403   # 只有 approver 能标
    r = post(c, store, f"/cases/{cid}/review", {f"st_{rows[0]['key']}": rv.WRONG}, user="bob")
    assert "请写明哪里不对" in c.get(r.headers["location"]).text and rv.status(out)["confirmed"] == 0
    for sec in dict.fromkeys(f"{x['scheme']}|{x['section']}" for x in rows):       # 整节确认，可疑行单独确认
        post(c, store, f"/cases/{cid}/review", {"bulk": sec}, user="bob")
    flagged = [x for x in rows if x["flag"]]
    assert rv.status(out)["confirmed"] == len(rows) - len(flagged)
    post(c, store, f"/cases/{cid}/review", {f"st_{x['key']}": rv.OK for x in flagged}, user="bob")
    assert rv.status(out)["pending"] == []
    assert any(a["action"] == "口径单确认" for a in store.audit_log(cid))
    stale = post(c, store, f"/cases/{cid}/confirm", {"result_version": "old"}, user="bob")
    assert "此次没有确认" in c.get(stale.headers["location"]).text
    import re
    version = re.search(r"name='result_version' value='([0-9a-f]+)'",c.get(f"/cases/{cid}").text)[1]
    r = post(c, store, f"/cases/{cid}/confirm", {"note": "已核对","result_version": version}, user="bob")
    assert "已确认" in c.get(r.headers["location"]).text
    assert (store.dir(cid) / "out" / "template" / "manifest.yaml").exists()
    # 按模板计算本期数据（不调用大模型）
    data = [("files", ("数据.xlsx", (m / "数据.xlsx").read_bytes()))]
    r = post(c, store, f"/cases/{cid}/template", files=data)
    assert "已算出 1 个结果" in c.get(r.headers["location"]).text
    run = next((store.dir(cid) / "runs").iterdir())
    out = next(run.glob("result_*.xlsx"))
    assert c.get(f"/cases/{cid}/dl/runs/{run.name}/{out.name}").status_code == 200
    # 越界路径、案卷内部状态不能下载
    assert c.get(f"/cases/{cid}/dl/out/..%2Fmeta.json").status_code == 404
    assert c.get(f"/cases/{cid}/dl/out/case.json").status_code == 404
    assert c.get("/cases/../../etc").status_code == 404
    acts = [a["action"] for a in store.audit_log(cid)]
    for want in ("新建案卷", "上传材料", "运行下一轮", "本轮结束", "答复问题", "确认结果", "按模板计算", "下载"):
        assert want in acts, (want, acts)
    ans = next(a for a in store.audit_log(cid) if a["action"] == "答复问题")
    assert ans["user"] == "张会计" and ans["question"] == "q1"


def test_running_case_is_locked(env):
    app, store, scripts, c, m = env
    import threading
    gate = threading.Event()

    def slow():
        gate.wait(10)
        return FakeLLM([{"tool": "finish", "args": {"summary": "x"}}])
    app.state.runner.llm_factory = slow
    cid = store.create("t", "x")
    (store.dir(cid) / "materials" / "数据.xlsx").write_bytes((m / "数据.xlsx").read_bytes())
    post(c, store, f"/cases/{cid}/run")
    assert post(c, store, f"/cases/{cid}/run").status_code == 409
    assert post(c, store, f"/cases/{cid}/answers", {"ans_q1": "0"}).status_code == 409
    files = [("files", ("x.docx", b"x"))]
    assert post(c, store, f"/cases/{cid}/materials", files=files).status_code == 409
    gate.set()
    assert wait(app, cid).status in ("done", "failed")


def test_running_view_does_not_read_large_calculation_snapshots(env, monkeypatch):
    from bonus_agent import case
    from bonus_agent.web import Job

    app, store, _, client, _ = env
    cid = store.create('运行中的大案卷', 'alice')
    job = Job(cid, 'alice', message='正在恢复已保存的计算合同')
    job.steps.append('[07] coefficient_policy ✓')
    app.state.runner.jobs[cid] = job
    def forbidden(*args, **kwargs):
        pytest.fail('运行中页面不应反复读取完整案卷或扫描原始材料')
    monkeypatch.setattr(case, 'load_case', forbidden)
    monkeypatch.setattr(app.state.runner, 'period_report', forbidden)
    page = as_(client, 'alice').get(f'/cases/{cid}')
    assert page.status_code == 200
    assert '正在恢复已保存的计算合同' in page.text
    assert '[07] coefficient_policy ✓' in page.text
    assert f'/cases/{cid}/stop' in page.text
    assert "http-equiv='refresh'" not in page.text
    assert '/assets/case-progress.js' in page.text
    assert '正在处理' in client.get('/').text
    job.tokens = 12000
    job.message = '正在核对 <材料>'
    job.steps.extend(f'第 {i} 步' for i in range(8, 24))
    url = f'/cases/{cid}/progress'
    response = client.get(url)
    assert response.headers['cache-control'] == 'no-store'
    snapshot = response.json()
    assert snapshot['running'] and snapshot['can_stop']
    assert snapshot['fields']['message'] == job.message
    assert '12,000' in snapshot['fields']['tokens']
    assert snapshot['log'].splitlines() == list(reversed(job.steps[-15:]))
    seen = snapshot['cursor']
    job.cancel = True
    delta = client.get(url, params={'seen': seen}).json()
    assert not delta['can_stop'] and '已收到停止请求' in delta['fields']['cancel']
    assert 'log' not in delta
    job.steps.append('新记录')
    assert client.get(url, params={'seen': seen}).json()['log'].startswith('新记录')
    job.status = 'done'
    assert client.get(url).json() == {'running': False}


def test_progress_authorization_and_round_change(env):
    from bonus_agent.web import Job
    app, store, _, client, _ = env
    cid = store.create('异步更新', 'alice')
    path = f'/cases/{cid}'
    job = Job(cid, 'alice', message='<img src=x>', steps=['<label>'])
    app.state.runner.jobs[cid] = job
    assert client.get(path + '/progress', follow_redirects=False).status_code == 303
    viewer = as_(client, 'carol')
    assert viewer.get('/cases/notacase/progress').status_code == 404
    data = viewer.get(path + '/progress').json()
    assert not data['can_stop'] and 'csrf' not in data
    html = viewer.get(path).text
    assert '/stop' not in html and '&lt;img src=x&gt;' in html and '&lt;label&gt;' in html
    script = viewer.get('/assets/case-progress.js')
    assert script.status_code == 200 and 'javascript' in script.headers['content-type']
    assert 'location.reload' not in script.text
    assert post(client, store, path + '/stop', user='carol').status_code == 403
    current = Job(cid, 'alice', steps=['本轮新记录'])
    app.state.runner.jobs[cid] = current
    update = client.get(path + '/progress', params={'seen': data['cursor']}).json()
    assert update['log'] == '本轮新记录'
    assert post(client, store, path + '/stop', {'run_id': job.run_id}).status_code == 409
    assert not current.cancel
    current.status = 'failed'
    assert client.get(path + '/progress').json() == {'running': False}
    assert '/assets/case-progress.js' not in client.get(path).text


def test_live_case_browser_keeps_reader_position_and_releases_the_answer_form(env):
    """Optional Chromium regression. Serve every request from the isolated TestClient."""
    from urllib.parse import urlsplit
    from bonus_agent.web import Job
    api = pytest.importorskip("playwright.sync_api")
    app, store, _, client, _ = env
    as_(client, 'alice')
    cid = store.create('进度切换测试', 'alice')
    path = f'/cases/{cid}'
    job = Job(cid, 'alice', steps=[f'{i} 步 ' + '示例 ' * 55 for i in range(15)])
    app.state.runner.jobs[cid] = job
    calls = []

    def serve(route):
        url = urlsplit(route.request.url)
        if url.hostname != 'testserver' or route.request.method != 'GET':
            return route.abort()
        calls.append(url.path)
        response = client.get(url.path + '?' + url.query)
        route.fulfill(status=response.status_code, body=response.content, headers=dict(response.headers))

    with api.sync_playwright() as pw:
        executable = os.environ.get("BONUS_TEST_CHROMIUM") or pw.chromium.executable_path
        if not Path(executable).is_file():
            pytest.skip("Chromium unavailable")
        browser = pw.chromium.launch(executable_path=executable)
        try:
            page = browser.new_page(viewport={'width': 740, 'height': 410})
            page.route('**/*', serve)
            page.goto('http://testserver' + path)
            page.locator('summary').click()
            page.evaluate("""() => {
                const log = document.querySelector('pre');
                log.focus();
                log.scrollTop = 90;
                window.scrollTo(0, 115);
            }""")
            position = """() => [document.querySelector('details').open,
                document.querySelector('pre').scrollTop, scrollY]"""
            job.tokens = 1234
            job.steps.append('新记录 <img src=x>')
            page.wait_for_selector('#show-latest:visible', timeout=10000)
            assert page.evaluate(position) == [True, 90, 115]
            assert page.evaluate("document.activeElement.tagName") == 'PRE'
            assert '1,234' in page.locator('[data-progress=tokens]').inner_text()
            assert '新记录' not in page.locator('pre').inner_text()
            assert calls.count(path) == 1
            page.reload()
            assert page.evaluate(position) == [True, 90, 115]
            assert '新记录' in page.locator('pre').inner_text() and not page.locator('pre img').count()
            page.locator('summary').click()
            job.status, job.message = 'done', '已结束'
            page.locator('#progress-link').click()
            page.wait_for_selector('#case-live', state='detached')
            box = page.locator('textarea').first
            box.fill('未提交的答复')
            n = calls.count(path + '/progress')
            page.wait_for_timeout(3300)
            assert calls.count(path + '/progress') == n
            assert box.input_value() == '未提交的答复'
            assert calls.count(path) == 3
        finally:
            browser.close()


def test_large_cases_index_does_not_decode_saved_calculation_state(env, monkeypatch):
    from bonus_agent import case

    _, store, _, client, _ = env
    cid = store.create('有大量计算追溯的案卷', 'alice')
    with (store.dir(cid) / 'out' / 'case.json').open('wb') as f:
        f.truncate(32 * 1024 * 1024)
    store.audit(cid, 'alice', '本轮结束', round=4, status='AWAITING_TOTAL_CONFIRMATION')
    store.audit(cid, 'alice', '确认核算总额', scheme='S', digest='version')
    monkeypatch.setattr(case, 'load_case', lambda *a, **k: pytest.fail('首页不应解码大案卷'))
    response = as_(client, 'alice').get('/')
    assert response.status_code == 200
    assert '有大量计算追溯的案卷' in response.text
    assert '最近记录' in response.text and '总额已确认' in response.text


def test_total_confirmation_returns_before_local_recalculation_finishes(env, monkeypatch):
    import threading
    from bonus_agent import case

    app, store, _, client, _ = env
    cid = store.create('后台确认', 'bob')
    entered, release = threading.Event(), threading.Event()
    def slow_confirm(out, scheme, digest, by):
        assert scheme == 'S' and digest == 'exact-version' and by == '李经理'
        entered.set()
        release.wait(10)
        raise case.ConfirmError('本版逐项复算不一致')
    monkeypatch.setattr(case, 'confirm_totals', slow_confirm)
    monkeypatch.setattr(app.state.runner, '_run', lambda *a, **k: pytest.fail('核验失败不能开始人员模型请求'))
    try:
        url=f'/cases/{cid}/confirm-totals'
        args={'scheme':'S','digest':'exact-version'}
        response=post(client,store,url,args,user='bob')
        assert response.status_code==303
        assert entered.wait(3) and app.state.runner.running(cid)
        page=client.get(f'/cases/{cid}')
        assert page.status_code==200 and '总额确认' in page.text and '复算' in page.text
        assert post(client,store,url,args,user='bob').status_code==409
    finally:
        release.set()
    job=wait(app,cid)
    assert job.status=='failed' and '逐项复算不一致' in job.message
    assert not any(x['action']=='确认核算总额' for x in store.audit_log(cid))


def test_stop_during_total_confirmation_keeps_approval_without_starting_personnel(env, monkeypatch):
    import threading
    from bonus_agent import case

    app,store,_,client,_=env
    cid=store.create('确认中暂停', 'bob')
    entered,release=threading.Event(),threading.Event()
    def confirm(out,scheme,digest,by):
        entered.set();release.wait(10)
        return {'scheme':scheme,'digest':digest,'by':by,'status':'PASS'}
    monkeypatch.setattr(case,'confirm_totals',confirm)
    monkeypatch.setattr(app.state.runner,'_run',lambda *args,**kw:pytest.fail('停止后不得启动人员核算'))
    try:
        assert post(client,store,f'/cases/{cid}/confirm-totals',{'scheme':'S','digest':'v1'},user='bob').status_code==303
        assert entered.wait(3)
        assert post(client,store,f'/cases/{cid}/stop',user='alice').status_code==303
    finally:
        release.set()
    job=wait(app,cid)
    assert job.status=='done' and job.result=='APPROVED'
    acts=[x['action'] for x in store.audit_log(cid)]
    assert acts.count('确认核算总额')==1 and '运行下一轮' not in acts


def test_safe_name_and_passwords(tmp_path):
    assert safe_name("../../etc/方案.docx") == "方案.docx" and safe_name("C:\\x\\数据.xlsx") == "数据.xlsx"
    for bad in (".env.docx", "~$tmp.docx", "run.sh", ""):
        with pytest.raises(ValueError):
            safe_name(bad)
    from bonus_agent.web import Users
    u = Users(tmp_path / "users.yaml")
    u.add("a", PW, ["editor"])
    assert PW not in (tmp_path / "users.yaml").read_text(encoding="utf-8")
    assert u.check("a", PW)["roles"] == ["editor"] and u.check("a", "x") is None and u.check("b", PW) is None
    with pytest.raises(ValueError):
        u.add("a", "short", ["editor"])
    with pytest.raises(ValueError):
        u.add("a", PW, ["root"])
    u.add("李经理", PW, ["approver"])                       # 中文用户名也可以
    assert u.check("李经理", PW)["roles"] == ["approver"]
    if os.name != "nt":                   # Windows 没有 Unix 权限位
        assert oct(Path(tmp_path / "users.yaml").stat().st_mode)[-3:] == "600"


def test_login_logout_and_lockout(env):
    app, store, scripts, c, m = env
    r = login(c, "alice")
    assert r.status_code == 303 and "httponly" in r.headers["set-cookie"].lower()
    assert "张会计" in c.get("/").text and "退出" in c.get("/").text
    sid = c.cookies.get("bonus_session")
    assert c.post("/logout", data={"csrf": "x"}, follow_redirects=False).status_code == 403   # 退出也要防伪码
    r = c.post("/logout", data={"csrf": store.csrf(sid)}, follow_redirects=False)
    assert r.status_code == 303 and sid not in app.state.sessions
    c.cookies.set("bonus_session", sid)                       # 旧会话号作废
    assert c.get("/", follow_redirects=False).status_code == 303
    # 外部跳转地址不接受
    r = c.post("/login", data={"username": "alice", "password": PW, "next": "//evil.example"}, follow_redirects=False)
    assert r.headers["location"] == "/"
    # 连续输错 5 次：正确口令也暂停登录
    for _ in range(5):
        login(c, "bob", "wrong-password")
    assert "msg=" in login(c, "bob").headers["location"] and not c.cookies.get("bonus_session")
    # 会话过期
    login(c, "carol")
    sid = c.cookies.get("bonus_session")
    app.state.sessions[sid] = ("carol", 0)
    assert c.get("/", follow_redirects=False).status_code == 303


def test_chat_window(env):
    app, store, scripts, c, m = env
    cid = store.create("对话", "张会计")
    for p in m.iterdir():
        (store.dir(cid) / "materials" / p.name).write_bytes(p.read_bytes())
    scripts.append([{"tool": "record_facts", "args": {"facts": [F5, F6]}}, *CLAUSES, DATASET,
                    {"tool": "finish", "args": {"summary": "季度奖"}}])
    post(c, store, f"/cases/{cid}/run")
    wait(app, cid)
    # 对话里答复问题并修改：生成第 2 轮
    scripts.append([{"tool": "answer_question", "args": {"id": "q1", "answer": "按 6%"}}, rules("6%"),
                    {"tool": "reply", "args": {"text": "已按 6% 重新计算"}}])
    assert post(c, store, f"/cases/{cid}/chat", {"text": "按 6%"}).status_code == 303
    assert "已出结果" in wait(app, cid).message
    # 只是提问：直接回复，不生成新的一轮
    scripts.append([{"tool": "reply", "args": {"text": "奖金池是销售额合计的 6%"}}])
    post(c, store, f"/cases/{cid}/chat", {"text": "奖金池怎么来的？"})
    assert wait(app, cid).message == "已回复"
    chat = store.chat(cid)
    assert [x["role"] for x in chat] == ["agent", "user", "agent", "user", "agent"]
    assert "第 1 轮暂停" in chat[0]["text"]          # 每轮结束都在对话里交代
    assert "已按修改生成第 2 轮" in chat[2]["text"] and chat[4]["text"] == "奖金池是销售额合计的 6%"
    page = c.get(f"/cases/{cid}").text
    assert "奖金池怎么来的？" in page and "发送" in page and "第 2 轮" in page
    assert post(c, store, f"/cases/{cid}/chat", {"text": "x"}, user="carol").status_code == 403
    assert any(a["action"] == "对话" for a in store.audit_log(cid))


def test_failure_explained_with_retry(env):
    app, store, scripts, c, m = env
    from bonus_agent.failure import explain
    x = explain("智能体卡住了，已停止以免继续消耗 tokens：trial_run 连续 3 次失败，最后一次：错误：方案「Q」试算失败："
                "- [阻断] eval_error: min 没有可计算的明细行（回款明细）")
    assert "「试算」" in x["title"] and "没有对应的明细行" in x["title"] and "重试" in x["advice"]
    assert x["ask"] == "" and "min 没有可计算的明细行" in x["where"]
    assert "核对核算范围" in x["title"] and "已有材料" in x["advice"]
    assert "欠费" in explain("Error code: 400 - Arrearage")["title"]
    x = explain("智能体卡住了，已停止以免继续消耗 tokens：verify 连续 3 次失败，最后一次：错误：验算式算不出来：计算失败："
                "变量 v_ew 属于「员工」层级，不能在「个人」层直接引用（需要聚合）（位置：个人:E007）")
    assert "算不出来" in x["title"] and "没对上" not in x["title"] and "不需要你回答" in x["title"]   # 写法问题，不问财务
    cid = store.create("失败", "张会计")
    (store.dir(cid) / "materials" / "数据.xlsx").write_bytes((m / "数据.xlsx").read_bytes())
    scripts.append([{"tool": "trial_run"}] * 3)          # 同一失败达到预算即停止，外层不能重新开两轮
    post(c, store, f"/cases/{cid}/run")
    wait(app, cid)
    acts = [json.loads(x)["action"] for x in (store.dir(cid) / "audit.jsonl").read_text(encoding="utf-8").splitlines()]
    assert acts.count("自动接续") == 0 and acts.count("本轮结束") == 1
    assert sum("程序自动接着做" in m["text"] for m in store.chat(cid)) == 0
    page = c.get(f"/cases/{cid}").text
    assert "停止自动接续" in page and ">重试<" in page and "详细信息" in page
    said = store.chat(cid)[-1]["text"]                 # 对话里先说原因，再说需要什么帮助、想了解什么
    assert "停止自动接续" in said and "怎么继续：" not in said
    assert "下一步操作" in page
    assert "不需要你回答" in said and "想请你确认：" not in said
    assert "程序内部出错" in explain("'list' object has no attribute 'items'")["title"]
    # 上一轮没完成时发文字：作为说明接着做这一轮（不是只回答问题的对话）
    scripts.append([{"tool": "finish", "args": {"summary": "x"}}])
    post(c, store, f"/cases/{cid}/chat", {"text": "没有回款的销售单按 0 处理"})
    wait(app, cid)
    audit = (store.dir(cid) / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    assert "运行下一轮" in audit[-2] and any(m["text"] == "没有回款的销售单按 0 处理" for m in store.chat(cid))


def test_recorded_coverage_failure_is_explained_without_asking_finance(env):
    from bonus_agent.case import save_case
    app, store, scripts, c, _ = env
    cid = store.create('缺少规则执行', '张会计', period='2027-02')
    error = "有效规则尚未进入任何执行组件：R4:1 '当前库存快照用于2月全部订单；'；共 1 条"
    context = {'item': '提成奖 / 原文规则覆盖与主对象绑定 / 口径.md / 第6行 / 条款 R4:1',
               'identified': '已定位实际原文：《口径.md》第6行：当前库存快照用于2月全部订单；',
               'missing': error, 'impact': '本版主对象及总额的计算或复核尚未通过，不能确认总额或进入正式人员核算。'}
    save_case(store.dir(cid) / 'out', {'rounds': [{'n': 1, 'status': 'FAILED', 'error': error, 'failure_context': context}]})
    # A previously saved chat must become readable too, without rewriting the audit history.
    original = '第 1 轮没做完。本轮没有完成。\n已识别内容\n' + context['identified'] + '\n缺少或待确认\n' + error + '\n怎么继续：直接点「重试」'
    store.chat_add(cid, 'agent', '智能体', original)
    page = as_(c, 'alice').get(f'/cases/{cid}').text
    chat = page.split("<div class='chat'>", 1)[1].split("</section>", 1)[0]
    assert '口径.md' in chat and '不需要你回答' in chat
    assert '程序' in chat and '材料已经写明' in chat
    assert '怎么继续：' not in chat and 'R4:1' not in chat
    assert '下一步操作' in page and '>重试<' in page
    assert store.chat(cid)[0]['text'] == original


def test_concrete_program_failure_and_retry_guard_are_plain_in_chat_and_action_panel(env):
    from bonus_agent.case import save_case
    from bonus_agent.commission_chain import _adaptive_failure_context,workflow_manifest,ADAPTIVE_MODE
    app,store,scripts,c,_=env;cid=store.create('真实参考查找阻断','张会计',period='2027-02')
    diag={'identified':'source_cost/sum 没有可用匹配行','owner':'coefficient_policy','kind':'data','dataset':'source_cost','key':'["202702","A"]','rules':['U:1'],
          'details':{'failure_code':'lookup_empty','empty_reason':'filtered_out','source_row_count':18,'matched_before_filter':2,'selected_row_count':0,'usable_value_count':0,'null_value_count':0,
                     'match_values':{'contract':'A'},'local_attempts_exhausted':True,'blocked_without_request':True,'repeat_count':2}}
    state={'adaptive_rule_sources':{'U':{'file':'规则.md','where':'第3行','text':'按合同月查费用，并按制度处理缺值。'}},
           'specs':{'reference_mapping':{'datasets':{'source_cost':{'label':'费用参考明细'}}}}}
    context=_adaptive_failure_context(diag,state,workflow_manifest(ADAPTIVE_MODE))
    save_case(store.dir(cid)/'out',{'rounds':[{'n':1,'status':'FAILED','error':diag['identified'],'failure_context':context}]})
    store.chat_add(cid,'agent','智能体','第 1 轮没做完。旧消息')
    page=as_(c,'alice').get(f'/cases/{cid}').text
    chat=page.split("<div class='chat'>",1)[1].split('</section>',1)[0]
    assert all(v in chat for v in ('费用参考明细','18 条','按关联找到 2 条','全部排除','为什么会出现问题','程序应如何处理'))
    assert '怎么继续：' not in chat and '检查修复版本后续跑' in page and '单独重复点击不会解决原问题' in page


def test_material_period_mismatch_pauses_before_model_and_can_confirm_scope(env):
    app, store, scripts, c, _ = env
    cid = store.create('期间自测', '张会计', period='2027-03')
    files = [('files', ('口径说明.md', '本批核算期间为 2027-01~2027-03。\n历史明细用于累计取数。'.encode()))]
    # No model script is provided. This must be a local settings check, not a model error.
    assert post(c, store, f'/cases/{cid}/chat', {'text': '使用现有规则'}, files=files).status_code == 303
    job = wait(app, cid)
    assert job.result == 'NEEDS_SETTINGS' and job.status == 'done'
    said = store.chat(cid)[-1]['text']
    assert all(s in said for s in ('设置', '口径说明.md', '第1行', '2027-03', '2027Q1'))
    assert '怎么继续：' not in said
    page = c.get(f'/cases/{cid}').text
    assert '下一步操作' in page and '确认按当前期间核算' in page
    import re
    token = re.search(r"name='confirm_period' value='([^']+)'", page).group(1)
    scripts.append([{'tool': 'finish', 'args': {'summary': 'x'}}])
    assert post(c, store, f'/cases/{cid}/run', {'confirm_period': token}).status_code == 303
    assert wait(app, cid).result != 'NEEDS_SETTINGS'
    assert len(scripts) == 0


def test_replacing_material_during_period_check_shows_an_actionable_conflict(env, monkeypatch):
    from bonus_agent import case_preflight as pf
    app, store, scripts, c, _ = env
    cid = store.create('期间变更', '张会计', period='2027-03')
    path = store.dir(cid) / "materials" / "月份说明.md"
    path.write_text("核算期间：2027-04。", encoding="utf-8")
    as_(c, "alice")
    original = pf.parse_any
    def rewrite(p):
        doc = original(p)
        with p.open("a", encoding="utf-8") as f:
            f.write(" ")
        return doc

    with monkeypatch.context() as change:
        change.setattr(pf, "parse_any", rewrite)
        response = c.get(f"/cases/{cid}")
        assert response.status_code == 409
        assert "月份说明.md" in response.text and "文件保存完成" in response.text
        assert "确认按当前期间" not in response.text and str(path.parent) not in response.text
    page = c.get(f"/cases/{cid}")
    assert page.status_code == 200 and "2027-04" in page.text and "确认按当前期间核算" in page.text
    assert not scripts and not app.state.runner.jobs


def test_historical_material_is_not_a_period_setting_conflict(env):
    app, store, scripts, c, _ = env
    cid = store.create('单月核算', '张会计', period='2027-03')
    files = [('files', ('1-3月历史说明.md', '原始数据覆盖2027年1–3月；历史用于平均值。本批核算期间为2027-03。'.encode()))]
    scripts.append([{'tool': 'finish', 'args': {'summary': 'x'}}])
    assert post(c, store, f'/cases/{cid}/chat', files=files).status_code == 303
    assert wait(app, cid).result != 'NEEDS_SETTINGS'
    assert not scripts


def test_missing_period_can_adopt_explicit_material_period_without_starting_model(env):
    app, store, scripts, c, _ = env
    cid = store.create('未填写期间', '张会计', scenario='sales_commission')
    files = [('files', ('核算说明.md', '本批核算期间为2027-01~2027-09。'.encode()))]
    assert post(c, store, f'/cases/{cid}/chat', files=files).status_code == 303
    assert wait(app, cid).result == 'NEEDS_SETTINGS'
    page = c.get(f'/cases/{cid}').text
    assert '尚未填写核算期间' in page and '采用材料中的核算期间' in page
    assert '确认按当前期间核算' not in page
    import re
    token = re.search(r"name='adopt_period' value='([^']+)'", page).group(1)
    assert post(c, store, f'/cases/{cid}/period', {'period': '2027-01~2027-09', 'adopt_period': token}).status_code == 303
    assert store.meta(cid)['period'] == '2027-01~2027-09'
    assert wait(app, cid).result == 'NEEDS_SETTINGS' and not scripts
    updated=c.get(f'/cases/{cid}').text
    assert '采用材料中的核算期间' not in updated and '>开始核算<' in updated and '核算设置已保存，尚未开始计算' in updated


def test_commission_without_declared_or_selected_period_never_starts_model(env):
    app, store, scripts, c, _ = env
    cid=store.create('未明确期间','张会计',scenario='sales_commission')
    files=[('files',('制度.md','按实际销售金额计算。'.encode()))]
    assert post(c,store,f'/cases/{cid}/chat',files=files).status_code==303
    assert wait(app,cid).result=='NEEDS_SETTINGS'
    assert '材料中未找到明确的本次核算期间' in store.chat(cid)[-1]['text']


def test_reference_material_can_be_confirmed_locally_before_model_receives_inputs(env,tmp_path,monkeypatch):
    from tests.test_material_roles import mixed
    from bonus_agent.material_roles import reference_file_report,active_material_paths
    app,store,scripts,c,_=env
    cid=store.create('混合材料','张会计',scenario='sales_commission',period='2026-09')
    p=mixed(tmp_path/'incoming')
    files=[('files',(p.name,p.read_bytes())),('files',('policy.txt','本次仅使用真实订单销售数据。'.encode()))]
    assert post(c,store,f'/cases/{cid}/chat',{'text':'仅核算本次实际订单'},files=files).status_code==303
    assert wait(app,cid).result=='NEEDS_MATERIALS' and not scripts
    d=store.dir(cid);original=d/'materials'/p.name
    report=reference_file_report(original)
    page=c.get(f'/cases/{cid}').text
    assert '材料用途与原件核对' in page and '仅作参考，不参与计算' in page and '提成奖核算底稿' in page
    assert post(c,store,f'/cases/{cid}/material-role',{'name':p.name,'signature':report['signature'],'role':'reference_only'}).status_code==303
    assert original.read_bytes()==p.read_bytes()
    assert [v.name for v in active_material_paths(d)]==['policy.txt']
    # Observe the actual Runner input list, not only the UI label.
    seen=[]
    def record_input(llm,paths,out,**kwargs):
        assert kwargs['instruction']=='仅核算本次实际订单'
        seen.extend(paths);raise RuntimeError('test stops at actual agent admission')
    monkeypatch.setattr('bonus_agent.agent.run_agent',record_input)
    scripts.append([])
    assert post(c,store,f'/cases/{cid}/run').status_code==303
    wait(app,cid)
    assert [v.name for v in seen]==['policy.txt'] and not scripts


def test_distinct_duplicate_upload_names_do_not_overwrite_other_source(env):
    _,store,_,c,_=env;cid=store.create('同名资料','张会计',period='2026-09')
    files=[('files',('first/source.txt',b'order a')),('files',('second/source.txt',b'order b'))]
    assert post(c,store,f'/cases/{cid}/materials',files=files).status_code==303
    paths=list((store.dir(cid)/'materials').glob('*.txt'))
    assert len(paths)==2 and {p.read_bytes() for p in paths}=={b'order a',b'order b'}


def test_unreadable_excel_returns_actionable_material_status_without_provider(env):
    app,store,scripts,c,_=env;cid=store.create('损坏文件','张会计',scenario='sales_commission',period='2026-09')
    assert post(c,store,f'/cases/{cid}/chat',files=[('files',('data.xlsx',b'not workbook'))]).status_code==303
    assert wait(app,cid).result=='NEEDS_MATERIALS' and not scripts
    page=c.get(f'/cases/{cid}')
    assert page.status_code==200 and 'data.xlsx' in page.text and '尚未发送模型请求' in page.text


def test_upload_in_chat(env):
    app, store, scripts, c, m = env
    cid = store.create("附件", "张会计")
    files = [("files", (p.name, p.read_bytes())) for p in m.iterdir()]
    scripts.append([{"tool": "finish", "args": {"summary": "x"}}])
    assert post(c, store, f"/cases/{cid}/chat", {"text": "这是第一批材料"}, files=files).status_code == 303
    wait(app, cid)
    chat = store.chat(cid)
    assert chat[0]["text"].startswith("上传了材料：") and "这是第一批材料" in chat[0]["text"]
    assert sorted(p.name for p in (store.dir(cid) / "materials").iterdir()) == sorted(p.name for p in m.iterdir())
    post(c, store, f"/cases/{cid}/chat", {"expected": "1"}, files=[("files", ("期望.xlsx", (m / "数据.xlsx").read_bytes()))])
    assert "期望结果" in store.chat(cid)[-1]["text"] and (store.dir(cid) / "expected" / "期望.xlsx").exists()
    page = c.get(f"/cases/{cid}").text
    assert "<h2>材料</h2>" not in page and "已有材料" in page


def test_steps_written_while_running(env):
    app, store, scripts, c, m = env
    cid = store.create("过程", "张会计")
    (store.dir(cid) / "materials" / "数据.xlsx").write_bytes((m / "数据.xlsx").read_bytes())
    scripts.append([{"tool": "trial_run"}] * 3)
    post(c, store, f"/cases/{cid}/run")
    wait(app, cid)
    log = (store.dir(cid) / "out" / "running_steps.txt").read_text(encoding="utf-8")
    # 同一问题累计3次即止损，不能靠清空历史重复执行9次。
    assert log.count("行动：trial_run") == 3 and log.count("行动：（反思）") == 0 and "观察：" in log and "思考：" in log


def test_chat_text_is_citable_source(tmp_path):
    """财务在对话里贴的规则原文可以作为出处登记参数（file 写「财务对话」），没上传成文件也不会卡住。"""
    from bonus_agent.agent import CHAT_SOURCE, Workspace, _said
    from bonus_agent.auto import build_inventory
    from bonus_agent.llm import FakeLLM

    doc = tmp_path / "01_制度.md"
    doc.write_text("客服奖金按月发放。", encoding="utf-8")
    ws = Workspace(FakeLLM([]), build_inventory([doc]))
    ws.said = _said([{"role": "user", "text": "上传了期望结果：x.xlsx（只用于核对，不交给智能体）"},
                     {"role": "agent", "text": "好的"}], "在线客服300.00 800.00\n上限作用于用工折算后的最终金额", None)
    assert "期望结果" not in ws.said and "好的" not in ws.said
    out = ws.record_facts([{"name": "在线客服保障标准", "value": "300.00", "file": CHAT_SOURCE, "quote": "在线客服300.00"},
                           {"name": "在线客服上限", "value": "800.00", "file": "03_说明.pdf", "quote": "800.00"}])
    assert "已登记 1 条" in out and f"file 只能是：01_制度.md、{CHAT_SOURCE}" in out
    assert CHAT_SOURCE in ws.list_files() and "上限作用于用工折算后的最终金额" in ws.briefing()


def test_list_where_object_expected_is_tolerated(tmp_path):
    """模型把对象写成列表（[{"C1": "pool"}]、[{"name": "x", "expr": ...}]）时程序改回来；改不回来的报参数错，不让整轮崩掉。"""
    from bonus_agent.agent import _coerce_args
    assert _coerce_args("cover_clauses", {"items": [{"C1": "pool"}, {"C2": "tables.t"}]}) == {"items": {"C1": "pool", "C2": "tables.t"}}
    assert _coerce_args("cover_clauses", {"items": [{"id": "C1", "where": "pool"}]}) == {"items": {"C1": "pool"}}
    v = _coerce_args("set_rules", {"variables": [{"name": "n", "expr": "1", "scope": "个人"}]})["variables"]
    assert v == {"n": {"expr": "1", "scope": "个人"}}


def test_stringified_json_missing_closing_brace_is_repaired():
    """本地模型常把对象写成 JSON 字符串，还漏掉结尾的 }：补上并提示核对；补不好的说清是哪个参数、怎么改。"""
    from bonus_agent.agent import ToolError, _coerce_args, _missing_args
    out = _coerce_args("set_rules", {"variables": '{"a": {"scope": "个人", "expr": "f(\\"x}\\")"}, "b": {"expr": "[1"}'})
    assert out["variables"] == {"a": {"scope": "个人", "expr": 'f("x}")'}, "b": {"expr": "[1"}}
    assert "补上了结尾的括号" in out["_fixed"]
    with pytest.raises(ToolError, match="参数 variables 写成了 JSON 字符串"):
        _coerce_args("set_rules", {"variables": '{"a": {"expr": "1"} "b": 2}'})
    # 键没加引号（{1: 1.0}）、多余逗号：字符串里、整段参数里都能修；整段参数被截断的不补括号（不能当成写完了）
    from bonus_agent.agent import _fix_arguments
    out = _coerce_args("set_rules", {"tables": '{"d": {"kind": "lookup", "mapping": {1: 1.0, 2: 1.1,}, "desc": "x {3: 4}"}}'})
    assert out["tables"] == {"d": {"kind": "lookup", "mapping": {"1": 1.0, "2": 1.1}, "desc": "x {3: 4}"}}
    fixed = json.loads(_fix_arguments('{"tables": {"d": {"mapping": {1: 2}}}, a: true}'))
    assert fixed["tables"] == {"d": {"mapping": {"1": 2}}} and fixed["a"] is True and "键补了双引号" in fixed["_note"]
    assert "_invalid_json" in json.loads(_fix_arguments('{"tables": {"d": {"mapping": {1: 2}}'))
    msg = _missing_args("define_dataset", TypeError("Workspace.define_dataset() missing 1 required positional argument: 'sheet'"))
    assert msg.startswith("缺少必填参数 sheet")


def test_rejected_upload_keeps_existing_files(env, monkeypatch):
    """#8 新文件被拒（太大）时：原来的期望结果还在；一批材料里有一个被拒，整批都不写入。"""
    import bonus_agent.web as web
    app, store, scripts, c, m = env
    cid = store.create("上传", "张会计")
    post(c, store, f"/cases/{cid}/expected", files=[("files", ("期望.xlsx", b"old"))])
    monkeypatch.setattr(web, "MAX_UPLOAD", 10)
    r = post(c, store, f"/cases/{cid}/expected", files=[("files", ("新期望.xlsx", b"x" * 20))])
    assert r.status_code == 413
    assert [p.name for p in (store.dir(cid) / "expected").iterdir()] == ["期望.xlsx"]
    r = post(c, store, f"/cases/{cid}/materials", files=[("files", ("a.xlsx", b"ok")), ("files", ("b.xlsx", b"x" * 20))])
    assert r.status_code == 413 and not list((store.dir(cid) / "materials").glob("*.xlsx"))


def test_long_thought_is_shortened_in_history_only():
    """思考太长时，记进历史（之后每步都要重发）的只留开头；短的、不是 JSON 的原样保留。"""
    from bonus_agent.agent import HISTORY_THOUGHT_CHARS, _short_thought
    long = json.dumps({"thought": "想" * 1000, "tool": "trial_run", "args": {}}, ensure_ascii=False)
    got = json.loads(_short_thought(long))
    assert len(got["thought"]) < HISTORY_THOUGHT_CHARS + 20 and got["tool"] == "trial_run"
    short = json.dumps({"thought": "试算", "tool": "trial_run"}, ensure_ascii=False)
    assert _short_thought(short) == short and _short_thought("不是 JSON") == "不是 JSON"


def test_explain_missing_node_lists_similar_ids():
    # 模型要的对象不在这个上级下（U007 不属于 J01），提示里要列出带 U007 的已有节点，而不是只给“形如 全部”
    from bonus_agent.agent import _not_found_hint
    known = ["全部"] + [f"参与分配:J0{j}-U00{u}" for j in (1, 2, 3) for u in range(1, 9) if (j, u) != (1, 7)]
    msg = _not_found_hint("参与分配:J01-U007", known)
    assert "参与分配:J02-U007" in msg and "参与分配:J03-U007" in msg
    assert msg.index("J02-U007") < msg.index("J01-U001")
    assert "全部" in _not_found_hint("XYZ", known)


def test_failed_word_view_keeps_original_sources_but_explains_the_scope_in_plain_words():
    from bonus_agent.web import current_failure_context, render_diagnosis
    from bonus_agent.commission_chain import ADAPTIVE_MODE
    from bonus_agent.failure import explain
    q='设备维护奖按有效维护单数量核算'
    source={'file':'设备管理.docx','where':'1','text':q}
    fixed={'mode':ADAPTIVE_MODE, 'profile':'prior', 'status':'FAILED','award_target':'设备维护奖','error':'test',
           'adaptive_diagnostic':{'kind':'contract','owner':'scope_mapping','identified':'内部字段',
              'rules':['R7P1'],'details':{'blocked_without_request':True,'failure_code':'effective_repair_conflict',
              'actual_source_units':[dict(unit='R7P1',**source)],'task':'adaptive/rules/abcdef'}},
           'source_obligation_reconciliations':{'proof':{'unit':'R7P1','requested_source_interpretation':{'clauses':[{'quote':q}]}}},
           'adaptive_rule_sources':{'R7P1':source,'T3R2':{**source,'where':'设备管理.docx/P1.T1.R2.C1'}},
           'award_scope_contract':{'target':'设备维护奖','locations':{'T3':{'file':source['file'],'units':['R7P1','T3R2']}}}}
    ctx=current_failure_context({'error':'test'},fixed)
    view=explain('test',diagnosis=ctx)
    html=render_diagnosis(view['diagnosis'])
    assert '设备维护奖' in html and '设备管理.docx' in html and '同一张表' in html and '第2行' in html
    assert ctx['version_changed'] and '程序已更新' in view['advice']
    assert '内部字段' not in html
    fixed['award_scope_contract']['locations']['T3']['units']=['R7P1']
    assert not current_failure_context({'error':'test'},fixed).get('version_changed')


def test_incomplete_usage_reports_the_actual_batch_without_guessing_amount_or_retry():
    from bonus_agent.web import current_failure_context
    from bonus_agent.failure import incomplete_usage_context, retryable
    error='模型请求用量未确认，已保留 12600 tokens 估算额度'
    data=dict(request_task='adaptive/award_scope/8',unconfirmed_reserved_tokens=31000,
              request_failure=dict(type='InvalidUsage',response_received=True,model='review-model'))
    expected=incomplete_usage_context(error,data)
    assert '第 8 批' in expected['item'] and '12,600' in expected['impact']
    assert '31,000' not in expected['impact'] and not retryable(error)
    assert not incomplete_usage_context(error,dict(data,request_failure={'type':'ReadTimeout'}))
    fixed=dict(error=error,status='FAILED',repair_tickets={'t':dict(kind='execution_stop',diagnostic={'identified':error},
               attempts=[dict(round=3,evidence=data)])})
    assert current_failure_context(dict(n=3,error=error),fixed)==expected
    assert not current_failure_context(dict(n=4,error=error),fixed)
