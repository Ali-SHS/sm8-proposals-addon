"""Data access + business logic for proposals."""
import re
import secrets
from decimal import Decimal

import db


def _d(v):
    return Decimal(str(v or 0))


def next_quote_ref(sm8_job_uuid, sm8_job_number):
    """Human quote reference from the job number: '14110' for the first quote on
    a job, then '14110-2', '14110-3' for subsequent ones. Falls back to None
    (caller shows the int number) when there's no job number."""
    base = (str(sm8_job_number).strip() if sm8_job_number else '')
    if not base:
        return None
    with db.cursor() as cur:
        cur.execute("SELECT count(*) AS c FROM proposal WHERE sm8_job_uuid=%s", (sm8_job_uuid,))
        n = (cur.fetchone() or {}).get('c', 0) or 0
    return base if n == 0 else f"{base}-{n + 1}"


def create_proposal(sm8_job_uuid, sm8_job_number, customer_name, customer_email,
                    title, items, valid_until=None, number=None, stages=None,
                    price_display='line', include_terms=None, template_id=None):
    """Create a proposal + its first version + items. `items` is a list of dicts.

    Terms resolution: when `template_id` is given the quote uses THAT template's
    OWN terms blocks (its independent copy, see template_terms()); otherwise it
    falls back to the GLOBAL standard terms. Either way each terms block's
    library attachments are copied onto the new quote's terms sections."""
    token = secrets.token_urlsafe(20)
    with db.get_conn() as c:
        with c.cursor() as cur:
            if number is None:
                cur.execute("SELECT nextval('proposal_number_seq')")
                number = cur.fetchone()[0]
            cur.execute(
                """INSERT INTO proposal (number, sm8_job_uuid, sm8_job_number,
                       customer_name, customer_email, title, public_token,
                       status, valid_until, price_display, quote_ref)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,'draft',%s,%s,%s) RETURNING id""",
                (number, sm8_job_uuid, sm8_job_number, customer_name,
                 customer_email, title, token, valid_until, price_display,
                 next_quote_ref(sm8_job_uuid, sm8_job_number)))
            pid = cur.fetchone()[0]
            cur.execute(
                """INSERT INTO proposal_version (proposal_id, version_no, kind, state)
                   VALUES (%s,1,'original','draft') RETURNING id""", (pid,))
            vid = cur.fetchone()[0]
            _new_design = (get_org_setting('quote_design', 'sm8') == 'sm8')
            if _new_design:
                items = [it for it in items if not (it.get('item_type') == 'text'
                         and (it.get('heading') or '').strip().lower() == 'scope of works')]
            _secs = _flat_to_sections(items)
            _seed = include_terms
            if _seed is None:
                _seed = _new_design
            if _seed:
                if template_id is not None:
                    _secs = _secs + _terms_sections(template_terms(template_id),
                                                    owner_template_id=template_id)
                else:
                    _secs = _secs + _terms_sections()
            _persist_sections(cur, vid, _secs)
            for j, st in enumerate(stages or []):
                cur.execute(
                    """INSERT INTO payment_stage (version_id, sort_order, name,
                           description, calc_type, value, is_grant)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (vid, st.get('sort_order', j), st.get('name'),
                     st.get('description'), st.get('calc_type', 'pct_total'),
                     st.get('value', 0), st.get('is_grant', False)))
            cur.execute("INSERT INTO proposal_event (proposal_id, version_id, kind, detail)"
                        " VALUES (%s,%s,'created',%s)", (pid, vid, title))
    return get_by_token(token)


def _flat_to_sections(items):
    """Convert a flat list of template/pack item dicts into Quotient-style
    sections: text items become text sections; consecutive priced items sharing
    a section label become one pricing section."""
    sections = []
    cur = None
    for it in items:
        if it.get('item_type') == 'text':
            sections.append({'kind': 'text', 'heading': it.get('heading'),
                             'description': it.get('description'), 'items': []})
            cur = None
        else:
            name = it.get('section') or ''
            if cur is None or (cur.get('heading') or '') != name:
                # reuse an earlier pricing section with the same label: a text item
                # between two same-section priced lines must NOT split them into two
                # sections (that duplicated the bundled "Works" block on auto-quotes)
                cur = next((sec for sec in sections if sec['kind'] == 'pricing'
                            and (sec.get('heading') or '') == name), None)
                if cur is None:
                    cur = {'kind': 'pricing', 'heading': name or None,
                           'description': None, 'items': []}
                    sections.append(cur)
            cur['items'].append(it)
    return sections


def _insert_component(cur, item_id, k, comp):
    """Insert one bundle component, carrying its catalogue link + snapshot
    cost/sell so a pack line can later be re-costed or have a component swapped."""
    cur.execute(
        """INSERT INTO proposal_item_component
               (item_id, sort_order, heading, qty, part_number,
                catalog_item_id, unit_cost, unit_price, stock_length, swap_group)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (item_id, comp.get('sort_order', k), comp.get('heading'),
         comp.get('qty', 1), comp.get('part_number'),
         comp.get('catalog_item_id'), comp.get('unit_cost'), comp.get('unit_price'),
         comp.get('stock_length'), comp.get('swap_group')))


def _insert_line_item(cur, vid, sid, sort_order, it, section_label):
    cur.execute(
        """INSERT INTO proposal_item (version_id, section_id, sort_order, item_type,
               heading, description, sm8_material_uuid, qty, unit_price, cost_price,
               vat_rate, sm8_tax_rate_uuid, is_optional, default_selected,
               customer_visible, section, item_code, category, discount,
               editable_qty, is_subscription, choice_group)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
        (vid, sid, sort_order, it.get('item_type', 'price'), it.get('heading'),
         it.get('description'), it.get('sm8_material_uuid'), it.get('qty', 1),
         it.get('unit_price', 0), it.get('cost_price', 0), it.get('vat_rate', 20),
         it.get('sm8_tax_rate_uuid'),
         it.get('is_optional', False), it.get('default_selected', True),
         it.get('customer_visible', True), section_label, it.get('item_code'),
         it.get('category'), it.get('discount', 0), it.get('editable_qty', False),
         it.get('is_subscription', False), it.get('choice_group')))
    item_id = cur.fetchone()[0]
    for k, comp in enumerate(it.get('components') or []):
        _insert_component(cur, item_id, k, comp)
    return item_id


def _persist_sections(cur, vid, sections):
    for si, sec in enumerate(sections):
        cur.execute(
            """INSERT INTO proposal_section (version_id, sort_order, kind, heading, description, is_terms)
               VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
            (vid, si, sec.get('kind', 'pricing'), sec.get('heading'), sec.get('description'),
             bool(sec.get('is_terms'))))
        sid = cur.fetchone()[0]
        for ii, it in enumerate(sec.get('items') or []):
            _insert_line_item(cur, vid, sid, ii, it, sec.get('heading'))
        # terms sections carry their source block id + owner so the block's
        # library attachments get copied onto this quote (own file copies)
        if sec.get('is_terms') and sec.get('_terms_block_id'):
            _copy_terms_files_to_section(cur, sec.get('_terms_owner_template_id'),
                                         sec['_terms_block_id'], sid)


def get_by_token(token):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM proposal WHERE public_token=%s", (token,))
        prop = cur.fetchone()
        if not prop:
            return None
        cur.execute("""SELECT * FROM proposal_version WHERE proposal_id=%s
                       ORDER BY version_no DESC LIMIT 1""", (prop['id'],))
        ver = cur.fetchone()
        return _load(prop, ver, cur)


