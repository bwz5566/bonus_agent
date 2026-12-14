import pytest
from hypothesis import given, strategies as st

from bonus_agent.adaptive_sources import check_relationships
from bonus_core.engine.adaptive import Dataset, Record, ProgramError


def table(keys, values):
    return Dataset({k:{'kind':'id'} for k in keys},
                   tuple(Record(dict(zip(keys, row)), f'实际表!{i}') for i,row in enumerate(values, 2)))


def inputs(codes, reference, mapping=None):
    data = {'orders':table(['code','sku'], codes), 'clients':table(['client','sku'], reference)}
    if mapping:
        data['links'] = table(['external','internal'], mapping)
    return data


def failure(data):
    rel = dict(fields=['code','sku'],target='clients',target_fields=['client','sku'],
               cardinality='exactly_one',rules=['a'])
    with pytest.raises(ProgramError) as err:
        check_relationships(data, {'orders': {'relationships':[rel]}})
    assert err.value.location == '实际表!2'
    return err.value


def test_actual_crosswalk_suggested_only_after_complete_proof():
    data = inputs([('001','A'),('002','B')], [('1','A'),('2','B')], [('001','1'),('002','2')])
    err = failure(data)
    evidence = err.details['identity_evidence']
    assert evidence['verified_paths'] == [dict(dataset='links',source_field='external',target_field='internal',
        source='实际表!2',original='001',mapped='1',covered_keys=2)]
    assert '对照' in str(err) and '001' in str(err) and 'links' in str(err)
    assert data['orders'].rows[0].values['code']=='001'


@pytest.mark.parametrize('mapping', [[('001','1')], [('001','1'),('002','9')],
    [('001','1'),('002','2'),('001','9')], [('001','1'),('002','2'),('001','1')]])
def test_reject_partial_wrong_or_duplicate_mapping(mapping):
    err = failure(inputs([('001','A'),('002','B')], [('1','A'),('2','B')], mapping))
    assert not err.details.get('identity_evidence',{}).get('verified_paths')


def test_missing_link_distinguishes_coverage_gap_from_complete_binding():
    data = inputs([('001','A'),('002','B')], [('1','A'),('2','B')], [('001','1')])
    err = failure(data)
    assert '002' in str(err) and '实际表!3' in str(err)
    assert err.details['identity_evidence']['incomplete_path']['unmatched_keys'] == 1
    assert '剔除' in str(err)


@given(st.integers(1, 99999), st.integers(1,5))
def test_zero_padding_is_never_permission_to_merge(number, pad):
    code = str(number)
    padded = '0'*pad + code
    err = failure(inputs([(padded,'K')], [(code,'K')]))
    assert '前导零' in str(err)
    assert err.details['identity_evidence']['possible_format_difference']['reference_key']==[code,'K']
    conflict = failure(inputs([(padded,'K'),(code,'K')], [(code,'K')]))
    assert '冲突' in str(conflict)
    assert not conflict.details['identity_evidence'].get('verified_paths')


def test_alpha_suffix_unrelated_sku_or_non_id_do_not_prompt_zero_removal():
    for left,right in [(('001D','K'),('1D','K')), (('001','K'),('1','X'))]:
        err = failure(inputs([left], [right]))
        assert '前导零' not in str(err)
    data = inputs([('001','K')], [('1','K')])
    data['orders'].fields['code']['kind'] = 'money'
    assert '前导零' not in str(failure(data))
