"""Supplier Email Templates management — self-contained Blueprint.

Registered via `supplieremail_routes.register(app)`. CRUD over
supplier_email_template + per-mode default. ctx-gated; threads carry params.
"""
from urllib.parse import urlencode

from flask import Blueprint, render_template, request, redirect, abort

import supplier_email_templates as sup_tpl
import sm8_addon

bp = Blueprint('supplieremail', __name__)


def _ctx():
    c = sm8_addon.context_from_request(request)
    if not c:
        abort(403)
    return c


def _carry():
    return {'s': request.values.get('s', ''),
            'job': request.values.get('job', ''),
            'job_uuid': request.values.get('job_uuid', '')}


def _qs():
    q = {k: v for k, v in _carry().items() if v}
    return ('?' + urlencode(q)) if q else ''


def _list_url():
    return '/sm8/addon/org/supplier-emails' + _qs()


def _edit_url(tid):
    return f'/sm8/addon/org/supplier-emails/{tid}' + _qs()


def _int(name, source=None):
    raw = (source or request.values).get(name, '')
    if not str(raw).strip().lstrip('-').isdigit():
        abort(404)
    return int(raw)


@bp.get('/sm8/addon/org/supplier-emails')
def supplier_emails_list():
    _ctx()
    items = sup_tpl.list_items()
    by_mode = {}
    for it in items:
        by_mode.setdefault(it['mode'], []).append(it)
    return render_template('org_supplier_emails.html', modes=sup_tpl.MODES,
                           by_mode=by_mode, carry=_carry())


@bp.post('/sm8/addon/org/supplier-emails/new')
def supplier_email_new():
    _ctx()
    tid = sup_tpl.create(request.form.get('name') or 'New supplier template',
                         request.form.get('mode') or 'price_request')
    return redirect(_edit_url(tid))


@bp.get('/sm8/addon/org/supplier-emails/<int:tid>')
def supplier_email_edit(tid):
    _ctx()
    t = sup_tpl.get(tid)
    if not t:
        abort(404)
    return render_template('org_supplier_email_edit.html', t=t, modes=sup_tpl.MODES,
                           carry=_carry(), saved=(request.args.get('saved') == '1'))


@bp.post('/sm8/addon/org/supplier-emails/update')
def supplier_email_update():
    _ctx()
    tid = _int('tid', request.form)
    if not sup_tpl.get(tid):
        abort(404)
    sup_tpl.update(tid, request.form.to_dict())
    q = {k: v for k, v in _carry().items() if v}
    q['saved'] = '1'
    return redirect(f'/sm8/addon/org/supplier-emails/{tid}?' + urlencode(q))


@bp.post('/sm8/addon/org/supplier-emails/default')
def supplier_email_default():
    _ctx()
    tid = _int('tid', request.form)
    sup_tpl.set_default(tid)
    return redirect(_list_url())


@bp.post('/sm8/addon/org/supplier-emails/delete')
def supplier_email_delete():
    _ctx()
    tid = _int('tid', request.form)
    sup_tpl.delete(tid)
    return redirect(_list_url())


def register(app):
    app.register_blueprint(bp)
