"""Attachments on terms blocks (global standard terms + each template's own
terms) — a self-contained Blueprint mirroring textitems_routes.

A terms block is a {id, heading, body} dict (the uuid `id` is its stable key).
Files attached here live in the LIBRARY (terms_block_file, owner_template_id
NULL = global, else the template's id) and are copied onto the quote's terms
SECTION when a quote is created (see models._copy_terms_files_to_section).

Registered via one `terms_files_routes.register(app)` line. All routes are
ctx-gated and thread the in-iframe carry params (s / job / job_uuid).
"""
from urllib.parse import urlencode

import os
import secrets
from pathlib import Path

from flask import Blueprint, request, redirect, abort, send_file

import config
import models
import sm8_addon

bp = Blueprint('termsfiles', __name__)


def _ctx():
    c = sm8_addon.context_from_request(request)
    if not c:
        abort(403)
    return c


def _carry():
    return {'s': request.values.get('s', ''),
            'job': request.values.get('job', ''),
            'job_uuid': request.values.get('job_uuid', '')}


def _qs(extra=None):
    q = {k: v for k, v in _carry().items() if v}
    if extra:
        q.update(extra)
    return ('?' + urlencode(q)) if q else ''


def _owner():
    """Owner of the terms block: None (global terms) or a template id (its own
    terms). Posted as `template_id` ('' / missing -> global)."""
    raw = (request.values.get('template_id') or '').strip()
    return int(raw) if raw.lstrip('-').isdigit() else None


def _return_url():
    """Back to the editor the block lives on (global terms page, or the
    template editor's terms tab)."""
    owner = _owner()
    if owner is None:
        return '/sm8/addon/org/terms' + _qs()
    return f'/sm8/addon/org/templates/edit/{owner}' + _qs() + '#terms'


@bp.post('/sm8/addon/org/terms/file/add')
def terms_file_add():
    _ctx()
    owner = _owner()
    block_id = (request.form.get('block_id') or '').strip()
    if not block_id:
        abort(404)
    if owner is not None and not models.get_org_template(owner):
        abort(404)
    f = request.files.get('file')
    if f and f.filename:
        fname = os.path.basename(f.filename)
        Path(config.FILES_DIR).mkdir(parents=True, exist_ok=True)
        stored = os.path.join(config.FILES_DIR, f'tb-{secrets.token_hex(8)}-{fname}')
        f.save(stored)
        try:
            size = os.path.getsize(stored)
        except OSError:
            size = 0
        models.add_terms_file(owner, block_id, fname, f.mimetype, size, stored)
    return redirect(_return_url())


@bp.post('/sm8/addon/org/terms/file/delete')
def terms_file_delete():
    _ctx()
    raw = (request.form.get('fid') or '').strip()
    if not raw.lstrip('-').isdigit():
        abort(404)
    path = models.delete_terms_file(int(raw))
    if path:
        try:
            os.remove(path)
        except OSError:
            pass
    return redirect(_return_url())


@bp.get('/sm8/addon/org/terms/file/<int:fid>')
def terms_file_view(fid):
    _ctx()
    rec = models.get_terms_file(fid)
    if not rec:
        abort(404)
    return send_file(rec['stored_path'], mimetype=rec.get('mime') or None,
                     download_name=rec['filename'], as_attachment=False)


def register(app):
    app.register_blueprint(bp)