def get_by_id(proposal_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM proposal WHERE id=%s", (proposal_id,))
        prop = cur.fetchone()
        if not prop:
            return None
        cur.execute("""SELECT * FROM proposal_version WHERE proposal_id=%s
                       ORDER BY version_no DESC LIMIT 1""", (prop['id'],))
        ver = cur.fetchone()
        return _load(prop, ver, cur)


# Text sections whose heading is one of the standard T&C blocks are rendered in
# the collapsible "Terms & Conditions" section (online quote + PDF), not inline in
# the body — even when they were added as ordinary body sections in the builder
# rather than via the per-template Terms editor. Matched case-insensitively.
_TERMS_HEADINGS = {
    'disclaimer', 'payment terms', 'payment', 'warranty', 'guarantee',
    'terms & conditions', 'terms and conditions', 'terms', 'conditions',
    'gdpr policy', 'gdpr', 'privacy policy', 'data protection',
    'waste management', 'cancellation', 'cancellation policy',
    'complaints', 'complaints procedure',
}


def _is_terms_heading(heading):
    return (heading or '').strip().lower() in _TERMS_HEADINGS


def _load(prop, ver, cur):
    cur.execute("SELECT * FROM proposal_section WHERE version_id=%s ORDER BY sort_order, id",
                (ver['id'],))
    sections = [dict(s) for s in cur.fetchall()]
    # treat standard-T&C text sections as terms so they render in the collapsible
    # Terms block (foot) rather than inline, regardless of how they were created
    for _s in sections:
        if not _s.get('is_terms') and (_s.get('kind') == 'text') and _is_terms_heading(_s.get('heading')):
            _s['is_terms'] = True
    # section-level attachments (terms blocks render as sections, so their
    # files hang off the section, mirroring item .files)
    if sections:
        sec_ids = tuple(s['id'] for s in sections)
        cur.execute("""SELECT * FROM proposal_section_file
                       WHERE section_id IN %s ORDER BY sort_order, id""", (sec_ids,))
        secfiles = {}
        for f in cur.fetchall():
            f = dict(f)
            f['is_image'] = (f.get('mime') or '').startswith('image/')
            secfiles.setdefault(f['section_id'], []).append(f)
        for sec in sections:
            sec['files'] = secfiles.get(sec['id'], [])
    cur.execute("SELECT * FROM proposal_item WHERE version_id=%s ORDER BY sort_order, id",
                (ver['id'],))
    items = [dict(it) for it in cur.fetchall()]
    if items:
        ids = tuple(it['id'] for it in items)
        cur.execute("""SELECT * FROM proposal_item_component
                       WHERE item_id IN %s ORDER BY sort_order, id""", (ids,))
        comps = {}
        for c in cur.fetchall():
            comps.setdefault(c['item_id'], []).append(dict(c))
        cur.execute("""SELECT * FROM proposal_item_file
                       WHERE item_id IN %s ORDER BY sort_order, id""", (ids,))
        files = {}
        for f in cur.fetchall():
            f = dict(f)
            f['is_image'] = (f.get('mime') or '').startswith('image/')
            files.setdefault(f['item_id'], []).append(f)
        for it in items:
            it['components'] = comps.get(it['id'], [])
            it['files'] = files.get(it['id'], [])
    by_section = {}
    for it in items:
        by_section.setdefault(it.get('section_id'), []).append(it)
    # legacy rows added before section_id wiring: attach by label, else last section
    for it in by_section.pop(None, []):
        match = next((sec for sec in sections if sec['kind'] != 'text'
                      and (sec.get('heading') or '') == (it.get('section') or '')), None)
        if match is None and sections:
            match = sections[-1]
        if match is not None:
            by_section.setdefault(match['id'], []).append(it)
    for sec in sections:
        sec['items'] = by_section.get(sec['id'], [])
        sec['subtotal'] = _section_subtotal(sec['items'])
        sec['has_visible'] = any(
            (it['item_type'] == 'price' and it.get('customer_visible', True)
             and (it.get('heading') or _d(it.get('unit_price'))))
            or (it['item_type'] == 'text'
                and ((it.get('heading') or '').strip()
                     or (it.get('description') or '').strip()))
            for it in sec['items'])
    # all editable items, text blocks included — the money functions filter by
    # item_type themselves (text used to be dropped here, which made builder-
    # added text items invisible everywhere)
    return {'proposal': prop, 'version': ver, 'sections': sections, 'items': items}


def _line_total(it):
    """One-off line value: unit × qty, less the percentage discount (Quotient-style)."""
    gross = _d(it['unit_price']) * _d(it['qty'])
    return gross * (Decimal(100) - _d(it.get('discount'))) / Decimal(100)


def _selected(it, selected_ids=None):
    """Is this optional / multiple-choice line currently chosen?
    (Plain lines are always chosen.)"""
    if it.get('choice_group') or it['is_optional']:
        if selected_ids is not None:
            return it['id'] in selected_ids
        return bool(it['default_selected'])
    return True


def _included(it, selected_ids=None):
    """Does this line count towards the one-off customer total?"""
    if it['item_type'] != 'price':
        return False
    if not it.get('customer_visible', True):
        return False                  # internal-only: costed, never charged
    if it.get('is_subscription'):
        return False                  # monthly money, kept out of the one-off total
    return _selected(it, selected_ids)


def _choice_winners(items, selected_ids=None):
    """Resolve exactly ONE winning line per multiple-choice group (the customer's
    pick, else the first default, else the first option) — duplicates can carry
    stray default flags, and two defaults must never both count."""
    winners = {}
    for it in items:
        g = it.get('choice_group')
        if not g or it['item_type'] != 'price' or not it.get('customer_visible', True):
            continue
        if selected_ids is not None:
            if it['id'] in selected_ids and g not in winners:
                winners[g] = it['id']
        elif it.get('default_selected') and g not in winners:
            winners[g] = it['id']
    for it in items:
        g = it.get('choice_group')
        if g and it['item_type'] == 'price' and it.get('customer_visible', True) \
                and g not in winners:
            winners[g] = it['id']
    return winners


def _section_subtotal(items, selected_ids=None):
    """£ value of a section's chosen lines — one winner per choice group, same
    rule as compute_totals, so section bands never double-count options."""
    winners = _choice_winners(items, selected_ids)
    total = Decimal(0)
    for it in items:
        g = it.get('choice_group')
        if g:
            if it['item_type'] != 'price' or not it.get('customer_visible', True) \
                    or it.get('is_subscription'):
                continue
            if winners.get(g) != it['id']:
                continue
        elif not _included(it, selected_ids):
            continue
        total += _line_total(it)
    return total


def compute_totals(items, selected_ids=None, overall_discount_pct=0):
    """Server-side totals. A line counts if it's visible, not a subscription, and
    chosen (non-optional, or selected/default-selected optional & multiple-choice).
    Hidden (internal-only) lines still count toward cost so margin stays honest.
    Subscription lines accumulate separately as a monthly figure.

    overall_discount_pct: a whole-quote discount applied uniformly to the one-off
    lines AFTER per-line discounts. Scaling every line (and its VAT) by the same
    factor keeps per-rate VAT exact on mixed-rate quotes; it eats into margin and
    is excluded from the monthly figure."""
    sub = vat = cost = monthly = Decimal(0)
    chosen = []
    # resolve exactly ONE winner per multiple-choice group (customer pick, else
    # the first default, else the first option) — duplicates can carry stray
    # default flags, and two defaults must never both count
    winners = {}
    for it in items:
        g = it.get('choice_group')
        if not g or it['item_type'] != 'price' or not it.get('customer_visible', True):
            continue
        if selected_ids is not None:
            if it['id'] in selected_ids and g not in winners:
                winners[g] = it['id']
        elif it.get('default_selected') and g not in winners:
            winners[g] = it['id']
    for it in items:
        g = it.get('choice_group')
        if g and it['item_type'] == 'price' and it.get('customer_visible', True) \
                and g not in winners:
            winners[g] = it['id']
    for it in items:
        if it['item_type'] != 'price':
            continue
        if not it.get('customer_visible', True):
            cost += _d(it['cost_price']) * _d(it['qty'])
            continue
        if it.get('is_subscription'):
            if _selected(it, selected_ids):
                monthly += _line_total(it)
            continue
        if it.get('choice_group'):
            if winners.get(it['choice_group']) != it['id']:
                continue
        elif not _selected(it, selected_ids):
            continue
        line = _line_total(it)
        sub += line
        vat += line * _d(it['vat_rate']) / Decimal(100)
        cost += _d(it['cost_price']) * _d(it['qty'])
        chosen.append(it['id'])
    # whole-quote discount: clamp 0–100, scale the one-off lines + their VAT
    disc = _d(overall_discount_pct)
    disc = Decimal(0) if disc < 0 else (Decimal(100) if disc > 100 else disc)
    gross_sub = sub
    disc_amount = (gross_sub * disc / 100) if disc else Decimal(0)
    net_sub = gross_sub - disc_amount
    vat = vat * (Decimal(100) - disc) / Decimal(100)
    total = net_sub + vat
    margin = net_sub - cost
    margin_pct = (margin / net_sub * 100) if net_sub else Decimal(0)
    # Quotient's "Options selected: N of M" — tickable lines only (optional,
    # visible, not part of a pick-one choice group, where the group always
    # contributes exactly one)
    options = [it for it in items
               if it['item_type'] == 'price' and it.get('customer_visible', True)
               and it['is_optional'] and not it.get('choice_group')]
    return {
        'subtotal': gross_sub, 'net_subtotal': net_sub,
        'discount_pct': disc, 'discount_amount': disc_amount,
        'vat': vat, 'total': total, 'monthly': monthly, 'cost': cost,
        'margin': margin, 'margin_pct': margin_pct, 'chosen_ids': chosen,
        'options_total': len(options),
        'options_selected': sum(1 for it in options if _selected(it, selected_ids)),
    }


def compute_running_subtotals(items, selected_ids=None):
    """£ value for each 'subtotal' line (Quotient's Subtotal insert): the sum
    of chosen one-off price lines above it since the previous subtotal, in
    document order. Same inclusion rules as compute_totals."""
    winners = _choice_winners(items, selected_ids)
    out = {}
    run = Decimal(0)
    for it in items:
        if it['item_type'] == 'subtotal':
            out[it['id']] = run
            run = Decimal(0)
            continue
        if it['item_type'] != 'price':
            continue
        g = it.get('choice_group')
        if g:
            if not it.get('customer_visible', True) or it.get('is_subscription'):
                continue
            if winners.get(g) != it['id']:
                continue
        elif not _included(it, selected_ids):
            continue
        run += _line_total(it)
    return out


def group_items(items, selected_ids=None, sections=None):
    """Group items into ordered sections, each with its computed £ subtotal
    (ex-VAT, selected items only). Sections preserve first-appearance order;
    items with no section fall into a single unlabelled group rendered flat.
    When `sections` (the version's proposal_section rows) is supplied, each
    group also carries that section's id/description/bundle flag so the builder
    can edit them."""
    from collections import OrderedDict
    meta = {}
    for sec in (sections or []):
        if sec.get('kind') == 'text':
            continue
        meta[(sec.get('heading') or '')] = sec
    groups = OrderedDict()
    for it in items:
        sec = it.get('section') or ''
        groups.setdefault(sec, []).append(it)
    out = []
    for sec, its in groups.items():
        m = meta.get(sec, {})
        out.append({'section': sec, 'items': its,
                    'subtotal': _section_subtotal(its, selected_ids),
                    'section_id': m.get('id'),
                    'description': m.get('description'),
                    'bundle': bool(m.get('bundle'))})
    return out


def set_section_meta(proposal_id, label, description=None, bundle=None):
    """Update a pricing section's customer-facing description and/or its
    'combine into one line' flag on the latest unlocked version. Matches by
    heading label (the builder works in labels). No-op on a locked version."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return False
        vid = ver[0]
        sets, args = [], []
        if description is not None:
            sets.append('description=%s'); args.append(description or None)
        if bundle is not None:
            sets.append('bundle=%s'); args.append(bool(bundle))
        if not sets:
            return False
        args += [vid, label or '']
        cur.execute("UPDATE proposal_section SET " + ', '.join(sets) +
                    " WHERE version_id=%s AND COALESCE(heading,'')=COALESCE(%s,'')"
                    " AND kind='pricing'", args)
        return True


DEPOSIT_THRESHOLD = Decimal('1000')


def get_payment_stages(version_id):
    """Persisted payment stages for a version (empty if none defined)."""
    with db.cursor() as cur:
        cur.execute("SELECT * FROM payment_stage WHERE version_id=%s "
                    "ORDER BY sort_order, id", (version_id,))
        return cur.fetchall()


def default_stages(total):
    """Company-policy default schedule when a version has no stages of its own.
    Quotes over £1,000 take a 50% deposit on acceptance, balance on completion;
    smaller jobs are paid in full on completion."""
    if _d(total) > DEPOSIT_THRESHOLD:
        return [
            {'name': 'Deposit', 'description': 'Due on acceptance',
             'calc_type': 'pct_total', 'value': Decimal('50'), 'is_grant': False},
            {'name': 'Balance', 'description': 'Due on completion',
             'calc_type': 'remainder', 'value': Decimal('0'), 'is_grant': False},
        ]
    return [
        {'name': 'Full payment', 'description': 'Due on completion',
         'calc_type': 'remainder', 'value': Decimal('0'), 'is_grant': False},
    ]


def compute_schedule(total, stages):
    """Attach a computed £ `amount` (and a `pct` for live recalc) to each stage.
    Grant stages are info-only and excluded from the customer-payable total."""
    total = _d(total)
    grant_total = Decimal(0)
    for s in stages:
        if s.get('is_grant') and s.get('calc_type') == 'fixed':
            grant_total += _d(s['value'])
    post_grant = total - grant_total
    rows = []
    remainder_idx = []
    allocated = Decimal(0)
    for s in stages:
        ct, v = s.get('calc_type', 'pct_total'), _d(s.get('value', 0))
        if ct == 'fixed':
            amt, pct = v, None
        elif ct == 'pct_post_grant':
            amt, pct = (post_grant * v / 100), None
        elif ct == 'remainder':
            amt, pct = Decimal(0), None  # filled in after the rest are known
        else:  # pct_total
            amt, pct = (total * v / 100), v
        row = {'name': s['name'], 'description': s.get('description'),
               'amount': amt, 'pct': pct, 'is_grant': s.get('is_grant', False),
               'calc_type': ct, 'value': v, 'basis': stage_basis(ct, v)}
        rows.append(row)
        if ct == 'remainder':
            remainder_idx.append(len(rows) - 1)
        else:
            allocated += amt
    for i in remainder_idx:
        rows[i]['amount'] = total - allocated  # split evenly if more than one
        allocated += rows[i]['amount']
    customer_total = sum((r['amount'] for r in rows if not r['is_grant']), Decimal(0))
    full_total = sum((r['amount'] for r in rows), Decimal(0))
    return {'rows': rows, 'grant_total': grant_total, 'total': full_total,
            'customer_total': customer_total, 'has_grant': grant_total > 0}


def schedule_for(version_id, total):
    """Convenience: stored stages if any, else policy default, computed to £."""
    stages = get_payment_stages(version_id) or default_stages(total)
    return compute_schedule(total, stages)


def _latest_version(cur, proposal_id):
    cur.execute("""SELECT id, is_locked FROM proposal_version WHERE proposal_id=%s
                   ORDER BY version_no DESC LIMIT 1""", (proposal_id,))
    return cur.fetchone()  # (id, is_locked) tuple on a plain cursor


def set_title(proposal_id, title):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal SET title=%s, updated_at=now() WHERE id=%s",
                    (title, proposal_id))


def _section_id_for(cur, version_id, label, kind='pricing'):
    """Find (or create) the proposal_section row matching a section label, so
    items added in the builder render on the customer page."""
    if label:
        cur.execute("SELECT id FROM proposal_section WHERE version_id=%s AND heading=%s "
                    "ORDER BY sort_order, id LIMIT 1", (version_id, label))
    else:
        cur.execute("SELECT id FROM proposal_section WHERE version_id=%s AND kind='pricing' "
                    "AND heading IS NULL ORDER BY sort_order, id LIMIT 1", (version_id,))
    row = cur.fetchone()
    if row:
        return row[0]
    cur.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM proposal_section WHERE version_id=%s",
                (version_id,))
    nxt = cur.fetchone()[0]
    cur.execute("INSERT INTO proposal_section (version_id, sort_order, kind, heading) "
                "VALUES (%s,%s,%s,%s) RETURNING id", (version_id, nxt, 'pricing', label))
    return cur.fetchone()[0]


def rename_section(proposal_id, old, new):
    """Rename a section (or name the unnamed group): updates both the items'
    label and the customer-page section heading on the latest unlocked version."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return False
        vid = ver[0]
        cur.execute("UPDATE proposal_item SET section=%s WHERE version_id=%s "
                    "AND COALESCE(section,'')=COALESCE(%s,'')", (new, vid, old))
        cur.execute("UPDATE proposal_section SET heading=%s WHERE version_id=%s "
                    "AND COALESCE(heading,'')=COALESCE(%s,'') AND kind='pricing'",
                    (new, vid, old))
        return True


def add_item(proposal_id, it):
    """Append a line item (and any bundle components) to the proposal's latest
    (unlocked) version. Returns the new item id, or None if the version is locked."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return None
        vid = ver[0]
        cur.execute("SELECT COALESCE(MAX(sort_order),0)+1 FROM proposal_item WHERE version_id=%s",
                    (vid,))
        sort_order = cur.fetchone()[0]
        sid = _section_id_for(cur, vid, it.get('section'),
                              kind=('text' if it.get('item_type') == 'text' else 'pricing'))
        cur.execute(
            """INSERT INTO proposal_item (version_id, section_id, sort_order, item_type, heading,
                   description, sm8_material_uuid, qty, unit_price, cost_price, vat_rate,
                   sm8_tax_rate_uuid, is_optional, default_selected, customer_visible,
                   section, item_code, category, discount, editable_qty,
                   is_subscription, choice_group, catalog_item_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (vid, sid, sort_order, it.get('item_type', 'price'), it.get('heading'),
             it.get('description'), it.get('sm8_material_uuid'), it.get('qty', 1),
             it.get('unit_price', 0), it.get('cost_price', 0), it.get('vat_rate', 20),
             it.get('sm8_tax_rate_uuid'),
             it.get('is_optional', False), it.get('default_selected', True),
             it.get('customer_visible', True), it.get('section'),
             it.get('item_code'), it.get('category'), it.get('discount', 0),
             it.get('editable_qty', False), it.get('is_subscription', False),
             it.get('choice_group'), it.get('catalog_item_id')))
        item_id = cur.fetchone()[0]
        for k, comp in enumerate(it.get('components') or []):
            _insert_component(cur, item_id, k, comp)
        return item_id


_EDITABLE = {'heading', 'description', 'section', 'qty', 'unit_price', 'cost_price',
             'vat_rate', 'sm8_tax_rate_uuid', 'is_optional', 'default_selected',
             'customer_visible', 'item_code', 'category', 'discount', 'editable_qty',
             'is_subscription', 'choice_group'}


def _item_locked(cur, item_id):
    cur.execute("""SELECT pv.is_locked FROM proposal_item pi
                   JOIN proposal_version pv ON pv.id=pi.version_id
                   WHERE pi.id=%s""", (item_id,))
    row = cur.fetchone()
    return (row is None) or bool(row[0])


def update_item(item_id, fields):
    cols = {k: v for k, v in fields.items() if k in _EDITABLE}
    if not cols:
        return
    sets = ', '.join(f'{k}=%s' for k in cols)
    with db.get_conn() as c, c.cursor() as cur:
        if _item_locked(cur, item_id):   # accepted versions are immutable
            return
        cur.execute(f"UPDATE proposal_item SET {sets} WHERE id=%s",
                    (*cols.values(), item_id))
        group = cols.get('choice_group')
        if group:
            # exactly one default per choice group: this line if it claims it,
            # otherwise keep an existing one, otherwise the first in the group
            cur.execute("""SELECT id, default_selected FROM proposal_item
                           WHERE version_id=(SELECT version_id FROM proposal_item WHERE id=%s)
                             AND choice_group=%s ORDER BY sort_order, id""",
                        (item_id, group))
            rows = cur.fetchall()
            keep = item_id if cols.get('default_selected') else \
                next((r[0] for r in rows if r[1]), rows[0][0] if rows else None)
            if keep is not None:
                cur.execute("""UPDATE proposal_item SET default_selected=(id=%s)
                               WHERE version_id=(SELECT version_id FROM proposal_item WHERE id=%s)
                                 AND choice_group=%s""", (keep, item_id, group))


def delete_item(item_id):
    with db.get_conn() as c, c.cursor() as cur:
        if _item_locked(cur, item_id):   # accepted versions are immutable
            return
        cur.execute("DELETE FROM proposal_item WHERE id=%s", (item_id,))


def item_proposal_id(item_id):
    with db.cursor() as cur:
        cur.execute("""SELECT pv.proposal_id FROM proposal_item pi
                       JOIN proposal_version pv ON pv.id=pi.version_id
                       WHERE pi.id=%s""", (item_id,))
        row = cur.fetchone()
    return row['proposal_id'] if row else None


def move_item(item_id, direction='up'):
    """Swap a line with its neighbour inside the same section block, then renumber
    the whole version so section blocks stay contiguous."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""SELECT pi.version_id, pv.is_locked, pi.section
                       FROM proposal_item pi JOIN proposal_version pv ON pv.id=pi.version_id
                       WHERE pi.id=%s""", (item_id,))
        row = cur.fetchone()
        if not row or row[1]:
            return False
        vid, _, section = row
        cur.execute("SELECT id, COALESCE(section,'') FROM proposal_item "
                    "WHERE version_id=%s ORDER BY sort_order, id", (vid,))
        rows = cur.fetchall()
        blocks, order = {}, []
        for rid, sec in rows:
            if sec not in blocks:
                blocks[sec] = []
                order.append(sec)
            blocks[sec].append(rid)
        ids = blocks[section or '']
        i = ids.index(item_id)
        j = i - 1 if direction == 'up' else i + 1
        if j < 0 or j >= len(ids):
            return False
        ids[i], ids[j] = ids[j], ids[i]
        k = 0
        for sec in order:
            for rid in blocks[sec]:
                cur.execute("UPDATE proposal_item SET sort_order=%s WHERE id=%s", (k, rid))
                k += 1
        return True


