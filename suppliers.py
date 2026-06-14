"""Suppliers (merchants) — the price-request / order recipients.

A tiny editable list (Settings → Suppliers) so the materials price-request /
order emails can be addressed to City Plumbing, PTS, Wolseley, etc. with the
address pre-filled, rather than typed every time.
"""
import db

_EDITABLE = {'name', 'email', 'notes', 'active'}


def list_suppliers(active_only=False):
    with db.cursor() as cur:
        sql = "SELECT * FROM supplier"
        if active_only:
            sql += " WHERE active"
        sql += " ORDER BY sort_order, lower(name), id"
        cur.execute(sql)
        return [dict(r) for r in cur.fetchall()]


def get_supplier(supplier_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM supplier WHERE id=%s", (supplier_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def create_supplier(name='New supplier', email=None):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM supplier")
        so = cur.fetchone()[0]
        cur.execute("INSERT INTO supplier (name, email, sort_order) "
                    "VALUES (%s,%s,%s) RETURNING id", (name, email, so))
        return cur.fetchone()[0]


def update_supplier(supplier_id, fields):
    cols = {k: v for k, v in fields.items() if k in _EDITABLE}
    if not cols:
        return
    sets = ', '.join(f'{k}=%s' for k in cols)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE supplier SET {sets} WHERE id=%s", (*cols.values(), supplier_id))


def delete_supplier(supplier_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM supplier WHERE id=%s", (supplier_id,))
