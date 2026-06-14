"""Phase 6 — pre-send validation gate + accept-page support logic."""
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


def wrap(items, title='Boiler swap', email='c@example.com', locked=False,
         sections=None):
    return {'proposal': {'title': title, 'customer_email': email},
            'version': {'is_locked': locked},
            'items': items,
            'sections': (sections if sections is not None else
                         [{'kind': 'pricing', 'heading': None,
                           'description': None, 'items': items}])}


def test_gate_passes_when_ready():
    data = wrap([mk(id=1, heading='Labour', unit_price=100)])
    assert models.validate_for_send(data) == []


def test_gate_requires_email():
    for bad in ('', '   ', 'not-an-email', 'a@b'):
        data = wrap([mk(id=1, heading='X', unit_price=1)], email=bad)
        assert [p['code'] for p in models.validate_for_send(data)] == ['email']


def test_gate_requires_a_visible_price_line():
    # text-only, hidden-only and blank seed lines don't count
    items = [mk(id=1, item_type='text', heading='Scope'),
             mk(id=2, heading='Internal', unit_price=50, customer_visible=False),
             mk(id=3, heading='', unit_price=0)]
    assert [p['code'] for p in models.validate_for_send(wrap(items))] == ['lines']


def test_gate_lists_unresolved_tags_once():
    items = [mk(id=1, heading='Boiler for <Name>', unit_price=100,
                description='Install at <install-address> for <Name>')]
    probs = models.validate_for_send(wrap(items))
    tags = [p['message'] for p in probs if p['code'] == 'tag']
    assert len(tags) == 2
    assert any('<Name>' in m for m in tags)
    assert any('<install-address>' in m for m in tags)


def test_gate_ignores_tags_on_hidden_lines():
    items = [mk(id=1, heading='Visible', unit_price=100),
             mk(id=2, heading='Internal <CostNote>', unit_price=0,
                customer_visible=False)]
    sections = [{'kind': 'pricing', 'heading': None, 'description': None,
                 'items': items}]
    assert models.validate_for_send(wrap(items, sections=sections)) == []


def test_gate_blocks_locked():
    data = wrap([mk(id=1, heading='X', unit_price=1)], locked=True)
    assert [p['code'] for p in models.validate_for_send(data)] == ['locked']


def test_options_counts():
    items = [mk(id=1, heading='Base', unit_price=100),
             mk(id=2, heading='Opt A', unit_price=50, is_optional=True),
             mk(id=3, heading='Opt B', unit_price=60, is_optional=True,
                default_selected=False),
             mk(id=4, heading='Choice 1', unit_price=10, choice_group='g'),
             mk(id=5, heading='Choice 2', unit_price=20, choice_group='g',
                default_selected=False)]
    t = models.compute_totals(items)
    assert t['options_total'] == 2          # pick-one choices aren't tick-options
    assert t['options_selected'] == 1
    t2 = models.compute_totals(items, selected_ids={2, 3, 4})
    assert t2['options_selected'] == 2


def test_section_subtotal_single_winner_per_choice_group():
    # duplicated options can carry stray default flags — only one may count
    items = [mk(id=1, heading='Labour', unit_price=100),
             mk(id=2, heading='Opt', unit_price=200, choice_group='Boiler choice'),
             mk(id=3, heading='Opt copy', unit_price=200, choice_group='Boiler choice')]
    assert models._section_subtotal(items) == Decimal('300')
    assert models.compute_totals(items)['subtotal'] == Decimal('300')




def test_gate_blocks_expired():
    import datetime
    data = wrap([mk(id=1, heading='X', unit_price=1)])
    data['proposal']['valid_until'] = datetime.date.today() - datetime.timedelta(days=1)
    assert [p['code'] for p in models.validate_for_send(data)] == ['expired']
    data['proposal']['valid_until'] = datetime.date.today()
    assert models.validate_for_send(data) == []


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_'):
            fn()
            print(f'  OK {name}')
    print('all tests passed')