def move_section(proposal_id, section, direction='up'):
    """Move a whole section block up/down within the latest (unlocked) version."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return False
        vid = ver[0]
        cur.execute("SELECT id, COALESCE(section,'') FROM proposal_item "
                    "WHERE version_id=%s ORDER BY sort_order, id", (vid,))
        rows = cur.fetchall()
        blocks, order = {}, []
        for rid, sec in rows:
            if sec not in blocks:
                blocks[sec] = []
                order.append(sec)
            blocks[sec].append(rid)
        key = section or ''
        if key not in blocks:
            return False
        i = order.index(key)
        j = i - 1 if direction == 'up' else i + 1
        if j < 0 or j >= len(order):
            return False
        order[i], order[j] = order[j], order[i]
        k = 0
        for sec in order:
            for rid in blocks[sec]:
                cur.execute("UPDATE proposal_item SET sort_order=%s WHERE id=%s", (k, rid))
                k += 1
        return True


def _place_after(cur, version_id, anchor_id, new_id):
    """Renumber a version so new_id sits directly after anchor_id, keeping
    section blocks contiguous (first-appearance order). Works on plain and
    dict cursors."""
    cur.execute("SELECT id, COALESCE(section,'') FROM proposal_item "
                "WHERE version_id=%s ORDER BY sort_order, id", (version_id,))
    blocks, order = {}, []
    for r in cur.fetchall():
        rid, sec = (r['id'], r['coalesce']) if isinstance(r, dict) else (r[0], r[1])
        if sec not in blocks:
            blocks[sec] = []
            order.append(sec)
        blocks[sec].append(rid)
    for sec in order:
        ids = blocks[sec]
        if new_id in ids and anchor_id in ids:
            ids.remove(new_id)
            ids.insert(ids.index(anchor_id) + 1, new_id)
    k = 0
    for sec in order:
        for rid in blocks[sec]:
            cur.execute("UPDATE proposal_item SET sort_order=%s WHERE id=%s", (k, rid))
            k += 1


def insert_blank_after(item_id, kind='price'):
    """Quotient '+' menu: insert a blank price line or text block directly
    after the given line, in its section. A blank price line inherits the
    neighbour's tax. Returns the new id, or None when locked."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""SELECT pi.version_id, pi.section_id, pi.section, pi.vat_rate,
                              pi.sm8_tax_rate_uuid, pv.is_locked
                       FROM proposal_item pi
                       JOIN proposal_version pv ON pv.id=pi.version_id
                       WHERE pi.id=%s""", (item_id,))
        row = cur.fetchone()
        if not row or row[5]:
            return None
        vid, sid, section, vat, tax_uuid, _ = row
        if kind in ('text', 'subtotal'):
            cur.execute("""INSERT INTO proposal_item (version_id, section_id, sort_order,
                               item_type, heading, section, qty, unit_price, cost_price,
                               vat_rate)
                           VALUES (%s,%s,0,%s,%s,%s,1,0,0,0) RETURNING id""",
                        (vid, sid, kind, 'Subtotal' if kind == 'subtotal' else '',
                         section))
        else:
            cur.execute("""INSERT INTO proposal_item (version_id, section_id, sort_order,
                               item_type, heading, section, qty, unit_price, cost_price,
                               vat_rate, sm8_tax_rate_uuid)
                           VALUES (%s,%s,0,'price','',%s,1,0,0,%s,%s) RETURNING id""",
                        (vid, sid, section, vat, tax_uuid))
        new_id = cur.fetchone()[0]
        _place_after(cur, vid, item_id, new_id)
        return new_id


def set_section_image(proposal_id, label, stored_path):
    """Attach a header image to a pricing section (by label) on the latest
    unlocked version. Returns the section id, or None."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return None
        cur.execute("""UPDATE proposal_section SET image_path=%s
                       WHERE version_id=%s AND kind='pricing'
                         AND COALESCE(heading,'')=COALESCE(%s,'') RETURNING id""",
                    (stored_path, ver[0], label or ''))
        row = cur.fetchone()
        return row[0] if row else None


def clear_section_image(proposal_id, label):
    """Remove a section's header image; returns the old stored_path to unlink."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return None
        cur.execute("""SELECT image_path FROM proposal_section
                       WHERE version_id=%s AND kind='pricing'
                         AND COALESCE(heading,'')=COALESCE(%s,'') AND image_path IS NOT NULL""",
                    (ver[0], label or ''))
        row = cur.fetchone()
        old = row[0] if row else None
        cur.execute("""UPDATE proposal_section SET image_path=NULL
                       WHERE version_id=%s AND kind='pricing'
                         AND COALESCE(heading,'')=COALESCE(%s,'')""",
                    (ver[0], label or ''))
        return old


def section_image_path(proposal_id, section_id):
    """The on-disk path of a section's image IF that section belongs to the
    proposal's current version (token-scoped serving)."""
    with db.cursor() as cur:
        cur.execute("""SELECT ps.image_path FROM proposal_section ps
                       JOIN proposal_version pv ON pv.id=ps.version_id
                       WHERE ps.id=%s AND pv.proposal_id=%s
                         AND pv.version_no=(SELECT MAX(version_no)
                             FROM proposal_version WHERE proposal_id=%s)""",
                    (section_id, proposal_id, proposal_id))
        row = cur.fetchone()
    return row['image_path'] if row and row['image_path'] else None


def section_images_by_label(data):
    """{label: {id, image_path}} for pricing sections — lets the builder
    (which works in section labels) show/manage header images."""
    out = {}
    for s in data.get('sections', []):
        if s.get('kind') != 'text':
            out[s.get('heading') or ''] = {'id': s['id'],
                                           'image_path': s.get('image_path')}
    return out


def delete_section(proposal_id, label):
    """Quotient section ✕: remove a whole section block — its lines (text
    included) and the customer-page section row — from the latest unlocked
    version."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return False
        vid = ver[0]
        cur.execute("DELETE FROM proposal_item WHERE version_id=%s "
                    "AND COALESCE(section,'')=COALESCE(%s,'')", (vid, label or ''))
        cur.execute("DELETE FROM proposal_section WHERE version_id=%s AND kind='pricing' "
                    "AND COALESCE(heading,'')=COALESCE(%s,'')", (vid, label or ''))
        return True


def duplicate_item(item_id):
    """Insert a copy of a line (and its components) directly after the original.
    Returns the new item id, or None if the version is locked."""
    with db.get_conn() as c:
        with db.cursor(c) as cur:
            cur.execute("""SELECT pi.version_id, pi.sort_order, pv.is_locked
                           FROM proposal_item pi
                           JOIN proposal_version pv ON pv.id=pi.version_id
                           WHERE pi.id=%s""", (item_id,))
            it = cur.fetchone()
            if not it or it['is_locked']:
                return None
            cur.execute(
                """INSERT INTO proposal_item (version_id, sort_order, item_type, heading,
                       description, sm8_material_uuid, qty, unit_price, cost_price, vat_rate,
                       sm8_tax_rate_uuid, is_optional, default_selected, customer_visible,
                       section, item_code, category, discount, editable_qty,
                       is_subscription, choice_group, catalog_item_id)
                   SELECT version_id, sort_order, item_type, heading, description,
                          sm8_material_uuid, qty, unit_price, cost_price, vat_rate,
                          sm8_tax_rate_uuid, is_optional, default_selected, customer_visible,
                          section, item_code, category, discount, editable_qty,
                          is_subscription, choice_group, catalog_item_id
                   FROM proposal_item WHERE id=%s RETURNING id""", (item_id,))
            new_id = cur.fetchone()['id']
            cur.execute("""INSERT INTO proposal_item_component (item_id, sort_order,
                               heading, qty, part_number, catalog_item_id,
                               unit_cost, unit_price, stock_length, swap_group)
                           SELECT %s, sort_order, heading, qty, part_number, catalog_item_id,
                               unit_cost, unit_price, stock_length, swap_group
                           FROM proposal_item_component WHERE item_id=%s""",
                        (new_id, item_id))
            _copy_item_files(cur, item_id, new_id)
            # the copy sits directly after the original, blocks stay contiguous
            _place_after(cur, it['version_id'], item_id, new_id)
            return new_id


def set_valid_until(proposal_id, d):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal SET valid_until=%s, updated_at=now() WHERE id=%s",
                    (d, proposal_id))


def list_events(proposal_id, limit=15):
    with db.cursor() as cur:
        cur.execute("""SELECT kind, detail, ip, at FROM proposal_event
                       WHERE proposal_id=%s ORDER BY id DESC LIMIT %s""",
                    (proposal_id, limit))
        return cur.fetchall()


def set_price_display(proposal_id, mode):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal SET price_display=%s, updated_at=now() "
                    "WHERE id=%s", (mode, proposal_id))


def set_overall_discount(proposal_id, pct):
    try:
        pct = float(pct)
    except (TypeError, ValueError):
        return
    pct = max(0.0, min(pct, 100.0))
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal SET overall_discount_pct=%s, updated_at=now() "
                    "WHERE id=%s", (pct, proposal_id))


def odp(proposal):
    """The whole-quote discount % off a proposal dict (0 when absent)."""
    return proposal.get('overall_discount_pct') or 0


def number_in_use(n):
    with db.cursor() as cur:
        cur.execute("SELECT 1 FROM proposal WHERE number=%s", (n,))
        return cur.fetchone() is not None


def list_by_job(sm8_job_uuid):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM proposal WHERE sm8_job_uuid=%s "
                    "ORDER BY updated_at DESC NULLS LAST, id DESC", (sm8_job_uuid,))
        return cur.fetchall()


# ---- per-line attachments (Quotient's 🖼 icon) ------------------------------

def add_item_file(item_id, filename, mime, size_bytes, stored_path):
    """Attach an uploaded file to a line; returns the new row id (None when
    the version is locked)."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""SELECT pv.is_locked FROM proposal_item pi
                       JOIN proposal_version pv ON pv.id=pi.version_id
                       WHERE pi.id=%s""", (item_id,))
        row = cur.fetchone()
        if not row or row[0]:
            return None
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM proposal_item_file "
                    "WHERE item_id=%s", (item_id,))
        so = cur.fetchone()[0]
        cur.execute("""INSERT INTO proposal_item_file (item_id, sort_order, filename,
                           mime, size_bytes, stored_path)
                       VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (item_id, so, filename, mime, size_bytes, stored_path))
        return cur.fetchone()[0]


