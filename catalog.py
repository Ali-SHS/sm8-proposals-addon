"""Org-level catalog (Spruce 'Inventory') — parts, labour, equipment, packs.

The catalog is the costing source of truth a quote line can LINK to
(`proposal_item.catalog_item_id`). Lines without a link are custom/freeform.
Items are imported from the ServiceM8 price book (`manage.py sync-catalog`),
whose cost field is in turn kept fresh by the weekly Odoo cost sync — so
catalog cost ≈ live supplier cost, price = our current sell price.
"""
import re
from decimal import Decimal

import db


def _d(v):
    return Decimal(str(v or 0))


def search(q, limit=15, kinds=None):
    """Multi-word search over active catalog items, most-used first.

    Every word of the query must appear somewhere in name+code (so
    'baxi 800' matches "Baxi Combi 830" / BAXI-COMBI-800-…). Ranking:
    code/name prefix match first, then 6-month usage (use_count — same
    idea as ServiceM8's own frequency-based suggestions), then name."""
    words = [w for w in re.split(r'\s+', (q or '').strip().lower()) if w]
    if not words:
        return []
    sql = "SELECT * FROM catalog_item WHERE active"
    params = []
    for w in words:
        sql += " AND lower(coalesce(name,'') || ' ' || coalesce(item_code,'')) LIKE %s"
        params.append(f'%{w}%')
    if kinds:
        sql += " AND kind = ANY(%s)"
        params.append(list(kinds))
    sql += (" ORDER BY (lower(coalesce(item_code,'')) LIKE %s"
            " OR lower(name) LIKE %s) DESC, use_count DESC, name LIMIT %s")
    params += [f'{words[0]}%', f'{words[0]}%', limit]
    with db.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def get(item_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM catalog_item WHERE id=%s", (item_id,))
        return cur.fetchone()


def always_include_items():
    with db.cursor() as cur:
        cur.execute("SELECT * FROM catalog_item WHERE active AND always_include "
                    "ORDER BY name")
        return cur.fetchall()


_KIND_SECTION = {'equipment': 'Appliances', 'labour': 'Labour', 'part': 'Materials'}


def as_line(item, qty=1, vat_rate=None, margin=None):
    """A quote line item dict LINKED to a catalog item (inherits cost+price).
    Items with cost but no standing sell price get one derived at the item's
    default margin (falling back to the company default)."""
    import config
    import models
    price = _d(item['price'])
    if price == 0 and _d(item['cost']) > 0:
        m = margin if margin is not None else (item.get('default_margin_pct') or config.DEFAULT_MARGIN_PCT)
        price = models.price_from_margin(item['cost'], m) or _d(item['cost'])
    return {
        'item_type': 'price',
        'heading': item['name'],
        'description': item.get('description'),
        'section': _KIND_SECTION.get(item['kind'], 'Materials'),
        'item_code': item.get('item_code'),
        'qty': qty,
        'unit_price': price,
        'cost_price': item['cost'],
        'vat_rate': vat_rate if vat_rate is not None else item.get('vat_rate', 20),
        'is_optional': False,
        'catalog_item_id': item['id'],
        'sm8_material_uuid': item.get('sm8_material_uuid'),
    }


def set_always_include(item_id, flag):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE catalog_item SET always_include=%s, updated_at=now() "
                    "WHERE id=%s", (bool(flag), item_id))


# ---------------------------------------------------------------------------
# Sync from the ServiceM8 price book
# ---------------------------------------------------------------------------

def derive_kind(code, name):
    """SM8's price book mixes physical parts, labour/pricing and billing/admin
    lines; tag them so search can rank and filter. The labour keyword test
    mirrors ServiceM8's own job-costing rule ('labour' in code or name)."""
    c = (code or '').strip().upper()
    n = (name or '').strip().lower()
    if c.startswith(('LABOUR', 'PRICE-', 'OOH', 'CALL-OUT', 'CALLOUT')) or 'labour' in n:
        return 'labour'
    if (c.startswith(('DEPOSIT', 'DISCOUNT', 'HEADING', 'SERVICEM8-', 'ADMIN',
                      'CIS', 'BAD-DEBT', 'WARRANTY', 'DELIVERY', 'TRAVEL',
                      'PARTIALINVOICE', 'QUOTE-', 'FOC'))
            or re.fullmatch(r'MISC-0\d\d', c)
            or n in ('misc markup', 'admin time', 'bus grant', 'cis suffered')):
        return 'admin'
    return 'part'


