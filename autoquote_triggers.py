"""autoquote_triggers.py — configurable "WHEN → DO" rules for auto-quote.

A trigger is one editable rule:
    WHEN  a job has, on a given SM8 form (default the Job Sheet), ALL of its
          field=value conditions — and (optionally) matches a category / status
    DO    build the quote on a chosen template, at a chosen automation level.

Triggers are evaluated in `priority` order; the first match wins. This is what
lets Ali "build different triggers for different things" — e.g. a Quote-Req rule
that fully automates, and a Parts-only rule that just drafts.

The per-template settings (autoquote_settings) still supply margin / supplier /
RFQ template etc.; a trigger only chooses the template and may override its
automation level.
"""
import json

import db

JOB_SHEET_FORM_UUID = '112c4146-a09e-4f1f-84ba-223f1428425b'


def _norm(v):
    return str(v or '').strip().lower()


# ── form field lookup (small, self-contained — no import cycle) ─────────────
def _parse_fields(field_data):
    if isinstance(field_data, list):
        return field_data
    if isinstance(field_data, str) and field_data:
        try:
            return json.loads(field_data)
        except Exception:
            return []
    return []


def _latest_form(responses, form_uuid):
    matches = [r for r in responses if r.get('form_uuid') == form_uuid]
    matches.sort(key=lambda r: r.get('edit_date') or r.get('date_created') or '', reverse=True)
    return matches[0] if matches else None


def _form_field(responses, form_uuid, question):
    r = _latest_form(responses, form_uuid or JOB_SHEET_FORM_UUID)
    if not r:
        return ''
    ql = _norm(question)
    for f in _parse_fields(r.get('field_data')):
        if _norm(f.get('Question')) == ql:
            return (f.get('Response') or '').strip()
    return ''


# ── CRUD ────────────────────────────────────────────────────────────────
def list_triggers(enabled_only=False):
    sql = "SELECT * FROM autoquote_triggers"
    if enabled_only:
        sql += " WHERE enabled"
    sql += " ORDER BY priority, id"
    with db.cursor() as cur:
        cur.execute(sql)
        return [dict(r) for r in cur.fetchall()]


def get_trigger(tid):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM autoquote_triggers WHERE id=%s", (tid,))
        r = cur.fetchone()
        return dict(r) if r else None


_COLS = ['name', 'enabled', 'priority', 'form_uuid', 'conditions',
         'match_category', 'match_status', 'template_id', 'automation_level']


def save_trigger(fields, tid=None):
    data = {k: fields.get(k) for k in _COLS}
    data['conditions'] = json.dumps(fields.get('conditions') or [])
    vals = [data[k] for k in _COLS]
    with db.get_conn() as c, c.cursor() as cur:
        if tid:
            sets = ', '.join(f"{k}=%s" for k in _COLS) + ", updated_at=now()"
            cur.execute(f"UPDATE autoquote_triggers SET {sets} WHERE id=%s", vals + [tid])
            return tid
        cur.execute(f"INSERT INTO autoquote_triggers ({', '.join(_COLS)}) "
                    f"VALUES ({', '.join(['%s'] * len(_COLS))}) RETURNING id", vals)
        return cur.fetchone()[0]


def delete_trigger(tid):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM autoquote_triggers WHERE id=%s", (tid,))


def parse_conditions_text(text):
    """A textarea of 'Field = Value' lines → [{field, value}]."""
    out = []
    for line in (text or '').splitlines():
        if '=' in line:
            field, _, value = line.partition('=')
            field, value = field.strip(), value.strip()
            if field:
                out.append({'field': field, 'value': value})
    return out


def conditions_to_text(conditions):
    if isinstance(conditions, str):
        try:
            conditions = json.loads(conditions or '[]')
        except Exception:
            conditions = []
    return '\n'.join(f"{c.get('field', '')} = {c.get('value', '')}" for c in (conditions or []))


def describe(trigger):
    """A plain-English 'WHEN → DO' summary for the settings list."""
    conds = trigger.get('conditions')
    if isinstance(conds, str):
        try:
            conds = json.loads(conds or '[]')
        except Exception:
            conds = []
    when = ' and '.join(f"{c.get('field')} = {c.get('value')}" for c in (conds or [])) or 'any job sheet'
    if (trigger.get('match_category') or '').strip():
        when += ' (category filtered)'
    return when


# ── matching ─────────────────────────────────────────────────────────────
def match(job, responses):
    """Return the first enabled trigger (by priority) whose conditions match this
    job, as {trigger_id, name, template_id, automation_level}, else None."""
    cat = (job.get('category_uuid') or '').strip()
    status = _norm(job.get('status'))
    for t in list_triggers(enabled_only=True):
        cats = {x.strip() for x in (t.get('match_category') or '').split(',') if x.strip()}
        if cats and cat not in cats:
            continue
        sts = {_norm(x) for x in (t.get('match_status') or '').split(',') if x.strip()}
        if sts and status not in sts:
            continue
        conds = t.get('conditions')
        if isinstance(conds, str):
            try:
                conds = json.loads(conds or '[]')
            except Exception:
                conds = []
        form_uuid = t.get('form_uuid') or JOB_SHEET_FORM_UUID
        if all(_norm(_form_field(responses, form_uuid, c.get('field', ''))) == _norm(c.get('value', ''))
               for c in (conds or [])):
            return {'trigger_id': t['id'], 'name': t['name'],
                    'template_id': t.get('template_id'),
                    'automation_level': t.get('automation_level')}
    return None
