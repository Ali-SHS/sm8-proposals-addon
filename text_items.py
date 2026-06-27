"""text_items.py — reusable text blocks for quotes ("Text Items").

The text counterpart to the priced catalog items: a small library of named text
blocks (heading + body) you can drop into a quote as a text section. CRUD over
the `text_item` table; the settings page (textitems_routes.py) is the only caller
for management, and the builder inserts one as a text section.
"""
import db


def list_items(q=None, archived=False):
    sql = "SELECT * FROM text_item WHERE active = %s"
    params = [not archived]
    term = (q or '').strip().lower()
    if term:
        sql += " AND (lower(coalesce(heading,'')) LIKE %s OR lower(coalesce(body,'')) LIKE %s)"
        params += [f'%{term}%', f'%{term}%']
    sql += " ORDER BY lower(coalesce(heading,'')), id"
    with db.cursor() as cur:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]


def active_items():
    """All active text items (for the builder's insert dropdown)."""
    return list_items(archived=False)


def get(item_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM text_item WHERE id=%s", (item_id,))
        r = cur.fetchone()
        return dict(r) if r else None


def create(heading='New text item', body=''):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("INSERT INTO text_item (heading, body) VALUES (%s,%s) RETURNING id",
                    (heading or 'New text item', body or ''))
        return cur.fetchone()[0]


def update(item_id, fields):
    sets, params = [], []
    if 'heading' in fields:
        sets.append('heading=%s'); params.append((fields.get('heading') or '').strip() or 'Untitled')
    if 'body' in fields:
        sets.append('body=%s'); params.append(fields.get('body') or '')
    if not sets:
        return False
    sets.append('updated_at=now()')
    params.append(item_id)
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(f"UPDATE text_item SET {', '.join(sets)} WHERE id=%s", params)
        return cur.rowcount > 0


def set_active(item_id, active_bool):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE text_item SET active=%s, updated_at=now() WHERE id=%s",
                    (bool(active_bool), item_id))
        return cur.rowcount > 0


def delete(item_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM text_item WHERE id=%s", (item_id,))
        return cur.rowcount > 0


# ── attachments (files / pictures on a text block) ──────────────────────────
def list_files(text_item_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM text_item_file WHERE text_item_id=%s ORDER BY sort_order, id",
                    (text_item_id,))
        return [dict(r) for r in cur.fetchall()]


def add_file(text_item_id, filename, mime, size_bytes, stored_path):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("SELECT COALESCE(MAX(sort_order),-1)+1 FROM text_item_file WHERE text_item_id=%s",
                    (text_item_id,))
        so = cur.fetchone()[0]
        cur.execute("""INSERT INTO text_item_file (text_item_id, sort_order, filename,
                           mime, size_bytes, stored_path)
                       VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
                    (text_item_id, so, filename, mime, size_bytes, stored_path))
        return cur.fetchone()[0]


def get_file(file_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM text_item_file WHERE id=%s", (file_id,))
        r = cur.fetchone()
        return dict(r) if r else None


def delete_file(file_id):
    """Delete the row; return its stored_path so the caller can unlink the file."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("DELETE FROM text_item_file WHERE id=%s RETURNING stored_path", (file_id,))
        r = cur.fetchone()
        return r[0] if r else None


def copy_files_to_item(text_item_id, proposal_item_id):
    """Copy a text item's attachments onto a proposal line (each quote gets its
    own file copies so deleting a quote can't remove the library original)."""
    import os
    import secrets
    import shutil
    import config
    import models
    for f in list_files(text_item_id):
        dst = f['stored_path']
        try:
            os.makedirs(config.FILES_DIR, exist_ok=True)
            dst = os.path.join(config.FILES_DIR, f"ti-{secrets.token_hex(8)}-{f['filename']}")
            shutil.copyfile(f['stored_path'], dst)
        except Exception:
            dst = f['stored_path']
        models.add_item_file(proposal_item_id, f['filename'], f.get('mime'),
                             f.get('size_bytes') or 0, dst)
