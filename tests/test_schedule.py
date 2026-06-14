"""Payment-schedule logic: default policy + grant-aware (heat-pump) stages."""
import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import models  # noqa: E402
import proposal_templates  # noqa: E402


def _amounts(sched):
    return [float(r['amount']) for r in sched['rows']]


def test_small_job_is_single_full_payment():
    stages = models.default_stages(360)
    sched = models.compute_schedule(360, stages)
    assert len(sched['rows']) == 1
    assert sched['rows'][0]['name'] == 'Full payment'
    assert float(sched['total']) == 360.0


def test_large_job_is_fifty_fifty():
    stages = models.default_stages(1620)
    sched = models.compute_schedule(1620, stages)
    assert [r['name'] for r in sched['rows']] == ['Deposit', 'Balance']
    assert _amounts(sched) == [810.0, 810.0]
    assert float(sched['total']) == 1620.0


def test_threshold_is_exclusive_at_1000():
    # exactly £1,000 stays a single full payment; £1,000.01 splits
    assert len(models.default_stages(1000)) == 1
    assert len(models.default_stages(Decimal('1000.01'))) == 2


def test_heat_pump_grant_schedule_matches_spruce():
    # canonical Spruce figures: an £18,050 project with a £7,500 BUS grant.
    stages = proposal_templates.get('heat-pump')['stages']
    sched = models.compute_schedule(18050, stages)
    names = [r['name'] for r in sched['rows']]
    assert names == ['Initial Deposit', 'Advanced Payment', 'Final Balance', 'BUS Grant']
    assert _amounts(sched) == [4512.50, 4512.50, 1525.0, 7500.0]
    assert float(sched['customer_total']) == 10550.0
    assert float(sched['grant_total']) == 7500.0
    assert float(sched['total']) == 18050.0


def test_remainder_never_negative_only_consumes_balance():
    # grant larger than the post-deposit balance -> remainder floors sensibly
    stages = [
        {'name': 'Deposit', 'calc_type': 'pct_total', 'value': 25},
        {'name': 'Balance', 'calc_type': 'remainder', 'value': 0},
        {'name': 'Grant', 'calc_type': 'fixed', 'value': 7500, 'is_grant': True},
    ]
    sched = models.compute_schedule(10000, stages)
    # 2500 deposit + remainder + 7500 grant == 10000  ->  remainder == 0
    assert float(sched['rows'][1]['amount']) == 0.0
    assert float(sched['total']) == 10000.0


def test_margin_model_quotient_style():
    # Quotient's worked example: cost £300 at 25% margin -> £400 price
    assert float(models.price_from_margin(300, 25)) == 400.00
    assert float(models.margin_from_price(300, 400)) == 25.0
    # bi-directional round trip
    p = models.price_from_margin(1490.05, 13)
    assert abs(float(models.margin_from_price(1490.05, p)) - 13.0) < 0.11
    # guards
    assert models.price_from_margin(300, 100) is None
    assert models.price_from_margin(300, -5) is None
    assert float(models.margin_from_price(300, 0)) == 0.0


def test_group_items_sections_and_subtotals():
    items = [
        {'item_type': 'text', 'heading': 'Scope', 'description': 'x', 'section': None},
        {'item_type': 'price', 'id': 1, 'heading': 'Labour', 'section': 'Labour',
         'unit_price': 450, 'qty': 1, 'is_optional': False, 'default_selected': True},
        {'item_type': 'price', 'id': 2, 'heading': 'Part', 'section': 'Parts',
         'unit_price': 900, 'qty': 1, 'is_optional': True, 'default_selected': True},
        {'item_type': 'price', 'id': 3, 'heading': 'Extra', 'section': 'Parts',
         'unit_price': 100, 'qty': 2, 'is_optional': False, 'default_selected': True},
    ]
    groups = models.group_items(items)
    secs = {g['section']: float(g['subtotal']) for g in groups}
    assert secs[''] == 0.0            # the text scope item, no priced lines
    assert secs['Labour'] == 450.0
    assert secs['Parts'] == 1100.0    # 900 optional (default on) + 200 fixed
    # deselect the optional part -> Parts subtotal drops to the fixed 200
    groups2 = models.group_items(items, selected_ids=set())
    secs2 = {g['section']: float(g['subtotal']) for g in groups2}
    assert secs2['Parts'] == 200.0
