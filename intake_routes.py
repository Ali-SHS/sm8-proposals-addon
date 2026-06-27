"""Inbound intake webhooks (Spruce heat-loss report -> auto-quote).

Self-contained Blueprint so the only shared edit is one register() call,
chained from deposit_routes.register() (the wiring aggregator), exactly like
schedule_routes. Mirrors the deposit/schedule Blueprint pattern.

PHASE 1 (now): **capture only.** A Zap (Spruce trigger -> "Webhooks by Zapier"
POST) sends Spruce's payload here; we store it verbatim so we can see exactly
what fields Spruce provides, then design the field-mapping -> draft proposal
against real data. Nothing customer-facing happens yet; no proposal is built.

Auth: a shared secret in the `X-Intake-Token` header (or `?token=`), compared
in constant time against PROPOSALS_INTAKE_TOKEN. If the secret isn't set the
endpoint refuses (503) so it can never run unprotected.

Routes (top-level, NOT under /sm8/addon -> no SM8 signed-context guard):
  POST /intake/spruce          -> capture a payload, returns {ok, id}
  GET  /intake/spruce/recent   -> last 10 captures (token-protected) for inspection
  GET  /intake/ping            -> liveness (token-protected)
"""
import hmac
import json
import os

from flask import Blueprint, request, jsonify, abort

import db

bp = Blueprint('intake', __name__)

MAX_BYTES = 512 * 1024  # don't store more than 512 KB of body


def _token():
    # read at call time so a service restart picks up a freshly-set secret
    return os.environ.get('PROPOSALS_INTAKE_TOKEN', '')


DDL = """
CREATE TABLE IF NOT EXISTS spruce_intake (
    id               BIGSERIAL PRIMARY KEY,
    received_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    source           TEXT,
    remote_addr      TEXT,
    headers          JSONB,
    payload          JSONB,
    raw_body         TEXT,
    matched_job_uuid TEXT,
    status           TEXT NOT NULL DEFAULT 'captured'
);
"""


def _ensure_table():
    try:
        with db.get_conn() as c, c.cursor() as cur:
            cur.execute(DDL)
    except Exception as e:  # pragma: no cover - logged, never fatal at import
        print(f'! spruce_intake table ensure failed: {e}')


def _authorised(req):
    tok = _token()
    if not tok:
        return False
    supplied = req.headers.get('X-Intake-Token') or req.args.get('token') or ''
    return hmac.compare_digest(str(supplied), tok)


@bp.post('/intake/spruce')
def intake_spruce():
    if not _token():
        abort(503)  # refuse to run unprotected
    if not _authorised(request):
        abort(401)
    payload = request.get_json(force=True, silent=True)
    raw = request.get_data(cache=True)[:MAX_BYTES]
    if payload is None and request.form:
        payload = {k: v for k, v in request.form.items()}
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in ('x-intake-token', 'authorization', 'cookie')}
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            "INSERT INTO spruce_intake (source, remote_addr, headers, payload, raw_body) "
            "VALUES (%s,%s,%s,%s,%s) RETURNING id",
            ('zapier',
             request.headers.get('X-Forwarded-For') or request.remote_addr,
             json.dumps(headers),
             json.dumps(payload) if payload is not None else None,
             raw.decode('utf-8', 'replace')))
        rid = cur.fetchone()[0]
    return jsonify(ok=True, id=rid), 200


@bp.get('/intake/spruce/recent')
def intake_recent():
    if not _authorised(request):
        abort(401)
    with db.cursor() as cur:
        cur.execute("SELECT id, received_at, payload, raw_body, status "
                    "FROM spruce_intake ORDER BY id DESC LIMIT 10")
        rows = []
        for r in cur.fetchall():
            r = dict(r)
            if r.get('received_at') is not None:
                r['received_at'] = r['received_at'].isoformat()
            rows.append(r)
    return jsonify(count=len(rows), items=rows), 200


@bp.get('/intake/ping')
def intake_ping():
    if not _authorised(request):
        abort(401)
    return jsonify(ok=True, service='intake'), 200


def register(app):
    _ensure_table()
    app.register_blueprint(bp)
