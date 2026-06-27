"""SHS Quotes — a standalone, phone/tablet-friendly dashboard on top of the same
quotes system the ServiceM8 add-on uses. Installable to the iOS/Android home screen
(PWA). It authenticates via an unguessable path segment (config.DASH_KEY) rather than
a login, then reuses the existing builder / preview / create screens by minting the
same signed context token the add-on uses.

Purely additive: the customer pages, the add-on, and the auto-quote pipeline are
untouched.
"""
import time
import datetime
from urllib.parse import quote as urlquote

from flask import (Blueprint, render_template, request, redirect, abort, jsonify,
                   Response)

import db
import models
import config
import sm8_addon
import sm8_writeback

bp = Blueprint('dash', __name__)

# ── auth: a private path segment (no login). Lives in the installed URL. ──────────
def _gate(key):
    if not config.DASH_KEY or key != config.DASH_KEY:
        abort(404)


def _ctx_token(job_uuid):
    """Mint the same signed context token the ServiceM8 add-on uses, so the dashboard
    can open the existing builder / preview / create screens for a job."""
    staff = None
    try:
        staff = models.get_org_setting('rfq_signature_staff') or None
    except Exception:
        staff = None
    return sm8_addon.mint_token({'jobUUID': job_uuid, 'staffUUID': staff},
                                config.ADDON_SECRET)


def _when(dt):
    if not dt:
        return ''
    try:
        today = datetime.date.today()
        d = dt.date()
        if d == today:
            return dt.strftime('%H:%M')
        if d == today - datetime.timedelta(days=1):
            return 'Yesterday'
        fmt = '%-d %b' if d.year == today.year else '%-d %b %y'
        return dt.strftime(fmt)
    except Exception:
        return ''


# ── quotes overview ───────────────────────────────────────────────────────────────
def _quote_rows():
    with db.cursor() as cur:
        cur.execute("""SELECT id, number, quote_ref, customer_name, title, status,
                              valid_until, updated_at, sm8_job_uuid
                         FROM proposal
                        WHERE COALESCE(is_template, false) = false
                        ORDER BY updated_at DESC NULLS LAST, id DESC""")
        props = cur.fetchall()
    rows = []
    for p in props:
        p = dict(p)
        try:
            data = models.get_by_id(p['id'])
            totals = models.compute_totals(data['items'],
                                           overall_discount_pct=models.odp(data['proposal']))
            p['total'] = totals['total']
        except Exception:
            p['total'] = None
        p['when'] = _when(p.get('updated_at'))
        if p.get('valid_until'):
            try:
                p['valid_until'] = p['valid_until'].strftime('%-d %b')
            except Exception:
                pass
        rows.append(p)
    return rows


@bp.get('/app/<key>/')
def home(key):
    _gate(key)
    rows = _quote_rows()
    today = datetime.date.today()
    awaiting = [r for r in rows if r['status'] in ('sent', 'viewed')]
    accepted_30 = [r for r in rows if r['status'] == 'accepted'
                   and r.get('updated_at') and r['updated_at'].date() >= today - datetime.timedelta(days=30)]
    tiles = {
        'total_n': len(rows),
        'draft_n': sum(1 for r in rows if r['status'] == 'draft'),
        'await_n': len(awaiting),
        'acc_n': len(accepted_30),
        'await_value': sum((r['total'] or 0) for r in awaiting),
    }
    filt = (request.args.get('f') or 'all').lower()
    if filt == 'draft':
        shown = [r for r in rows if r['status'] == 'draft']
    elif filt == 'awaiting':
        shown = awaiting
    elif filt == 'accepted':
        shown = [r for r in rows if r['status'] == 'accepted']
    elif filt == 'declined':
        shown = [r for r in rows if r['status'] == 'declined']
    else:
        filt = 'all'
        shown = rows
    return render_template('app_quotes.html', key=key, company=config.COMPANY,
                           nav_active='quotes', filt=filt, tiles=tiles, quotes=shown)


