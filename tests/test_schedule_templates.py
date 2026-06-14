"""Phase 5b — org schedule-template logic (pure parts: warning chip + basis)."""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import models  # noqa: E402


def st(ct='pct_total', v=0, grant=False):
    return {'name': 'Stage', 'calc_type': ct, 'value': v, 'is_grant': grant}


def test_warning_pure_pct_must_total_100():
    assert models.template_warning([st(v=60), st(v=40)]) is None
    w = models.template_warning([st(v=30), st(v=30)])
    assert w and '60%' in w


def test_warning_remainder_always_reconciles():
    assert models.template_warning([st(v=25), st('remainder')]) is None
    assert models.template_warning([st(v=90), st(v=90), st('remainder')]) is None


def test_warning_fixed_and_grants_skipped():
    # fixed £ can't be judged against an unknown total
    assert models.template_warning([st('fixed', 500), st(v=50)]) is None
    # grant stages are info-only and don't count toward the 100%
    assert models.template_warning([st('fixed', 7500, grant=True),
                                    st(v=50), st(v=50)]) is None


def test_basis_labels():
    assert models.stage_basis('pct_total', 25) == '25% of the total'
    assert models.stage_basis('pct_post_grant', Decimal('12.5')) \
        == '12.5% of the post-grant balance'
    assert models.stage_basis('remainder', 0) == 'remaining balance'
    assert models.stage_basis('fixed', 100) is None


def test_compute_schedule_rows_carry_basis():
    rows = models.compute_schedule(Decimal(1000), [
        st(v=25), st('pct_post_grant', 25), st('remainder'),
        st('fixed', 100)])['rows']
    assert [r['basis'] for r in rows] == [
        '25% of the total', '25% of the post-grant balance',
        'remaining balance', None]


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_'):
            fn()
            print(f'  OK {name}')
    print('all tests passed')
