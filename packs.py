"""Reusable material packs (DESIGN §7) — universal, sourced from the materials DB.

A pack is a named group of parts and/or appliances (each with a default quantity
and part number) that combine to a price. Packs are universal — an appliance pack
(heat pump, boiler, cylinder...) lives under the **Appliances** section; a
materials pack (pipe & fittings) under **Materials**.

Two unit kinds:
  * 'each'      — fixed quantity components (e.g. aroTHERM 5kW + rubber feet)
  * 'per_metre' — components are defined per 1 linear metre and scale with the
                  linear length you enter. (Primary pipework counts 2 m of pipe
                  per linear metre: flow + return.)

Drop a pack into a proposal either way:
  * as_bundle(key, quantity) -> ONE line, combined price, components listed as a
                                bulleted breakdown underneath (Spruce-style).
  * as_lines(key, quantity)  -> each component as its own priced line under the
                                pack's section (Parts / Materials).

Two layers live here:
  * The CODE dict `PACKS` + its pure functions (`as_bundle` / `as_lines` /
    `appliance_with_materials`) — the original seed, still used by
    `proposal_templates.py` and the unit tests, and by `catalog.seed_packs_from_code`.
  * The DATA layer (`resolve_pack`, `list_db_packs`, and the `*_pack*` CRUD
    functions) — packs as editable rows in `catalog_pack` / `catalog_pack_member`,
    priced LIVE from the catalogue (`catalog_item.cost` ← Odoo, `price` or margin).
    This is what the in-ServiceM8 builder uses, so packs are editable in the UI
    and always carry current pricing. Extras over the code layer: a per-metre
    `min_qty` floor, `swap_group` (swap the boiler/pipe in one click), nested
    child packs, per-member margin override and a flat-rate pricing mode.
"""
from decimal import Decimal, ROUND_CEILING

import db


def _d(v):
    return Decimal(str(v or 0))


PACKS = {
    # ---- Appliance packs (Appliances section) ----------------------------
    'arotherm-5kw': {
        'label': 'Vaillant aroTHERM plus 5kW',
        'section': 'Appliances', 'kind': 'appliance', 'unit': 'each',
        'description': 'Air source heat pump, supplied with mounting feet.',
        'default_materials': 'hp-min-materials',  # always required with this appliance
        'components': [
            {'heading': 'Vaillant aroTHERM plus 5kW', 'qty': 1, 'swap_group': 'ashp',
             'part_number': '0010047894', 'unit_price': 4500, 'cost_price': 3200},
            {'heading': '600mm Rubber Feet', 'qty': 1,
             'part_number': '0020268359', 'unit_price': 80, 'cost_price': 45},
        ],
    },
    'arotherm-7kw': {
        'label': 'Vaillant aroTHERM plus 7kW',
        'section': 'Appliances', 'kind': 'appliance', 'unit': 'each',
        'description': 'Air source heat pump, supplied with mounting feet and controls.',
        'default_materials': 'hp-min-materials',
        'components': [
            {'heading': 'Vaillant aroTHERM plus 7kW', 'qty': 1, 'swap_group': 'ashp',
             'part_number': '0010047895', 'unit_price': 5400, 'cost_price': 3900},
            {'heading': '600mm Rubber Feet', 'qty': 1,
             'part_number': '0020268359', 'unit_price': 80, 'cost_price': 45},
            {'heading': 'Vaillant MyVaillant Connect Internet Gateway', 'qty': 1,
             'part_number': '0020260962', 'unit_price': 150, 'cost_price': 95},
            {'heading': 'Vaillant VR720F SensoComfort', 'qty': 1,
             'part_number': '0020260914', 'unit_price': 320, 'cost_price': 210},
        ],
    },

    # ---- Materials packs (Materials section) -----------------------------
    'hp-min-materials': {
        'label': 'Heat-pump minimum materials',
        'section': 'Materials', 'kind': 'materials', 'unit': 'each',
        'description': 'Minimum materials required for every heat-pump install.',
        'components': [
            {'heading': 'Filling loop & isolation valves', 'qty': 1, 'unit_price': 85, 'cost_price': 50},
            {'heading': 'Magnetic system filter', 'qty': 1, 'unit_price': 120, 'cost_price': 70},
            {'heading': 'Anti-freeze / pressure relief valve', 'qty': 1, 'unit_price': 60, 'cost_price': 35},
            {'heading': 'Wiring centre & cable', 'qty': 1, 'unit_price': 95, 'cost_price': 55},
        ],
    },
    'hp-primary-pipework': {
        'label': 'HP external primary pipework',
        'section': 'Materials', 'kind': 'materials', 'unit': 'per_metre',
        'description': 'External primary pipework (flow & return) per linear metre.',
        'min_qty': 3,
        'components': [
            # per 1 linear metre: 2 m of pipe (flow + return), plus fittings
            {'heading': '22mm copper pipe', 'qty': 2, 'stock_length': 3, 'swap_group': 'copper-pipe',
             'unit_price': 9.50, 'cost_price': 6.20},
            {'heading': '22mm bend', 'qty': 0.5, 'unit_price': 2.10, 'cost_price': 1.20},
            {'heading': '22mm straight coupling', 'qty': 0.4, 'unit_price': 1.80, 'cost_price': 0.95},
            {'heading': 'Pipe clip', 'qty': 3, 'unit_price': 0.65, 'cost_price': 0.30},
            {'heading': '22mm Armaflex insulation', 'qty': 2, 'stock_length': 2,
             'unit_price': 3.40, 'cost_price': 2.10},
        ],
    },
}


