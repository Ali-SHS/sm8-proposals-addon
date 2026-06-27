"""Customer-facing stage-payment routes + the office "Send now" action.

Registered alongside the deposit Blueprint (deposit_routes.register calls
schedule_routes.register), so app.py keeps its single wiring line.

Customer:  GET  /p/<token>/pay/<stage_id>            pay page
           POST /p/<token>/pay/<stage_id>/checkout   → Stripe
           GET  /p/<token>/pay/<stage_id>/return     records + confirms
           GET  /p/<token>/pay/<stage_id>/cancel
Office:    POST /sm8/addon/stage/send/<stage_id>      manual "Send now"
"""
from flask import Blueprint, render_template, request, redirect, abort, jsonify, Response

import config
import models
import deposits
import schedule_pay as sp
import sm8_addon

bp = Blueprint('schedule_pay', __name__)


def _load(token, stage_id):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    prop, ver = data['proposal'], data['version']
    stages = {s['id']: s for s in models.get_payment_stages(ver['id'])}
    st = stages.get(stage_id)
    if not st:
        abort(404)
    total = sp.proposal_total(data)
    amount = sp.stage_amount(ver['id'], stage_id, total) or 0
    return data, prop, ver, st, amount


def _render(token, state, prop, st, amount, **extra):
    return render_template('stage_pay.html', token=token, state=state, p=prop,
                           stage=st, amount=float(amount), company=config.COMPANY,
                           test_mode=deposits.is_test_mode(), **extra)


@bp.get('/p/<token>/pay/<int:stage_id>')
def stage_page(token, stage_id):
    data, prop, ver, st, amount = _load(token, stage_id)
    if not deposits.enabled() or ver['state'] != 'accepted':
        return redirect(f'/p/{token}')
    rec = sp.get_by_stage(stage_id)
    if rec and rec['status'] == 'paid':
        return _render(token, 'paid', prop, st, (rec['amount_pence'] / 100.0))
    if float(amount) <= 0:
        return _render(token, 'none', prop, st, amount)
    return _render(token, 'pay', prop, st, amount)


@bp.post('/p/<token>/pay/<int:stage_id>/checkout')
def stage_checkout(token, stage_id):
    data, prop, ver, st, amount = _load(token, stage_id)
    if not deposits.enabled() or ver['state'] != 'accepted' or float(amount) <= 0:
        return redirect(f'/p/{token}/pay/{stage_id}')
    rec = sp.get_by_stage(stage_id)
    if rec and rec['status'] == 'paid':
        return redirect(f'/p/{token}/pay/{stage_id}')
    pence = deposits.to_pence(amount)
    try:
        session = sp.create_stage_checkout(prop, ver, st, pence, token)
    except Exception as e:
        models.record_event(prop['id'], ver['id'], 'stage_checkout_error',
                            detail=str(e)[:300])
        return _render(token, 'pay', prop, st, amount,
                       error='Sorry — we could not start the card payment. '
                             'Please try again, or call us.'), 502
    # ensure a row exists (covers a customer paying via a direct link before the
    # scheduled "sent" seed), then attach the Stripe session
    sp._seed_sent(prop['id'], ver['id'], stage_id, st.get('trigger'), None, pence, 'manual')
    sp._set_session(stage_id, session['id'])
    models.record_event(prop['id'], ver['id'], 'stage_checkout',
                        detail=f'{st["name"]} £{float(amount):.2f} · session {session["id"]}')
    return redirect(session['url'], code=303)


@bp.get('/p/<token>/pay/<int:stage_id>/return')
def stage_return(token, stage_id):
    data, prop, ver, st, amount = _load(token, stage_id)
    session_id = request.args.get('session_id', '')
    state, paid_amount = 'processing', None
    if session_id and deposits.enabled():
        try:
            session = deposits.get_checkout_session(session_id)
            if sp.record_stage_if_needed(session) in ('recorded', 'already'):
                state = 'paid'
                paid_amount = (session.get('amount_total') or 0) / 100.0
        except Exception as e:
            models.record_event(prop['id'], ver['id'], 'stage_return_error',
                                detail=str(e)[:300])
    return _render(token, state, prop, st, paid_amount or amount)