def get_item_file(file_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM proposal_item_file WHERE id=%s", (file_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def delete_item_file(file_id):
    """Remove the row; returns the stored_path so the caller can unlink it.
    Files on accepted (locked) versions are part of the legal record."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""SELECT pv.is_locked FROM proposal_item_file f
                       JOIN proposal_item pi ON pi.id=f.item_id
                       JOIN proposal_version pv ON pv.id=pi.version_id
                       WHERE f.id=%s""", (file_id,))
        row = cur.fetchone()
        if not row or row[0]:
            return None
        cur.execute("DELETE FROM proposal_item_file WHERE id=%s RETURNING stored_path",
                    (file_id,))
        row = cur.fetchone()
        return row[0] if row else None


def file_proposal_id(file_id):
    with db.cursor() as cur:
        cur.execute("""SELECT pv.proposal_id FROM proposal_item_file f
                       JOIN proposal_item pi ON pi.id=f.item_id
                       JOIN proposal_version pv ON pv.id=pi.version_id
                       WHERE f.id=%s""", (file_id,))
        row = cur.fetchone()
    return row['proposal_id'] if row else None


def _copy_item_files(cur, src_item_id, dst_item_id):
    """Duplicate the attachment rows AND their disk files (each row owns its
    file, so deletes stay independent)."""
    import os
    import shutil
    cur.execute("SELECT sort_order, filename, mime, size_bytes, stored_path "
                "FROM proposal_item_file WHERE item_id=%s ORDER BY sort_order, id",
                (src_item_id,))
    rows = cur.fetchall()
    for r in rows:
        so, fname, mime, size, path = (
            (r['sort_order'], r['filename'], r['mime'], r['size_bytes'],
             r['stored_path']) if isinstance(r, dict)
            else (r[0], r[1], r[2], r[3], r[4]))
        new_path = path
        try:
            base = os.path.basename(path)
            new_path = os.path.join(os.path.dirname(path),
                                    secrets.token_hex(4) + '-' + base.split('-', 1)[-1])
            shutil.copy2(path, new_path)
        except OSError:
            continue   # source file missing: skip rather than break the copy
        cur.execute("""INSERT INTO proposal_item_file (item_id, sort_order, filename,
                           mime, size_bytes, stored_path)
                       VALUES (%s,%s,%s,%s,%s,%s)""",
                    (dst_item_id, so, fname, mime, size, new_path))


def set_proposal_source(proposal_id, source):
    """Tag how a proposal was created (e.g. 'auto' for the auto-quote)."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal SET source=%s WHERE id=%s", (source, proposal_id))


def duplicate_proposal(proposal_id, to_job=None):
    """Quotient 'Copy to New Quote': a fresh draft (new number + link) copying
    the latest version's sections, lines (components and tax included) and
    payment stages. With `to_job` ({uuid, number, customer_name, customer_email})
    the copy lands on a DIFFERENT job. Returns the new proposal id, or None."""
    src = get_by_id(proposal_id)
    if not src:
        return None
    prop = src['proposal']
    job_uuid = (to_job or {}).get('uuid') or prop['sm8_job_uuid']
    job_no = (to_job or {}).get('number') or prop['sm8_job_number']
    cust = (to_job or {}).get('customer_name') or prop['customer_name']
    email = (to_job or {}).get('customer_email') or prop['customer_email']
    token = secrets.token_urlsafe(20)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT nextval('proposal_number_seq')")
        number = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO proposal (number, sm8_job_uuid, sm8_job_number,
                   customer_name, customer_email, title, public_token,
                   status, valid_until, price_display, overall_discount_pct, quote_ref)
               VALUES (%s,%s,%s,%s,%s,%s,%s,'draft',%s,%s,%s,%s) RETURNING id""",
            (number, job_uuid, job_no, cust, email, prop['title'],
             token, prop['valid_until'], prop['price_display'],
             prop.get('overall_discount_pct') or 0,
             next_quote_ref(job_uuid, job_no)))
        new_pid = cur.fetchone()[0]
        cur.execute("""INSERT INTO proposal_version (proposal_id, version_no, kind, state)
                       VALUES (%s,1,'original','draft') RETURNING id""", (new_pid,))
        new_vid = cur.fetchone()[0]
        _copy_version_content(cur, src, new_vid)
        detail = f"copied from #{prop['number']}" + (f" to job {job_no}" if to_job else "")
        cur.execute("INSERT INTO proposal_event (proposal_id, version_id, kind, detail)"
                    " VALUES (%s,%s,'created',%s)", (new_pid, new_vid, detail))
        return new_pid


def _copy_version_content(cur, src, new_vid):
    """Copy a loaded version's sections, items (components + attachments) and
    payment stages into another version row."""
    import os
    import shutil
    secmap = {}
    for s in src['sections']:
        img = s.get('image_path')
        if img:                       # give the copy its own image file
            try:
                base = os.path.basename(img)
                new_img = os.path.join(os.path.dirname(img),
                                       secrets.token_hex(4) + '-' + base.split('-', 1)[-1])
                shutil.copy2(img, new_img)
                img = new_img
            except OSError:
                img = None
        cur.execute(
            """INSERT INTO proposal_section (version_id, sort_order, kind,
                   heading, description, image_path, is_terms)
               VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (new_vid, s['sort_order'], s['kind'], s.get('heading'),
             s.get('description'), img, bool(s.get('is_terms'))))
        secmap[s['id']] = cur.fetchone()[0]
    for it in src['items']:
        cur.execute(
            """INSERT INTO proposal_item (version_id, section_id, sort_order,
                   item_type, heading, description, sm8_material_uuid, qty,
                   unit_price, cost_price, vat_rate, sm8_tax_rate_uuid,
                   is_optional, default_selected, customer_visible, section,
                   item_code, category, discount, editable_qty,
                   is_subscription, choice_group, catalog_item_id)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               RETURNING id""",
            (new_vid, secmap.get(it.get('section_id')), it['sort_order'],
             it['item_type'], it.get('heading'), it.get('description'),
             it.get('sm8_material_uuid'), it.get('qty', 1),
             it.get('unit_price', 0), it.get('cost_price', 0),
             it.get('vat_rate', 20), it.get('sm8_tax_rate_uuid'),
             it.get('is_optional', False), it.get('default_selected', True),
             it.get('customer_visible', True), it.get('section'),
             it.get('item_code'), it.get('category'), it.get('discount', 0),
             it.get('editable_qty', False), it.get('is_subscription', False),
             it.get('choice_group'), it.get('catalog_item_id')))
        new_item = cur.fetchone()[0]
        for comp in it.get('components') or []:
            _insert_component(cur, new_item, comp.get('sort_order', 0), comp)
        _copy_item_files(cur, it['id'], new_item)
    for j, st in enumerate(get_payment_stages(src['version']['id'])):
        cur.execute(
            """INSERT INTO payment_stage (version_id, sort_order, name,
                   description, calc_type, value, is_grant)
               VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (new_vid, j, st['name'], st.get('description'),
             st['calc_type'], st['value'], st.get('is_grant', False)))


def create_variation(proposal_id):
    """The promise on the locked banner: a new editable draft VERSION of an
    accepted quote, same number and customer link, copying the accepted
    content. The accepted version stays locked with its PDF — the legal
    record is untouched. Returns the new version id, or None."""
    src = get_by_id(proposal_id)
    if not src or not src['version']['is_locked']:
        return None
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO proposal_version (proposal_id, version_no,
                           kind, state)
                       VALUES (%s,%s,'variation','draft') RETURNING id""",
                    (proposal_id, src['version']['version_no'] + 1))
        new_vid = cur.fetchone()[0]
        _copy_version_content(cur, src, new_vid)
        cur.execute("INSERT INTO proposal_event (proposal_id, version_id, kind, detail)"
                    " VALUES (%s,%s,'variation_created',%s)",
                    (proposal_id, new_vid,
                     f"v{src['version']['version_no'] + 1} from accepted "
                     f"v{src['version']['version_no']}"))
        cur.execute("UPDATE proposal SET status='draft', updated_at=now() WHERE id=%s",
                    (proposal_id,))
        return new_vid


# ---- org-wide settings (key/value) ------------------------------------------

def get_org_setting(key, default=None):
    with db.cursor() as cur:
        cur.execute("SELECT value FROM org_setting WHERE key=%s", (key,))
        row = cur.fetchone()
    return row['value'] if row else default


def set_org_setting(key, value):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO org_setting (key, value) VALUES (%s,%s)
                       ON CONFLICT (key) DO UPDATE
                       SET value=EXCLUDED.value, updated_at=now()""",
                    (key, str(value)))


EMAIL_TPL_DEFAULTS = {
    'email_subject': 'Quote #<quote-no> from <company>',
    'email_heading': 'Your quote is ready \u2014 #<quote-no>',
    'email_message': ("Hi <Name>,\n\nYour quote is ready \u2014 click the button below "
                      "to view it online, choose any options, and accept when you\u2019re "
                      "happy. Any questions, just reply to this email."),
}


def email_template():
    """The org's editable quote-email template (subject / heading / message),
    falling back to the built-in defaults. Merge tags (<Name>, <quote-no>,
    <company>, <total>, <valid-until>) are resolved at send/preview time."""
    return {k[6:]: get_org_setting(k, v) for k, v in EMAIL_TPL_DEFAULTS.items()}


def set_email_template(fields):
    for short, val in (fields or {}).items():
        key = 'email_' + short
        if key in EMAIL_TPL_DEFAULTS and val is not None:
            set_org_setting(key, val)


import json as _json

STANDARD_TERMS_DEFAULT = [
    {"heading": "Disclaimer",
     "body": ("We trust we have interpreted your requirements correctly as every effort "
              "has been made to correctly quote for your project. If there are any changes "
              "to be made, please let us know. This is a fixed quote based on the details "
              "described. However, this doesn\u2019t include any remedial work for unforeseen "
              "circumstances which will be charged at a rate of \u00a355/hr plus materials + "
              "VAT. Work to be agreed prior to being carried out.")},
    {"heading": "Payment terms",
     "body": ("Payments to: Your Company Ltd \u00b7 Sort Code 00-00-00 \u00b7 "
              "Account Number 00000000. A deposit becomes payable on acceptance for quotes "
              "over \u00a31,000.00; smaller jobs are settled on completion.")},
    {"heading": "Warranty",
     "body": "All work is covered by a 12-month parts and labour warranty."},
    {"heading": "Terms & Conditions",
     "body": ("For us to proceed with the works described, the quote must be accepted by "
              "clicking the \u201cAccept\u201d button, or by confirmation verbally, in writing, "
              "or via a Purchase Order, in which case we will assume you wish us to carry out "
              "the work. If accepted, you are entitled to cancel within 14 days of acceptance "
              "by writing to accounts@example.com. Work carried out within the "
              "14-day cooling-off period at your request may incur reasonable costs if "
              "subsequently cancelled.")},
    {"heading": "GDPR Policy",
     "body": ("We keep your name, address, phone and email solely to arrange appointments "
              "and service reminders, and to register warranties/Building Regulations "
              "compliance with Gas Safe / OFTEC. We do not use your details for marketing. "
              "Contact us to be removed from our database.")},
    {"heading": "Waste Management",
     "body": ("We remove all waste from site free of charge, including scrap metal which "
              "offsets the cost of waste management. If you wish to keep the scrap, we will "
              "either charge separately for waste removal, or leave all waste on site for you "
              "to dispose of correctly.")},
]


def _norm_terms_blocks(raw_list):
    """Clean a list of {id?,heading,body} dicts: drop empties, assign a stable
    uuid id to any block that lacks one (handles legacy data with no ids)."""
    out = []
    for b in raw_list or []:
        heading = (b.get("heading") or "").strip()
        body = (b.get("body") or "").strip()
        if not (heading or body):
            continue
        bid = (b.get("id") or "").strip() or secrets.token_hex(8)
        out.append({"id": bid, "heading": heading, "body": body})
    return out


def standard_terms():
    """The org's master set of standard terms blocks ({id, heading, body}).
    Edited in Settings; the default used for quotes created WITHOUT a template,
    and the seed copied into a template's own terms when it is created. Each
    block carries a stable uuid `id` so attachments can hang off it."""
    raw = get_org_setting("standard_terms")
    if not raw:
        return _norm_terms_blocks(STANDARD_TERMS_DEFAULT)
    try:
        return _norm_terms_blocks(_json.loads(raw))
    except Exception:
        return _norm_terms_blocks(STANDARD_TERMS_DEFAULT)


def set_standard_terms(blocks):
    set_org_setting("standard_terms", _json.dumps(_norm_terms_blocks(blocks)))


