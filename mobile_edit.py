"""mobile_edit.py — phone-friendly quick-edit & send for a single quote.

Staff open this from a SHORT "Edit & Send" link in the ServiceM8 job Diary —
no addon, no login. The link is `/m/<code>` where <code> is a short random
code stored on the proposal (proposal.staff_edit_code). Resolving it sets a
signed session cookie (HS256, ADDON_SECRET) scoped to that one proposal, then
opens the quick-edit page. A short URL is used because a full JWT in the URL
gets truncated inside ServiceM8 notes.

Revoke everything at once (e.g. a lost phone) with revoke_all(): it clears all
codes and bumps 'staff_edit_token_version' so any live cookies 403 too.

The surface is deliberately small (line prices, labour, materials, scope, Send);
the full desktop builder is untouched.
"""
import secrets

from flask import (Blueprint, request, render_template, jsonify, make_response,
                   redirect, abort)

import config
import db
import models
import sm8_addon

bp = Blueprint('mobile_edit', __name__)

STAFF_EDIT_TTL = 90 * 24 * 3600          # 90 days
COOKIE = 'shs_medit'


def _money(v):
    try:
        return f"£{float(v):,.2f}"
    except (TypeError, ValueError):
        return "£0.00"


def _token_version():
    try:
        return str(models.get_org_setting('staff_edit_token_version', '1') or '1')
    except Exception:
        return '1'


def revoke_all():
    """Kill every outstanding staff-edit link at once (e.g. a lost phone): clear
    all short codes AND bump the version so any live session cookies 403 too."""
    try:
        nv = str(int(_token_version()) + 1)
    except ValueError:
        nv = '2'
    with db.get_conn() as c:
        c.cursor().execute("UPDATE proposal SET staff_edit_code=NULL "
                           "WHERE staff_edit_code IS NOT NULL")
    models.set_org_setting('staff_edit_token_version', nv)
    return nv


def mint_staff_edit(pid, staff_uuid=None):
    """Create/refresh a SHORT per-proposal "Edit & Send" link. Returns
    (code, mobile_url). The url is short so ServiceM8 notes can't truncate it."""
    code = secrets.token_urlsafe(16)
    with db.get_conn() as c:
        c.cursor().execute("UPDATE proposal SET staff_edit_code=%s WHERE id=%s",
                           (code, int(pid)))
    return code, f'{config.BASE_URL}/m/{code}'


def _session_token(pid, staff_uuid=None):
    staff_uuid = staff_uuid or (models.get_org_setting('rfq_signature_staff') or None)
    return sm8_addon.mint_token(
        {'kind': 'staff_edit', 'pid': int(pid), 'staffUUID': staff_uuid,
         'v': _token_version()},
        config.ADDON_SECRET, ttl=STAFF_EDIT_TTL)


def _claims(pid):
    tok = (request.values.get('k') or request.cookies.get(COOKIE) or '').strip()
    p = sm8_addon.verify_token(tok, config.ADDON_SECRET) if tok else None
    if not p or p.get('kind') != 'staff_edit':
        return None, None
    if int(p.get('pid', -1)) != int(pid):
        return None, None
    if str(p.get('v', '1')) != _token_version():
        return None, None          # revoked
    return p, tok


def _require(pid):
    claims, tok = _claims(pid)
    if not claims:
        abort(403)
    return claims, tok


def _pid_for_code(code):
    if not code:
        return None
    with db.cursor() as cur:
        cur.execute("SELECT id FROM proposal WHERE staff_edit_code=%s", (code,))
        row = cur.fetchone()
    if not row:
        return None
    return row['id'] if isinstance(row, dict) else row[0]


def _editable_lines(data):
    """Price lines the operator can adjust (labour / materials / parts) — skip
    the template text / terms blocks."""
    return [it for it in data['items'] if (it.get('item_type') or 'price') != 'text']


def _scope(data):
    for s in data['sections']:
        if (s.get('heading') or '').strip().lower() == 'works':
            return s.get('description') or ''
    return ''


def _totals_str(data):
    t = models.compute_totals(data['items'],
                              overall_discount_pct=models.odp(data['proposal']))
    return {'total': _money(t['total']), 'subtotal': _money(t['subtotal']),
            'vat': _money(t['vat'])}