def sync_from_sm8(api):
    """Upsert every active SM8 material as a catalog item (kind derived from
    code/name) and deactivate catalog items whose SM8 material is no longer
    active. Returns (added, updated, deactivated)."""
    mats = api.list_materials(active_only=True)
    added = updated = 0
    seen = []
    with db.get_conn() as c, c.cursor() as cur:
        for m in mats:
            uuid = m.get('uuid')
            if not uuid:
                continue
            name = (m.get('name') or '').strip()
            if not name:
                continue
            seen.append(uuid)
            price = m.get('price') or 0
            cost = m.get('cost') or 0
            code = (m.get('item_number') or '').strip() or None
            desc = (m.get('item_description') or m.get('description') or '').strip() or None
            kind = derive_kind(code, name)
            cur.execute(
                """INSERT INTO catalog_item (kind, name, description, item_code,
                       cost, price, sm8_material_uuid, active, updated_at)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,true,now())
                   ON CONFLICT (sm8_material_uuid) DO UPDATE SET
                       kind=EXCLUDED.kind, name=EXCLUDED.name,
                       description=EXCLUDED.description,
                       item_code=EXCLUDED.item_code, cost=EXCLUDED.cost,
                       price=EXCLUDED.price, active=true, updated_at=now()
                   RETURNING (xmax = 0)""",
                (kind, name, desc, code, cost, price, uuid))
            if cur.fetchone()[0]:
                added += 1
            else:
                updated += 1
        cur.execute(
            """UPDATE catalog_item SET active=false, updated_at=now()
               WHERE sm8_material_uuid IS NOT NULL AND active
                 AND NOT (sm8_material_uuid = ANY(%s))""", (seen,))
        deactivated = cur.rowcount
    return added, updated, deactivated


def refresh_usage(api, since_days=183):
    """Refresh use_count = number of SM8 job billing lines (jobmaterial)
    referencing each material in the window. Drives search ranking."""
    from datetime import date, timedelta
    cutoff = (date.today() - timedelta(days=since_days)).isoformat()
    counts = {}
    for row in api.paginate('jobmaterial.json',
                            filter_expr=f"edit_date gt '{cutoff} 00:00:00'",
                            max_pages=60):
        mu = row.get('material_uuid')
        if mu:
            counts[mu] = counts.get(mu, 0) + 1
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE catalog_item SET use_count=0 WHERE use_count<>0")
        for mu, n in counts.items():
            cur.execute("UPDATE catalog_item SET use_count=%s "
                        "WHERE sm8_material_uuid=%s", (n, mu))
    return len(counts)


# ---------------------------------------------------------------------------
# Seed DB packs from the code-defined packs (packs.py) — one-off bridge
# ---------------------------------------------------------------------------

def seed_packs_from_code():
    """Create catalog items + DB packs mirroring packs.PACKS, so packs become
    data (editable in the settings UI later) rather than code."""
    import packs as packlib
    created = 0
    with db.get_conn() as c, c.cursor() as cur:
        for key, p in packlib.PACKS.items():
            cur.execute("SELECT id FROM catalog_pack WHERE key=%s", (key,))
            if cur.fetchone():
                continue
            kind = 'equipment' if p.get('kind') == 'appliance' else 'part'
            cur.execute(
                """INSERT INTO catalog_pack (key, name, description, section, unit, min_qty)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                (key, p['label'], p.get('description'), p.get('section'),
                 p.get('unit', 'each'), p.get('min_qty')))
            pack_id = cur.fetchone()[0]
            for i, comp in enumerate(p['components']):
                cur.execute("SELECT id FROM catalog_item WHERE lower(name)=lower(%s) LIMIT 1",
                            (comp['heading'],))
                row = cur.fetchone()
                if row:
                    cid = row[0]
                else:
                    cur.execute(
                        """INSERT INTO catalog_item (kind, name, item_code, cost, price)
                           VALUES (%s,%s,%s,%s,%s) RETURNING id""",
                        (kind if i == 0 and p.get('kind') == 'appliance' else 'part',
                         comp['heading'], comp.get('part_number'),
                         comp.get('cost_price', 0), comp.get('unit_price', 0)))
                    cid = cur.fetchone()[0]
                cur.execute(
                    """INSERT INTO catalog_pack_member (pack_id, sort_order,
                           catalog_item_id, heading, qty, stock_length, swap_group)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (pack_id, i, cid, comp['heading'], comp.get('qty', 1),
                     comp.get('stock_length'), comp.get('swap_group')))
            created += 1
        # nest each appliance's default minimum-materials pack as a child member,
        # rendered as its own Materials lines (the "default materials ride along").
        for key, p in packlib.PACKS.items():
            dm = p.get('default_materials')
            if not dm:
                continue
            cur.execute("SELECT id FROM catalog_pack WHERE key=%s", (key,))
            ap = cur.fetchone()
            cur.execute("SELECT id, name FROM catalog_pack WHERE key=%s", (dm,))
            mp = cur.fetchone()
            if not ap or not mp:
                continue
            cur.execute("""SELECT 1 FROM catalog_pack_member
                           WHERE pack_id=%s AND child_pack_id=%s""", (ap[0], mp[0]))
            if cur.fetchone():
                continue
            cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM catalog_pack_member "
                        "WHERE pack_id=%s", (ap[0],))
            so = cur.fetchone()[0]
            cur.execute("""INSERT INTO catalog_pack_member
                               (pack_id, sort_order, child_pack_id, heading, qty, as_section)
                           VALUES (%s,%s,%s,%s,1,true)""",
                        (ap[0], so, mp[0], mp[1]))
    return created