def get(key):
    return PACKS.get(key)


def names():
    return list(PACKS.keys())


def is_per_metre(key):
    return PACKS[key].get('unit') == 'per_metre'


def _round_stock(cq, stock_length):
    """A component with a `stock_length` rounds UP to whole stock units (e.g.
    copper pipe only comes in 3 m lengths, so 10 m of pipe is ordered/priced
    as 12 m)."""
    if not stock_length:
        return cq
    sl = _d(stock_length)
    units = (cq / sl).to_integral_value(rounding=ROUND_CEILING)
    return units * sl


def _member_qty(m, metres, pack_unit):
    """How much of a pack member to order, after scaling. For per_metre packs each
    member chooses HOW it scales via `scale_mode`:
      'per_metre'    -> qty x metres   (linear; stock-rounded if a stock length is set)
      'per_interval' -> ONE unit every `stock_length` metres, rounded UP (e.g. a 2 m
                        trunking length, a coupling per length, a bend every 6 m)
      'fixed'        -> the qty as entered, regardless of length (a one-off, e.g. a wall cover)
    For 'each' packs members never scale (always the qty as entered)."""
    base = _d(m.get('qty', 1))
    if pack_unit != 'per_metre':
        return base
    mode = m.get('scale_mode') or 'per_metre'
    sl = m.get('stock_length')
    if mode == 'fixed':
        return base
    if mode == 'per_interval' and sl:
        intervals = (_d(metres) / _d(sl)).to_integral_value(rounding=ROUND_CEILING)
        return intervals * base
    return _round_stock(base * _d(metres), sl)


def _scaled(p, quantity):
    """Components with quantities scaled by `quantity` (linear metres for
    per_metre packs, otherwise a simple multiplier), then stock-length rounded."""
    q = _d(quantity)
    out = []
    for c in p['components']:
        cq = _member_qty(c, q, p.get('unit'))
        out.append({**c, 'qty': cq})
    return out


def bundle_price(p, quantity=1):
    return sum((_d(c.get('unit_price', 0)) * c['qty'] for c in _scaled(p, quantity)),
               Decimal(0))


def as_bundle(key, quantity=1, heading=None, is_optional=False,
              default_selected=True, vat_rate=None):
    """One combined line; components ride along for a bulleted breakdown."""
    p = PACKS[key]
    label = heading or p['label']
    if p.get('unit') == 'per_metre':
        label = f"{label} — {quantity}m"
    return {
        'item_type': 'price',
        'heading': label,
        'description': p.get('description'),
        'section': p.get('section'),
        'qty': 1,
        'unit_price': bundle_price(p, quantity),
        'cost_price': sum((_d(c.get('cost_price', 0)) * c['qty']
                           for c in _scaled(p, quantity)), Decimal(0)),
        'vat_rate': vat_rate if vat_rate is not None else p.get('vat_rate', 20),
        'is_optional': is_optional,
        'default_selected': default_selected,
        'components': [{'heading': c['heading'], 'qty': c['qty'],
                        'part_number': c.get('part_number')}
                       for c in _scaled(p, quantity)],
    }


