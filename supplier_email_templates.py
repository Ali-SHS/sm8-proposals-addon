"""supplier_email_templates.py — editable supplier email templates.

Multiple named templates, each tagged with a MODE:
    price_request   — ask a merchant to price materials (used by the auto-quote)
    branch_collect  — order parts for collection from branch
    deliver_office  — order parts for delivery to the office
    deliver_site    — order parts for delivery to site

The body is free text with merge tags — {job} {appliance} {phone} {company}
{supplier} {site_address} {office_address} — and a {materials} placeholder where
the parts table is inserted. One template per mode is the default.
"""
import db

MODES = [
    ('price_request', 'Price request'),
    ('branch_collect', 'Parts order — branch collection'),
    ('deliver_office', 'Parts order — delivery to office'),
    ('deliver_site', 'Parts order — delivery to site'),
]
MODE_LABELS = dict(MODES)


def list_items(active_only=False):
    sql = "SELECT * FROM supplier_email_template"
    if active_only:
        sql += " WHERE active"
    sql += " ORDER BY mode, is_default DESC, lower(name), id"
    with db.cursor() as cur:
        cur.execute(sql)
        return [dict(r) for r in cur.fetchall()]


def get(tid):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM supplier_email_template WHERE id=%s", (tid,))
        r = cur.fetchone()
        return dict(r) if r else None


def by_mode(mode):
    """The default (else first active) template for a mode."""
    with db.cursor() as cur:
        cur.execute("SELECT * FROM supplier_email_template WHERE mode=%s AND active "
                    "ORDER BY is_default DESC, id LIMIT 1", (mode,))
        r = cur.fetchone()
        return dict(r) if r else None


def create(name='New supplier template', mode='price_request'):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("INSERT INTO supplier_email_template (name, mode, subject, body) "
                    "VALUES (%s,%s,'',' ') RETURNING id", (name or 'New supplier template', mode))
        return cur.fetchone()[0]


_FIELDS = {'name', 'mode', 'subject', 'body'}


def update(tid, fields):
    sets, params = [], []
    for k in _FIELDS:
        if k in fields:
            v = fields[k]
            if k == 'name':
                v = (v or '').strip() or 'Untitled'
            sets.append(f'{k}=%s')
            params.append(v)
    if not sets:
        return False
    sets.append('updated_at=now()')
    params.append(tid)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE supplier_email_template SET {', '.join(sets)} WHERE id=%s", params)
        return cur.rowcount > 0


def set_active(tid, flag):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE supplier_email_template SET active=%s, updated_at=now() WHERE id=%s",
                    (bool(flag), tid))


def set_default(tid):
    """Make this the default for its mode (clears the flag on its siblings)."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT mode FROM supplier_email_template WHERE id=%s", (tid,))
        row = cur.fetchone()
        if not row:
            return
        mode = row[0]
        cur.execute("UPDATE supplier_email_template SET is_default=false WHERE mode=%s", (mode,))
        cur.execute("UPDATE supplier_email_template SET is_default=true, updated_at=now() WHERE id=%s", (tid,))


def delete(tid):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM supplier_email_template WHERE id=%s", (tid,))
        return cur.rowcount > 0
