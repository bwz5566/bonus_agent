"""Extra clauses, role domains and complete roster identities in the monthly path."""
from types import SimpleNamespace

import pytest

from bonus_agent import commission_grid as grid, commission_grid_review as review
from bonus_agent.commission_calculation import _parse_shares


def catalog(*texts):
    return SimpleNamespace(blocks={f'R{i}':dict(file='制度.md',where=f'第{i}行',text=t)
                                   for i,t in enumerate(texts,1)})


@pytest.mark.parametrize('text', [
    '单个项目最终可分配金额不得超过5000元。', '每名员工奖金上限为基本工资的两倍。',
    '按原毛利率计算。另每月最高发放 2 万元。', '团队提成按季度封顶。', '保底金额另取协议价。'])
def test_unsupported_limits_cannot_bypass_monthly_scope(text):
    with pytest.raises(grid.Unsupported,match='制度.md.*第2行'):
        review.source_coverage(catalog('项目按阶梯提成计算',text))


def test_unclassified_text_keeps_source_and_is_never_lost():
    cat=catalog('按毛利率计算','没有命中任何现有分类的约定','发放前先联系业务部门','逾期应收款比例')
    routes,remaining=review.source_coverage(cat)
    assert set(routes)|set(remaining)==set(cat.blocks)
    assert 'coefficient_policy' in routes['R1']
    assert remaining['R2']==cat.blocks['R2']
    assert not set(routes)&set(remaining)
    with pytest.raises(grid.Unsupported,match='R2'):
        review.validate_coverage_response(remaining,dict(status='PASS',reason='均已处理',decisions={}))
    with pytest.raises(grid.Unsupported,match='R2'):
        review.validate_coverage_response(remaining,dict(status='PASS',reason='均已处理',
            decisions={k:'unsupported' for k in remaining}))


def test_region_choices_are_physical_labels_not_age_headings():
    single=SimpleNamespace(rows=[['','新项目','老项目'],['销售执行人','35','30']])
    dual=SimpleNamespace(rows=[['','新项目','老项目'],['销售执行人','40 非南方區\n42.5 南方區','35 非南方區\n40 南方區']])
    assert grid.role_variants(single)==['']
    assert grid.role_variants(dual)==['非南方區','南方區']
    dual.rows[1][2]='35 其他区\n40 南方區'
    with pytest.raises(grid.Unsupported):
        grid.role_variants(dual)


def test_full_identity_in_english_is_not_stripped_or_combined():
    names=['王敏 Alice','王敏 Bob']
    parts=_parse_shares('王敏 Alice 40%，王敏 Bob 60%',names,{},dict(text_precedence=True),'Q2')
    assert [n for n,_ in parts]==names
    assert sum(p for _,p in parts)==1
    assert _parse_shares(None,[names[1]],dict(default_share=1),{},'O3')==[(names[1],1)]


def test_scope_review_is_bounded_resumable_and_rechecks_changed_sources():
    from bonus_agent.adaptive_audit import VERSION
    from bonus_agent.recovery import fingerprint
    cat=catalog(*['补充说明'+str(i) for i in range(26)])
    calls=[]
    state={'identity':'demo','events':[],'business_scope':{},'receipts':{}}
    def ask(model,task,data,prompt,**kwargs):
        assert kwargs['review'] and kwargs['think']
        calls.append((task,list(data['sources']),kwargs.get('feedback')))
        assert len(data['sources'])<=24
        decisions={k:'roster' if k=='R1' else 'context' for k in data['sources']}
        if len(calls)==1:decisions.pop('R1')
        if len(calls)==3:raise TimeoutError
        result={'status':'PASS','reason':'test fixture','decisions':decisions}
        state['events'].append(dict(node=task+'/独立复核',status='PASS',result=result,
            request=dict(semantic_review_policy=VERSION,thinking=True,reasoning_effort='high',simulated=True)))
        return result
    def compiler():
        return review.GridCompiler(cat,'202701',state,({}, {}, [], {}, {}),ask,None,
            SimpleNamespace(name='test-reviewer'),lambda *a:None,lambda *a:pytest.fail())
    with pytest.raises(TimeoutError):compiler().cover_sources()
    assert 'R1' in calls[1][2]['problem']
    engine=compiler()
    covered=engine.cover_sources()
    assert [len(call[1]) for call in calls]==[24,24,2,2]
    assert len(covered['routes'])==26
    assert engine.supplemental=={'roster':{'R1':cat.blocks['R1']}}
    assert compiler().cover_sources()==covered and len(calls)==4
    cat.blocks['R26']['text']='补充说明有变化'
    assert fingerprint(compiler().cover_sources())!=fingerprint(covered)
    assert len(calls)==5 and calls[-1][1]==['R25','R26']
    next(iter(state['grid_scope_reviews'].values()))['response']['decisions']['R1']='context'
    assert compiler().cover_sources()['routes']['R1']==['roster']
    assert len(calls)==6


def test_monthly_basis_rejects_unhandled_cap_before_any_model_or_calculation():
    state={'identity':'demo','events':[],'business_scope':{}}
    engine=review.GridCompiler(catalog('销售业绩达标后，每笔提成不得超过5000元'), '202701',state,
        ({}, {}, [], {}, {}),lambda *a,**k:pytest.fail(),None,None,lambda *a:None,None)
    with pytest.raises(grid.Unsupported,match='不得超过5000元'):
        engine.build_basis()
    assert 'adaptive_basis_contract' not in state


def test_partial_or_inconclusive_response_cannot_authorize_context():
    state={'identity':'demo','events':[],'business_scope':{}}
    engine=review.GridCompiler(catalog('补充事项'), '202701',state,({}, {}, [], {}, {}),
        lambda *a,**k:{'status':'PASS','reason':'仅说明','decisions':{'R1':'context'}},
        None,SimpleNamespace(name='test-reviewer'),lambda *a:None,None)
    with pytest.raises(review.ChainError,match='缺少独立审核回执'):engine.cover_sources()
    assert not state['grid_scope_reviews']