@bp.get('/app/<key>/q/<int:pid>')
def open_quote(key, pid):
    """Open a quote in the existing builder (drafts) or preview/send (already sent)."""
    _gate(key)
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    job = data['proposal'].get('sm8_job_uuid')
    tok = _ctx_token(job)
    status = data['proposal'].get('status')
    page = 'preview' if status in ('sent', 'viewed', 'accepted', 'declined') else 'edit'
    return redirect(f'/sm8/addon/{page}/{pid}?s={urlquote(tok)}&app={urlquote(key)}')


# ── jobs → create a quote ─────────────────────────────────────────────────────────
_JOBS_TTL = 60
_jobs_cache = {'at': 0.0, 'data': None}


def _open_jobs():
    """Open ServiceM8 jobs (Quote + Work Order), customer names resolved, Quote first
    then newest. Cached 60s so searching/reloading stays snappy."""
    now = time.time()
    if _jobs_cache['data'] is not None and now - _jobs_cache['at'] < _JOBS_TTL:
        return _jobs_cache['data']
    api = sm8_writeback.client()
    try:
        jobs = (api.list_jobs(status='Quote', active_only=True) or []) \
            + (api.list_jobs(status='Work Order', active_only=True) or [])
    except Exception:
        return _jobs_cache['data'] or []
    names = {}
    try:
        for c in (api.list_companies(active_only=True) or []):
            names[c.get('uuid')] = c.get('name')
    except Exception:
        pass
    out = []
    for j in jobs:
        addr = [a.strip() for a in (j.get('job_address') or '').splitlines() if a.strip()]
        out.append({
            'uuid': j.get('uuid'),
            'number': j.get('generated_job_id'),
            'customer': names.get(j.get('company_uuid')) or (addr[0] if addr else 'Customer'),
            'address': ', '.join(addr),
            'desc': (j.get('job_description') or '').strip(),
            'status': j.get('status'),
            'edit_date': j.get('edit_date') or '',
        })
    out.sort(key=lambda r: r['edit_date'], reverse=True)            # newest first
    out.sort(key=lambda r: 0 if r['status'] == 'Quote' else 1)     # Quote group first (stable)
    _jobs_cache.update(at=now, data=out)
    return out


def _job_quote_map():
    """{sm8_job_uuid: latest proposal id} so jobs that already have a quote link to it."""
    m = {}
    with db.cursor() as cur:
        cur.execute("""SELECT sm8_job_uuid, id FROM proposal
                        WHERE COALESCE(is_template, false) = false AND sm8_job_uuid IS NOT NULL
                        ORDER BY updated_at DESC NULLS LAST, id DESC""")
        for r in cur.fetchall():
            m.setdefault(r['sm8_job_uuid'], r['id'])
    return m


@bp.get('/app/<key>/jobs')
def jobs(key):
    _gate(key)
    js = _open_jobs()
    qm = _job_quote_map()
    n_quote = sum(1 for j in js if j['status'] == 'Quote')
    return render_template('app_jobs.html', key=key, company=config.COMPANY,
                           nav_active='jobs', jobs=js, quoted=qm, n_quote=n_quote)


@bp.get('/app/<key>/job/<job_uuid>/new')
def job_new(key, job_uuid):
    """Open the create/list screen for a ServiceM8 job (reuses the add-on home)."""
    _gate(key)
    tok = _ctx_token(job_uuid)
    return redirect(f'/sm8/addon?s={urlquote(tok)}')


# ── PWA: manifest + service worker (both behind the private key) ──────────────────
@bp.get('/app/<key>/manifest.webmanifest')
def manifest(key):
    _gate(key)
    base = f'/app/{key}/'
    return jsonify({
        'name': 'SHS Quotes', 'short_name': 'SHS Quotes',
        'start_url': base, 'scope': '/', 'display': 'standalone',
        'background_color': '#f4f5f7', 'theme_color': '#1a7f37',
        'icons': [
            {'src': '/static/app/icon-192.png', 'sizes': '192x192', 'type': 'image/png'},
            {'src': '/static/app/icon-512.png', 'sizes': '512x512', 'type': 'image/png',
             'purpose': 'any maskable'},
        ],
    })


@bp.get('/app/<key>/sw.js')
def sw(key):
    _gate(key)
    js = ("self.addEventListener('install',e=>self.skipWaiting());"
          "self.addEventListener('activate',e=>self.clients.claim());"
          "self.addEventListener('fetch',function(e){});")
    return Response(js, mimetype='application/javascript')
