"""In-place editor for saved quote templates, kept in a Blueprint so the only
edit to the shared app.py is a single `template_admin_routes.register(app)` line.

Until now staff could only rename / delete / pick-a-schedule for a saved quote
template (templates/org_templates.html) — changing its *content* meant starting a
quote from it, editing, and re-saving. These routes add a proper editor that
mirrors the schedule-stage template editor (org/schedules/<tid> + org/stage/*):
a blank-template creator plus add / update / delete / move of the template's
line items, ctx-gated and redirecting back to the edit page.

All routes verify the ServiceM8 add-on context (sm8_addon.context_from_request)
and thread the in-iframe carry params (s / job / job_uuid) through every form,
exactly like the schedule editor.
"""
from urllib.parse import urlencode

from flask import Blueprint, render_template, request, redirect, abort, jsonify

import config
import models
import sm8_addon

bp = Blueprint('tpladmin', __name__)


def _ctx():
    """Resolve + require a trusted add-on context (403 otherwise)."""
    c = sm8_addon.context_from_request(request)
    if not c:
        abort(403)
    return c


def _carry():
    """In-iframe nav params threaded through every form/redirect."""
    return {'s': request.values.get('s', ''),
            'job': request.values.get('job', ''),
            'job_uuid': request.values.get('job_uuid', '')}


def _edit_url(tid):
    """Edit-page URL for template `tid`, carrying the iframe ctx params."""
    q = {k: v for k, v in _carry().items() if v}
    return f'/sm8/addon/org/templates/edit/{tid}' + (('?' + urlencode(q)) if q else '')


def _builder_url(pid):
    """The shared per-job builder, carrying the iframe ctx params — a template is
    edited in the SAME builder as a quote (its draft proposal id)."""
    q = {k: v for k, v in _carry().items() if v}
    return f'/sm8/addon/edit/{pid}' + (('?' + urlencode(q)) if q else '')


def _int(name):
    """Parse a required form int; abort(404) on a missing/bad value."""
    raw = request.form.get(name, '')
    if not str(raw).strip().lstrip('-').isdigit():
        abort(404)
    return int(raw)


def _wants_json():
    return request.headers.get('X-SHS-Ajax') == '1'


@bp.post('/sm8/addon/org/templates/new')
def template_new():
    _ctx()
    tid = models.create_blank_template(request.form.get('name') or 'New template')
    pid = models.ensure_template_draft(tid)
    return redirect(_builder_url(pid))


@bp.get('/sm8/addon/org/templates/edit/<int:tid>')
def template_edit(tid):
    _ctx()
    if not models.get_org_template(tid):
        abort(404)
    pid = models.ensure_template_draft(tid)
    return redirect(_builder_url(pid))


@bp.post('/sm8/addon/org/templates/meta')
def template_meta():
    _ctx()
    tid = _int('template_id')
    if not models.get_org_template(tid):
        abort(404)
    models.set_template_meta(
        tid,
        name=request.form.get('name'),
        title=request.form.get('title'),
        price_display=request.form.get('price_display'),
    )
    if _wants_json():
        return jsonify({'ok': True})
    return redirect(_edit_url(tid))


@bp.post('/sm8/addon/org/templates/pack/add')
def template_pack_add():
    _ctx()
    tid = _int('template_id')
    pack_id = request.form.get('pack_id')
    try:
        qty = float(request.form.get('quantity') or 1)
    except ValueError:
        qty = 1
    if tid and pack_id:
        models.add_template_pack(tid, pack_id, qty)
    return redirect(_edit_url(tid))


@bp.post('/sm8/addon/org/templates/item/add')
def template_item_add():
    _ctx()
    tid = _int('template_id')
    if not models.get_org_template(tid):
        abort(404)
    models.add_template_item(tid, request.form.get('item_type', 'price'))
    return redirect(_edit_url(tid) + '#items')


@bp.post('/sm8/addon/org/templates/item/update')
def template_item_update():
    _ctx()
    item_id = _int('item_id')
    tid = models.template_item_template_id(item_id)
    if tid is None:
        abort(404)
    models.update_template_item(item_id, request.form.to_dict())
    if _wants_json():
        return jsonify({'ok': True})
    return redirect(_edit_url(tid))


@bp.post('/sm8/addon/org/templates/item/delete')
def template_item_delete():
    _ctx()
    item_id = _int('item_id')
    tid = models.template_item_template_id(item_id)
    if tid is None:
        abort(404)
    models.delete_template_item(item_id)
    return redirect(_edit_url(tid) + '#items')


@bp.post('/sm8/addon/org/templates/item/move')
def template_item_move():
    _ctx()
    item_id = _int('item_id')
    tid = models.template_item_template_id(item_id)
    if tid is None:
        abort(404)
    models.move_template_item(item_id, request.form.get('direction', 'up'))
    return redirect(_edit_url(tid) + '#items')


@bp.post('/sm8/addon/org/templates/terms')
def template_terms_save():
    """Save THIS template's own terms blocks (seed-once-then-independent). Stable
    block ids round-trip via the hidden block_id fields so attachments stay
    keyed correctly across edits/reorders."""
    _ctx()
    tid = _int('template_id')
    if not models.get_org_template(tid):
        abort(404)
    ids = request.form.getlist('block_id')
    heads = request.form.getlist('heading')
    bodies = request.form.getlist('body')
    blocks = [{'id': i, 'heading': h, 'body': b}
              for i, h, b in zip(ids, heads, bodies)]
    models.set_template_terms(tid, blocks)
    return redirect(_edit_url(tid) + '#terms')


def register(app):
    app.register_blueprint(bp)