def template_terms(template_id):
    """A template's OWN terms blocks. NULL `terms` column means the template
    predates the per-template feature, so fall back to the global terms (read
    only — it is not seeded back into the column)."""
    with db.cursor() as cur:
        cur.execute("SELECT terms FROM org_proposal_template WHERE id=%s", (template_id,))
        row = cur.fetchone()
    if not row or row.get("terms") is None:
        return standard_terms()
    try:
        return _norm_terms_blocks(_json.loads(row["terms"]))
    except Exception:
        return standard_terms()


def set_template_terms(template_id, blocks):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE org_proposal_template SET terms=%s WHERE id=%s",
                    (_json.dumps(_norm_terms_blocks(blocks)), template_id))


def _seed_terms_json():
    """JSON for a fresh copy of the current global standard terms (new uuids) —
    used to seed a template's `terms` column inside its create transaction."""
    seed = [{"id": secrets.token_hex(8), "heading": b["heading"], "body": b["body"]}
            for b in standard_terms()]
    return _json.dumps(seed)


def seed_template_terms(template_id):
    """Copy the CURRENT global standard terms into a freshly-created template's
    own `terms` column (seed once, independent thereafter). Each seeded block
    gets a NEW uuid id so its attachments are distinct from the global ones."""
    seed = [{"id": secrets.token_hex(8), "heading": b["heading"], "body": b["body"]}
            for b in standard_terms()]
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE org_proposal_template SET terms=%s WHERE id=%s",
                    (_json.dumps(seed), template_id))


def _terms_sections(blocks=None, owner_template_id=None):
    """Terms blocks as text sections flagged is_terms (render at the foot of the
    quote; still editable per-quote in the builder). `blocks` defaults to the
    global standard terms. Each section carries `_terms_block_id` and
    `_terms_owner_template_id` so create can copy the block's library
    attachments onto the resulting quote section."""
    blocks = blocks if blocks is not None else standard_terms()
    return [{"kind": "text", "heading": t.get("heading"), "description": t.get("body"),
             "items": [], "is_terms": True, "_terms_block_id": t.get("id"),
             "_terms_owner_template_id": owner_template_id} for t in blocks]


# ── attachments on terms blocks (library: global or per-template) ────────────
def list_terms_files(owner_template_id, block_id):
    """Library attachments for one terms block (owner_template_id NULL = global)."""
    with db.cursor() as cur:
        if owner_template_id is None:
            cur.execute("SELECT * FROM terms_block_file WHERE owner_template_id IS NULL "
                        "AND block_id=%s ORDER BY sort_order, id", (block_id,))
        else:
            cur.execute("SELECT * FROM terms_block_file WHERE owner_template_id=%s "
                        "AND block_id=%s ORDER BY sort_order, id",
                        (owner_template_id, block_id))
        return [dict(r) for r in cur.fetchall()]


def terms_files_by_block(owner_template_id):
    """All library attachments for an owner, grouped by block_id (for the editor)."""
    with db.cursor() as cur:
        if owner_template_id is None:
            cur.execute("SELECT * FROM terms_block_file WHERE owner_template_id IS NULL "
                        "ORDER BY sort_order, id")
        else:
            cur.execute("SELECT * FROM terms_block_file WHERE owner_template_id=%s "
                        "ORDER BY sort_order, id", (owner_template_id,))
        out = {}
        for r in cur.fetchall():
            r = dict(r)
            out.setdefault(r["block_id"], []).append(r)
        return out


def add_terms_file(owner_template_id, block_id, filename, mime, size_bytes, stored_path):
    with db.get_conn() as c, c.cursor() as cur:
        if owner_template_id is None:
            cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM terms_block_file "
                        "WHERE owner_template_id IS NULL AND block_id=%s", (block_id,))
        else:
            cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM terms_block_file "
                        "WHERE owner_template_id=%s AND block_id=%s",
                        (owner_template_id, block_id))
        so = cur.fetchone()[0]
        cur.execute("""INSERT INTO terms_block_file (owner_template_id, block_id,
                           sort_order, filename, mime, size_bytes, stored_path)
                       VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (owner_template_id, block_id, so, filename, mime, size_bytes, stored_path))
        return cur.fetchone()[0]


def get_terms_file(file_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM terms_block_file WHERE id=%s", (file_id,))
        r = cur.fetchone()
        return dict(r) if r else None


def delete_terms_file(file_id):
    """Delete the row; return its stored_path so the caller can unlink the file."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM terms_block_file WHERE id=%s RETURNING stored_path",
                    (file_id,))
        r = cur.fetchone()
        return r[0] if r else None


# ── attachments on a quote SECTION (terms render as sections, not item rows) ──
def add_section_file(cur, section_id, sort_order, filename, mime, size_bytes, stored_path):
    cur.execute("""INSERT INTO proposal_section_file (section_id, sort_order,
                       filename, mime, size_bytes, stored_path)
                   VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                (section_id, sort_order, filename, mime, size_bytes, stored_path))
    return cur.fetchone()[0]


def get_section_file(file_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM proposal_section_file WHERE id=%s", (file_id,))
        r = cur.fetchone()
        return dict(r) if r else None


def _copy_terms_files_to_section(cur, owner_template_id, block_id, section_id):
    """Copy a terms block's LIBRARY attachments onto a quote section (each quote
    owns its own file copies, so deleting a quote never touches the library /
    template original — mirrors text_items.copy_files_to_item)."""
    import os
    import shutil
    import config
    if owner_template_id is None:
        cur.execute("SELECT sort_order, filename, mime, size_bytes, stored_path "
                    "FROM terms_block_file WHERE owner_template_id IS NULL AND block_id=%s "
                    "ORDER BY sort_order, id", (block_id,))
    else:
        cur.execute("SELECT sort_order, filename, mime, size_bytes, stored_path "
                    "FROM terms_block_file WHERE owner_template_id=%s AND block_id=%s "
                    "ORDER BY sort_order, id", (owner_template_id, block_id))
    for r in cur.fetchall():
        so, fname, mime, size, path = r[0], r[1], r[2], r[3], r[4]
        dst = path
        try:
            os.makedirs(config.FILES_DIR, exist_ok=True)
            dst = os.path.join(config.FILES_DIR, f"sec-{secrets.token_hex(8)}-{fname}")
            shutil.copyfile(path, dst)
        except Exception:
            dst = path
        add_section_file(cur, section_id, so, fname, mime, size or 0, dst)


def default_expiry_days():
    """How long new quotes stay valid (Ali-adjustable, 1–365, default 30)."""
    try:
        days = int(get_org_setting('default_expiry_days', '30'))
    except (TypeError, ValueError):
        return 30
    return min(max(days, 1), 365)


# ---- org-level saved quote templates ("Copy to Template") ------------------

_TPL_ITEM_COLS = ('item_type', 'heading', 'description', 'section', 'item_code',
                  'category', 'qty', 'unit_price', 'cost_price', 'vat_rate',
                  'sm8_tax_rate_uuid', 'is_optional', 'default_selected',
                  'customer_visible', 'discount', 'editable_qty',
                  'is_subscription', 'choice_group')

_TPL_DEFAULTS = {'item_type': 'price', 'qty': 1, 'unit_price': 0,
                 'cost_price': 0, 'vat_rate': 20, 'discount': 0,
                 'is_optional': False, 'default_selected': True,
                 'customer_visible': True, 'editable_qty': False,
                 'is_subscription': False}


def create_template_from_proposal(proposal_id, name=None):
    """Quotient 'Copy to Template': snapshot the quote's current content as a
    reusable starting point (attachments excluded). Walks the SECTION
    structure: text sections (which have no item rows) become text items so
    they round-trip through _flat_to_sections on create."""
    src = get_by_id(proposal_id)
    if not src:
        return None
    prop = src['proposal']
    name = (name or '').strip() or prop['title'] or f'Quote #{prop["number"]} template'
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO org_proposal_template (name, title, price_display)
                       VALUES (%s,%s,%s) RETURNING id""",
                    (name, prop['title'], prop['price_display']))
        tid = cur.fetchone()[0]
        seq = [0]

        def emit(it):
            cur.execute(
                f"""INSERT INTO org_proposal_template_item
                        (template_id, sort_order, {', '.join(_TPL_ITEM_COLS)})
                    VALUES (%s,%s,{','.join(['%s'] * len(_TPL_ITEM_COLS))})
                    RETURNING id""",
                (tid, seq[0], *[it.get(k) if it.get(k) is not None
                                else _TPL_DEFAULTS.get(k)
                                for k in _TPL_ITEM_COLS]))
            seq[0] += 1
            new_item = cur.fetchone()[0]
            for comp in it.get('components') or []:
                cur.execute(
                    """INSERT INTO org_proposal_template_component
                           (item_id, sort_order, heading, qty, part_number)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (new_item, comp.get('sort_order', 0), comp.get('heading'),
                     comp.get('qty', 1), comp.get('part_number')))

        for sec in src['sections']:
            if sec['kind'] == 'text':
                if (sec.get('heading') or '').strip() or (sec.get('description') or '').strip():
                    emit({'item_type': 'text', 'heading': sec.get('heading'),
                          'description': sec.get('description')})
                continue
            for it in sec['items']:
                emit(it)
        cur.execute("UPDATE org_proposal_template SET terms=%s WHERE id=%s",
                    (_seed_terms_json(), tid))
        return tid


def create_template_from_items(name, items, title=None, price_display='line',
                               schedule_template_id=None):
    """Create an editable org template directly from a list of item dicts (the
    same shape proposal_templates uses). Bundles carry their `components`. Used
    to seed the built-in code templates into the editable library."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO org_proposal_template (name, title, price_display,
                                                          schedule_template_id)
                       VALUES (%s,%s,%s,%s) RETURNING id""",
                    (name, title, price_display, schedule_template_id))
        tid = cur.fetchone()[0]
        for seq, it in enumerate(items):
            cur.execute(
                f"""INSERT INTO org_proposal_template_item
                        (template_id, sort_order, {', '.join(_TPL_ITEM_COLS)})
                    VALUES (%s,%s,{','.join(['%s'] * len(_TPL_ITEM_COLS))})
                    RETURNING id""",
                (tid, seq, *[it.get(k) if it.get(k) is not None
                             else _TPL_DEFAULTS.get(k) for k in _TPL_ITEM_COLS]))
            new_item = cur.fetchone()[0]
            for cseq, comp in enumerate(it.get('components') or []):
                cur.execute(
                    """INSERT INTO org_proposal_template_component
                           (item_id, sort_order, heading, qty, part_number)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (new_item, comp.get('sort_order', cseq), comp.get('heading'),
                     comp.get('qty', 1), comp.get('part_number')))
        cur.execute("UPDATE org_proposal_template SET terms=%s WHERE id=%s",
                    (_seed_terms_json(), tid))
        return tid


def org_template_name_exists(name):
    with db.cursor() as cur:
        cur.execute("SELECT 1 FROM org_proposal_template WHERE lower(name)=lower(%s) LIMIT 1",
                    (name or '',))
        return cur.fetchone() is not None


def list_org_templates():
    with db.cursor() as cur:
        cur.execute("""SELECT t.*, count(i.id) AS n_items
                       FROM org_proposal_template t
                       LEFT JOIN org_proposal_template_item i ON i.template_id = t.id
                       GROUP BY t.id ORDER BY lower(t.name), t.id""")
        return [dict(r) for r in cur.fetchall()]


def get_org_template(template_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM org_proposal_template WHERE id=%s", (template_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def rename_org_template(template_id, name):
    name = (name or '').strip()
    if not name:
        return
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE org_proposal_template SET name=%s WHERE id=%s",
                    (name, template_id))


def delete_org_template(template_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM org_proposal_template WHERE id=%s RETURNING id",
                    (template_id,))
        return cur.fetchone() is not None


def set_org_template_schedule(template_id, schedule_template_id):
    """Which payment-schedule template quotes created from this saved quote
    template start with (None = org default / company policy)."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE org_proposal_template SET schedule_template_id=%s "
                    "WHERE id=%s", (schedule_template_id, template_id))


def org_template_items(template_id):
    """Template content shaped exactly like the built-in templates' item
    dicts, ready for create_proposal (merge tags resolve at create)."""
    with db.cursor() as cur:
        cur.execute("SELECT * FROM org_proposal_template_item WHERE template_id=%s "
                    "ORDER BY sort_order, id", (template_id,))
        items = [dict(i) for i in cur.fetchall()]
        for it in items:
            cur.execute("""SELECT sort_order, heading, qty, part_number
                           FROM org_proposal_template_component
                           WHERE item_id=%s ORDER BY sort_order, id""", (it['id'],))
            comps = [dict(x) for x in cur.fetchall()]
            if comps:
                it['components'] = comps
            it.pop('id', None)
            it.pop('template_id', None)
            it.pop('sort_order', None)
    return items


# ---- in-place editing of saved quote templates (Phase: template editor) ----
# Mirrors the per-proposal item editor (update_item / move_item) and the
# schedule-stage template editor (add/update/delete/move_template_stage).

_TPL_NUMERIC_COLS = {'qty', 'unit_price', 'cost_price', 'vat_rate', 'discount'}
_TPL_BOOL_COLS = {'is_optional', 'default_selected', 'customer_visible',
                  'editable_qty', 'is_subscription'}
_TPL_PRICE_DISPLAYS = {'line', 'subtotals', 'totals', 'hidden'}


def _tpl_to_num(v):
    try:
        return Decimal(str(v).strip() or 0)
    except Exception:
        return Decimal(0)


def _tpl_to_bool(v):
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ('on', '1', 'true', 'yes')


def create_blank_template(name='New template'):
    """Create an empty saved quote template plus one starter price line, so the
    editor has something to show. Returns the new template id."""
    name = (name or '').strip() or 'New template'
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO org_proposal_template (name, title, price_display)
                       VALUES (%s, NULL, 'line') RETURNING id""", (name,))
        tid = cur.fetchone()[0]
        cur.execute("""INSERT INTO org_proposal_template_item
                           (template_id, sort_order, item_type, heading, qty,
                            unit_price, vat_rate)
                       VALUES (%s, 0, 'price', '', 1, 0, 20)""", (tid,))
        cur.execute("UPDATE org_proposal_template SET terms=%s WHERE id=%s",
                    (_seed_terms_json(), tid))
        return tid


