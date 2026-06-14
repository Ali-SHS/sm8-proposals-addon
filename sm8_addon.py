"""ServiceM8 add-on glue.

How ServiceM8 actually invokes a self-hosted ("web service") add-on: when a staff
member clicks our button on a job card, ServiceM8 POSTs to our callback URL with the
request body being an HS256 JWT signed with the add-on's App Secret. Its payload is
the add-on event — {eventName, auth:{accountUUID, staffUUID, accessToken...},
eventArgs:{jobUUID}}. We must reply with JSON {"eventResponse": "<full html page>"}
which ServiceM8 renders in an iframe.

Because every page after that first one is served plain from our domain (forms and
links inside the iframe), we mint our own short-lived JWT (`s`, signed with the same
secret) carrying the job/staff/account, and thread it through each form. This module
verifies both kinds of token and resolves a request to a trusted context.

Until the add-on is registered (so we have ADDON_SECRET), or when ADDON_DEV=1,
we run in a local test mode that accepts ?job=<number> / ?job_uuid=<uuid> so the
flow can be exercised before go-live.
"""
import base64
import hashlib
import hmac
import json
import time

import config

# Lifetime of the session tokens we mint for in-iframe navigation. Long enough to
# build a quote over a cuppa, short enough that a leaked URL goes stale same-day.
SESSION_TTL = 12 * 3600


def _b64url_decode(s):
    s += '=' * (-len(s) % 4)
    return base64.urlsafe_b64decode(s.encode())


def _b64url_encode(b):
    return base64.urlsafe_b64encode(b).decode().rstrip('=')


def verify_token(token, secret):
    """Return the decoded JWT payload if the HS256 signature checks out (and any
    exp claim is still in the future), else None."""
    if not token or not secret:
        return None
    try:
        header_b64, payload_b64, sig_b64 = token.split('.')
    except ValueError:
        return None
    signing_input = f'{header_b64}.{payload_b64}'.encode()
    expected = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    try:
        given = _b64url_decode(sig_b64)
    except Exception:
        return None
    if not hmac.compare_digest(given, expected):
        return None
    try:
        payload = json.loads(_b64url_decode(payload_b64))
    except Exception:
        return None
    exp = payload.get('exp') if isinstance(payload, dict) else None
    if exp is not None:
        try:
            if time.time() > float(exp):
                return None
        except (TypeError, ValueError):
            return None
    return payload


def mint_token(claims, secret, ttl=SESSION_TTL):
    """Create an HS256 JWT carrying `claims` (plus iat/exp), signed with `secret`."""
    now = int(time.time())
    payload = dict(claims, iat=now, exp=now + ttl)
    header_b64 = _b64url_encode(json.dumps({'alg': 'HS256', 'typ': 'JWT'}).encode())
    payload_b64 = _b64url_encode(json.dumps(payload).encode())
    signing_input = f'{header_b64}.{payload_b64}'.encode()
    sig = hmac.new(secret.encode(), signing_input, hashlib.sha256).digest()
    return f'{header_b64}.{payload_b64}.{_b64url_encode(sig)}'


def event_from_request(req):
    """If this request is ServiceM8 invoking the callback (POST, body = signed JWT),
    return the decoded event payload; otherwise None."""
    if req.method != 'POST' or not config.ADDON_SECRET:
        return None
    body = req.get_data(as_text=True).strip()
    if body.count('.') != 2 or '=' in body.split('.')[0]:
        return None
    return verify_token(body, config.ADDON_SECRET)


def _job_uuid_from_payload(payload):
    """ServiceM8 puts the job UUID in different places depending on the action;
    check the common ones, including a JSON-encoded eventArgs blob."""
    if not payload:
        return None
    for k in ('jobUUID', 'job_uuid', 'regardingObjectUUID', 'objectUUID'):
        if payload.get(k):
            return payload[k]
    args = payload.get('eventArgs')
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            args = None
    if isinstance(args, dict):
        for k in ('jobUUID', 'job_uuid', 'uuid', 'regardingObjectUUID'):
            if args.get(k):
                return args[k]
    return None


def context_from_request(req):
    """Resolve the add-on request to a {job_uuid, staff_uuid, account_uuid, dev}
    context, or None if it can't be trusted.

    Production: verify the `s` JWT with ADDON_SECRET.
    Test mode (ADDON_DEV=1): accept ?job / ?job_uuid.
    """
    token = req.values.get('s')
    payload = verify_token(token, config.ADDON_SECRET) if config.ADDON_SECRET else None
    if payload:
        return {
            'job_uuid': _job_uuid_from_payload(payload),
            'staff_uuid': payload.get('staffUUID'),
            'account_uuid': payload.get('accountUUID'),
            'dev': False,
        }
    # test mode — must be explicitly enabled (don't leave an open endpoint)
    if config.ADDON_DEV:
        job_uuid = req.values.get('job_uuid')
        job_number = req.values.get('job')
        return {'job_uuid': job_uuid, 'job_number': job_number,
                'staff_uuid': None, 'account_uuid': None, 'dev': True}
    return None