# ---------------------------------------------------------------------------
# Price Items management (Quotient-style "Price Items" tab) — CRUD over the
# same catalog_item table. List / create / update / archive / duplicate /
# delete, plus an approximate "where used" count. Kept self-contained so the
# settings UI (priceitems_routes.py) is the only caller.
# ---------------------------------------------------------------------------

# Only these keys may be written by update_item (allow-list guards the dynamic
# UPDATE). Value = cast applied to the incoming form value.
_TEXT = lambda v: (str(v).strip() or None)
_NUM = lambda v: _d(v)
_BOOL = lambda v: str(v).lower() in ('on', '1', 'true', 'yes')

_UPDATE_FIELDS = {
    'name': lambda v: (str(v).strip() or 'Untitled'),
    'description': _TEXT,
    'item_code': _TEXT,
    'account_category': _TEXT,
    'kind': lambda v: (str(v).strip() or 'part'),
    'cost': _NUM,
    'price': _NUM,
    'default_margin_pct': lambda v: (_d(v) if str(v).strip() != '' else None),
    'vat_rate': _NUM,
    'default_qty': lambda v: (_d(v) if str(v).strip() != '' else None),
    'always_include': _BOOL,
}


def list_items(q=None, archived=False):
    """Price items for the management list: active = not archived, optional
    case-insensitive match on name/description/item_code, name-ordered."""
    sql = "SELECT * FROM catalog_item WHERE active = %s"
    params = [not archived]
    term = (q or '').strip()
    if term:
        sql += (" AND (lower(coalesce(name,'')) LIKE %s"
                " OR lower(coalesce(description,'')) LIKE %s"
                " OR lower(coalesce(item_code,'')) LIKE %s)")
        like = f'%{term.lower()}%'
        params += [like, like, like]
    sql += " ORDER BY lower(name)"
    with db.cursor() as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def create_item(name='New price item'):
    """Insert a minimal active price item; return its id."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            """INSERT INTO catalog_item (kind, name, active, vat_rate, cost, price, updated_at)
               VALUES ('part', %s, true, 20, 0, 0, now()) RETURNING id""",
            (name or 'New price item',))
        return cur.fetchone()[0]


def update_item(item_id, fields):
    """Update only the allow-listed keys present in `fields`; always bumps
    updated_at. Returns True if a row was touched."""
    sets, params = [], []
    for key, cast in _UPDATE_FIELDS.items():
        if key in fields:
            sets.append(f'{key}=%s')
            params.append(cast(fields[key]))
    sets.append('updated_at=now()')
    params.append(item_id)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE catalog_item SET {', '.join(sets)} WHERE id=%s", params)
        return cur.rowcount > 0


def set_active(item_id, active_bool):
    """Archive (active=false) / unarchive (active=true) a price item."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE catalog_item SET active=%s, updated_at=now() WHERE id=%s",
                    (bool(active_bool), item_id))
        return cur.rowcount > 0


