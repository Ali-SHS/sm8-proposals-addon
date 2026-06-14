"""Unit tests for proposal totals — the money math must be exact."""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import models  # noqa: E402


def mk(**kw):
    base = dict(item_type='price', is_optional=False, default_selected=True,
                qty=1, unit_price=0, cost_price=0, vat_rate=20, id=1)
    base.update(kw)
    return base


def test_fixed_items():
    t = models.compute_totals([mk(id=1, unit_price=100), mk(id=2, unit_price=200)])
    assert t['subtotal'] == Decimal('300')
    assert t['vat'] == Decimal('60.00')
    assert t['total'] == Decimal('360.00')


def test_optional_excluded():
    items = [mk(id=1, unit_price=100), mk(id=2, unit_price=200, is_optional=True)]
    t = models.compute_totals(items, selected_ids=set())
    assert t['subtotal'] == Decimal('100')
    assert 2 not in t['chosen_ids']


def test_optional_included():
    items = [mk(id=1, unit_price=100), mk(id=2, unit_price=200, is_optional=True)]
    t = models.compute_totals(items, selected_ids={2})
    assert t['subtotal'] == Decimal('300')


def test_text_items_ignored():
    t = models.compute_totals([mk(id=1, item_type='text'), mk(id=2, unit_price=50)])
    assert t['subtotal'] == Decimal('50')


def test_margin():
    t = models.compute_totals([mk(id=1, unit_price=100, cost_price=60)])
    assert t['margin'] == Decimal('40')
    assert round(t['margin_pct']) == 40


def test_percent_discount():
    t = models.compute_totals([mk(id=1, unit_price=100, qty=2, discount=10)])
    assert t['subtotal'] == Decimal('180.0')          # 200 less 10%
    assert t['vat'] == Decimal('36.000')


def test_hidden_line_costed_but_not_charged():
    items = [mk(id=1, unit_price=100, cost_price=40),
             mk(id=2, unit_price=999, cost_price=50, customer_visible=False)]
    t = models.compute_totals(items)
    assert t['subtotal'] == Decimal('100')            # hidden price not charged
    assert t['margin'] == Decimal('10')               # but its cost counts: 100-(40+50)
    assert 2 not in t['chosen_ids']


def test_choice_group_default_and_override():
    items = [mk(id=1, unit_price=100),
             mk(id=2, unit_price=3000, choice_group='boiler', default_selected=True),
             mk(id=3, unit_price=4000, choice_group='boiler', default_selected=False)]
    t = models.compute_totals(items)                  # default pick = item 2
    assert t['subtotal'] == Decimal('3100')
    t2 = models.compute_totals(items, selected_ids={3})   # customer picks item 3
    assert t2['subtotal'] == Decimal('4100')
    assert 2 not in t2['chosen_ids'] and 3 in t2['chosen_ids']


def test_subscription_kept_out_of_oneoff_total():
    items = [mk(id=1, unit_price=100),
             mk(id=2, unit_price=15, is_subscription=True)]
    t = models.compute_totals(items)
    assert t['subtotal'] == Decimal('100')
    assert t['monthly'] == Decimal('15')
    assert 2 not in t['chosen_ids']


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_'):
            fn()
            print(f'  OK {name}')
    print('all tests passed')