def template_draft_pid(template_id):
    """The proposal id of a template's editable builder draft, or None."""
    with db.cursor() as cur:
        cur.execute("SELECT builder_pid FROM org_proposal_template WHERE id=%s",
                    (template_id,))
        r = cur.fetchone()
        return (r or {}).get('builder_pid')


def ensure_template_draft(template_id):
    """Return the proposal id of this template's editable builder draft, creating
    it on first use from the template's current flat items + its own terms +
    schedule. The draft is flagged is_template and carries no job; it is edited
    in the ordinary builder and DUPLICATED onto a job when the template is used."""
    tpl = get_org_template(template_id)
    if not tpl:
        return None
    pid = tpl.get('builder_pid')
    if pid and get_by_id(pid):
        return pid
    items = org_template_items(template_id)
    stages = (schedule_template_stages(tpl['schedule_template_id'])
              if tpl.get('schedule_template_id') else None)
    token = secrets.token_urlsafe(20)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT nextval('proposal_number_seq')")
        number = cur.fetchone()[0]
        # templates carry no job; sentinel job fields keep the NOT NULL columns
        # satisfied without colliding with any real job (is_template gates them out)
        cur.execute(
            """INSERT INTO proposal (number, sm8_job_uuid, sm8_job_number,
                   customer_name, customer_email, title, public_token, status,
                   price_display, is_template)
               VALUES (%s,%s,'',NULL,'',%s,%s,'draft',%s,TRUE) RETURNING id""",
            (number, f'tpl:{template_id}',
             tpl.get('title') or tpl.get('name'),
             token, tpl.get('price_display') or 'line'))
        new_pid = cur.fetchone()[0]
        cur.execute("""INSERT INTO proposal_version (proposal_id, version_no, kind, state)
                       VALUES (%s,1,'original','draft') RETURNING id""", (new_pid,))
        vid = cur.fetchone()[0]
        _secs = _flat_to_sections(items)
        # only seed the standard terms when the template body doesn't already
        # carry its own terms blocks (migrated templates built terms inline)
        _has_terms = any(it.get('item_type') == 'text' and _is_terms_heading(it.get('heading'))
                         for it in items)
        if not _has_terms:
            _secs = _secs + _terms_sections(template_terms(template_id),
                                            owner_template_id=template_id)
        _persist_sections(cur, vid, _secs)
        for j, st in enumerate(stages or []):
            cur.execute(
                """INSERT INTO payment_stage (version_id, sort_order, name,
                       description, calc_type, value, is_grant)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (vid, st.get('sort_order', j), st.get('name'), st.get('description'),
                 st.get('calc_type', 'pct_total'), st.get('value', 0),
                 st.get('is_grant', False)))
        cur.execute("UPDATE org_proposal_template SET builder_pid=%s WHERE id=%s",
                    (new_pid, template_id))
    return new_pid


def apply_job_context(pid, job, valid_until=None, title=None):
    """After duplicating a template draft onto a job: resolve <merge tags> in the
    title and every section/line using the job, and set the valid-until date."""
    data = get_by_id(pid)
    if not data:
        return
    mctx = merge_ctx(job)
    base_title = title if title is not None else data['proposal'].get('title')
    new_title = resolve_merge_tags(base_title, mctx)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal SET title=%s, valid_until=COALESCE(%s, valid_until) "
                    "WHERE id=%s", (new_title, valid_until, pid))
        for sec in data['sections']:
            cur.execute("UPDATE proposal_section SET heading=%s, description=%s WHERE id=%s",
                        (resolve_merge_tags(sec.get('heading'), mctx),
                         resolve_merge_tags(sec.get('description'), mctx), sec['id']))
        for it in data['items']:
            cur.execute("UPDATE proposal_item SET heading=%s, description=%s WHERE id=%s",
                        (resolve_merge_tags(it.get('heading'), mctx),
                         resolve_merge_tags(it.get('description'), mctx), it['id']))


def set_template_meta(template_id, name=None, title=None, price_display=None):
    """Update only the supplied fields on a saved quote template."""
    sets, vals = [], []
    if name is not None:
        nm = (name or '').strip()
        if nm:
            sets.append('name=%s')
            vals.append(nm)
    if title is not None:
        sets.append('title=%s')
        vals.append(title if title.strip() else None)
    if price_display is not None and price_display in _TPL_PRICE_DISPLAYS:
        sets.append('price_display=%s')
        vals.append(price_display)
    if not sets:
        return
    vals.append(template_id)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE org_proposal_template SET {', '.join(sets)} WHERE id=%s",
                    tuple(vals))


def add_template_pack(template_id, pack_id, qty=1):
    """Resolve a pack and append it (bundle line + components) to a saved
    template — mirrors the builder's 'Add a pack'."""
    import packs as packlib
    try:
        lines = packlib.resolve_pack(int(pack_id), quantity=qty)
    except Exception:
        return 0
    if not lines:
        return 0
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM org_proposal_template_item "
                    "WHERE template_id=%s", (template_id,))
        so = cur.fetchone()[0]
        for line in lines:
            cur.execute(
                f"""INSERT INTO org_proposal_template_item (template_id, sort_order, {', '.join(_TPL_ITEM_COLS)})
                    VALUES (%s,%s,{','.join(['%s'] * len(_TPL_ITEM_COLS))}) RETURNING id""",
                (template_id, so, *[line.get(k) if line.get(k) is not None
                                    else _TPL_DEFAULTS.get(k) for k in _TPL_ITEM_COLS]))
            so += 1
            new_id = cur.fetchone()[0]
            for cseq, comp in enumerate(line.get('components') or []):
                cur.execute(
                    """INSERT INTO org_proposal_template_component (item_id, sort_order, heading, qty, part_number)
                       VALUES (%s,%s,%s,%s,%s)""",
                    (new_id, comp.get('sort_order', cseq), comp.get('heading'),
                     comp.get('qty', 1), comp.get('part_number')))
    return len(lines)


def add_template_item(template_id, item_type='price'):
    """Append a blank text or price line at max(sort_order)+1; return its id."""
    item_type = 'text' if item_type == 'text' else 'price'
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 "
                    "FROM org_proposal_template_item WHERE template_id=%s",
                    (template_id,))
        so = cur.fetchone()[0]
        cur.execute("""INSERT INTO org_proposal_template_item
                           (template_id, sort_order, item_type, heading, qty,
                            unit_price, vat_rate)
                       VALUES (%s, %s, %s, '', 1, 0, 20) RETURNING id""",
                    (template_id, so, item_type))
        return cur.fetchone()[0]


def update_template_item(item_id, fields):
    """Update only keys in the _TPL_ITEM_COLS allow-list (mirrors update_item),
    casting numerics and booleans sensibly."""
    cols = {}
    for k, v in fields.items():
        if k not in _TPL_ITEM_COLS:
            continue
        if k in _TPL_NUMERIC_COLS:
            cols[k] = _tpl_to_num(v)
        elif k in _TPL_BOOL_COLS:
            cols[k] = _tpl_to_bool(v)
        else:
            cols[k] = v if (v is None or str(v) != '') else None
    if not cols:
        return
    sets = ', '.join(f'{k}=%s' for k in cols)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE org_proposal_template_item SET {sets} WHERE id=%s",
                    (*cols.values(), item_id))


def delete_template_item(item_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM org_proposal_template_item WHERE id=%s", (item_id,))


def move_template_item(item_id, direction='up'):
    """Swap sort_order with the adjacent item in the same template (mirrors
    move_template_stage)."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT template_id, sort_order FROM org_proposal_template_item "
                    "WHERE id=%s", (item_id,))
        row = cur.fetchone()
        if not row:
            return
        tid, so = row
        if direction == 'up':
            cur.execute("""SELECT id, sort_order FROM org_proposal_template_item
                           WHERE template_id=%s AND (sort_order, id) < (%s, %s)
                           ORDER BY sort_order DESC, id DESC LIMIT 1""",
                        (tid, so, item_id))
        else:
            cur.execute("""SELECT id, sort_order FROM org_proposal_template_item
                           WHERE template_id=%s AND (sort_order, id) > (%s, %s)
                           ORDER BY sort_order ASC, id ASC LIMIT 1""",
                        (tid, so, item_id))
        nb = cur.fetchone()
        if not nb:
            return
        cur.execute("UPDATE org_proposal_template_item SET sort_order=%s WHERE id=%s",
                    (nb[1], item_id))
        cur.execute("UPDATE org_proposal_template_item SET sort_order=%s WHERE id=%s",
                    (so, nb[0]))


def template_item_template_id(item_id):
    with db.cursor() as cur:
        cur.execute("SELECT template_id FROM org_proposal_template_item WHERE id=%s",
                    (item_id,))
        row = cur.fetchone()
    return row['template_id'] if row else None


def template_items_raw(template_id):
    """Raw template item rows (incl. id + sort_order + all cols) ordered by
    sort_order, id — for the in-place editor, which needs stable ids."""
    with db.cursor() as cur:
        cur.execute("SELECT * FROM org_proposal_template_item WHERE template_id=%s "
                    "ORDER BY sort_order, id", (template_id,))
        return [dict(r) for r in cur.fetchall()]


def resolve_merge_tags(text, ctx):
    """Fill <Name>-style placeholders from job/customer context. Tag names are
    matched case/punctuation-insensitively (<install-address> == <InstallAddress>);
    unknown or empty-valued tags survive so the send gate can list them."""
    if not text:
        return text

    def sub(m):
        key = re.sub(r'[^a-z0-9]', '', m.group(1).lower())
        val = ctx.get(key)
        return str(val) if val not in (None, '') else m.group(0)
    return _TAG_RE.sub(sub, text)


def merge_ctx(job):
    """Tag context from a resolved SM8 job dict ({customer, email, number,
    description, address})."""
    cust = (job.get('customer') or '').strip()
    return {
        'name': cust, 'customername': cust, 'customer': cust, 'company': cust,
        'firstname': cust.split()[0] if cust else '',
        'address': job.get('address') or '', 'installaddress': job.get('address') or '',
        'jobaddress': job.get('address') or '',
        'jobnumber': job.get('number') or '', 'jobdescription': job.get('description') or '',
        'email': job.get('email') or '',
    }


def delete_proposal(proposal_id):
    """Remove a proposal outright — drafts only; anything sent/accepted stays."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""DELETE FROM proposal WHERE id=%s AND status IN ('draft','viewed')
                       RETURNING id""", (proposal_id,))
        return cur.fetchone() is not None


# ---- org-level payment-schedule templates (Phase 5b — Spruce-derived) ------
# Stored in schedule_template / schedule_template_stage. At most ONE default;
# while no default is set, new quotes keep the company-policy threshold rule
# (50% deposit over £1,000, else full payment) via default_stages().

SEED_STAGE_SETS = [
    ('Full payment on completion', [
        {'name': 'Full payment', 'description': 'Due on completion',
         'calc_type': 'remainder', 'value': 0},
    ]),
    ('50% deposit, balance on completion', [
        {'name': 'Deposit', 'description': 'Due on acceptance',
         'calc_type': 'pct_total', 'value': 50},
        {'name': 'Balance', 'description': 'Due on completion',
         'calc_type': 'remainder', 'value': 0},
    ]),
    ('Heat pump — BUS grant staged', None),  # stages from the HP proposal template
]


def seed_schedule_templates():
    """Idempotent: create the three starter templates when none exist yet.
    None is marked default, preserving the policy-threshold behaviour."""
    with db.cursor() as cur:
        cur.execute("SELECT count(*) AS n FROM schedule_template")
        if cur.fetchone()['n']:
            return 0
    import proposal_templates
    made = 0
    with db.get_conn() as c, c.cursor() as cur:
        for name, stages in SEED_STAGE_SETS:
            if stages is None:
                stages = proposal_templates.TEMPLATES['heat-pump'].get('stages') \
                    or proposal_templates.HP_STAGES
            cur.execute("INSERT INTO schedule_template (name, is_default) "
                        "VALUES (%s, false) RETURNING id", (name,))
            tid = cur.fetchone()[0]
            for j, st in enumerate(stages):
                cur.execute(
                    """INSERT INTO schedule_template_stage (template_id, sort_order,
                           name, description, calc_type, value, is_grant)
                       VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                    (tid, j, st.get('name'), st.get('description'),
                     st.get('calc_type', 'pct_total'), st.get('value', 0),
                     st.get('is_grant', False)))
            made += 1
    return made