def as_lines(key, quantity=1, vat_rate=None):
    """Each component as its own priced line under the pack's section."""
    p = PACKS[key]
    out = []
    for c in _scaled(p, quantity):
        out.append({
            'item_type': 'price',
            'heading': c['heading'],
            'description': (f"Part no. {c['part_number']}" if c.get('part_number') else None),
            'section': p.get('section'),
            'qty': c['qty'],
            'unit_price': c.get('unit_price', 0),
            'cost_price': c.get('cost_price', 0),
            'vat_rate': vat_rate if vat_rate is not None else p.get('vat_rate', 20),
            'is_optional': False,
        })
    return out


def appliance_with_materials(key, quantity=1, bundle_materials=False, vat_rate=None):
    """An appliance bundle plus its default minimum-materials pack.
    `bundle_materials=False` shows the materials as separate lines under
    Materials (Spruce-style); True folds them into one materials bundle line."""
    p = PACKS[key]
    items = [as_bundle(key, quantity, vat_rate=vat_rate)]
    dm = p.get('default_materials')
    if dm:
        items += ([as_bundle(dm, vat_rate=vat_rate)] if bundle_materials
                  else as_lines(dm, vat_rate=vat_rate))
    return items


# ===========================================================================
# DATA LAYER — packs as editable, live-priced rows (catalog_pack / _member).
# This is what the in-ServiceM8 builder uses.
# ===========================================================================

_PACK_EDITABLE = {'name', 'description', 'section', 'unit', 'min_qty',
                  'pricing_mode', 'flat_sell_price', 'vat_rate', 'active'}
_MEMBER_EDITABLE = {'heading', 'qty', 'stock_length', 'swap_group', 'margin_pct', 'scale_mode',
                    'as_section', 'catalog_item_id', 'child_pack_id'}


def _member_cost_price(m):
    """Live unit cost + sell for a member, from its linked catalogue item.
    Sell = the item's standing price, or a margin-derived price when it has a
    cost but no sell (member margin override > item default margin > org default)."""
    import config
    import models
    cost = _d(m.get('cost'))
    price = _d(m.get('price'))
    if price == 0 and cost > 0:
        margin = (m.get('margin_pct') if m.get('margin_pct') is not None
                  else m.get('default_margin_pct'))
        if margin is None:
            margin = config.DEFAULT_MARGIN_PCT
        price = _d(models.price_from_margin(cost, margin) or cost)
    return cost, price


def get_db_pack(pack_id):
    """A pack row + its members, each member carrying its linked catalogue
    cost/price/code (LEFT JOIN so unlinked/child members still come through)."""
    with db.cursor() as cur:
        cur.execute("SELECT * FROM catalog_pack WHERE id=%s", (pack_id,))
        pack = cur.fetchone()
        if not pack:
            return None
        pack = dict(pack)
        cur.execute(
            """SELECT m.*, ci.cost, ci.price, ci.item_code, ci.name AS ci_name,
                      ci.default_margin_pct, cp.name AS child_name, cp.unit AS child_unit
                 FROM catalog_pack_member m
                 LEFT JOIN catalog_item ci ON ci.id = m.catalog_item_id
                 LEFT JOIN catalog_pack cp ON cp.id = m.child_pack_id
                WHERE m.pack_id=%s ORDER BY m.sort_order, m.id""", (pack_id,))
        pack['members'] = [dict(r) for r in cur.fetchall()]
    return pack


def effective_quantity(pack, quantity):
    """Apply the per-metre minimum floor. Returns (qty, floored?)."""
    q = _d(quantity)
    if pack.get('unit') == 'per_metre' and pack.get('min_qty'):
        floor = _d(pack['min_qty'])
        if q < floor:
            return floor, True
    return q, False


def _flatten_components(pack_id, quantity, _seen):
    """Resolve a pack to a flat component list (for an INLINE nested child —
    folds the child's parts into the parent bundle). Recurses, guarding cycles."""
    if pack_id in _seen:
        return []
    pack = get_db_pack(pack_id)
    if not pack:
        return []
    _seen = _seen | {pack_id}
    q, _ = effective_quantity(pack, quantity)
    out = []
    for m in pack['members']:
        if m.get('child_pack_id'):
            child_q = _d(m.get('qty', 1)) * (q if pack['unit'] == 'per_metre' else _d(1))
            out += _flatten_components(m['child_pack_id'], child_q, _seen)
            continue
        cq = _member_qty(m, q, pack['unit'])
        cost, price = _member_cost_price(m)
        out.append({
            'heading': m.get('heading') or m.get('ci_name'),
            'qty': cq, 'part_number': m.get('item_code'),
            'catalog_item_id': m.get('catalog_item_id'),
            'unit_cost': cost, 'unit_price': price,
            'stock_length': m.get('stock_length'), 'swap_group': m.get('swap_group'),
        })
    return out