@bp.get('/p/<token>/pay/<int:stage_id>/cancel')
def stage_cancel(token, stage_id):
    data, prop, ver, st, amount = _load(token, stage_id)
    return _render(token, 'pay', prop, st, amount,
                   error='Payment cancelled — nothing has been taken. You can pay '
                         'whenever you are ready.')


# ---- office: manual "Send now" --------------------------------------------
@bp.post('/sm8/addon/stage/send/<int:stage_id>')
def stage_send_now(stage_id):
    if not sm8_addon.context_from_request(request):
        abort(403)
    pid, _ = sp.proposal_for_stage(stage_id)
    if not pid:
        abort(404)
    ok, msg = sp.send_stage_request(pid, stage_id, mode='manual')
    return jsonify({'ok': ok, 'message': msg}), (200 if ok else 400)


# ---- office: payment automation control panel -----------------------------
# NOTE: `s` is the signed add-on session token (sm8_addon auth). We must preserve
# it across redirects and post it back via a hidden field, and use a SEPARATE
# `saved` flag for the success banner.
@bp.get('/sm8/addon/payments')
def payments_page():
    if not sm8_addon.context_from_request(request):
        abort(403)
    return render_template(
        'payments.html',
        automation=sp.automation_enabled(),
        stripe_ok=deposits.enabled(),
        test_mode=deposits.is_test_mode(),
        advance_days=sp.advance_lead_days(),
        final_days=sp.final_lead_days(),
        triggers=sp.TRIGGERS,
        quotes=sp.accepted_overview(),
        company=config.COMPANY,
        saved=(request.args.get('saved') == '1'),
        s_tok=(request.values.get('s') or ''))


def _back(saved=True):
    tok = request.values.get('s') or ''
    return redirect(f'/sm8/addon/payments?s={tok}' + ('&saved=1' if saved else ''))


@bp.post('/sm8/addon/payments/settings')
def payments_settings():
    if not sm8_addon.context_from_request(request):
        abort(403)
    sp.set_automation_enabled(request.form.get('automation') == 'on')
    import models
    for key, field in (('advance_lead_days', 'advance_days'),
                       ('final_lead_days', 'final_days')):
        v = (request.form.get(field) or '').strip()
        if v.isdigit():
            models.set_org_setting(key, str(int(v)))
    return _back()


@bp.post('/sm8/addon/payments/stage/<int:stage_id>/trigger')
def payments_stage_trigger(stage_id):
    if not sm8_addon.context_from_request(request):
        abort(403)
    sp.set_stage_trigger(stage_id,
                         request.form.get('trigger', 'manual'),
                         request.form.get('offset', 0),
                         request.form.get('auto') == 'on')
    return _back()


# ---- customer: payment tracker + receipts ---------------------------------
@bp.get('/p/<token>/payments')
def payments_view(token):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    prop = data['proposal']
    cp = sp.customer_payments(prop['id'], token)
    return render_template('payments_customer.html', token=token, p=prop, cp=cp,
                           company=config.COMPANY, stripe_ok=deposits.enabled())


@bp.get('/p/<token>/receipt/deposit')
def receipt_deposit(token):
    return _receipt(token, 'deposit', None)


@bp.get('/p/<token>/receipt/stage/<int:stage_id>')
def receipt_stage(token, stage_id):
    return _receipt(token, 'stage', stage_id)


def _receipt(token, kind, stage_id):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    ctx = sp.receipt_context(data['proposal']['id'], kind, token, stage_id)
    if not ctx:
        abort(404)
    pdf = sp.receipt_pdf(data['proposal']['id'], kind, token, stage_id)
    if not pdf:
        abort(404)
    import re
    prop = ctx['prop']
    jobno = (str(prop.get('sm8_job_number') or '').strip() or str(prop.get('number') or '')).strip()
    title = (prop.get('title') or 'Quote').strip()
    stage = (ctx.get('stage_name') or 'Payment').strip()
    fname = re.sub(r'[\\/:*?"<>|]+', '-',
                   re.sub(r'\s+', ' ', f'{jobno} {title} - {stage} Receipt')).strip() + '.pdf'
    return Response(pdf, mimetype='application/pdf',
                    headers={'Content-Disposition': f'attachment; filename="{fname}"'})


def register(app):
    app.register_blueprint(bp)
