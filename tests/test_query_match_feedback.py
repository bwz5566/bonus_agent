"""Reject invalid range syntax with actual evidence, never approve a guessed data window."""
from copy import deepcopy
from decimal import Decimal
from fractions import Fraction
import json
from types import SimpleNamespace

import pytest
from hypothesis import given, settings, strategies as st

from bonus_agent import case as cases, commission_revision
from bonus_agent.adaptive_sources import compile_inputs
from bonus_agent.agent import run_agent
from bonus_agent.commission_chain import ADAPTIVE_MODE
from bonus_agent.llm import FakeLLM
from bonus_core.engine.adaptive import CalculationProgram, Context, Dataset, ProgramError, Record
from test_adaptive_commission_workflow import Contracts, _write_sources
from test_adaptive_program import fixture, fld, key, op, query as make_query


@pytest.mark.parametrize('dependency,first,second', [
    ('key', Decimal('1.00'), Decimal('1')), ('ref', Decimal('-0'), Decimal('0')),
])
def test_lookup_uses_printed_identifier_when_expression_concatenates_a_number(dependency, first, second):
    c, ds, parameters, plan, _ = fixture()
    p = CalculationProgram(compile_inputs(c, ds, parameters, {}, period='2027-01'), plan, '2027-01')
    p._population_rows = tuple(
        Record({'id': 'ID' + str(code), 'pay': Decimal(amount)}, f'line{i}')
        for i, (code, amount) in enumerate(((first, 10), (second, 25)))
    )
    q = make_query('$population', 'sum', fld('pay'), match={'id': op('concat', 'ID', {dependency: 'tag'})})['query']
    for code, expected, source in [(first, 10, 'line0'), (second, 25, 'line1'), (first, 10, 'line0')]:
        ctx = Context(keys={'tag': code}, metrics={'tag': code}, trace=[])
        assert p.query(q, ctx) == expected
        assert ctx.trace[-1]['rows'] == [source]


@settings(max_examples=30, deadline=None)
@given(st.lists(st.sampled_from(['1', '1.00', '0', '-0', '0.0', '2.50', '2.5']), min_size=2, max_size=18))
def test_cached_query_agrees_with_fresh_lookup_and_evidence(codes):
    c, ds, params, plan, _ = fixture()
    p = CalculationProgram(compile_inputs(c, ds, params, {}, period='2027-01'), plan, '2027-01')
    rows = tuple(Record({'tag': tag, 'fee': Decimal(i)}, f'row{i}')
                 for i, tag in enumerate(sorted(set(codes)), 1))
    p._population_rows = rows
    q = make_query('$population', 'sum', fld('fee'), match={'tag': op('concat', key('tag'))})['query']
    for code in codes:
        ctx = Context(keys={'tag': Decimal(code)}, trace=[])
        # A row-local query always bypasses cross-project result reuse.
        fresh = Context(keys=ctx.keys, trace=[], row=rows[0])
        assert p.query(q, ctx) == p.query(q, fresh)
        assert ctx.trace == fresh.trace


def test_lookup_distinguishes_text_literal_from_decimal_in_the_same_filter():
    c, ds, parameters, plan, _ = fixture()
    p = CalculationProgram(compile_inputs(c, ds, parameters, {}, period='2027-01'), plan, '2027-01')
    p._population_rows = (Record({'id': '1', 'pay': Decimal(30)}, 'text'), Record({'id': Decimal(1), 'pay': Decimal(40)}, 'number'))
    for code, expected in [('1', 30), (Decimal(1), 40)]:
        q = make_query('$population', 'sum', fld('pay'), where=op('eq', fld('id'), code))['query']
        assert p.query(q, Context()) == expected


def test_rebinding_person_sources_invalidates_old_lookup_results_and_row_index():
    c, ds, parameters, plan, _ = fixture()
    p = CalculationProgram(compile_inputs(c, ds, parameters, {}, period='2027-01'), plan, '2027-01')
    p.prepare_population()
    q = make_query('collection', 'unique', fld('ratio'), match={'agreement': key('agreement')})['query']
    assert p.query(q, Context(keys={'agreement': '0007'})) == Decimal('.8')
    c.sheets['S3'].rows[1:] = [('0008', '45%'), ('0007', '70%')]
    p.inputs = compile_inputs(c, ds, parameters, {}, period='2027-01')
    assert p.query(q, Context(keys={'agreement': '0007'})) == Decimal('.7')
    ctx = Context(keys={'agreement': '0008'}, trace=[])
    assert p.query(q, ctx) == Decimal('.45')
    assert ctx.trace[-1]['rows'] == ['quality.xlsx/status!2']


