"""Auto-quote feedback / learning loop  (CAPTURE-ONLY).

The auto-quote drafts a proposal; a human then corrects it and sends/accepts it.
This module records BOTH states so the system can learn over time:

  capture_original(pid)  – the as-drafted snapshot (phase='original'),
                           written right after the auto-quote creates the draft.
  capture_final(pid, t)  – the snapshot at the moment a human sends/accepts
                           (phase='final'), plus a `deltas` diff vs the original.
  learn_prices(pid)      – push the final per-line material prices back into the
                           catalogue so the same part is auto-priced next time.
  recent_examples(...)   – a few recent finals shaped for few-shot prompting.

Design rules:
  * It NEVER changes any auto-quote output or send/accept behaviour.
  * Every public function is best-effort: wrapped in try/except, returns a
    benign value, and NEVER raises into a request handler or the worker engine.
  * It only reads the existing proposal/catalog data + writes the new
    `autoquote_feedback` table; it invents no columns elsewhere.

`repair_quote` puts the Proposals app dir on sys.path, so `import models` /
`import catalog` / `import db` resolve to the live app modules from here too.
"""
import json
import re
from decimal import Decimal

import db
import models


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _num(v):
    """A plain float from Decimal/str/None — JSON-safe, never raises."""
    try:
        if v is None:
            return 0.0
        return float(v)
    except Exception:
        return 0.0


def _is_labour(it):
    """A price line that represents labour rather than a material."""
    blob = ' '.join(str(it.get(k) or '') for k in ('category', 'heading', 'section')).lower()
    return 'labour' in blob


def _job_type_from_title(title):
    """Best-effort job-type label from the proposal title.

    Titles look like 'Quote 14289 - Commercial - Repair' or
    'Quote - 14323 - 45 Beaconsfield Rd'. Drop the leading 'Quote' token and the
    job-number token, keep the descriptive remainder. Returns None if nothing
    useful is left.
    """
    try:
        parts = [p.strip() for p in str(title or '').split(' - ') if p.strip()]
        # strip a leading 'Quote' / 'Quote <num>' token
        if parts and parts[0].lower().startswith('quote'):
            head = parts.pop(0)
            # 'Quote 14289' style: the number rode along in the first token
            tail = head[len('quote'):].strip()
            if tail and not tail.isdigit():
                parts.insert(0, tail)
        # drop a pure-number job-number token if it leads
        if parts and re.fullmatch(r'\d+', parts[0]):
            parts.pop(0)
        label = ' - '.join(parts).strip()
        return label or None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# snapshot
# ---------------------------------------------------------------------------

def snapshot(proposal_id):
    """Capture the quote's current customer-relevant content as a small,
    deterministic JSON-able dict:

        {
          'proposal_id': int,
          'sm8_job_number': str|None,
          'title': str,
          'job_type': str|None,
          'labour_gbp': float,                  # sum of visible labour lines
          'lines': [ {heading, category, qty, unit_price}, ... ],  # visible price lines
        }

    Returns {} on any failure (never raises).
    """
    try:
        data = models.get_by_id(proposal_id)
        if not data:
            return {}
        prop = data['proposal']
        title = prop.get('title') or ''
        lines = []
        labour = 0.0
        for it in data['items']:
            if it.get('item_type') != 'price':
                continue
            if not it.get('customer_visible', True):
                continue
            heading = (it.get('heading') or '').strip()
            qty = _num(it.get('qty'))
            unit_price = _num(it.get('unit_price'))
            category = (it.get('category') or '').strip() or None
            lines.append({
                'heading': heading,
                'category': category,
                'qty': qty,
                'unit_price': unit_price,
            })
            if _is_labour(it):
                labour += unit_price * (qty or 1)
        return {
            'proposal_id': int(proposal_id),
            'sm8_job_number': prop.get('sm8_job_number'),
            'title': title,
            'job_type': _job_type_from_title(title),
            'labour_gbp': round(labour, 2),
            'lines': lines,
        }
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# store original / final
# ---------------------------------------------------------------------------

def capture_original(proposal_id):
    """Store the AS-DRAFTED snapshot for an auto-quote (phase='original').

    Called right after the auto-quote creates the draft. Idempotent-ish: it does
    not de-dupe (cheap append), but a re-run just adds another 'original' row;
    `_original_snapshot` always uses the EARLIEST one. Returns the new row id or
    None.
    """
    try:
        snap = snapshot(proposal_id)
        if not snap:
            return None
        with db.get_conn() as c, c.cursor() as cur:
            cur.execute(
                """INSERT INTO autoquote_feedback
                       (proposal_id, sm8_job_number, job_type, phase, snapshot)
                   VALUES (%s, %s, %s, 'original', %s) RETURNING id""",
                (int(proposal_id), snap.get('sm8_job_number'),
                 snap.get('job_type'), json.dumps(snap)))
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        return None