def duplicate_item(item_id):
    """Copy a price item ("… (copy)", active, no SM8 link). Returns new id or None."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            """INSERT INTO catalog_item
                   (kind, name, description, item_code, cost, price,
                    default_margin_pct, vat_rate, always_include, range_name,
                    account_category, default_qty, sm8_material_uuid, active, updated_at)
               SELECT kind, name || ' (copy)', description, item_code, cost, price,
                      default_margin_pct, vat_rate, always_include, range_name,
                      account_category, default_qty, NULL, true, now()
               FROM catalog_item WHERE id=%s
               RETURNING id""",
            (item_id,))
        row = cur.fetchone()
        return row[0] if row else None


def delete_item(item_id):
    """Hard-delete a price item. Returns True if a row was removed."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM catalog_item WHERE id=%s", (item_id,))
        return cur.rowcount > 0


def usage_count(item):
    """Approximate "where used": number of DISTINCT proposals + templates whose
    line items reference this catalog item by item_code OR sm8_material_uuid.
    Best-effort and cheap; never raises (returns 0 on any error)."""
    code = (item.get('item_code') or '').strip() or None
    uuid = (item.get('sm8_material_uuid') or '').strip() or None
    if not code and not uuid:
        return 0
    try:
        with db.cursor() as cur:
            # Distinct proposals with a matching line item.
            cur.execute(
                """SELECT count(DISTINCT pv.proposal_id)
                     FROM proposal_item pi
                     JOIN proposal_version pv ON pv.id = pi.version_id
                    WHERE (%s IS NOT NULL AND pi.item_code = %s)
                       OR (%s IS NOT NULL AND pi.sm8_material_uuid = %s)""",
                (code, code, uuid, uuid))
            n_prop = cur.fetchone()['count'] or 0
            # Distinct org templates with a matching line item (templates store
            # item_code only, no sm8_material_uuid column).
            cur.execute(
                """SELECT count(DISTINCT template_id)
                     FROM org_proposal_template_item
                    WHERE %s IS NOT NULL AND item_code = %s""",
                (code, code))
            n_tpl = cur.fetchone()['count'] or 0
        return int(n_prop) + int(n_tpl)
    except Exception:
        return 0


# ---------------------------------------------------------------------------
# Repair/parts auto-quote support: make sure an identified part (ideally with
# its manufacturer part number) exists in the materials DB, so the proposals
# supplier-email sender can quote it with a part number. Search by part number
# first, then name; back-fill a missing part number onto an existing item;
# otherwise insert a new structured 'part' item.
# ---------------------------------------------------------------------------

def find_or_create_part(description, part_number=None, manufacturer=None, context=None):
    """Return (item_dict, created_bool, code_added_bool) for a repair part.

    Part-number-first, and deliberately conservative: a located/confirmed part
    number is NEVER discarded by a fuzzy name match. So:
      - exact item_code match wins;
      - else, if we HAVE a part number, create a new 'part' item carrying it
        (don't risk matching a similarly-named but different item);
      - only when we have NO number do we fall back to a name match, else create.
    New items are left at cost/price 0 — pricing stays a human/Odoo decision, but
    the part (and its number) is now reusable and quotable."""
    code = (part_number or '').strip() or None
    name = ' '.join(filter(None, [(manufacturer or '').strip(),
                                  (description or '').strip()])) or 'Part'

    if code:
        with db.cursor() as cur:
            cur.execute("SELECT * FROM catalog_item WHERE active "
                        "AND lower(coalesce(item_code,''))=lower(%s) LIMIT 1", (code,))
            row = cur.fetchone()
        if row:
            return dict(row), False, False
        # We have a part number but it isn't in the catalogue yet — create it WITH
        # the number rather than fuzzy-matching to a similarly named item.
        with db.get_conn() as c, c.cursor() as cur:
            cur.execute(
                """INSERT INTO catalog_item (kind, name, description, item_code,
                       cost, price, vat_rate, active, updated_at)
                   VALUES ('part', %s, %s, %s, 0, 0, 20, true, now()) RETURNING id""",
                (name, context, code))
            new_id = cur.fetchone()[0]
        return dict(get(new_id)), True, True

    hits = search(name, limit=1, kinds=['part'])
    if hits:
        return dict(hits[0]), False, False

    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            """INSERT INTO catalog_item (kind, name, description, item_code,
                   cost, price, vat_rate, active, updated_at)
               VALUES ('part', %s, %s, NULL, 0, 0, 20, true, now()) RETURNING id""",
            (name, context))
        new_id = cur.fetchone()[0]
    return dict(get(new_id)), True, False