def test_index_lookup_does_not_link_boolean_to_numeric_identifier():
    c, ds, parameters, plan, _ = fixture()
    p = CalculationProgram(compile_inputs(c, ds, parameters, {}, period='2027-01'), plan, '2027-01')
    rows = (Record({'key': True, 'pay': Decimal(1)}, 'flag'), Record({'key': Decimal(1), 'pay': Decimal(2)}, 'amount'))
    p._population_rows = rows
    for name in ('$population', '$project'):
        for code, expected in [(True, 1), (Decimal(1), 2)]:
            q = make_query(name, 'sum', fld('pay'), match={'key': code})['query']
            assert p.query(q, Context(project_rows=rows)) == expected


def test_relationship_precheck_rejects_a_boolean_even_when_it_equals_the_number_one():
    from bonus_agent.adaptive_sources import check_relationships
    data = {
        'left': Dataset({'flag': {'kind': 'bool'}}, (Record({'flag': True}, 'left!2'),)),
        'right': Dataset({'id': {'kind': 'number'}}, (Record({'id': Decimal(1)}, 'right!2'),)),
    }
    link = {'fields': ['flag'], 'target': 'right', 'target_fields': ['id'], 'cardinality': 'exactly_one', 'rules': []}
    with pytest.raises(ProgramError) as error:
        check_relationships(data, {'left': {'relationships': [link]}})
    assert error.value.details['actual_matches'] == []
    assert error.value.details['key'][0] is True
    link['cardinality'] = 'optional_unique'
    assert check_relationships(data, {'left': {'relationships': [link]}})['left:0']['optional_missing'] == 1


def test_query_cache_preserves_exact_arithmetic_and_actual_trace_per_context():
    c,ds,parameters,plan,_=fixture()
    p=CalculationProgram(compile_inputs(c,ds,parameters,{},period='2027-01'),plan,'2027-01')
    p.prepare_population()
    q={'dataset':'$population','aggregate':'sum','match':{'office':{'key':'office'}},'value':{'field':'revenue'},'empty':'zero','nulls':'error'}
    a=Context(keys={'office':'N','irrelevant':'p1'},trace=[]);b=Context(keys={'office':'N','irrelevant':'p2'},trace=[])
    first=p.query(q,a);size=len(p._query_cache)
    assert p.query(q,b)==first and len(p._query_cache)==size and a.trace==b.trace
    p.query(q,Context(keys={'office':'N'},trace=None),exact=True)
    assert len(p._query_cache)>size
    assert p.query(q,Context(keys={'office':'S'}))!=first
    p.prepare_population();assert not p._query_cache



def test_filter_reuses_decisions_only_within_a_query_and_keeps_every_source(monkeypatch):
    c,ds,params,plan,_=fixture()
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='2027-01'),plan,'2027-01')
    p._population_rows=tuple(Record({'month':m,'amount':Decimal(i+1)},f'row{i}')
                             for i,m in enumerate(['202612','202701','202702','202701']*50))
    period=key('cutoff')
    predicate=op('and',op('eq',op('year',fld('month')),op('year',period)),op('le',fld('month'),period))
    q=make_query('$population','sum',fld('amount'),where=predicate,empty='zero')['query']
    run=p.eval
    hits=[]
    def counting(expr,ctx,*,exact=False):
        if expr is predicate:
            hits.append((ctx.keys['cutoff'],exact))
        return run(expr,ctx,exact=exact)
    monkeypatch.setattr(p,'eval',counting)
    for cutoff,exact in [('202701',False),('202702',False),('202701',True)]:
        ctx=Context(keys={'cutoff':cutoff},trace=[])
        selected=[r for r in p._population_rows if '202701'<=r.values['month']<=cutoff]
        value=p.query(q,ctx,exact=exact)
        assert value==sum(r.values['amount'] for r in selected)
        assert isinstance(value,Fraction if exact else Decimal)
        assert ctx.trace[-1]['rows']==[r.source for r in selected]
        assert [item['value'] for item in ctx.trace[-1]['items']]==[r.values['amount'] for r in selected]
        assert hits.count((cutoff,exact))==3


