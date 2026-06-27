"""Customer-facing Stripe deposit routes, kept in a Blueprint so the only edit
to the shared app.py is a single `deposit_routes.register(app)` line.

Flow:
  accepted.html shows "Pay your deposit" → GET  /p/<token>/deposit         (pay page)
                                           POST /p/<token>/deposit/checkout (→ Stripe)
  Stripe success_url                     → GET  /p/<token>/deposit/return
  Stripe cancel_url                      → GET  /p/<token>/deposit/cancel
  Stripe webhook (authoritative)         → POST /stripe/webhook

The webhook is the source of truth for recording the ServiceM8 jobpayment; the
return URL also records (best-effort) so the customer sees confirmation instantly
even if the webhook is a few seconds behind. Both go through the idempotent
deposits.record_payment_if_needed().
"""
from flask import Blueprint, render_template, request, redirect, abort

import config
import models
import deposits

bp = Blueprint('deposit', __name__)


def _ctx(token):
    """Resolve token → (data, prop, ver, totals, schedule, due£). 404 if unknown."""
    data = models.get_by_token(token)
    if not data:
        abort(404)
    prop, ver = data['proposal'], data['version']
    totals = models.compute_totals(data['items'],
                                   overall_discount_pct=models.odp(prop))
    schedule = models.schedule_for(ver['id'], totals['total'])
    due = deposits.deposit_due_now(schedule)
    return data, prop, ver, totals, schedule, due


def _render(token, state, prop, due, **extra):
    return render_template('deposit.html', token=token, state=state, p=prop,
                           due=due, company=config.COMPANY,
                           test_mode=deposits.is_test_mode(), **extra)


@bp.get('/p/<token>/deposit')
def deposit_page(token):
    data, prop, ver, totals, schedule, due = _ctx(token)
    if not deposits.enabled():
        return redirect(f'/p/{token}')
    if ver['state'] != 'accepted':
        # deposit is only payable once the quote is accepted
        return redirect(f'/p/{token}')
    dep = deposits.latest_for_proposal(prop['id'])
    if dep and dep['status'] == 'recorded':
        return _render(token, 'paid', prop, due,
                       paid_amount=(dep['amount_pence'] / 100.0))
    if due <= 0:
        return _render(token, 'none', prop, due)
    return _render(token, 'pay', prop, due)


@bp.post('/p/<token>/deposit/checkout')
def deposit_checkout(token):
    data, prop, ver, totals, schedule, due = _ctx(token)
    if not deposits.enabled() or ver['state'] != 'accepted' or due <= 0:
        return redirect(f'/p/{token}/deposit')
    dep = deposits.latest_for_proposal(prop['id'])
    if dep and dep['status'] == 'recorded':
        return redirect(f'/p/{token}/deposit')
    amount_pence = deposits.to_pence(due)
    try:
        session = deposits.create_checkout_session(
            prop, ver, amount_pence, prop.get('customer_email'), token)
    except Exception as e:
        models.record_event(prop['id'], ver['id'], 'deposit_checkout_error',
                            detail=str(e)[:300])
        return _render(token, 'pay', prop, due,
                       error='Sorry — we could not start the card payment. '
                             'Please try again, or call us.'), 502
    deposits.create_deposit(prop['id'], ver['id'], session['id'], amount_pence)
    models.record_event(prop['id'], ver['id'], 'deposit_checkout',
                        detail=f'£{due:.2f} · session {session["id"]}')
    return redirect(session['url'], code=303)


@bp.get('/p/<token>/deposit/return')
def deposit_return(token):
    data, prop, ver, totals, schedule, due = _ctx(token)
    session_id = request.args.get('session_id', '')
    state = 'processing'
    paid_amount = None
    if session_id and deposits.enabled():
        try:
            session = deposits.get_checkout_session(session_id)
            result = deposits.record_payment_if_needed(session)
            if result in ('recorded', 'already'):
                state = 'paid'
                paid_amount = (session.get('amount_total') or 0) / 100.0
        except Exception as e:
            models.record_event(prop['id'], ver['id'], 'deposit_return_error',
                                detail=str(e)[:300])
    return _render(token, state, prop, due, paid_amount=paid_amount)


@bp.get('/p/<token>/deposit/cancel')
def deposit_cancel(token):
    data, prop, ver, totals, schedule, due = _ctx(token)
    return _render(token, 'pay', prop, due,
                   error='Payment cancelled — your booking deposit has not been '
                         'taken. You can pay whenever you are ready.')


# Post/Redirect/Get: a GET on the POST-only accept endpoint (refresh / Back /
# revisit after accepting) returned a bare 405. Redirect to the quote instead.
@bp.get('/p/<token>/accept')
def accept_get_redirect(token):
    return redirect(f'/p/{token}')


@bp.post('/stripe/webhook')
def stripe_webhook():
    payload = request.get_data()
    event = deposits.verify_webhook(payload, request.headers.get('Stripe-Signature', ''))
    if event is None:
        # bad signature, or webhook secret not configured yet
        abort(400)
    if event.get('type') in ('checkout.session.completed',
                             'checkout.session.async_payment_succeeded'):
        session = (event.get('data') or {}).get('object') or {}
        sid = session.get('id')
        try:
            # re-fetch for authoritative payment_status / amount / payment_intent
            full = deposits.get_checkout_session(sid) if sid else session
            if (full.get('metadata') or {}).get('kind') == 'stage':
                import schedule_pay
                schedule_pay.record_stage_if_needed(full)
            else:
                deposits.record_payment_if_needed(full)
        except Exception:
            # 200 anyway so Stripe doesn't hammer retries; the return URL and
            # the next webhook retry both reconcile idempotently.
            return '', 200
    return '', 200


def register(app):
    app.register_blueprint(bp)
    import schedule_routes
    schedule_routes.register(app)
    import intake_routes
    intake_routes.register(app)
    import autoquote_routes
    autoquote_routes.register(app)
    import jobsheet_webhook_routes
    jobsheet_webhook_routes.register(app)
    import textitems_routes
    textitems_routes.register(app)
    import supplieremail_routes
    supplieremail_routes.register(app)

    @app.errorhandler(404)
    def _branded_404(e):
        return render_template('404.html', company=config.COMPANY), 404

    @app.context_processor
    def _deposit_flags():
        # lets accepted.html show the "Pay deposit" CTA only when configured AND
        # an up-front deposit is actually due (deposit_due_now(schedule) > 0)
        return {'deposits_enabled': deposits.enabled(),
                'deposit_due_now': deposits.deposit_due_now}