BUILDER_TTL = 30 * 24 * 3600       # staff builder session (threaded in the URL)


@bp.get('/m/<code>')
def resolve(code):
    """Short diary link → open the FULL desktop builder with a minted staff
    session (the same kind the ServiceM8 addon mints), so staff get the complete
    editor on their phone, not just the quick-edit."""
    pid = _pid_for_code(code)
    if not pid:
        abort(403)
    data = models.get_by_id(pid)
    job_uuid = data['proposal'].get('sm8_job_uuid') if data else None
    staff = models.get_org_setting('rfq_signature_staff') or None
    from urllib.parse import quote as _q
    s = sm8_addon.mint_token({'jobUUID': job_uuid, 'staffUUID': staff},
                             config.ADDON_SECRET, ttl=BUILDER_TTL)
    return redirect(f'/sm8/addon/edit/{int(pid)}?s={_q(s)}')


@bp.get('/m/q/<int:pid>')
def quick(pid):
    claims, tok = _require(pid)
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    resp = make_response(render_template(
        'mobile_quick.html',
        p=data['proposal'],
        lines=_editable_lines(data),
        scope=_scope(data),
        totals=_totals_str(data),
        company=config.COMPANY,
    ))
    if request.values.get('k'):
        resp.set_cookie(COOKIE, tok, max_age=STAFF_EDIT_TTL, httponly=True,
                        secure=True, samesite='Lax')
    return resp


@bp.post('/m/q/<int:pid>/line/<int:item_id>')
def save_line(pid, item_id):
    _require(pid)
    if models.item_proposal_id(item_id) != pid:
        abort(403)
    fields = {}
    if 'unit_price' in request.form:
        try:
            fields['unit_price'] = float(request.form['unit_price'] or 0)
        except ValueError:
            return jsonify(ok=False, error='bad price'), 400
    if 'qty' in request.form:
        try:
            fields['qty'] = float(request.form['qty'] or 1)
        except ValueError:
            return jsonify(ok=False, error='bad qty'), 400
    if 'heading' in request.form:
        fields['heading'] = (request.form.get('heading') or '').strip()
    if fields:
        models.update_item(item_id, fields)
    return jsonify(ok=True, **_totals_str(models.get_by_id(pid)))


@bp.post('/m/q/<int:pid>/scope')
def save_scope(pid):
    _require(pid)
    scope = (request.form.get('scope') or '').strip()
    try:
        models.set_section_meta(pid, 'Works', description=scope, bundle=True)
    except Exception:
        pass
    return jsonify(ok=True)


@bp.post('/m/q/<int:pid>/to')
def save_to(pid):
    _require(pid)
    to = (request.form.get('to_email') or '').strip()
    models.set_customer_email(pid, to or None)
    return jsonify(ok=True)


@bp.post('/m/q/<int:pid>/send')
def send(pid):
    claims, _ = _require(pid)
    from app import _send_proposal          # lazy import — avoid load-time cycle
    msg = (request.form.get('message') or '').strip()
    ok, err = _send_proposal(pid, claims.get('staffUUID'), subject=None, message=msg)
    return jsonify(ok=ok, error=err)


def ensure_diary_link(pid):
    """Post a short 'open & edit' link to the job diary the FIRST time a proposal
    is opened in the builder, so staff can reopen it straight from the ServiceM8
    diary without going back into the addon. Idempotent: the proposal's
    staff_edit_code (set on first run) marks it done. No-op for templates (no job)."""
    try:
        with db.cursor() as cur:
            cur.execute("SELECT staff_edit_code, sm8_job_uuid, number, title "
                        "FROM proposal WHERE id=%s", (pid,))
            row = cur.fetchone()
        if not row:
            return
        if isinstance(row, dict):
            code, job_uuid, number, title = (row['staff_edit_code'], row['sm8_job_uuid'],
                                             row['number'], row['title'])
        else:
            code, job_uuid, number, title = row
        if code or not (job_uuid or '').strip():
            return                              # already linked, or a template
        _, url = mint_staff_edit(pid)           # sets the code + short url
        note = f'📄 Quote #{number} - open & edit: {url}'
        import sm8_writeback
        sm8_writeback.client().add_job_note(job_uuid, note)
    except Exception:
        pass
