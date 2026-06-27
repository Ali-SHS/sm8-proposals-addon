"""Quotient-style "Price Items" management — a self-contained Blueprint so the
only edit to the shared app.py is a single `priceitems_routes.register(app)`
line (mirrors template_admin_routes.py).

Price items are reusable, costed line items stored in the existing
`catalog_item` table (the same rows the quote builder links lines to). These
routes add a searchable Current/Archived list and a per-item editor with
archive / make-a-copy / delete and an approximate "used in N templates/quotes"
count, all ctx-gated and threading the in-iframe carry params (s / job /
job_uuid) through every form, exactly like the schedule + template editors.

The maths (price from cost+margin, total from price×qty) is mirrored in the
editor JS for instant feedback; update_item() persists whatever the form sends.
"""
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import urlencode

from flask import Blueprint, render_template, request, redirect, abort, jsonify

import catalog
import config
import sm8_addon
import sm8_tax

bp = Blueprint('priceitems', __name__)


def _ctx():
    """Resolve + require a trusted add-on context (403 otherwise)."""
    c = sm8_addon.context_from_request(request)
    if not c:
        abort(403)
    return c


def _carry():
    """In-iframe nav params threaded through every form/redirect."""
    return {'s': request.values.get('s', ''),
            'job': request.values.get('job', ''),
            'job_uuid': request.values.get('job_uuid', '')}


def _qs():
    """`?s=…&job=…&job_uuid=…` suffix (only the params that are set)."""
    q = {k: v for k, v in _carry().items() if v}
    return ('?' + urlencode(q)) if q else ''


def _list_url():
    return '/sm8/addon/org/price-items' + _qs()


def _edit_url(iid):
    return f'/sm8/addon/org/price-items/{iid}' + _qs()


def _int(name, source=None):
    """Parse a required int from form/values; abort(404) on missing/bad."""
    raw = (source or request.values).get(name, '')
    if not str(raw).strip().lstrip('-').isdigit():
        abort(404)
    return int(raw)


def _wants_json():
    return request.headers.get('X-SHS-Ajax') == '1'


def _d(v):
    try:
        return Decimal(str(v or 0))
    except Exception:
        return Decimal(0)


def _money(v):
    return str(_d(v).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))


@bp.get('/sm8/addon/org/price-items')
def price_items_list():
    _ctx()
    q = (request.values.get('q') or '').strip()
    show = request.values.get('show') or 'current'
    archived = (show == 'archived')
    items = catalog.list_items(q=q or None, archived=archived)
    return render_template('org_price_items.html', items=items, q=q, show=show,
                           carry=_carry())


@bp.post('/sm8/addon/org/price-items/new')
def price_item_new():
    _ctx()
    iid = catalog.create_item(request.form.get('name') or 'New price item')
    return redirect(_edit_url(iid))


@bp.get('/sm8/addon/org/price-items/<int:iid>')
def price_item_edit(iid):
    _ctx()
    item = catalog.get(iid)
    if not item:
        abort(404)
    return render_template('org_price_item_edit.html', item=item,
                           rates=sm8_tax.rates(),
                           used=catalog.usage_count(item),
                           default_margin=config.DEFAULT_MARGIN_PCT,
                           carry=_carry())


@bp.post('/sm8/addon/org/price-items/update')
def price_item_update():
    _ctx()
    iid = _int('iid', request.form)
    if not catalog.get(iid):
        abort(404)
    catalog.update_item(iid, request.form.to_dict())
    if _wants_json():
        item = catalog.get(iid)
        price = _d(item['price'])
        qty = _d(item['default_qty']) if item.get('default_qty') is not None else Decimal(1)
        total = price * qty
        return jsonify({'ok': True, 'price': _money(price),
                        'total': _money(total)})
    return redirect(_edit_url(iid))


@bp.post('/sm8/addon/org/price-items/archive')
def price_item_archive():
    _ctx()
    iid = _int('iid', request.form)
    if not catalog.get(iid):
        abort(404)
    active = str(request.form.get('active', '0')).strip() in ('1', 'on', 'true')
    catalog.set_active(iid, active)
    if request.form.get('back') == 'list':
        return redirect(_list_url())
    return redirect(_edit_url(iid))


@bp.post('/sm8/addon/org/price-items/copy')
def price_item_copy():
    _ctx()
    iid = _int('iid', request.form)
    if not catalog.get(iid):
        abort(404)
    new_id = catalog.duplicate_item(iid)
    if not new_id:
        abort(404)
    return redirect(_edit_url(new_id))


@bp.post('/sm8/addon/org/price-items/delete')
def price_item_delete():
    _ctx()
    iid = _int('iid', request.form)
    catalog.delete_item(iid)
    return redirect(_list_url())


def register(app):
    app.register_blueprint(bp)
