"""Stripe deposit collection for accepted proposals — "ServiceM8-Pay-spirit".

WHY THIS EXISTS
---------------
ServiceM8's own deposit feature (ServiceM8 Pay → Deposits) only fires when the
customer accepts ServiceM8's *native* online quote. Our add-on replaces that page
with our own (`/p/<token>`), so the native prompt never runs. ServiceM8 also gives
NO public API to set a per-job deposit or mint a partial SM8-Pay link (the job's
`payment_*`/`deposit_*` fields are documented "Not used. Refer to JobPayment
endpoint"). What IS fully API-supported is writing a `jobpayment` record onto the
*main* job.

So we collect the deposit with Stripe Checkout (use the SAME Stripe account that
powers ServiceM8 Pay, so funds land in one balance / one payout stream) and then
record a `jobpayment` on the main ServiceM8 job. ServiceM8 syncs that to Xero. The
result Ali wanted: ONE job number (no `1234A` sub-job), the deposit recorded and
reconciled in ServiceM8, then approved through to Xero.

SAFETY
------
Everything here is inert until PROPOSALS_STRIPE_SECRET_KEY is set in
/etc/shs-proposals.env. `enabled()` is False without it, the customer never sees a
pay button, and the existing bank-transfer note on the quote is unchanged. Deploying
this code changes nothing live until you add the key.

No third-party SDK: the Stripe REST API is plain form-encoded, and webhook
signatures are HMAC-SHA256 — both done with the stdlib, mirroring sm8_oauth.py /
sm8_addon.py.
"""
import hashlib
import hmac
import json
import os
import re
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP

import config
import db

STRIPE_API = 'https://api.stripe.com/v1'
# Pin a Stripe API version so behaviour can't drift under us.
STRIPE_VERSION = '2024-06-20'
# Reject webhook events whose timestamp is older than this (replay guard).
WEBHOOK_TOLERANCE = 300


# ---------------------------------------------------------------------------
# Config (read straight from the environment so we don't have to edit config.py
# while another session may be editing shared files).
# ---------------------------------------------------------------------------
def secret_key():
    return os.environ.get('PROPOSALS_STRIPE_SECRET_KEY', '').strip()


def webhook_secret():
    return os.environ.get('PROPOSALS_STRIPE_WEBHOOK_SECRET', '').strip()


def enabled():
    """Online deposits are live only once a Stripe secret key is configured."""
    return bool(secret_key())


def is_test_mode():
    return secret_key().startswith('sk_test_')


# ---------------------------------------------------------------------------
# Deposit amount: what's payable *at acceptance*, derived from the quote's own
# payment schedule. A stage counts as "due now" when its name/description marks
# it as a deposit / due on acceptance — so a "Full payment on completion" quote
# correctly has nothing payable up front (returns 0).
# ---------------------------------------------------------------------------
_DUE_NOW = re.compile(r'deposit|accept|upfront|on order|to proceed|to secure|booking',
                      re.IGNORECASE)


def deposit_due_now(schedule):
    """Decimal £ payable at acceptance (0 if the schedule has no up-front stage)."""
    total = Decimal('0')
    for r in (schedule or {}).get('rows', []):
        if r.get('is_grant'):
            continue
        text = f"{r.get('name', '')} {r.get('description', '')}"
        if _DUE_NOW.search(text):
            total += Decimal(str(r.get('amount') or 0))
    return total


