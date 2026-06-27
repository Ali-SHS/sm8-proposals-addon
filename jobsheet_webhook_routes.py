"""jobsheet_webhook_routes.py — SM8 Job Sheet submission → auto-quote (trigger).

Event-driven, not polled. A ServiceM8 object webhook on `formresponse` calls
this endpoint when an engineer submits/edits a form. If it's the Job Sheet form
we fire the repair/parts auto-quote for THAT one job — never a sweep over every
job. All the gating (master switch, template routing, trigger flags, idempotency,
automation level) lives in repair_quote.process_job; this receiver only finds the
job and kicks it off (as a detached subprocess so SM8's webhook returns at once).

Auth: a shared secret in the URL (?token=) compared in constant time against
PROPOSALS_INTAKE_TOKEN. Every payload is captured to a jsonl so the exact SM8
shape can be confirmed and the extraction tightened.

Route (top-level, no SM8 signed-context guard):
  POST /sm8/jobsheet-webhook       — SM8 calls this; fires the auto-quote
  GET  /sm8/jobsheet-webhook/ping  — liveness (token-protected)
"""
import hmac
import json
import os
import subprocess
from datetime import datetime, timezone

from flask import Blueprint, request, jsonify, abort

import config

JOB_SHEET_FORM_UUID = '112c4146-a09e-4f1f-84ba-223f1428425b'
CAPTURE = '/var/log/shs-agents/jobsheet-webhook.jsonl'
AQ_SCRIPT = '/opt/shs/proposals/autoquote/repair_quote.py'
PYBIN = '/opt/shs/proposals/venv/bin/python3'
RUN_LOG = '/var/log/shs-agents/jobsheet-webhook.out'

bp = Blueprint('jobsheet_webhook', __name__)


def _token():
    return os.environ.get('PROPOSALS_INTAKE_TOKEN', '')


def _authorised(req):
    tok = _token()
    if not tok:
        return False
    supplied = req.args.get('token') or req.headers.get('X-Intake-Token') or ''
    return hmac.compare_digest(str(supplied), tok)


def _capture(payload):
    try:
        os.makedirs(os.path.dirname(CAPTURE), exist_ok=True)
        with open(CAPTURE, 'a') as f:
            f.write(json.dumps({'ts': datetime.now(timezone.utc).isoformat(),
                                'payload': payload})[:200000] + '\n')
    except Exception:
        pass


def _resolve_job_uuids(payload):
    """Find the job uuid(s) a Job Sheet submission relates to.

    SM8's real object-webhook envelope is {object, entry:[{uuid, changed_fields,
    time}], resource_url}. A FormResponse entry carries only its own uuid, so we
    fetch the record to read its form_uuid + regarding (job) uuid. Also handles a
    job uuid / form_uuid carried inline (the simulated/older shapes)."""
    out, fr_uuids = set(), set()
    envelopes = payload if isinstance(payload, list) else [payload]
    for env in envelopes:
        if not isinstance(env, dict):
            continue
        obj = (env.get('object') or '').lower()
        entries = env.get('entry')
        if not isinstance(entries, list):
            entries = [env.get('entry') or env.get('data') or env]
        for rec in entries:
            if not isinstance(rec, dict):
                continue
            robj = (rec.get('object') or obj or '').lower()
            form = rec.get('form_uuid') or rec.get('form')
            ju = rec.get('regarding_object_uuid') or rec.get('job_uuid')
            if ju and (not form or form == JOB_SHEET_FORM_UUID):
                out.add(ju)
            elif robj == 'job' and rec.get('uuid'):
                out.add(rec['uuid'])
            elif rec.get('uuid') and (robj in ('formresponse', 'form_response')
                                      or form or rec.get('field_data') is not None
                                      or rec.get('changed_fields') is not None):
                fr_uuids.add(rec['uuid'])
    if fr_uuids:
        try:
            import sys
            sys.path.insert(0, config.SM8_LIB)
            from sm8_api import SM8API
            api = SM8API()
            for fr_uuid in fr_uuids:
                fr = api._get(f'formresponse/{fr_uuid}.json') or {}
                if (fr.get('form_uuid') == JOB_SHEET_FORM_UUID) and fr.get('regarding_object_uuid'):
                    out.add(fr['regarding_object_uuid'])
        except Exception:
            pass
    return list(out)


def _fire(job_uuid):
    """Run the auto-quote for one job, detached so the webhook returns instantly."""
    env = dict(os.environ)
    env.setdefault('SSL_CERT_FILE', '/etc/ssl/certs/ca-certificates.crt')
    try:
        out = open(RUN_LOG, 'a')
    except Exception:
        out = subprocess.DEVNULL
    subprocess.Popen([PYBIN, AQ_SCRIPT, '--job', job_uuid, '--apply'],
                     cwd='/opt/shs/proposals', env=env,
                     stdout=out, stderr=subprocess.STDOUT, start_new_session=True)


@bp.post('/sm8/jobsheet-webhook')
def jobsheet_webhook():
    if not _token():
        abort(503)  # refuse to run unprotected
    if not _authorised(request):
        abort(401)
    payload = request.get_json(force=True, silent=True)
    if payload is None and request.form:
        payload = {k: v for k, v in request.form.items()}
    _capture(payload)
    fired = []
    for ju in _resolve_job_uuids(payload or {}):
        try:
            _fire(ju)
            fired.append(ju)
        except Exception:
            pass
    return jsonify(ok=True, fired=fired), 200


@bp.get('/sm8/jobsheet-webhook/ping')
def jobsheet_ping():
    if not _authorised(request):
        abort(401)
    return jsonify(ok=True, service='jobsheet-webhook'), 200


def register(app):
    app.register_blueprint(bp)