def template_warning(stages):
    """Quotient-style reconcile chip: pure-percentage schedules (no remainder,
    no fixed £) must add up to 100%. Mixed/fixed schedules can't be judged
    statically and remainder always reconciles — no warning for those."""
    payable = [s for s in stages if not s.get('is_grant')]
    if any(s.get('calc_type') == 'remainder' for s in payable):
        return None
    if any(s.get('calc_type') == 'fixed' for s in payable):
        return None
    total = sum(_d(s.get('value', 0)) for s in payable
                if s.get('calc_type') in ('pct_total', 'pct_post_grant'))
    if total != 100:
        return f'Stages add up to {float(total):g}%, not 100%'
    return None


def stage_basis(calc_type, value):
    """Human label for what a stage's number means — QA: '25%' alone reads
    against the wrong figure on grant quotes."""
    if calc_type == 'pct_total':
        return f'{float(value):g}% of the total'
    if calc_type == 'pct_post_grant':
        return f'{float(value):g}% of the post-grant balance'
    if calc_type == 'remainder':
        return 'remaining balance'
    return None


def list_schedule_templates():
    """All templates with their stages, computed warning and a resolved
    summary, default first."""
    with db.cursor() as cur:
        cur.execute("SELECT * FROM schedule_template "
                    "ORDER BY is_default DESC, lower(name), id")
        tpls = [dict(t) for t in cur.fetchall()]
        for t in tpls:
            cur.execute("SELECT * FROM schedule_template_stage WHERE template_id=%s "
                        "ORDER BY sort_order, id", (t['id'],))
            t['stages'] = [dict(s) for s in cur.fetchall()]
            t['warning'] = template_warning(t['stages'])
            for s in t['stages']:
                s['basis'] = (f"£{s['value']:,.2f}" if s['calc_type'] == 'fixed'
                              else stage_basis(s['calc_type'], s['value']))
    return tpls


def get_schedule_template(template_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM schedule_template WHERE id=%s", (template_id,))
        tpl = cur.fetchone()
        if not tpl:
            return None
        tpl = dict(tpl)
        cur.execute("SELECT * FROM schedule_template_stage WHERE template_id=%s "
                    "ORDER BY sort_order, id", (template_id,))
        tpl['stages'] = [dict(s) for s in cur.fetchall()]
        tpl['warning'] = template_warning(tpl['stages'])
    return tpl


def create_schedule_template(name='New payment schedule'):
    """'+ Add template' — seeded the Spruce way; becomes default only when the
    org has no templates at all."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT count(*) FROM schedule_template")
        first = cur.fetchone()[0] == 0
        cur.execute("INSERT INTO schedule_template (name, is_default) "
                    "VALUES (%s,%s) RETURNING id", (name, first))
        tid = cur.fetchone()[0]
        for j, st in enumerate([
                {'name': 'Initial Deposit', 'description': 'Due upon acceptance of proposal',
                 'calc_type': 'pct_total', 'value': 25},
                {'name': 'Final Balance', 'description': 'Payable on completion',
                 'calc_type': 'remainder', 'value': 0}]):
            cur.execute("""INSERT INTO schedule_template_stage (template_id, sort_order,
                               name, description, calc_type, value, is_grant)
                           VALUES (%s,%s,%s,%s,%s,%s,false)""",
                        (tid, j, st['name'], st['description'], st['calc_type'],
                         st['value']))
        return tid


def rename_schedule_template(template_id, name):
    name = (name or '').strip()
    if not name:
        return
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE schedule_template SET name=%s WHERE id=%s",
                    (name, template_id))


def duplicate_schedule_template(template_id):
    """Copy (never default), name suffixed ' (copy)'."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("INSERT INTO schedule_template (name, is_default) "
                    "SELECT name || ' (copy)', false FROM schedule_template "
                    "WHERE id=%s RETURNING id", (template_id,))
        row = cur.fetchone()
        if not row:
            return None
        new_id = row[0]
        cur.execute("""INSERT INTO schedule_template_stage (template_id, sort_order,
                           name, description, calc_type, value, is_grant)
                       SELECT %s, sort_order, name, description, calc_type, value, is_grant
                       FROM schedule_template_stage WHERE template_id=%s""",
                    (new_id, template_id))
        return new_id


def set_default_schedule_template(template_id):
    """Exactly one default: setting this clears every other."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE schedule_template SET is_default=(id=%s)", (template_id,))


def delete_schedule_template(template_id):
    """The default cannot be deleted (set another default first)."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM schedule_template WHERE id=%s AND NOT is_default "
                    "RETURNING id", (template_id,))
        return cur.fetchone() is not None


def default_schedule_template():
    with db.cursor() as cur:
        cur.execute("SELECT * FROM schedule_template WHERE is_default LIMIT 1")
        return cur.fetchone()


def schedule_template_stages(template_id):
    with db.cursor() as cur:
        cur.execute("SELECT name, description, calc_type, value, is_grant "
                    "FROM schedule_template_stage WHERE template_id=%s "
                    "ORDER BY sort_order, id", (template_id,))
        return [dict(s) for s in cur.fetchall()]


def schedule_template_stages_by_name(name):
    if not name:
        return None
    with db.cursor() as cur:
        cur.execute("SELECT id FROM schedule_template WHERE name=%s "
                    "ORDER BY id LIMIT 1", (name,))
        row = cur.fetchone()
    return schedule_template_stages(row['id']) if row else None


# template stage editing (mirrors the per-proposal stage editor)

def add_template_stage(template_id, st):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM schedule_template_stage "
                    "WHERE template_id=%s", (template_id,))
        so = cur.fetchone()[0]
        cur.execute("""INSERT INTO schedule_template_stage (template_id, sort_order,
                           name, description, calc_type, value, is_grant)
                       VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (template_id, so, st.get('name') or 'Payment', st.get('description'),
                     st.get('calc_type', 'pct_total'), st.get('value', 0),
                     st.get('is_grant', False)))
        return cur.fetchone()[0]


def update_template_stage(stage_id, fields):
    cols = {k: v for k, v in fields.items() if k in _STAGE_EDITABLE}
    if not cols:
        return
    sets = ', '.join(f'{k}=%s' for k in cols)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE schedule_template_stage SET {sets} WHERE id=%s",
                    (*cols.values(), stage_id))


def delete_template_stage(stage_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM schedule_template_stage WHERE id=%s", (stage_id,))


def move_template_stage(stage_id, direction):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT template_id, sort_order FROM schedule_template_stage "
                    "WHERE id=%s", (stage_id,))
        row = cur.fetchone()
        if not row:
            return
        tid, so = row
        if direction == 'up':
            cur.execute("""SELECT id, sort_order FROM schedule_template_stage
                           WHERE template_id=%s AND (sort_order, id) < (%s, %s)
                           ORDER BY sort_order DESC, id DESC LIMIT 1""",
                        (tid, so, stage_id))
        else:
            cur.execute("""SELECT id, sort_order FROM schedule_template_stage
                           WHERE template_id=%s AND (sort_order, id) > (%s, %s)
                           ORDER BY sort_order ASC, id ASC LIMIT 1""",
                        (tid, so, stage_id))
        nb = cur.fetchone()
        if not nb:
            return
        cur.execute("UPDATE schedule_template_stage SET sort_order=%s WHERE id=%s",
                    (nb[1], stage_id))
        cur.execute("UPDATE schedule_template_stage SET sort_order=%s WHERE id=%s",
                    (so, nb[0]))


def template_stage_template_id(stage_id):
    with db.cursor() as cur:
        cur.execute("SELECT template_id FROM schedule_template_stage WHERE id=%s",
                    (stage_id,))
        row = cur.fetchone()
    return row['template_id'] if row else None


def apply_schedule_template_id(proposal_id, template_id):
    """Replace the proposal's stages with a stored template's stages."""
    stages = schedule_template_stages(template_id)
    if not stages:
        return False
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return False
        cur.execute("DELETE FROM payment_stage WHERE version_id=%s", (ver[0],))
        for j, st in enumerate(stages):
            cur.execute("""INSERT INTO payment_stage (version_id, sort_order, name,
                               description, calc_type, value, is_grant)
                           VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                        (ver[0], j, st.get('name'), st.get('description'),
                         st.get('calc_type', 'pct_total'), st.get('value', 0),
                         st.get('is_grant', False)))
        cur.execute("UPDATE proposal_version SET schedule_template_id=%s WHERE id=%s",
                    (template_id, ver[0]))
    return True