def to_pence(amount):
    return int((Decimal(str(amount)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


# ---------------------------------------------------------------------------
# Stripe REST (form-encoded). Nested params use Stripe's bracket notation.
# ---------------------------------------------------------------------------
def _flatten(params, parent=None):
    out = []
    for k, v in params.items():
        key = f'{parent}[{k}]' if parent else str(k)
        if v is None:
            continue
        if isinstance(v, dict):
            out += _flatten(v, key)
        elif isinstance(v, (list, tuple)):
            for i, el in enumerate(v):
                ik = f'{key}[{i}]'
                if isinstance(el, dict):
                    out += _flatten(el, ik)
                else:
                    out.append((ik, el))
        elif isinstance(v, bool):
            out.append((key, 'true' if v else 'false'))
        else:
            out.append((key, v))
    return out


def _request(method, path, params=None):
    key = secret_key()
    if not key:
        raise RuntimeError('Stripe not configured (PROPOSALS_STRIPE_SECRET_KEY unset)')
    data = urllib.parse.urlencode(_flatten(params)).encode() if params is not None else None
    req = urllib.request.Request(
        STRIPE_API + path, data=data, method=method,
        headers={
            'Authorization': f'Bearer {key}',
            'Content-Type': 'application/x-www-form-urlencoded',
            'Stripe-Version': STRIPE_VERSION,
        })
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors='replace')
        raise RuntimeError(f'Stripe {method} {path} -> {e.code}: {body[:400]}')


def create_checkout_session(prop, ver, amount_pence, email, token):
    """Create a Stripe-hosted Checkout Session for the deposit; returns the
    session dict (id + url to redirect the customer to)."""
    company = config.COMPANY['name']
    params = {
        'mode': 'payment',
        'success_url': f'{config.BASE_URL}/p/{token}/deposit/return'
                       '?session_id={CHECKOUT_SESSION_ID}',
        'cancel_url': f'{config.BASE_URL}/p/{token}/deposit/cancel',
        'client_reference_id': str(prop['id']),
        'customer_email': (email or None),
        'line_items': [{
            'quantity': 1,
            'price_data': {
                'currency': 'gbp',
                'unit_amount': amount_pence,
                'product_data': {
                    'name': f'Deposit — Quote #{prop["number"]} · {company}',
                },
            },
        }],
        'payment_intent_data': {
            'description': f'Deposit Quote #{prop["number"]} '
                           f'{prop.get("customer_name") or ""}'.strip(),
            'metadata': {
                'proposal_id': str(prop['id']),
                'quote_number': str(prop['number']),
                'sm8_job_uuid': prop['sm8_job_uuid'],
            },
        },
        'metadata': {
            'proposal_id': str(prop['id']),
            'version_id': str(ver['id']),
            'job_uuid': prop['sm8_job_uuid'],
            'token': token,
            'quote_number': str(prop['number']),
        },
    }
    return _request('POST', '/checkout/sessions', params)


def get_checkout_session(session_id):
    return _request('GET', f'/checkout/sessions/{urllib.parse.quote(session_id)}')


def verify_webhook(payload_bytes, sig_header):
    """Verify a Stripe webhook signature (HMAC-SHA256 over `t.payload`).
    Returns the decoded event dict, or None if the signature/timestamp is bad."""
    secret = webhook_secret()
    if not secret or not sig_header:
        return None
    parts = {}
    for kv in sig_header.split(','):
        if '=' in kv:
            k, v = kv.split('=', 1)
            parts.setdefault(k.strip(), v.strip())
    t, v1 = parts.get('t'), parts.get('v1')
    if not t or not v1:
        return None
    signed = t.encode() + b'.' + payload_bytes
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, v1):
        return None
    if WEBHOOK_TOLERANCE:
        try:
            if abs(time.time() - int(t)) > WEBHOOK_TOLERANCE:
                return None
        except (TypeError, ValueError):
            return None
    try:
        return json.loads(payload_bytes.decode())
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Persistence — deposit_payment table (idempotency + reconciliation record).
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE IF NOT EXISTS deposit_payment (
    id                    BIGSERIAL PRIMARY KEY,
    proposal_id           BIGINT NOT NULL REFERENCES proposal(id) ON DELETE CASCADE,
    version_id            BIGINT,
    stripe_session_id     TEXT UNIQUE NOT NULL,
    stripe_payment_intent TEXT,
    amount_pence          INTEGER NOT NULL,
    currency              TEXT NOT NULL DEFAULT 'gbp',
    status                TEXT NOT NULL DEFAULT 'created',  -- created/paid/recorded
    sm8_jobpayment_uuid   TEXT,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    paid_at               TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_deposit_proposal ON deposit_payment(proposal_id);
"""

_schema_ready = False


def ensure_schema():
    """Create the deposit_payment table on first use (idempotent)."""
    global _schema_ready
    if _schema_ready:
        return
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(_SCHEMA)
    _schema_ready = True


def create_deposit(proposal_id, version_id, session_id, amount_pence):
    ensure_schema()
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            """INSERT INTO deposit_payment
                   (proposal_id, version_id, stripe_session_id, amount_pence)
               VALUES (%s,%s,%s,%s)
               ON CONFLICT (stripe_session_id) DO NOTHING""",
            (proposal_id, version_id, session_id, amount_pence))


def get_deposit_by_session(session_id):
    ensure_schema()
    with db.cursor() as cur:
        cur.execute("SELECT * FROM deposit_payment WHERE stripe_session_id=%s",
                    (session_id,))
        return cur.fetchone()


def latest_for_proposal(proposal_id):
    ensure_schema()
    with db.cursor() as cur:
        cur.execute("""SELECT * FROM deposit_payment WHERE proposal_id=%s
                       ORDER BY id DESC LIMIT 1""", (proposal_id,))
        return cur.fetchone()


def _mark(session_id, status, payment_intent=None, jobpayment_uuid=None, paid=False):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            """UPDATE deposit_payment
                  SET status=%s,
                      stripe_payment_intent=COALESCE(%s, stripe_payment_intent),
                      sm8_jobpayment_uuid=COALESCE(%s, sm8_jobpayment_uuid),
                      paid_at=CASE WHEN %s THEN COALESCE(paid_at, now()) ELSE paid_at END
                WHERE stripe_session_id=%s""",
            (status, payment_intent, jobpayment_uuid, paid, session_id))


# ---------------------------------------------------------------------------
# ServiceM8 write-back: record the paid deposit as a jobpayment on the MAIN job.
# ---------------------------------------------------------------------------
def record_job_payment(api, job_uuid, amount, method='Stripe', note=None):
    """POST a jobpayment onto the job. Returns the new payment UUID or None.
    This is what keeps everything on ONE job (no letter-suffix sub-job)."""
    fields = {
        'job_uuid': job_uuid,
        'amount': round(float(amount), 2),
        'method': method,
        'active': 1,
        'timestamp': datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S'),
    }
    if note:
        fields['note'] = note[:255]
    return api._post_get_uuid('jobpayment.json', fields)


def record_payment_if_needed(session):
    """Idempotently record a paid Checkout Session as a ServiceM8 jobpayment.
    Safe to call from both the webhook and the browser return URL — it writes
    the SM8 jobpayment exactly once. Returns 'recorded' | 'already' | 'unpaid'.
    """
    import models  # lazy — avoid import cycles
    sid = session.get('id')
    if not sid:
        return 'unpaid'
    dep = get_deposit_by_session(sid)
    if dep and dep['status'] == 'recorded':
        return 'already'
    if session.get('payment_status') != 'paid':
        return 'unpaid'

    md = session.get('metadata') or {}
    job_uuid = md.get('job_uuid')
    pid = int(md['proposal_id']) if md.get('proposal_id') else (dep and dep['proposal_id'])
    vid = int(md['version_id']) if md.get('version_id') else (dep and dep['version_id'])
    qnum = md.get('quote_number') or '?'
    amount = (session.get('amount_total') or 0) / 100.0
    pi = session.get('payment_intent')
    if isinstance(pi, dict):
        pi = pi.get('id')

    _mark(sid, 'paid', payment_intent=pi, paid=True)

    jobpayment_uuid = None
    if job_uuid:
        import sm8_writeback
        try:
            api = sm8_writeback.client()
            note = f'Deposit · Quote #{qnum} · Stripe {pi or ""} · paid online'
            jobpayment_uuid = record_job_payment(api, job_uuid, amount, note=note)
            ts = datetime.now(timezone.utc).strftime('%d %b %Y %H:%M UTC')
            sm8_writeback.job_note(
                api, job_uuid,
                f'💳 DEPOSIT RECEIVED — Quote #{qnum}\n'
                f'Amount:    £{amount:.2f} (paid online by card)\n'
                f'Processor: Stripe{" [TEST]" if is_test_mode() else ""} '
                f'{pi or ""}\n'
                f'Recorded:  jobpayment on this job (no sub-job) · {ts}\n'
                f'This deposit will sync to Xero as a prepayment; the final '
                f'invoice will show the remaining balance.')
        except Exception as e:
            if pid:
                models.record_event(pid, vid, 'deposit_writeback_error',
                                    detail=str(e)[:300])

    _mark(sid, 'recorded', payment_intent=pi, jobpayment_uuid=jobpayment_uuid)
    if pid:
        models.record_event(
            pid, vid, 'deposit_paid',
            detail=f'£{amount:.2f} · Stripe {pi or "?"} · '
                   f'jobpayment={jobpayment_uuid or "WRITE FAILED"}')
        email_receipt(pid, md.get('token'), f"/p/{md.get('token')}/receipt/deposit",
                      amount, 'deposit')
        try:
            import schedule_pay
            import sm8_writeback
            rb = schedule_pay.receipt_pdf(pid, 'deposit', md.get('token'))
            if rb and job_uuid:
                sm8_writeback.upload_pdf(sm8_writeback.client(), job_uuid, rb,
                                         f'SHS-Receipt-{qnum}-Deposit.pdf')
        except Exception:
            pass
    return 'recorded'


def email_receipt(proposal_id, token, receipt_url, amount, label):
    """Best-effort: email the customer a branded receipt (HTML) with links to the
    receipt PDF and the payment tracker. Sent via ServiceM8 so it lands in the
    job's email trail."""
    if not token:
        return
    try:
        import models
        import sm8_writeback
        prop = models.get_by_id(proposal_id)['proposal']
        if not prop.get('customer_email'):
            return
        co = config.COMPANY
        rlink = f'{config.BASE_URL}{receipt_url}'
        plink = f'{config.BASE_URL}/p/{token}/payments'
        name = prop.get('customer_name') or 'there'
        num = prop['number']
        amt = f'{amount:.2f}'
        btn = ('display:inline-block;text-decoration:none;color:#fff;font-weight:700;'
               'padding:12px 22px;border-radius:8px;margin:5px')
        html = f"""\
<div style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Arial,sans-serif;max-width:540px;margin:0 auto;color:#1f2937">
  <div style="text-align:center;padding:18px 0 10px"><img src="{config.BASE_URL}/static/logo.png" alt="{co['name']}" style="height:44px;max-width:78%"></div>
  <div style="background:#1a7f37;color:#fff;padding:18px 24px;border-radius:12px 12px 0 0;font-size:19px;font-weight:800">Payment received</div>
  <div style="border:1px solid #e5e7eb;border-top:0;border-radius:0 0 12px 12px;padding:24px">
    <p style="font-size:15px;margin:0 0 12px">Hi {name},</p>
    <p style="font-size:15px;margin:0 0 6px">Thank you \u2014 we&rsquo;ve received your {label} of
       <b>\u00a3{amt}</b> for quote <b>#{num}</b>.</p>
    <div style="text-align:center;margin:24px 0 14px">
      <a href="{rlink}" style="{btn}background:#0e5a8a">\u2193 Download receipt</a>
      <a href="{plink}" style="{btn}background:#1a7f37">View your payments</a>
    </div>
    <p style="color:#6b7280;font-size:13px;margin:14px 0 0">Your full VAT invoice is issued on
       completion of the works and shows every payment netted off.</p>
    <p style="color:#6b7280;font-size:12.5px;border-top:1px solid #e5e7eb;margin-top:18px;padding-top:14px">
       {co['name']} &middot; {co['web']} &middot; {co['phone']}</p>
  </div>
</div>"""
        text = (f"Hi {name},\n\nThank you \u2014 we've received your {label} of "
                f"\u00a3{amt} for quote #{num}.\n\n"
                f"Download your receipt:\n{rlink}\n\nView your payments:\n{plink}\n\n"
                f"Your full VAT invoice is issued on completion.\n\n"
                f"{co['name']} \u00b7 {co['phone']}")
        api = sm8_writeback.client()
        api.send_email(to=prop['customer_email'],
                       subject=f"Payment received \u2014 Quote #{num}",
                       html_body=html, text_body=text,
                       reply_to=co['from_email'], related_job_uuid=prop['sm8_job_uuid'])
    except Exception:
        pass