def _bundle_from_components(pack, comps, quantity, qty_floored, vat_rate,
                            is_optional=False, default_selected=True):
    label = pack['name']
    if pack.get('unit') == 'per_metre':
        qnum = _d(quantity).normalize()
        qtxt = format(qnum, 'f') if qnum == qnum.to_integral_value() else format(qnum, 'f')
        label = f"{label} — {qtxt}m" + (' (min)' if qty_floored else '')
    cost = sum((_d(c['unit_cost']) * c['qty'] for c in comps), Decimal(0))
    if pack.get('pricing_mode') == 'flat_rate' and pack.get('flat_sell_price') is not None:
        price = _d(pack['flat_sell_price'])
    else:
        price = sum((_d(c['unit_price']) * c['qty'] for c in comps), Decimal(0))
    return {
        'item_type': 'price', 'heading': label, 'description': pack.get('description'),
        'section': pack.get('section'), 'qty': 1,
        'unit_price': price, 'cost_price': cost,
        'vat_rate': vat_rate if vat_rate is not None else (pack.get('vat_rate') or 20),
        'is_optional': is_optional, 'default_selected': default_selected,
        'components': comps,
    }


def _components_as_lines(pack, comps, vat_rate):
    out = []
    for c in comps:
        out.append({
            'item_type': 'price', 'heading': c['heading'],
            'description': (f"Part no. {c['part_number']}" if c.get('part_number') else None),
            'section': pack.get('section'), 'qty': c['qty'],
            'unit_price': c['unit_price'], 'cost_price': c['unit_cost'],
            'vat_rate': vat_rate if vat_rate is not None else (pack.get('vat_rate') or 20),
            'is_optional': False,
            'catalog_item_id': c.get('catalog_item_id'),
            'item_code': c.get('part_number'),
        })
    return out


def resolve_pack(pack_id, quantity=1, vat_rate=None, mode='bundle', _seen=None):
    """Resolve a DB pack to a LIST of ready-to-add line-item dicts, priced live.

    The pack's own direct members form one bundle line (or separate lines when
    mode='lines'); flat_rate packs take their fixed sell price. Nested child
    packs flagged `as_section` are appended as their own lines/section (this is
    how a heat-pump appliance carries its minimum-materials pack); inline child
    packs fold their parts into the bundle.
    """
    _seen = _seen or set()
    if pack_id in _seen:
        return []
    pack = get_db_pack(pack_id)
    if not pack:
        return []
    _seen = _seen | {pack_id}
    q, floored = effective_quantity(pack, quantity)

    direct = []
    section_children = []
    for m in pack['members']:
        if m.get('child_pack_id'):
            child_q = _d(m.get('qty', 1)) * (q if pack['unit'] == 'per_metre' else _d(1))
            if m.get('as_section'):
                section_children += resolve_pack(m['child_pack_id'], child_q,
                                                  vat_rate=vat_rate, mode=mode, _seen=_seen)
            else:
                direct += _flatten_components(m['child_pack_id'], child_q, _seen)
            continue
        cq = _member_qty(m, q, pack['unit'])
        cost, price = _member_cost_price(m)
        direct.append({
            'heading': m.get('heading') or m.get('ci_name'),
            'qty': cq, 'part_number': m.get('item_code'),
            'catalog_item_id': m.get('catalog_item_id'),
            'unit_cost': cost, 'unit_price': price,
            'stock_length': m.get('stock_length'), 'swap_group': m.get('swap_group'),
        })

    if mode == 'lines' and pack.get('pricing_mode') != 'flat_rate':
        main = _components_as_lines(pack, direct, vat_rate)
    else:
        main = [_bundle_from_components(pack, direct, q, floored, vat_rate)] if direct \
            else []
    return main + section_children


def list_db_packs(active_only=True):
    """Packs with a member count and a representative live price (resolved at
    qty 1, or the min floor for per-metre packs). Drives the picker + manager."""
    with db.cursor() as cur:
        sql = "SELECT * FROM catalog_pack"
        if active_only:
            sql += " WHERE active"
        sql += " ORDER BY section, lower(name), id"
        cur.execute(sql)
        packs = [dict(p) for p in cur.fetchall()]
    for p in packs:
        try:
            lines = resolve_pack(p['id'], quantity=(p.get('min_qty') or 1))
            p['member_count'] = sum(len(l.get('components') or [1]) for l in lines) if lines else 0
            p['price_from'] = sum((_d(l['unit_price']) for l in lines), Decimal(0))
        except Exception:
            p['member_count'], p['price_from'] = 0, Decimal(0)
    return packs


