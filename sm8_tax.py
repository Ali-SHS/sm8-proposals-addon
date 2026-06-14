"""ServiceM8 tax rates for the builder's Tax dropdown.

The quote's VAT must round-trip into ServiceM8 billing lines (tax_rate_uuid on
jobmaterial) or invoicing applies the account default regardless of the quote —
so the dropdown mirrors SM8's active (Xero-synced) rates instead of hardcoding
20/5/0. The numeric amount still drives all quote maths (proposal_item.vat_rate);
the uuid rides along (proposal_item.sm8_tax_rate_uuid) for write-back.
"""
import sys
import time

import config

# An hour's cache: tax rates change ~never, and the builder shouldn't pay an
# SM8 round-trip per page. force=True bypasses (manage.py / tests).
TTL = 3600
_cache = {'at': 0.0, 'rates': None}

# Offline / pre-activation fallback — mirrors the old hardcoded trio. No uuids,
# so write-back simply omits tax_rate_uuid (the pre-Phase-6 behaviour).
FALLBACK = [
    {'uuid': None, 'name': '20% VAT', 'amount': 20.0, 'is_default': True},
    {'uuid': None, 'name': '5% VAT', 'amount': 5.0, 'is_default': False},
    {'uuid': None, 'name': 'No VAT / grant works', 'amount': 0.0, 'is_default': False},
]

# Where several SM8 rates share an amount (six different 0% rates), legacy
# numeric-only lines map to the everyday choice, not e.g. Reverse Charge.
PREFERRED_BY_AMOUNT = {
    20.0: '20% (VAT on Income)',
    5.0: '5% (VAT on Income)',
    0.0: 'Zero Rated Income',
}


def rates(force=False):
    """Active SM8 tax rates, default first then by amount (desc) and name."""
    now = time.time()
    if not force and _cache['rates'] and now - _cache['at'] < TTL:
        return _cache['rates']
    try:
        sys.path.insert(0, config.SM8_LIB)
        from sm8_api import SM8API
        out = []
        for r in SM8API()._get('taxrate.json'):
            if not int(r.get('active') or 0):
                continue
            out.append({'uuid': r['uuid'], 'name': r['name'],
                        'amount': float(r.get('amount') or 0),
                        'is_default': str(r.get('is_default_tax_rate')) == '1'})
        out.sort(key=lambda r: (not r['is_default'], -r['amount'], r['name']))
        if out:
            _cache.update(at=now, rates=out)
            return out
    except Exception as e:
        print(f'  ! SM8 taxrate fetch failed: {e}')
    return _cache['rates'] or FALLBACK


def uuid_for_rate(pct):
    """Best SM8 tax-rate uuid for a bare numeric rate (legacy lines that
    predate the uuid column). None when nothing matches (custom rates)."""
    try:
        pct = float(pct or 0)
    except (TypeError, ValueError):
        return None
    rs = rates()
    name = PREFERRED_BY_AMOUNT.get(pct)
    if name:
        for r in rs:
            if r['name'] == name and r['uuid']:
                return r['uuid']
    for r in rs:
        if r['uuid'] and abs(r['amount'] - pct) < 0.005:
            return r['uuid']
    return None
