"""Build a supplier materials list (RFQ / order list) from a proposal.

Expands appliance/material bundles down to their actual parts, aggregates
duplicate parts, and excludes labour/admin. Output as CSV to send to suppliers
(same shape as the heat-pump pack spreadsheets: part number, description, qty).
"""
import csv
import io
from collections import OrderedDict
from decimal import Decimal

# Sections / categories whose plain (non-bundle) line items are real materials
# to order. Both the section heading AND the per-line Category are consulted.
MATERIAL_SECTIONS = {'Appliances', 'Parts', 'Materials', 'Equipment'}
MATERIAL_CATEGORIES = {'Materials', 'Appliances', 'Parts', 'Equipment', 'Sales'}


def _d(v):
    return Decimal(str(v or 0))


def _is_labour(it):
    """True for labour / admin lines we never put on a supplier order."""
    if (it.get('category') or '') == 'Labour':
        return True
    code = (it.get('item_code') or '').upper()
    return code.startswith('LABOUR') or code.startswith('LAB-')


def _is_material(it):
    """Should this plain (non-bundle) priced line appear on the merchant list?
    Driven first by the line's Category, then its section, then a sensible
    fallback so an uncategorised quote still produces a usable list."""
    if (it.get('category') or '') in MATERIAL_CATEGORIES:
        return True
    if (it.get('section') or '') in MATERIAL_SECTIONS:
        return True
    if it.get('sm8_material_uuid'):
        return True
    # Fallback: an uncategorised priced line that clearly isn't labour and has
    # an identity (a code or a name) is treated as a material, so the RFQ isn't
    # empty just because nobody set the Category dropdown.
    if not (it.get('category') or '') and not _is_labour(it):
        return bool((it.get('item_code') or '').strip()
                    or (it.get('heading') or '').strip())
    return False


def build(items, selected_ids=None):
    """Return aggregated material rows: [{part_number, description, qty}].
    Bundles are expanded to their components; labour/text lines are skipped."""
    rows = OrderedDict()

    def add(part, desc, qty):
        key = (part or '').strip() or desc
        if key in rows:
            rows[key]['qty'] += qty
        else:
            rows[key] = {'part_number': (part or '').strip(),
                         'description': desc, 'qty': qty}

    for it in items:
        if it.get('item_type') != 'price':
            continue
        if _is_labour(it):
            continue
        if it.get('is_optional'):
            inc = (it['id'] in selected_ids) if selected_ids is not None \
                else it.get('default_selected', True)
            if not inc:
                continue
        comps = it.get('components')
        if comps:  # a bundle -> order the actual parts inside it
            for c in comps:
                add(c.get('part_number'), c['heading'], _d(c['qty']))
        elif _is_material(it):
            add(it.get('item_code') or it.get('part_number'),
                it.get('heading') or it.get('description') or '',
                _d(it.get('qty', 1)))
    return list(rows.values())


def to_csv(rows):
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(['Part Number', 'Description', 'Quantity'])
    for r in rows:
        w.writerow([r['part_number'], r['description'],
                    format(r['qty'].normalize(), 'f')])
    return buf.getvalue()


def to_html(rows):
    """An HTML parts table for injecting into a supplier price-request / order
    email (part number, description, quantity). Plain inline styles so it
    renders in any mail client."""
    import html
    head = ('<table cellpadding="6" cellspacing="0" '
            'style="border-collapse:collapse;font-family:Arial,sans-serif;font-size:13px;width:100%">'
            '<thead><tr style="background:#f0f3f7">'
            '<th align="left" style="border:1px solid #d7dde5">Part no.</th>'
            '<th align="left" style="border:1px solid #d7dde5">Description</th>'
            '<th align="right" style="border:1px solid #d7dde5">Qty</th>'
            '</tr></thead><tbody>')
    body = []
    for r in rows:
        qty = r['qty']
        try:
            qty = format(qty.normalize(), 'f')
        except Exception:
            qty = str(qty)
        body.append(
            '<tr>'
            f'<td style="border:1px solid #d7dde5">{html.escape(r.get("part_number") or "")}</td>'
            f'<td style="border:1px solid #d7dde5">{html.escape(r.get("description") or "")}</td>'
            f'<td align="right" style="border:1px solid #d7dde5">{html.escape(qty)}</td>'
            '</tr>')
    return head + ''.join(body) + '</tbody></table>'
