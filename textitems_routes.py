"""Text Items management — a self-contained Blueprint (mirrors priceitems_routes).

Reusable text blocks (heading + body) you drop into a quote as a text section.
Registered via one `textitems_routes.register(app)` line. All routes are ctx-gated
and thread the in-iframe carry params (s / job / job_uuid).
"""
from urllib.parse import urlencode

import os
import secrets
from pathlib import Path

from flask import Blueprint, render_template, request, redirect, abort, send_file

import config

import text_items
import sm8_addon

bp = Blueprint('textitems', __name__)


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
    return '/sm8/addon/org/text-items' + _qs()


def _edit_url(iid):
    return f'/sm8/addon/org/text-items/{iid}' + _qs()


def _int(name, source=None):
    raw = (source or request.values).get(name, '')
    if not str(raw).strip().lstrip('-').isdigit():
        abort(404)
    return int(raw)


@bp.get('/sm8/addon/org/text-items')
def text_items_list():
    _ctx()
    q = (request.values.get('q') or '').strip()
    show = request.values.get('show') or 'current'
    items = text_items.list_items(q=q or None, archived=(show == 'archived'))
    return render_template('org_text_items.html', items=items, q=q, show=show, carry=_carry())


@bp.post('/sm8/addon/org/text-items/new')
def text_item_new():
    _ctx()
    iid = text_items.create(request.form.get('heading') or 'New text item')
    return redirect(_edit_url(iid))


@bp.get('/sm8/addon/org/text-items/<int:iid>')
def text_item_edit(iid):
    _ctx()
    item = text_items.get(iid)
    if not item:
        abort(404)
    return render_template('org_text_item_edit.html', item=item, carry=_carry(),
                           files=text_items.list_files(iid),
                           saved=(request.args.get('saved') == '1'))


@bp.post('/sm8/addon/org/text-items/update')
def text_item_update():
    _ctx()
    iid = _int('iid', request.form)
    if not text_items.get(iid):
        abort(404)
    text_items.update(iid, request.form.to_dict())
    q = {k: v for k, v in _carry().items() if v}
    q['saved'] = '1'
    return redirect(f'/sm8/addon/org/text-items/{iid}?' + urlencode(q))


@bp.post('/sm8/addon/org/text-items/archive')
def text_item_archive():
    _ctx()
    iid = _int('iid', request.form)
    active = str(request.form.get('active', '0')).strip() in ('1', 'on', 'true')
    text_items.set_active(iid, active)
    return redirect(_list_url())


@bp.post('/sm8/addon/org/text-items/delete')
def text_item_delete():
    _ctx()
    iid = _int('iid', request.form)
    text_items.delete(iid)
    return redirect(_list_url())


@bp.post('/sm8/addon/org/text-items/file/add')
def text_item_file_add():
    _ctx()
    iid = _int('iid', request.form)
    if not text_items.get(iid):
        abort(404)
    f = request.files.get('file')
    if f and f.filename:
        fname = os.path.basename(f.filename)
        Path(config.FILES_DIR).mkdir(parents=True, exist_ok=True)
        stored = os.path.join(config.FILES_DIR, f'ti-{secrets.token_hex(8)}-{fname}')
        f.save(stored)
        try:
            size = os.path.getsize(stored)
        except OSError:
            size = 0
        text_items.add_file(iid, fname, f.mimetype, size, stored)
    return redirect(_edit_url(iid))


@bp.post('/sm8/addon/org/text-items/file/delete')
def text_item_file_delete():
    _ctx()
    fid = _int('fid', request.form)
    rec = text_items.get_file(fid)
    iid = rec['text_item_id'] if rec else None
    path = text_items.delete_file(fid)
    if path:
        try:
            os.remove(path)
        except OSError:
            pass
    return redirect(_edit_url(iid) if iid else _list_url())


@bp.get('/sm8/addon/org/text-items/file/<int:fid>')
def text_item_file_view(fid):
    _ctx()
    rec = text_items.get_file(fid)
    if not rec:
        abort(404)
    return send_file(rec['stored_path'], mimetype=rec.get('mime') or None,
                     download_name=rec['filename'], as_attachment=False)


def register(app):
    app.register_blueprint(bp)