def _original_snapshot(proposal_id):
    """The earliest stored 'original' snapshot dict for this proposal, or None
    if this proposal was never an auto-quote (no original recorded)."""
    try:
        with db.cursor() as cur:
            cur.execute(
                """SELECT snapshot FROM autoquote_feedback
                   WHERE proposal_id=%s AND phase='original'
                   ORDER BY id ASC LIMIT 1""", (int(proposal_id),))
            row = cur.fetchone()
        if not row:
            return None
        snap = row['snapshot']
        # JSONB comes back already-parsed under RealDictCursor, but be defensive.
        if isinstance(snap, str):
            snap = json.loads(snap)
        return snap or None
    except Exception:
        return None


def capture_final(proposal_id, trigger):
    """Store the snapshot at the moment a human sends/accepts (phase='final',
    trigger='sent'|'accepted'), together with a `deltas` diff vs the stored
    original.

    If there is NO 'original' for this proposal (i.e. it was not an auto-quote),
    this does nothing and returns None. Best-effort; never raises.
    """
    try:
        original = _original_snapshot(proposal_id)
        if not original:
            return None  # not an auto-quote — nothing to learn from
        final = snapshot(proposal_id)
        if not final:
            return None
        deltas = _diff(original, final)
        with db.get_conn() as c, c.cursor() as cur:
            cur.execute(
                """INSERT INTO autoquote_feedback
                       (proposal_id, sm8_job_number, job_type, phase, trigger,
                        snapshot, deltas)
                   VALUES (%s, %s, %s, 'final', %s, %s, %s) RETURNING id""",
                (int(proposal_id), final.get('sm8_job_number'),
                 final.get('job_type'), trigger,
                 json.dumps(final), json.dumps(deltas)))
            row = cur.fetchone()
            return row[0] if row else None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# diff
# ---------------------------------------------------------------------------

def _line_key(line):
    """Match key for a line: its heading, lower-cased + whitespace-collapsed."""
    return re.sub(r'\s+', ' ', (line.get('heading') or '').strip().lower())


def _diff(original, final):
    """Compute a human-readable diff between two snapshots.

    Lines are matched by (normalised) heading. Produces:
        {
          'price_changes': [ {heading, from, to, delta} ],     # same line, price moved
          'added':   [ {heading, qty, unit_price} ],           # only in final
          'removed': [ {heading, qty, unit_price} ],           # only in original
          'renamed': [ {from, to, unit_price} ],               # best-effort guess
          'labour_change': {from, to, delta},
          'line_count': {from, to},
        }
    Renames are inferred conservatively: a removed line and an added line that
    share the SAME unit_price (and there is exactly one such pair) are treated as
    a rename rather than a remove+add. Everything is best-effort; never raises.
    """
    try:
        o_lines = original.get('lines') or []
        f_lines = final.get('lines') or []
        o_by = {}
        for ln in o_lines:
            o_by.setdefault(_line_key(ln), ln)
        f_by = {}
        for ln in f_lines:
            f_by.setdefault(_line_key(ln), ln)

        price_changes = []
        for k, ol in o_by.items():
            fl = f_by.get(k)
            if fl is None:
                continue
            o_up = _num(ol.get('unit_price'))
            f_up = _num(fl.get('unit_price'))
            if round(o_up, 2) != round(f_up, 2):
                price_changes.append({
                    'heading': fl.get('heading') or ol.get('heading'),
                    'from': round(o_up, 2),
                    'to': round(f_up, 2),
                    'delta': round(f_up - o_up, 2),
                })

        removed = [ol for k, ol in o_by.items() if k not in f_by]
        added = [fl for k, fl in f_by.items() if k not in o_by]

        # conservative rename inference: a single removed/added pair at the same
        # unit_price is far more likely a relabel than an independent add+remove.
        renamed = []
        if len(removed) == 1 and len(added) == 1:
            r, a = removed[0], added[0]
            if round(_num(r.get('unit_price')), 2) == round(_num(a.get('unit_price')), 2):
                renamed.append({
                    'from': r.get('heading'),
                    'to': a.get('heading'),
                    'unit_price': round(_num(a.get('unit_price')), 2),
                })
                removed, added = [], []

        o_lab = _num(original.get('labour_gbp'))
        f_lab = _num(final.get('labour_gbp'))

        return {
            'price_changes': price_changes,
            'added': [{'heading': a.get('heading'), 'qty': _num(a.get('qty')),
                       'unit_price': round(_num(a.get('unit_price')), 2)} for a in added],
            'removed': [{'heading': r.get('heading'), 'qty': _num(r.get('qty')),
                         'unit_price': round(_num(r.get('unit_price')), 2)} for r in removed],
            'renamed': renamed,
            'labour_change': {
                'from': round(o_lab, 2),
                'to': round(f_lab, 2),
                'delta': round(f_lab - o_lab, 2),
            },
            'line_count': {'from': len(o_lines), 'to': len(f_lines)},
        }
    except Exception:
        return {}