def test_filter_cache_never_hides_types_signed_zero_or_late_row_errors():
    c,ds,params,plan,_=fixture()
    p=CalculationProgram(compile_inputs(c,ds,params,{},period='2027-01'),plan,'2027-01')
    def select(values,where):
        ctx=Context(project_rows=tuple(Record({'x':x},str(i)) for i,x in enumerate(values)))
        return [r.values['x'] for r,_ in p.selected_rows(
            {'dataset':'$project','match':{},'where':where},ctx)]
    assert select([True]*40+[1],op('eq',fld('x'),True))==[True]*40
    assert len(select([Decimal('0')]*40+[Decimal('-0')],op('eq',op('concat',fld('x'),'!'),'0!')))==40
    assert len(select([Decimal('1.00')]*40+[Decimal('1')],op('eq',op('concat',fld('x'),'!'),'1.00!')))==40
    with pytest.raises(ProgramError,match='分母为零'):
        select([2]*40+[0],op('gt',op('div',1,fld('x')),0))


@settings(max_examples=35,deadline=None)
@given(st.lists(st.tuples(st.integers(-3,3),st.one_of(st.none(),st.text(max_size=3))),min_size=20,max_size=90))
def test_filter_decisions_match_uncached_lazy_selection(values):
    p=object.__new__(CalculationProgram)
    ctx=Context(project_rows=tuple(Record({'n':x,'text':v},str(i)) for i,(x,v) in enumerate(values)))
    where=op('and',op('ne',fld('n'),0),op('gt',op('div',1,fld('n')),0),
             op('not',op('is_missing',fld('text'))),op('ne',op('casefold',fld('text')),'a'))
    for exact in (True,False):
        expect=[r.source for r in ctx.project_rows if p.eval(where,Context(row=r),exact=exact)]
        found=[r.source for r,_ in p.selected_rows({'dataset':'$project','match':{},'where':where},ctx,exact=exact)]
        assert found==expect


@pytest.mark.parametrize("dataset", ["$project", "$population", "orders"])
def test_invalid_match_preserves_equalities_and_history_boundaries(dataset):
    cat, specs, params, plan, _ = fixture()
    inputs = compile_inputs(cat, specs, params, {}, period="202701")
    metric = plan["metrics"]["sales_net"]
    metric["rules"] = ["A:1"]
    query = metric["expr"]["query"]
    query.update(dataset=dataset, where=op("eq", fld("office"), key("office")),
                 match={"agreement": key("agreement"), "month": {"$gte": "202612", "$lte": "202701"},
                        "revenue": {"$ne": 0}})
    before = deepcopy(query)
    with pytest.raises(ProgramError) as caught:
        CalculationProgram(inputs, plan, "2027-01")
    error = caught.value
    assert query == before
    assert error.owner == "project_policy" and error.dataset == dataset
    assert error.metric == "sales_net" and error.rules == ["A:1"]
    assert "query.match" in str(error) and "where" in str(error)
    detail = error.details
    assert detail["failure_code"] == "query_match_comparison"
    assert detail["comparison_fields"] == {"month": ["$gte", "$lte"], "revenue": ["$ne"]}
    assert detail["where_example_only"] == op("and", op("ge", fld("month"), "202612"),
                                             op("le", fld("month"), "202701"), op("ne", fld("revenue"), 0))
    assert "历史" in detail["scope_warning"]
    assert "保留" in detail["action"] and "分组" in detail["action"]
    json.dumps(error.diagnostic(), allow_nan=False)
    # The same syntax on the wrong scope still omits history. The engine must
    # never silently replace the chosen dataset or its filter.
    query.update(match={"agreement": key("agreement")},
                 where=op("and", before["where"], detail["where_example_only"]))
    baseline = deepcopy(query)
    result = CalculationProgram(inputs, plan, "2027-01").basis()
    assert query == baseline
    totals = {r["key_values"]["agreement"]: r["metrics"]["sales_net"] for r in result["projects"].values()}
    assert totals == {"0007": 1200, "0008": 1799 if dataset == "orders" else 800}


