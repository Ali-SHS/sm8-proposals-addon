"""autoquote_settings.py — per-template auto-quote configuration.

Two layers: a GLOBAL defaults row (template_id 0) and one row per template that
opts in. A template inherits every global default; a non-NULL column on its own
row overrides that default. So adding a template is cheap — tick "use for
auto-quote" and tweak only what differs.

`automation_level` is the headline control:
    off        — template is not auto-quoted
    draft      — build the draft proposal; send nothing
    draft_rfq  — draft + STAGE the supplier price-request (prepared, not sent)
    full       — draft + auto-SEND the supplier price-request

The customer quote is always a draft for a human to send (never auto-sent).
"""
import db

GLOBAL_ID = 0

# Field name -> default (the seeded global row carries these; this dict is the
# safety net if the row is missing, and documents the schema).
DEFAULTS = {
    'enabled': True,
    'automation_level': 'draft',
    'parts_margin_pct': 30,
    'trust_websearch': False,
    'add_parts_to_db': True,
    'new_wo_on_completed': True,
    'rfq_supplier_id': None,
    'rfq_email_template': 'price',
    'customer_email_template': None,
    'valid_until_days': 30,
    'notify_admin': True,
    'trigger_flags': 'quote_req,parts_required,work_still_required',
    'trigger_categories': None,
}
FIELDS = list(DEFAULTS)

# automation_level -> what the supplier RFQ should do
RFQ_MODE = {'off': 'skip', 'draft': 'skip', 'draft_rfq': 'stage', 'full': 'send'}
LEVELS = ['off', 'draft', 'draft_rfq', 'full']


def _row(template_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM autoquote_settings WHERE template_id=%s", (template_id,))
        r = cur.fetchone()
        return dict(r) if r else None


def get_global():
    """Global defaults: the seeded row 0 overlaid on DEFAULTS (so a missing
    column still has a sensible value)."""
    out = dict(DEFAULTS)
    row = _row(GLOBAL_ID) or {}
    for k in FIELDS:
        if row.get(k) is not None:
            out[k] = row[k]
    return out


def get_for_template(template_id):
    """The raw per-template row (NULLs = inherit). None if not configured."""
    return _row(int(template_id)) if template_id else None


def get_effective(template_id):
    """Global defaults with the template's non-NULL overrides applied."""
    eff = get_global()
    row = get_for_template(template_id) or {}
    for k in FIELDS:
        if row.get(k) is not None:
            eff[k] = row[k]
    # a template that hasn't opted in is effectively off
    if not row or row.get('enabled') is not True:
        eff['enabled'] = bool(row.get('enabled')) if row else False
    eff['template_id'] = int(template_id) if template_id else None
    eff['rfq_mode'] = RFQ_MODE.get(eff.get('automation_level'), 'skip')
    return eff


def save(template_id, fields):
    """Upsert a settings row. Only known FIELDS are written; omit a field (or
    pass None) to inherit the global default. `enabled`/`automation_level` on the
    global row act as the master switch / default."""
    cols = [k for k in FIELDS if k in fields]
    if not cols:
        return
    vals = [fields[k] for k in cols]
    placeholders = ', '.join(['%s'] * (len(cols) + 1))
    updates = ', '.join(f"{c}=EXCLUDED.{c}" for c in cols) + ', updated_at=now()'
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            f"INSERT INTO autoquote_settings (template_id, {', '.join(cols)}) "
            f"VALUES ({placeholders}) "
            f"ON CONFLICT (template_id) DO UPDATE SET {updates}",
            [int(template_id)] + vals)


def enabled_templates():
    """Opted-in templates (id, name, automation_level), excluding the global row
    and any set to 'off'."""
    with db.cursor() as cur:
        cur.execute(
            "SELECT s.template_id, t.name, "
            "       COALESCE(s.automation_level, (SELECT automation_level FROM autoquote_settings WHERE template_id=0)) AS level "
            "FROM autoquote_settings s JOIN org_proposal_template t ON t.id=s.template_id "
            "WHERE s.template_id<>0 AND s.enabled IS TRUE "
            "  AND COALESCE(s.automation_level,'draft')<>'off' "
            "ORDER BY t.name")
        return [dict(r) for r in cur.fetchall()]


def master_enabled():
    """The global master switch."""
    return bool(get_global().get('enabled'))