# ---------------------------------------------------------------------------
# price learning
# ---------------------------------------------------------------------------

def learn_prices(proposal_id):
    """For each priced MATERIAL line on the (final) quote, upsert its price into
    the catalogue so the same part is auto-priced next time.

    Conservative by design:
      * skip labour and non-price / hidden lines;
      * require a real heading and unit_price > 0 (NEVER overwrite with 0);
      * resolve the part via catalog.find_or_create_part (matches on part
        number/name; creates a 'part' if genuinely new) and write the price with
        catalog.update_item — no invented columns.

    Returns a small summary dict: {'updated': n, 'parts': [...]}. Never raises.
    """
    import catalog
    summary = {'updated': 0, 'parts': []}
    try:
        data = models.get_by_id(proposal_id)
        if not data:
            return summary
        for it in data['items']:
            if it.get('item_type') != 'price':
                continue
            if not it.get('customer_visible', True):
                continue
            if _is_labour(it):
                continue
            heading = (it.get('heading') or '').strip()
            unit_price = _num(it.get('unit_price'))
            if not heading or unit_price <= 0:
                continue  # need a real heading and a real price; never write 0
            try:
                part, created, _code_added = catalog.find_or_create_part(
                    description=heading,
                    part_number=(it.get('item_code') or None),
                    context=(it.get('description') or None))
                if not part:
                    continue
                pid_cat = part.get('id')
                old_price = _num(part.get('price'))
                # only write when the value actually moves (avoid churn) — and
                # never down to 0 (guarded above by unit_price>0)
                if round(old_price, 2) != round(unit_price, 2):
                    catalog.update_item(pid_cat, {'price': unit_price})
                    summary['updated'] += 1
                summary['parts'].append({
                    'catalog_item_id': pid_cat,
                    'heading': heading,
                    'from': round(old_price, 2),
                    'to': round(unit_price, 2),
                    'created': bool(created),
                })
            except Exception:
                continue
        return summary
    except Exception:
        return summary


# ---------------------------------------------------------------------------
# few-shot examples (built now; wired into the prompt later by the parent)
# ---------------------------------------------------------------------------

def recent_examples(job_type=None, limit=5):
    """Return a few recent FINAL examples shaped for few-shot prompting:

        [ {'job_type': str|None,
           'parts': [ {'description': str, 'unit_price': float}, ... ],
           'labour_gbp': float}, ... ]

    Optionally filter by job_type (case-insensitive substring match). Only
    materials (non-labour visible price lines) are listed under 'parts'; labour
    is summarised separately. Never raises — returns [] on failure.
    """
    out = []
    try:
        params = []
        sql = ("SELECT job_type, snapshot FROM autoquote_feedback "
               "WHERE phase='final'")
        if job_type:
            sql += " AND lower(coalesce(job_type,'')) LIKE %s"
            params.append('%' + str(job_type).strip().lower() + '%')
        sql += " ORDER BY id DESC LIMIT %s"
        params.append(int(limit))
        with db.cursor() as cur:
            cur.execute(sql, params)
            rows = cur.fetchall()
        for r in rows:
            snap = r.get('snapshot')
            if isinstance(snap, str):
                snap = json.loads(snap)
            snap = snap or {}
            parts = []
            for ln in (snap.get('lines') or []):
                blob = ' '.join(str(ln.get(k) or '')
                                for k in ('category', 'heading')).lower()
                if 'labour' in blob:
                    continue
                desc = (ln.get('heading') or '').strip()
                up = _num(ln.get('unit_price'))
                if not desc or up <= 0:
                    continue
                parts.append({'description': desc, 'unit_price': round(up, 2)})
            out.append({
                'job_type': r.get('job_type') or snap.get('job_type'),
                'parts': parts,
                'labour_gbp': round(_num(snap.get('labour_gbp')), 2),
            })
        return out
    except Exception:
        return out