def ensure_stages(proposal_id):
    """Materialise the policy-default stages as editable rows if the latest
    version has none, so in-proposal editing always works on real rows.
    Returns the version id, or None if the version is locked/missing."""
    data = get_by_id(proposal_id)
    if not data or data['version']['is_locked']:
        return None
    vid = data['version']['id']
    if get_payment_stages(vid):
        return vid
    # the org default template wins; with none set, the policy threshold
    # (50% deposit over £1,000, else full payment) applies as before
    tpl = default_schedule_template()
    stages = schedule_template_stages(tpl['id']) if tpl else None
    if not stages:
        total = compute_totals(data['items'])['total']
        stages = default_stages(total)
    with db.get_conn() as c, c.cursor() as cur:
        for j, st in enumerate(stages):
            cur.execute(
                """INSERT INTO payment_stage (version_id, sort_order, name,
                       description, calc_type, value, is_grant)
                   VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (vid, j, st['name'], st.get('description'),
                 st['calc_type'], st['value'], st.get('is_grant', False)))
    return vid


def add_stage(proposal_id, st):
    vid = ensure_stages(proposal_id)
    if not vid:
        return None
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM payment_stage "
                    "WHERE version_id=%s", (vid,))
        so = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO payment_stage (version_id, sort_order, name, description,
                   calc_type, value, is_grant)
               VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (vid, so, st.get('name') or 'Payment', st.get('description'),
             st.get('calc_type', 'pct_total'), st.get('value', 0),
             st.get('is_grant', False)))
        return cur.fetchone()[0]


_STAGE_EDITABLE = {'name', 'description', 'calc_type', 'value', 'is_grant'}


def _stage_locked(cur, stage_id):
    cur.execute("""SELECT pv.is_locked FROM payment_stage ps
                   JOIN proposal_version pv ON pv.id=ps.version_id
                   WHERE ps.id=%s""", (stage_id,))
    row = cur.fetchone()
    return (row is None) or bool(row[0])


def update_stage(stage_id, fields):
    cols = {k: v for k, v in fields.items() if k in _STAGE_EDITABLE}
    if not cols:
        return
    sets = ', '.join(f'{k}=%s' for k in cols)
    with db.get_conn() as c, c.cursor() as cur:
        if _stage_locked(cur, stage_id):   # accepted versions are immutable
            return
        cur.execute(f"UPDATE payment_stage SET {sets} WHERE id=%s",
                    (*cols.values(), stage_id))


def delete_stage(stage_id):
    with db.get_conn() as c, c.cursor() as cur:
        if _stage_locked(cur, stage_id):
            return
        cur.execute("DELETE FROM payment_stage WHERE id=%s", (stage_id,))


def move_stage(stage_id, direction):
    """Swap a stage with its neighbour above/below (button-based reorder)."""
    with db.get_conn() as c, c.cursor() as cur:
        if _stage_locked(cur, stage_id):
            return
        cur.execute("SELECT version_id, sort_order FROM payment_stage WHERE id=%s",
                    (stage_id,))
        row = cur.fetchone()
        if not row:
            return
        vid, so = row
        if direction == 'up':
            cur.execute("""SELECT id, sort_order FROM payment_stage
                           WHERE version_id=%s AND (sort_order, id) < (%s, %s)
                           ORDER BY sort_order DESC, id DESC LIMIT 1""",
                        (vid, so, stage_id))
        else:
            cur.execute("""SELECT id, sort_order FROM payment_stage
                           WHERE version_id=%s AND (sort_order, id) > (%s, %s)
                           ORDER BY sort_order ASC, id ASC LIMIT 1""",
                        (vid, so, stage_id))
        nb = cur.fetchone()
        if not nb:
            return
        cur.execute("UPDATE payment_stage SET sort_order=%s WHERE id=%s", (nb[1], stage_id))
        cur.execute("UPDATE payment_stage SET sort_order=%s WHERE id=%s", (so, nb[0]))


def stage_proposal_id(stage_id):
    with db.cursor() as cur:
        cur.execute("""SELECT pv.proposal_id FROM payment_stage ps
                       JOIN proposal_version pv ON pv.id=ps.version_id
                       WHERE ps.id=%s""", (stage_id,))
        row = cur.fetchone()
    return row['proposal_id'] if row else None


def reset_stages(proposal_id):
    """Remove custom stages so the company-policy default applies again."""
    with db.get_conn() as c, c.cursor() as cur:
        ver = _latest_version(cur, proposal_id)
        if not ver or ver[1]:
            return
        cur.execute("DELETE FROM payment_stage WHERE version_id=%s", (ver[0],))


# ---- margin model (Quotient-style: margin is % of selling price) ----------

def price_from_margin(cost, margin_pct):
    """Price = Cost / (1 - margin%). Returns None for margin >= 100 or < 0."""
    cost, m = _d(cost), _d(margin_pct)
    if m >= 100 or m < 0:
        return None
    return (cost / (1 - m / 100)).quantize(Decimal('0.01'))


def margin_from_price(cost, price):
    """Margin% = (Price - Cost) / Price * 100 (0 when price is 0)."""
    cost, price = _d(cost), _d(price)
    if price <= 0:
        return Decimal(0)
    return ((price - cost) / price * 100).quantize(Decimal('0.1'))


# ---- per-section parts margin (global default -> template -> section) ------
# Margin acts on MATERIALS/parts only; labour and text lines keep their own
# price. Resolution order: a proposal section's own override, then the template
# default, then the org-wide `default_parts_margin` setting.
def global_parts_margin():
    import config as _cfg
    v = get_org_setting('default_parts_margin')
    try:
        return Decimal(str(v)) if v not in (None, '') else Decimal(str(_cfg.DEFAULT_MARGIN_PCT))
    except Exception:
        return Decimal(str(_cfg.DEFAULT_MARGIN_PCT))


def resolve_parts_margin(section_default=None, template_default=None):
    for v in (section_default, template_default):
        if v is not None:
            try:
                return Decimal(str(v))
            except Exception:
                pass
    return global_parts_margin()


# ---- Phase 6: Preview & Send gate -----------------------------------------

# Merge-tag-like placeholders (<Name>, <install-address>) that template work
# leaves behind. Letters first, then letters/digits/space/_/- up to 40 chars.
_TAG_RE = re.compile(r'<([A-Za-z][A-Za-z0-9 _-]{0,40})>')

_EMAIL_RE = re.compile(r'^[^@\s]+@[^@\s]+\.[^@\s]+$')


def unresolved_tags(data):
    """Unique merge-tag placeholders still present in customer-facing text
    (title, section headings/bodies, visible line headings/descriptions)."""
    texts = [data['proposal'].get('title') or '']
    for sec in data.get('sections', []):
        texts += [sec.get('heading') or '', sec.get('description') or '']
        for it in sec.get('items', []):
            if it.get('customer_visible', True):
                texts += [it.get('heading') or '', it.get('description') or '']
    seen = []
    for t in texts:
        for m in _TAG_RE.findall(t):
            tag = f'<{m}>'
            if tag not in seen:
                seen.append(tag)
    return seen


def validate_for_send(data):
    """The pre-send gate: a list of {code, message} problems blocking the send
    (empty list = ready). Codes: email / lines / tag / locked."""
    problems = []
    email = (data['proposal'].get('customer_email') or '').strip()
    if not _EMAIL_RE.match(email):
        problems.append({'code': 'email',
                         'message': 'You must add a customer email address.'})
    has_line = any(
        it['item_type'] == 'price' and it.get('customer_visible', True)
        and ((it.get('heading') or '').strip() or _d(it.get('unit_price')))
        for it in data['items'])
    if not has_line:
        problems.append({'code': 'lines',
                         'message': 'Add at least one price line the customer can see.'})
    for tag in unresolved_tags(data):
        problems.append({'code': 'tag',
                         'message': f'Unresolved placeholder {tag} — fill it in before sending.'})
    vu = data['proposal'].get('valid_until')
    if vu:
        import datetime as _dt
        if isinstance(vu, _dt.date) and vu < _dt.date.today():
            problems.append({'code': 'expired',
                             'message': 'The valid-until date has passed — set a new one before sending.'})
    if data['version']['is_locked']:
        problems.append({'code': 'locked',
                         'message': 'This version is accepted and locked — create a variation to re-send.'})
    return problems


def set_customer_email(proposal_id, email):
    with db.get_conn() as c, c.cursor() as cur:
        # the first time the send-to is changed, remember the original recipient
        # (usually the account / billing contact) so it can be offered as a Cc default
        cur.execute("SELECT customer_email, billing_email FROM proposal WHERE id=%s", (proposal_id,))
        row = cur.fetchone()
        if row:
            old = row.get('customer_email') if isinstance(row, dict) else row[0]
            bill = row.get('billing_email') if isinstance(row, dict) else row[1]
            new_to = (email or '').strip()
            if not (bill or '').strip() and (old or '').strip() and (old or '').strip() != new_to:
                cur.execute("UPDATE proposal SET billing_email=%s WHERE id=%s", (old, proposal_id))
        cur.execute("UPDATE proposal SET customer_email=%s, updated_at=now() WHERE id=%s",
                    (email, proposal_id))


def latest_event(proposal_id, kind):
    with db.cursor() as cur:
        cur.execute("""SELECT kind, detail, ip, at FROM proposal_event
                       WHERE proposal_id=%s AND kind=%s ORDER BY id DESC LIMIT 1""",
                    (proposal_id, kind))
        return cur.fetchone()


def list_questions(proposal_id, limit=20):
    """Customer questions asked on the public page, oldest first."""
    with db.cursor() as cur:
        cur.execute("""SELECT detail, at FROM proposal_event
                       WHERE proposal_id=%s AND kind='question'
                       ORDER BY id ASC LIMIT %s""", (proposal_id, limit))
        return cur.fetchall()


def record_event(proposal_id, version_id, kind, detail=None, ip=None):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""INSERT INTO proposal_event (proposal_id, version_id, kind, detail, ip)
                       VALUES (%s,%s,%s,%s,%s)""", (proposal_id, version_id, kind, detail, ip))


def mark_status(proposal_id, status):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal SET status=%s, updated_at=now() WHERE id=%s",
                    (status, proposal_id))


def lock_accept(version_id, accepted_by, ip, signature, basis,
                comments=None, order_ref=None):
    """Atomically lock the version. Returns True only for the request that
    actually flipped it — a double-submitted Accept loses the race here and
    must NOT write billing lines again."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""UPDATE proposal_version SET state='accepted', is_locked=true,
                          accepted_at=now(), accepted_by=%s, accepted_ip=%s,
                          accepted_sig=%s, accept_basis=%s,
                          accept_comments=%s, accept_order_ref=%s
                       WHERE id=%s AND NOT is_locked RETURNING id""",
                    (accepted_by, ip, signature, basis, comments, order_ref,
                     version_id))
        return cur.fetchone() is not None


def billing_uuid_history(proposal_id):
    """SM8 jobmaterial uuids this proposal wrote on previous accepts (the
    'billing_lines' events) — a variation re-accept deactivates them so the
    job is never double-billed."""
    with db.cursor() as cur:
        cur.execute("""SELECT detail FROM proposal_event
                       WHERE proposal_id=%s AND kind='billing_lines'
                       ORDER BY id""", (proposal_id,))
        rows = cur.fetchall()
    return [u for r in rows for u in (r['detail'] or '').split(',') if u]


def set_version_pdf(version_id, pdf_path, sm8_attachment_uuid=None):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""UPDATE proposal_version SET pdf_path=%s, sm8_attachment_uuid=%s
                       WHERE id=%s""", (pdf_path, sm8_attachment_uuid, version_id))


def swap_component(item_id, component_id, new_catalog_id):
    """Swap one component of a pack line for a different catalogue item, then
    re-price the parent bundle from its components. No-op on a locked version."""
    import config
    import catalog
    item = catalog.get(new_catalog_id)
    if not item:
        return False
    cost = _d(item.get('cost'))
    price = _d(item.get('price'))
    if price == 0 and cost > 0:
        margin = item.get('default_margin_pct') or config.DEFAULT_MARGIN_PCT
        price = _d(price_from_margin(cost, margin) or cost)
    with db.get_conn() as c, c.cursor() as cur:
        if _item_locked(cur, item_id):
            return False
        cur.execute("""UPDATE proposal_item_component
                       SET heading=%s, part_number=%s, catalog_item_id=%s,
                           unit_cost=%s, unit_price=%s
                       WHERE id=%s AND item_id=%s""",
                    (item.get('name'), item.get('item_code'), new_catalog_id,
                     cost, price, component_id, item_id))
        if cur.rowcount == 0:
            return False
        # re-price the bundle line from the sum of its components
        cur.execute("""SELECT qty, unit_cost, unit_price FROM proposal_item_component
                       WHERE item_id=%s""", (item_id,))
        rows = cur.fetchall()
        tot_cost = sum((_d(r[1]) * _d(r[0]) for r in rows), Decimal(0))
        tot_sell = sum((_d(r[2]) * _d(r[0]) for r in rows), Decimal(0))
        cur.execute("UPDATE proposal_item SET unit_price=%s, cost_price=%s WHERE id=%s",
                    (tot_sell, tot_cost, item_id))
    return True


# ---------------------------------------------------------------------------
# Materials editor — component-level helpers (used by /sm8/addon/materials/*)
# Components are descriptive parts inside a pack/bundle line. Editing a
# component changes only the supplier/order list (materials CSV), NOT the
# customer quote price (the price lives on the parent line). All three helpers
# are locked-aware (no-op on an accepted/locked version) and best-effort.
# ---------------------------------------------------------------------------

def _component_locked(cur, component_id):
    """True if a component's parent version is locked (or the component is
    missing). `cur` is a plain (tuple) cursor from db.get_conn()."""
    cur.execute("""SELECT pv.is_locked
                   FROM proposal_item_component pic
                   JOIN proposal_item pi ON pi.id = pic.item_id
                   JOIN proposal_version pv ON pv.id = pi.version_id
                   WHERE pic.id=%s""", (component_id,))
    row = cur.fetchone()
    return (row is None) or bool(row[0])


def set_component_qty(component_id, qty):
    """Update a pack component's qty (order-list quantity only). No-op when the
    version is locked. Returns True on a real update, else False."""
    try:
        q = _d(qty)
    except Exception:
        return False
    with db.get_conn() as c, c.cursor() as cur:
        if _component_locked(cur, component_id):
            return False
        cur.execute("UPDATE proposal_item_component SET qty=%s WHERE id=%s",
                    (q, component_id))
        return cur.rowcount > 0


def delete_component(component_id):
    """Remove a pack component (order-list line). No-op when the version is
    locked. Returns True if a row was deleted, else False."""
    with db.get_conn() as c, c.cursor() as cur:
        if _component_locked(cur, component_id):
            return False
        cur.execute("DELETE FROM proposal_item_component WHERE id=%s",
                    (component_id,))
        return cur.rowcount > 0


def add_component(item_id, heading, qty=1, part_number=None):
    """Append a component to a line (next sort_order). The added component has
    no price (components are descriptive only). No-op when the version is
    locked. Returns the new component id, or None."""
    with db.get_conn() as c, c.cursor() as cur:
        if _item_locked(cur, item_id):
            return None
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 "
                    "FROM proposal_item_component WHERE item_id=%s", (item_id,))
        nxt = cur.fetchone()[0]
        cur.execute(
            """INSERT INTO proposal_item_component (item_id, sort_order, heading,
                   qty, part_number)
               VALUES (%s,%s,%s,%s,%s) RETURNING id""",
            (item_id, nxt, (heading or '').strip() or 'New part', _d(qty),
             (part_number or '').strip() or None))
        return cur.fetchone()[0]


def reprice_pack(item_id):
    """Recompute a pack/bundle line's unit_price by summing each component's
    CURRENT catalogue price x qty. Only applies when EVERY component can be
    priced (otherwise the pack would be undervalued) — else it reports which
    components aren't in the catalogue and leaves the price unchanged."""
    import catalog
    from decimal import Decimal
    with db.cursor() as cur:
        cur.execute("""SELECT pv.is_locked FROM proposal_item pi
                       JOIN proposal_version pv ON pv.id=pi.version_id WHERE pi.id=%s""", (item_id,))
        r = cur.fetchone()
        if not r:
            return {'ok': False, 'reason': 'not found'}
        if r['is_locked']:
            return {'ok': False, 'reason': 'locked'}
        cur.execute("""SELECT id, heading, qty, part_number, catalog_item_id
                       FROM proposal_item_component WHERE item_id=%s ORDER BY sort_order, id""", (item_id,))
        comps = [dict(x) for x in cur.fetchall()]
    if not comps:
        return {'ok': False, 'reason': 'no components'}

    def _price(cmp):
        it = catalog.get(cmp['catalog_item_id']) if cmp.get('catalog_item_id') else None
        if it is None and (cmp.get('part_number') or '').strip():
            h = catalog.search(cmp['part_number'], limit=1); it = h[0] if h else None
        if it is None and (cmp.get('heading') or '').strip():
            h = catalog.search(cmp['heading'], limit=1); it = h[0] if h else None
        if it is None:
            return None
        try:
            return Decimal(str(catalog.as_line(it)['unit_price']))
        except Exception:
            return None

    total = Decimal('0'); unpriced = []
    for cmp in comps:
        p = _price(cmp)
        if p is None:
            unpriced.append(cmp.get('heading') or '?')
        else:
            total += p * Decimal(str(cmp.get('qty') or 0))
    if unpriced:
        return {'ok': False, 'reason': 'unpriced', 'unpriced': unpriced,
                'priced': len(comps) - len(unpriced), 'would_be': float(total)}
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE proposal_item SET unit_price=%s WHERE id=%s", (total, item_id))
    return {'ok': True, 'new_price': float(total)}
