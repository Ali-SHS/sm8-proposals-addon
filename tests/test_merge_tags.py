"""Merge tags: <Name>-style placeholders resolved from the SM8 job at create."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
import models  # noqa: E402

JOB = {'customer': 'Sandy Browning', 'email': 's@example.com', 'number': '14110',
       'description': 'No heating', 'address': '1 Example Street, Townsville'}


def test_known_tags_fill_in():
    ctx = models.merge_ctx(JOB)
    out = models.resolve_merge_tags(
        'Boiler swap for <Name> at <install-address> (job <JobNumber>)', ctx)
    assert out == 'Boiler swap for Sandy Browning at 1 Example Street, Townsville (job 14110)'


def test_case_and_punctuation_insensitive():
    ctx = models.merge_ctx(JOB)
    assert models.resolve_merge_tags('<INSTALLADDRESS>', ctx) == JOB['address']
    assert models.resolve_merge_tags('<First-Name>', ctx) == 'Sandy'


def test_unknown_and_empty_tags_survive_for_the_gate():
    ctx = models.merge_ctx(dict(JOB, address=''))
    out = models.resolve_merge_tags('<WeirdTag> at <Address>', ctx)
    assert out == '<WeirdTag> at <Address>'   # unknown + empty both left intact
    # and the gate still flags them
    data = {'proposal': {'title': out, 'customer_email': 'a@b.co'},
            'version': {'is_locked': False},
            'items': [{'item_type': 'price', 'heading': 'X', 'unit_price': 1,
                       'customer_visible': True, 'is_optional': False,
                       'default_selected': True, 'qty': 1, 'id': 1}],
            'sections': []}
    codes = [p['code'] for p in models.validate_for_send(data)]
    assert codes.count('tag') == 2


def test_none_text_passes_through():
    assert models.resolve_merge_tags(None, models.merge_ctx(JOB)) is None


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_'):
            fn()
            print(f'  OK {name}')
    print('all tests passed')