def db_pack_by_key(key):
    with db.cursor() as cur:
        cur.execute("SELECT id FROM catalog_pack WHERE key=%s ORDER BY id LIMIT 1", (key,))
        row = cur.fetchone()
    return row['id'] if row else None


# ---- pack CRUD (mirrors the schedule-template editor) ---------------------

def create_pack(name='New pack', section='Materials', unit='each'):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO catalog_pack (name, section, unit, pricing_mode, active)
                       VALUES (%s,%s,%s,'cost_plus',true) RETURNING id""",
                    (name, section, unit))
        return cur.fetchone()[0]


def update_pack(pack_id, fields):
    cols = {k: v for k, v in fields.items() if k in _PACK_EDITABLE}
    if not cols:
        return
    sets = ', '.join(f'{k}=%s' for k in cols)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE catalog_pack SET {sets} WHERE id=%s", (*cols.values(), pack_id))


def delete_pack(pack_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM catalog_pack WHERE id=%s", (pack_id,))


def duplicate_pack(pack_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO catalog_pack
                         (key, name, description, section, unit, min_qty,
                          pricing_mode, flat_sell_price, vat_rate, active)
                       SELECT NULL, name || ' (copy)', description, section, unit, min_qty,
                              pricing_mode, flat_sell_price, vat_rate, active
                         FROM catalog_pack WHERE id=%s RETURNING id""", (pack_id,))
        row = cur.fetchone()
        if not row:
            return None
        new_id = row[0]
        cur.execute("""INSERT INTO catalog_pack_member
                         (pack_id, sort_order, catalog_item_id, child_pack_id, heading,
                          qty, stock_length, swap_group, margin_pct, as_section)
                       SELECT %s, sort_order, catalog_item_id, child_pack_id, heading,
                              qty, stock_length, swap_group, margin_pct, as_section
                         FROM catalog_pack_member WHERE pack_id=%s""", (new_id, pack_id))
        return new_id


def add_pack_member(pack_id, m):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM catalog_pack_member "
                    "WHERE pack_id=%s", (pack_id,))
        so = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO catalog_pack_member
                   (pack_id, sort_order, catalog_item_id, child_pack_id, heading,
                    qty, stock_length, swap_group, margin_pct, as_section)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (pack_id, so, m.get('catalog_item_id'), m.get('child_pack_id'),
             m.get('heading'), m.get('qty', 1), m.get('stock_length'),
             m.get('swap_group'), m.get('margin_pct'), m.get('as_section', False)))
        return cur.fetchone()[0]


def update_pack_member(member_id, fields):
    cols = {k: v for k, v in fields.items() if k in _MEMBER_EDITABLE}
    if not cols:
        return
    sets = ', '.join(f'{k}=%s' for k in cols)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE catalog_pack_member SET {sets} WHERE id=%s",
                    (*cols.values(), member_id))


def delete_pack_member(member_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM catalog_pack_member WHERE id=%s", (member_id,))


def member_pack_id(member_id):
    with db.cursor() as cur:
        cur.execute("SELECT pack_id FROM catalog_pack_member WHERE id=%s", (member_id,))
        row = cur.fetchone()
    return row['pack_id'] if row else None


def move_pack_member(member_id, direction):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT pack_id, sort_order FROM catalog_pack_member WHERE id=%s",
                    (member_id,))
        row = cur.fetchone()
        if not row:
            return
        pid, so = row
        if direction == 'up':
            cur.execute("""SELECT id, sort_order FROM catalog_pack_member
                           WHERE pack_id=%s AND (sort_order, id) < (%s, %s)
                           ORDER BY sort_order DESC, id DESC LIMIT 1""", (pid, so, member_id))
        else:
            cur.execute("""SELECT id, sort_order FROM catalog_pack_member
                           WHERE pack_id=%s AND (sort_order, id) > (%s, %s)
                           ORDER BY sort_order ASC, id ASC LIMIT 1""", (pid, so, member_id))
        nb = cur.fetchone()
        if not nb:
            return
        cur.execute("UPDATE catalog_pack_member SET sort_order=%s WHERE id=%s", (nb[1], member_id))
        cur.execute("UPDATE catalog_pack_member SET sort_order=%s WHERE id=%s", (so, nb[0]))