@pytest.mark.parametrize("match", [
    {"$and": [{"month": {"$gte": "202612"}}, {"revenue": {"$ne": 0}}]},
    {"$or": [{"month": {"$lte": "202701"}}]},
    {"month": {"$gte": {"field": "start"}}},
    {"month": {"$gte": "202601", "$unknown": "202701"}},
    {"month": {"$ne": None}},
    {"month": {"$gte": "202612"}, "revenue": {"$unknown": 0}},
])
def test_no_executable_suggestion_for_ambiguous_predicates(match):
    cat, specs, params, plan, _ = fixture()
    inputs = compile_inputs(cat, specs, params, {}, period="202701")
    plan["metrics"]["sales_net"]["expr"]["query"]["match"] = deepcopy(match)
    with pytest.raises(ProgramError) as caught:
        CalculationProgram(inputs, plan, "2027-01")
    details = caught.value.details
    assert details["failure_code"] == "query_match_comparison"
    assert "where_example_only" not in details


@pytest.mark.parametrize("origin", ["author", "reviewer", "repeated"])
def test_only_one_syntax_retry_and_no_unreviewed_success(tmp_path, origin):
    node = "adaptive/project_policy/group/base"
    events = []

    def invalid(candidate):
        candidate["metrics"]["sales_net"]["expr"]["query"]["match"] = {"month": {"$gte": "202701"}}
        return candidate

    class Queries(Contracts):
        def reply(self, msg):
            payload = json.loads(msg[-1]["content"])
            candidate = super().reply(msg)
            if payload["current_node"] != node:
                return candidate
            if not events:
                events.append("author")
                return candidate if origin == "reviewer" else invalid(candidate)
            events.append("author_retry")
            assert "query_match_comparison" in payload["specific_counterexample"]
            return invalid(candidate) if origin == "repeated" else candidate

        def reviewer(self, msg):
            payload = json.loads(msg[-1]["content"])
            if payload["current_node"] == node:
                valid = payload["candidate_validation"]["status"] == "PASS"
                if origin == "reviewer" and events == ["author"]:
                    events.append("bad_revision")
                    assert valid
                    return json.dumps({"status": "REVISE", "reason": "尝试改动期间", "patches": [
                        {"op": "set", "path": ["metrics", "sales_net", "expr", "query", "match"],
                         "value": {"month": {"$gte": "202701"}}}]}, ensure_ascii=False)
                if not valid:
                    events.append("invalid_review")
                    assert "query_match_comparison" in str(payload)
                    return json.dumps({"status": "REVISE", "reason": "本项目已筛选期间", "patches": [
                        {"op": "set", "path": ["metrics", "sales_net", "expr", "query", "match"],
                         "value": {}}]}, ensure_ascii=False)
                if origin == "reviewer":
                    assert "specific_counterexample" not in payload
                    rejected = payload["rejected_previous_review"]
                    assert rejected["status"] == "REJECTED_NOT_APPLIED"
                    assert "query_match_comparison" in str(rejected)
                assert payload["candidate"]["metrics"]["sales_net"]["expr"]["query"]["match"] == {}
                events.append("reviewed")
            return super().reviewer(msg)

    c = Queries()
    c.bad_gross = False
    flash = FakeLLM(c.primary, name="fixture-flash")
    flash.checker_llm = FakeLLM(c.reviewer, name="fixture-pro")
    scenario = SimpleNamespace(id="fictional", execution=ADAPTIVE_MODE, files=[], rule_store=None)
    out = tmp_path / "out"
    result = run_agent(flash, _write_sources(tmp_path / "materials"), out, scenario=scenario,
                       period="2027-01", max_steps=250)
    assert result.status == "AWAITING_TOTAL_CONFIRMATION", (events, result.error)
    expected = ["author", "bad_revision" if origin == "reviewer" else "author_retry"]
    if origin == "repeated":
        expected.append("invalid_review")
    assert events == expected + ["reviewed"]
    state = commission_revision.state_of(cases.load_case(out))
    assert Decimal(state["basis_view"]["pool"]) == Decimal("108.80")
    assert sum(e["node"] == node + "/query_match_preflight" for e in state["events"]) == int(origin != "reviewer")
    assert not (out / "result.xlsx").exists()
