"""Unit tests for the Stripe deposit module (no network / no DB)."""
import hashlib
import hmac
import os
import sys
import time
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import deposits  # noqa: E402


# ---- deposit_due_now: which schedule stages are payable up front -----------
def _sched(*rows):
    return {'rows': list(rows)}


def test_deposit_due_default_50pct():
    s = _sched(
        {'name': 'Deposit', 'description': 'Due on acceptance', 'amount': Decimal('600'),
         'is_grant': False},
        {'name': 'Balance', 'description': 'Due on completion', 'amount': Decimal('600'),
         'is_grant': False})
    assert deposits.deposit_due_now(s) == Decimal('600')


def test_no_deposit_for_full_payment_on_completion():
    s = _sched({'name': 'Full payment', 'description': 'Due on completion',
                'amount': Decimal('400'), 'is_grant': False})
    assert deposits.deposit_due_now(s) == Decimal('0')


def test_initial_deposit_template_wording():
    s = _sched(
        {'name': 'Initial Deposit', 'description': 'Due upon acceptance of proposal',
         'amount': Decimal('250'), 'is_grant': False},
        {'name': 'Final Balance', 'description': 'On completion', 'amount': Decimal('750'),
         'is_grant': False})
    assert deposits.deposit_due_now(s) == Decimal('250')


def test_grant_stage_excluded():
    s = _sched(
        {'name': 'Deposit', 'description': 'Due on acceptance', 'amount': Decimal('500'),
         'is_grant': False},
        {'name': 'BUS grant deposit', 'description': 'Paid on acceptance by grant body',
         'amount': Decimal('7500'), 'is_grant': True})
    assert deposits.deposit_due_now(s) == Decimal('500')


def test_to_pence_rounds():
    assert deposits.to_pence(Decimal('600.00')) == 60000
    assert deposits.to_pence(Decimal('12.345')) == 1235   # round-half-even/up
    assert deposits.to_pence('0.01') == 1


# ---- Stripe form flattening (nested bracket notation) ----------------------
def test_flatten_nested_line_items():
    params = {'mode': 'payment',
              'line_items': [{'quantity': 1,
                              'price_data': {'currency': 'gbp', 'unit_amount': 60000}}]}
    flat = dict(deposits._flatten(params))
    assert flat['mode'] == 'payment'
    assert flat['line_items[0][quantity]'] == 1
    assert flat['line_items[0][price_data][currency]'] == 'gbp'
    assert flat['line_items[0][price_data][unit_amount]'] == 60000


def test_flatten_drops_none():
    assert dict(deposits._flatten({'a': None, 'b': 2})) == {'b': 2}


# ---- webhook signature verification ----------------------------------------
def _sign(payload: bytes, secret: str, t=None):
    t = t or int(time.time())
    mac = hmac.new(secret.encode(), f'{t}.'.encode() + payload, hashlib.sha256).hexdigest()
    return f't={t},v1={mac}'


def test_verify_webhook_good(monkeypatch):
    secret = 'whsec_test_123'
    monkeypatch.setenv('PROPOSALS_STRIPE_WEBHOOK_SECRET', secret)
    payload = b'{"type":"checkout.session.completed","id":"evt_1"}'
    ev = deposits.verify_webhook(payload, _sign(payload, secret))
    assert ev and ev['type'] == 'checkout.session.completed'


def test_verify_webhook_bad_signature(monkeypatch):
    monkeypatch.setenv('PROPOSALS_STRIPE_WEBHOOK_SECRET', 'whsec_real')
    payload = b'{"x":1}'
    assert deposits.verify_webhook(payload, _sign(payload, 'whsec_wrong')) is None


def test_verify_webhook_stale_timestamp(monkeypatch):
    secret = 'whsec_test_123'
    monkeypatch.setenv('PROPOSALS_STRIPE_WEBHOOK_SECRET', secret)
    payload = b'{"x":1}'
    stale = int(time.time()) - 10_000
    assert deposits.verify_webhook(payload, _sign(payload, secret, t=stale)) is None


def test_verify_webhook_no_secret(monkeypatch):
    monkeypatch.delenv('PROPOSALS_STRIPE_WEBHOOK_SECRET', raising=False)
    payload = b'{"x":1}'
    assert deposits.verify_webhook(payload, 't=1,v1=abc') is None


def test_enabled_reflects_secret(monkeypatch):
    monkeypatch.delenv('PROPOSALS_STRIPE_SECRET_KEY', raising=False)
    assert deposits.enabled() is False
    monkeypatch.setenv('PROPOSALS_STRIPE_SECRET_KEY', 'sk_test_abc')
    assert deposits.enabled() is True
    assert deposits.is_test_mode() is True
