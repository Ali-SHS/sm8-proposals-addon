"""SHS Proposals — Flask app (customer-facing page + accept + PDF)."""
import os
from pathlib import Path

from flask import (Flask, abort, render_template, request,
                   send_file, redirect, url_for, jsonify, Response)

import config
import models
import pdf as pdfgen
import sm8_writeback
import text_items
import materials
import sm8_addon
import sm8_tax
import proposal_templates
import packs as packlib
import suppliers as supplierlib
import catalog
import copy
import threading

app = Flask(__name__)

def _bg(fn, *a, **kw):
    """Fire-and-forget a slow side effect (e.g. a ServiceM8 diary note) in a
    daemon thread so it never blocks the page. Each thread opens its own DB
    connection (db.get_conn() is per-call) and SM8 client; errors are swallowed."""
    def run():
        try:
            fn(*a, **kw)
        except Exception:
            pass
    threading.Thread(target=run, daemon=True).start()
app.config['MAX_CONTENT_LENGTH'] = config.MAX_UPLOAD_MB * 1024 * 1024
app.jinja_env.filters['money'] = pdfgen._money


def _ukdate(d):
    if not d:
        return ''
    try:
        return d.strftime('%d %B %Y')
    except AttributeError:
        return str(d)


def _qty(v):
    from decimal import Decimal
    try:
        return format(Decimal(str(v)).normalize(), 'f')
    except Exception:
        return str(v)


app.jinja_env.filters['ukdate'] = _ukdate
app.jinja_env.filters['qty'] = _qty


def client_ip():
    fwd = request.headers.get('X-Forwarded-For', '')
    return (fwd.split(',')[0].strip() if fwd else request.remote_addr) or '?'


@app.get('/healthz')
def healthz():
    return 'ok', 200


def _customer_page(data, token, preview=False, **extra):
    """Render the customer page with everything it needs (also used to
    re-render with an error from the accept route)."""
    prop, ver = data['proposal'], data['version']
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(ver['id'], totals['total'])
    return render_template(
        'customer.html', p=prop, v=ver, items=data['items'],
        totals=totals, company=config.COMPANY, sections=data['sections'],
        accepted=ver['state'] == 'accepted', token=token, schedule=schedule,
        subs=models.compute_running_subtotals(data['items']),
        preview=preview, questions=models.list_questions(prop['id']),
        declined_ev=(models.latest_event(prop['id'], 'declined')
                     if prop['status'] == 'declined' else None), **extra)


@app.get('/p/<token>')
def view_proposal(token):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    prop, ver = data['proposal'], data['version']
    # view tracking — internal previews (builder iframe) don't count as the
    # customer opening it, so they don't pollute status or the activity log
    preview = request.args.get('preview') == '1'
    _vip = client_ip() or ''
    _excl = [x.strip() for x in (models.get_org_setting('view_exclude_ips', '') or '').split(',') if x.strip()]
    _skip = _vip in ('127.0.0.1', '::1', '', '?') or any(_vip.startswith(p) for p in _excl)
    if not preview and not _skip:
        models.record_event(prop['id'], ver['id'], 'viewed', ip=_vip)
        if prop['status'] in ('draft', 'sent'):
            models.mark_status(prop['id'], 'viewed')
    return _customer_page(data, token, preview=preview)


@app.post('/p/<token>/accept')
def accept_proposal(token):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    prop, ver = data['proposal'], data['version']
    if ver['state'] == 'accepted' or ver['is_locked']:
        return redirect(url_for('view_proposal', token=token))

    signature = (request.form.get('signature') or '').strip()
    agreed = request.form.get('agree') == 'on'
    if not signature or not agreed:
        return _customer_page(
            data, token,
            error='To accept, please type your full name and tick the agreement box.'), 400
    comments = (request.form.get('comments') or '').strip()[:2000] or None
    order_ref = (request.form.get('order_ref') or '').strip()[:100] or None

    # Customer's ticks (optional items) and picks (multiple-choice radios)
    selected_ids = {int(x) for x in request.form.getlist('item') if x.isdigit()}
    for k, v in request.form.items():
        if k.startswith('choice_') and str(v).isdigit():
            selected_ids.add(int(v))

    # Editable quantities: persist the customer's qty before recomputing, so the
    # locked record, billing lines and PDF all reflect what was actually agreed.
    qty_changed = False
    for it in data['items']:
        if not (it.get('editable_qty') and it.get('customer_visible', True)):
            continue
        raw = request.form.get(f'qty_{it["id"]}')
        if raw is None:
            continue
        try:
            q = float(raw)
        except ValueError:
            continue
        q = max(0.5, min(q, 999))
        if q != float(it['qty']):
            models.update_item(it['id'], {'qty': q})
            qty_changed = True
    if qty_changed:
        data = models.get_by_token(token)

    totals, schedule = _finalise_accept(data, signature=signature, basis='online',
                                        ip=client_ip(), comments=comments,
                                        order_ref=order_ref, selected_ids=selected_ids)
    return render_template('accepted.html', p=prop, company=config.COMPANY,
                           totals=totals, signature=signature, token=token,
                           schedule=schedule, order_ref=order_ref)


def _finalise_accept(data, signature, basis, ip, comments=None, order_ref=None,
                     selected_ids=None):
    """The accept pipeline shared by the customer page and accept-on-behalf:
    freeze the version (legal record), write the named PDF, push billing lines
    + PDF + audit note into ServiceM8. Returns (totals, schedule)."""
    prop, ver = data['proposal'], data['version']
    totals = models.compute_totals(data['items'], selected_ids=selected_ids, overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(ver['id'], totals['total'])

    # 1) freeze the accepted version (immutable legal record). The lock is
    # atomic — if a double-submitted Accept lost the race, the winner has
    # already done everything below, so bail out without double-billing.
    if not models.lock_accept(ver['id'], accepted_by=signature, ip=ip,
                              signature=signature, basis=basis,
                              comments=comments, order_ref=order_ref):
        return totals, schedule
    models.mark_status(prop['id'], 'accepted')
    models.record_event(prop['id'], ver['id'], 'accepted',
                        detail=f'by {signature} ({basis}) (£{totals["total"]:.2f})'
                               + (f' · ref {order_ref}' if order_ref else '')
                               + (f' · comments: {comments}' if comments else ''),
                        ip=ip)

    # Capture-only feedback/learning loop: record the accepted snapshot (+ diff
    # vs the auto-quote original) and learn material prices into the catalogue.
    # Best-effort; never affects the accept pipeline.
    try:
        from autoquote import feedback
        feedback.capture_final(prop['id'], 'accepted')
        feedback.learn_prices(prop['id'])
    except Exception:
        pass

    accepted_meta = {'by': signature, 'ip': ip, 'basis': basis}

    # 2) generate the named PDF (durable record)
    pdf_bytes = pdfgen.render_pdf(data, totals, totals['chosen_ids'], accepted_meta, schedule)
    fname = pdfgen.pdf_filename(prop)
    Path(config.PDF_DIR).mkdir(parents=True, exist_ok=True)
    pdf_path = os.path.join(config.PDF_DIR, fname)
    with open(pdf_path, 'wb') as f:
        f.write(pdf_bytes)

    # 3) ServiceM8 write-back: billing lines + PDF on the job + audit note
    att_uuid = None
    try:
        api = sm8_writeback.client()
        # accepted quote -> Work Order in ServiceM8 (only if still a Quote; never
        # downgrade a job that's already further along)
        try:
            cur_job = api.get_job(prop['sm8_job_uuid']) or {}
            if cur_job.get('status') == 'Quote':
                api.set_job_status(prop['sm8_job_uuid'], 'Work Order')
                models.record_event(prop['id'], ver['id'], 'job_to_workorder')
        except Exception:
            pass
        # supersede OUR lines from any previous accept (variation re-accepts
        # must never double-bill the job)
        prior = models.billing_uuid_history(prop['id'])
        superseded = sm8_writeback.deactivate_lines(api, prior) if prior else 0
        # anything else active on the job is NOT ours — flag it for review,
        # never touch it (it may be legitimately billable diary work)
        ours = set(prior)
        foreign = [m for m in sm8_writeback.list_active_lines(api, prop['sm8_job_uuid'])
                   if m.get('uuid') not in ours]
        foreign_total = sum(float(m.get('price') or 0) * float(m.get('quantity') or 1)
                            for m in foreign)
        chosen_items = [it for it in data['items'] if it['id'] in totals['chosen_ids']]
        created = sm8_writeback.write_billing_lines(api, prop['sm8_job_uuid'], chosen_items)
        # a whole-quote discount becomes negative billing line(s), per VAT rate
        created += sm8_writeback.write_discount_lines(
            api, prop['sm8_job_uuid'], chosen_items, models.odp(prop))
        if created:
            models.record_event(prop['id'], ver['id'], 'billing_lines',
                                detail=','.join(created))
        att_uuid = sm8_writeback.upload_pdf(api, prop['sm8_job_uuid'], pdf_bytes, fname)
        from datetime import datetime, timezone
        ts = datetime.now(timezone.utc).strftime('%d %b %Y %H:%M UTC')
        sm8_writeback.job_note(
            api, prop['sm8_job_uuid'],
            f'✓ QUOTE #{prop["number"]} ACCEPTED\n'
            f'Customer:  {prop["customer_name"]}\n'
            f'Accepted:  {signature} ({basis})\n'
            f'Value:     £{totals["total"]:.2f} inc VAT\n'
            + (f'Reference: {order_ref}\n' if order_ref else '')
            + (f'Comments:  {comments}\n' if comments else '')
            + f'Billing:   {len(created)} line(s) added to this job\n'
            + (f'Superseded: {superseded} line(s) from the previous version '
               f'deactivated\n' if superseded else '')
            + (f'⚠ Review:  {len(foreign)} other billing line(s) were already on '
               f'this job (£{foreign_total:.2f} ex VAT) — keep or remove them '
               f'before invoicing\n' if foreign else '')
            + f'PDF copy attached above  ·  {ts}')
        models.record_event(prop['id'], ver['id'], 'billing_written',
                            detail=f'{len(created)} lines'
                                   + (f'; {superseded} superseded' if superseded else '')
                                   + (f'; {len(foreign)} pre-existing flagged' if foreign else '')
                                   + f'; pdf={att_uuid}')
    except Exception as e:
        models.record_event(prop['id'], ver['id'], 'writeback_error', detail=str(e)[:300])

    models.set_version_pdf(ver['id'], pdf_path, att_uuid)
    return totals, schedule


def _notify_company(prop, subject, body_text):
    """Best-effort heads-up email to the office (never blocks the customer)."""
    try:
        api = sm8_writeback.client()
        api.send_email(to=config.COMPANY['from_email'], subject=subject,
                       text_body=body_text,
                       related_job_uuid=prop['sm8_job_uuid'])
        return True
    except Exception as e:
        print(f'  ! office notification failed: {e}')
        return False


@app.post('/p/<token>/decline')
def decline_proposal(token):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    prop, ver = data['proposal'], data['version']
    if ver['is_locked'] or ver['state'] == 'accepted':
        return redirect(url_for('view_proposal', token=token))
    reason = (request.form.get('reason') or '').strip()[:500]
    models.mark_status(prop['id'], 'declined')
    models.record_event(prop['id'], ver['id'], 'declined',
                        detail=reason or None, ip=client_ip())
    _notify_company(
        prop, f'Quote #{prop["number"]} declined — {prop["customer_name"]}',
        f'{prop["customer_name"]} declined quote #{prop["number"]} '
        f'({prop["title"]}).' + (f'\nReason: {reason}' if reason else ''))
    return redirect(url_for('view_proposal', token=token))


@app.post('/p/<token>/question')
def ask_question(token):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    prop, ver = data['proposal'], data['version']
    q = (request.form.get('question') or '').strip()[:1000]
    if q:
        models.record_event(prop['id'], ver['id'], 'question', detail=q,
                            ip=client_ip())
        _notify_company(
            prop, f'Question on quote #{prop["number"]} — {prop["customer_name"]}',
            f'{prop["customer_name"]} asked on quote #{prop["number"]} '
            f'({prop["title"]}):\n\n{q}\n\nReply to them directly by email: '
            f'{prop.get("customer_email") or "(no email on file)"}')
    return redirect(url_for('view_proposal', token=token) + '#qa')


_PIXEL_GIF = (b'GIF89a\x01\x00\x01\x00\x80\x00\x00\x00\x00\x00\x00\x00\x00'
              b'!\xf9\x04\x01\x00\x00\x00\x00,\x00\x00\x00\x00\x01\x00\x01\x00'
              b'\x00\x02\x02D\x01\x00;')


@app.get('/p/<token>/open.gif')
def email_open_pixel(token):
    """Tracking pixel embedded in the quote email — logs 'email_opened' on
    the activity timeline. (Mail providers that proxy images can fire this
    early; treat it as a strong hint, not gospel.)"""
    data = models.get_by_token(token)
    if data:
        models.record_event(data['proposal']['id'], data['version']['id'],
                            'email_opened', ip=client_ip())
    from flask import Response
    return Response(_PIXEL_GIF, mimetype='image/gif',
                    headers={'Cache-Control': 'no-store, max-age=0'})


@app.get('/p/<token>/quotedoc')
@app.get('/p/<token>/quote.pdf')
@app.get('/p/<token>/preview.pdf')
def preview_pdf(token):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(data['version']['id'], totals['total'])
    pdf_bytes = pdfgen.render_pdf(data, totals, totals['chosen_ids'], None, schedule)
    return _pdf_http(pdf_bytes, data['proposal'])


def _pdf_filename(prop):
    """A filing-friendly download name: '<job number> <quote title>.pdf'."""
    import re
    jobno = (str(prop.get('sm8_job_number') or '').strip() or str(prop.get('number') or '')).strip()
    title = (prop.get('title') or 'Quote').strip()
    name = re.sub(r'\s+', ' ', f'{jobno} {title}').strip()
    name = re.sub(r'[\\/:*?"<>|]+', '-', name)  # strip filename-illegal chars
    return f'{name}.pdf'


def _pdf_http(pdf_bytes, prop):
    """Inline PDF, or a forced download when ?dl=1 — octet-stream + attachment so
    a PDF-handler extension (e.g. Adobe Acrobat) can't intercept the save."""
    fname = _pdf_filename(prop)
    if request.args.get('dl') == '1':
        return Response(pdf_bytes, mimetype='application/octet-stream',
                        headers={'Content-Disposition': f'attachment; filename="{fname}"',
                                 'Cache-Control': 'no-store, max-age=0'})
    return Response(pdf_bytes, mimetype='application/pdf',
                    headers={'Content-Disposition': f'inline; filename="{fname}"',
                             'Cache-Control': 'no-store, max-age=0'})


@app.get('/sm8/addon/quotedoc/<int:pid>')
@app.get('/sm8/addon/pdf/<int:pid>')
def addon_quote_pdf(pid):
    """Live quote PDF served under the add-on path. The customer-facing
    /p/<token>/quote.pdf can be caught by office ad/privacy blockers (it sits on
    the public /p/ path); every /sm8/addon/ page already loads fine through
    those blockers, so the office Preview/Save-to-PDF buttons use this instead."""
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    # Durable access: a live add-on session OR the proposal's own stable public
    # token (?k=). The add-on JWT (?s=) expires after a few hours, so a saved or
    # shared /sm8/addon/quotedoc link would otherwise stop working; the public
    # token is the same secret the customer already holds, so it leaks nothing new.
    key = request.args.get('k')
    if not (sm8_addon.context_from_request(request)
            or (key and key == data['proposal'].get('public_token'))):
        abort(403)
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(data['version']['id'], totals['total'])
    pdf_bytes = pdfgen.render_pdf(data, totals, totals['chosen_ids'], None, schedule)
    return _pdf_http(pdf_bytes, data['proposal'])


@app.get('/sm8/addon/quotedoc/<int:pid>/view')
def addon_quote_view(pid):
    """In-add-on PDF viewer. ServiceM8's add-on frame can't render a raw PDF and
    can't open a new tab, but it *can* show a normal same-origin HTML page, so we
    rasterise the quote to page images and display those, with a Back button."""
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    key = request.args.get('k')
    if not (sm8_addon.context_from_request(request)
            or (key and key == data['proposal'].get('public_token'))):
        abort(403)
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(data['version']['id'], totals['total'])
    pdf_bytes = pdfgen.render_pdf(data, totals, totals['chosen_ids'], None, schedule)
    import fitz, base64
    doc = fitz.open(stream=pdf_bytes, filetype='pdf')
    pages = [base64.b64encode(pg.get_pixmap(dpi=140).tobytes('png')).decode()
             for pg in doc]
    pdf_b64 = base64.b64encode(pdf_bytes).decode()
    dl = f"{config.BASE_URL}/p/{data['proposal']['public_token']}/preview.pdf"
    return render_template('pdf_view.html', pages=pages, p=data['proposal'], dl_url=dl, pdf_b64=pdf_b64)


@app.get('/sm8/addon/quotedoc/<int:pid>/pdfpage')
def addon_quote_pdfpage(pid):
    """Opens the *real* PDF in a new tab without ever hitting a blockable PDF URL:
    this route returns an HTML page (which managed blockers leave alone, like the
    /view page) that embeds the PDF as an inline data: URL. Chrome renders it in
    its normal PDF viewer (with save/print) in the new tab."""
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    key = request.args.get('k')
    if not (sm8_addon.context_from_request(request)
            or (key and key == data['proposal'].get('public_token'))):
        abort(403)
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(data['version']['id'], totals['total'])
    pdf_bytes = pdfgen.render_pdf(data, totals, totals['chosen_ids'], None, schedule)
    import base64
    return render_template('pdf_page.html',
                           pdf_b64=base64.b64encode(pdf_bytes).decode(),
                           p=data['proposal'])


@app.get('/p/<token>/accepteddoc')
@app.get('/p/<token>/pdf')
def download_pdf(token):
    data = models.get_by_token(token)
    if not data or not data['version'].get('pdf_path'):
        abort(404)
    path = data['version']['pdf_path']
    if not os.path.exists(path):
        abort(404)
    resp = send_file(path, mimetype='application/pdf',
                     as_attachment=False, download_name=os.path.basename(path))
    resp.headers['Cache-Control'] = 'no-store, max-age=0'
    return resp


@app.get('/p/<token>/materials.csv')
def materials_csv(token):
    """Internal supplier materials list (RFQ) for a proposal — parts + quantities."""
    data = models.get_by_token(token)
    if not data:
        abort(404)
    rows = materials.build(data['items'])
    from flask import Response
    fname = f"Materials-Quote-{data['proposal']['number']}.csv"
    return Response(materials.to_csv(rows), mimetype='text/csv',
                    headers={'Content-Disposition': f'attachment; filename="{fname}"'})


# ---------------------------------------------------------------------------
# ServiceM8 add-on (job-card button -> in-ServiceM8 proposal builder)
# ---------------------------------------------------------------------------

# Short-lived cache for resolved jobs: the SM8 `job/<uuid>` endpoint takes ~2.5s
# per call, and every add-on page (proposals list, builder, display) resolves the
# same job. Caching for a couple of minutes makes navigating the add-on feel
# instant without going stale within an editing session.
_JOB_CACHE = {}
_JOB_CACHE_TTL = 120  # seconds


def _resolve_job(ctx, force=False):
    """Resolve the add-on context to a job dict {uuid, number, customer, email,
    description} using the ServiceM8 API. Cached for _JOB_CACHE_TTL seconds."""
    import sys, time as _time
    key = ctx.get('job_uuid') or ('n:' + str(ctx.get('job_number') or ''))
    if not force and key:
        hit = _JOB_CACHE.get(key)
        if hit and (_time.time() - hit[0]) < _JOB_CACHE_TTL:
            return hit[1]
    sys.path.insert(0, config.SM8_LIB)
    from sm8_api import SM8API
    api = SM8API()
    job = None
    if ctx.get('job_uuid'):
        try:
            job = api.get_job(ctx['job_uuid'])
        except Exception:
            job = None
    if not job and ctx.get('job_number'):  # dev/test convenience
        jobs = api.list_jobs_by_number(str(ctx['job_number']))
        job = jobs[0] if jobs else None
    if not job:
        return None
    cust, email = '?', None
    try:
        comp = api.get_company(job.get('company_uuid', ''))
        cust = comp.get('name', '?')
        email = comp.get('email') or api.get_primary_contact_email(job['company_uuid'])
    except Exception:
        pass
    result = {
        'uuid': job['uuid'],
        'number': job.get('generated_job_id') or job.get('job_number') or '',
        'customer': cust, 'email': email,
        'description': (job.get('job_description') or '').split('\n')[0][:120].strip(),
        'address': (job.get('job_address') or '').strip(),
    }
    if key:
        _JOB_CACHE[key] = (_time.time(), result)
    return result


def _recent_spruce(limit=5):
    """Recent Spruce report captures not yet drafted (add-on home shortcuts)."""
    try:
        import db
        with db.cursor() as cur:
            cur.execute("SELECT id, received_at, payload FROM spruce_intake "
                        "WHERE payload IS NOT NULL AND status <> 'drafted' "
                        "ORDER BY id DESC LIMIT %s", (limit,))
            rows = cur.fetchall()
    except Exception:
        return []
    out = []
    for r in rows:
        p = r['payload'] if isinstance(r['payload'], dict) else {}
        j = p.get('job') or {}
        who = ' '.join(x for x in (j.get('homeowner_first_name'), j.get('homeowner_last_name')) if x).strip() \
            or ' '.join(x for x in (j.get('first_name'), j.get('last_name')) if x).strip() or 'Spruce report'
        addr = ', '.join(x for x in (j.get('address'), j.get('postcode')) if x)
        out.append({'id': r['id'], 'who': who, 'addr': addr,
                    'when': r['received_at'].strftime('%d %b %H:%M') if r['received_at'] else ''})
    return out


def _addon_render(ctx, job, **extra):
    proposals = models.list_by_job(job['uuid']) if job else []
    carry = {'s': request.values.get('s', ''),
             'job': request.values.get('job', ''),
             'job_uuid': request.values.get('job_uuid', '')}
    return render_template('addon_home.html', job=job, proposals=proposals,
                           templates=proposal_templates.TEMPLATES,
                           org_templates=models.list_org_templates(),
                           company=config.COMPANY, base_url=config.BASE_URL,
                           carry=carry, spruce_reports=_recent_spruce(), **extra)


@app.get('/sm8/manifest.json')
def sm8_manifest():
    return send_file(os.path.join(os.path.dirname(__file__), 'sm8_addon_manifest.json'),
                     mimetype='application/json')


# ---- add-on activation (OAuth) --------------------------------------------
# ServiceM8 requires a self-hosted add-on to have an Activation URL that starts an
# OAuth flow (it won't accept a blank one). We complete the handshake to activate
# the add-on; data still flows via the private app key, so the token is incidental.

@app.get('/sm8/activate')
def sm8_activate():
    import sm8_oauth
    if not config.SM8_APP_SECRET:
        return ('SHS Proposals is not ready to activate yet — the add-on secret '
                'is not set on the server.'), 503
    return redirect(sm8_oauth.authorize_url(sm8_oauth.redirect_uri(request)))


@app.get('/sm8/oauth/callback')
def sm8_oauth_callback():
    import sm8_oauth
    if request.args.get('error'):
        return f'ServiceM8 activation was cancelled: {request.args.get("error")}', 400
    code = request.args.get('code')
    if not code:
        abort(400)
    try:
        tok = sm8_oauth.exchange_code(code, sm8_oauth.redirect_uri(request))
    except Exception as e:
        return f'Activation failed while contacting ServiceM8: {e}', 502
    if not tok.get('access_token'):
        return ('Activation failed: ServiceM8 did not return an access token '
                f'({tok.get("error_description") or tok.get("error") or "unknown"}).'), 502
    sm8_oauth.save_token(tok)
    return render_template('addon_activated.html', company=config.COMPANY)


def _addon_base_url(req):
    """Absolute URL of this app on the host the request arrived on — the
    eventResponse iframe has no origin of ours, so navigation must be absolute."""
    host = req.headers.get('X-Forwarded-Host') or req.host
    return f'https://{host}'


@app.route('/sm8/addon', methods=['GET', 'POST'])
def sm8_addon_home():
    # ServiceM8 button click: POST whose body is the signed event JWT. Reply with
    # {"eventResponse": html} — a bootstrap page that sizes the window via the
    # ServiceM8 SDK, then loads the add-on UI from our domain with a session token.
    event = sm8_addon.event_from_request(request)
    if event:
        job_uuid = sm8_addon._job_uuid_from_payload(event)
        auth = event.get('auth') or {}
        s = sm8_addon.mint_token(
            {'jobUUID': job_uuid,
             'staffUUID': auth.get('staffUUID'),
             'accountUUID': auth.get('accountUUID')},
            config.ADDON_SECRET)
        from urllib.parse import quote
        url = f'{_addon_base_url(request)}/sm8/addon?s={quote(s)}'
        html = render_template('addon_bootstrap.html', url=url)
        from flask import jsonify
        return jsonify({'eventResponse': html})

    ctx = sm8_addon.context_from_request(request)
    if not ctx:
        abort(403)
    job = _resolve_job(ctx)
    if not job:
        return _addon_render(ctx, None, error='Job not found.'), 404
    return _addon_render(ctx, job)


@app.post('/sm8/addon/display')
def sm8_addon_display():
    ctx = sm8_addon.context_from_request(request)
    if not ctx:
        abort(403)
    job = _resolve_job(ctx)
    pid = request.form.get('proposal_id')
    mode = request.form.get('price_display', 'line')
    if pid and pid.isdigit() and mode in ('line', 'subtotals', 'totals', 'hidden'):
        models.set_price_display(int(pid), mode)
    return _addon_render(ctx, job)


@app.post('/sm8/addon/new')
def sm8_addon_new():
    ctx = sm8_addon.context_from_request(request)
    if not ctx:
        abort(403)
    job = _resolve_job(ctx)
    if not job:
        abort(404)
    sel = request.form.get('template', 'repair')
    price_display = request.form.get('price_display', 'line')
    import datetime as _dt
    if sel.startswith('db:') and sel[3:].isdigit():
        # saved org template: edited in the full builder as its own draft
        # proposal, so we DUPLICATE that draft onto this job (identical content),
        # then resolve merge tags against the job.
        otpl = models.get_org_template(int(sel[3:]))
        if not otpl:
            return _addon_render(ctx, job, error='Unknown template.'), 400
        bpid = models.ensure_template_draft(otpl['id'])
        if not bpid:
            return _addon_render(ctx, job, error='That template has no content yet.'), 400
        newpid = models.duplicate_proposal(bpid, to_job={
            'uuid': job['uuid'], 'number': str(job['number']),
            'customer_name': job['customer'], 'customer_email': job['email']})
        if not newpid:
            return _addon_render(ctx, job, error='Could not create the quote.'), 400
        models.apply_job_context(
            newpid, job,
            valid_until=_dt.date.today() + _dt.timedelta(days=models.default_expiry_days()),
            title=otpl.get('title') or job['description'] or 'Quote')
        ndata = models.get_by_id(newpid)
        models.record_event(newpid, ndata['version']['id'],
                            'created_via_addon', detail=f"saved template: {otpl['name']}")
        return redirect(_builder_url(newpid))
    # ---- built-in code template -> global standard terms ----
    org_template_id = None
    tpl = proposal_templates.get(sel)
    if not tpl:
        return _addon_render(ctx, job, error='Unknown template.'), 400
    raw_title = tpl.get('title') or job['description'] or 'Quote'
    items = copy.deepcopy(tpl['items'])
    items += [catalog.as_line(ci) for ci in catalog.always_include_items()]
    # the org-editable schedule template (by name) beats the code fallback
    stages = models.schedule_template_stages_by_name(tpl.get('schedule_template')) \
        or (copy.deepcopy(tpl['stages']) if tpl.get('stages') else None)
    tpl_detail = sel
    # fill <Name>/<install-address>-style template tags from the job; whatever
    # can't resolve survives and the send gate lists it
    mctx = models.merge_ctx(job)
    title = models.resolve_merge_tags(raw_title, mctx)
    for it in items:
        it['heading'] = models.resolve_merge_tags(it.get('heading'), mctx)
        it['description'] = models.resolve_merge_tags(it.get('description'), mctx)
    number = int(job['number']) if str(job['number']).isdigit() else None
    if number is not None and models.number_in_use(number):
        number = None  # job already has a proposal at its number -> auto-number this one
    data = models.create_proposal(
        sm8_job_uuid=job['uuid'], sm8_job_number=str(job['number']),
        customer_name=job['customer'], customer_email=job['email'],
        title=title, items=items,
        number=number,
        valid_until=_dt.date.today() + _dt.timedelta(days=models.default_expiry_days()),
        stages=stages,
        price_display=price_display,
        template_id=org_template_id)
    models.record_event(data['proposal']['id'], data['version']['id'],
                        'created_via_addon', detail=tpl_detail)
    # straight into the editor for the new quote — no hunting it out of the list
    return redirect(_builder_url(data['proposal']['id']))


# ---- in-add-on quote builder (edit items / packs / title) -----------------

def _builder_render(ctx, pid, **extra):
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    try:
        import schedule_pay
        schedule_pay.ensure_addresses(pid)
        data = models.get_by_id(pid)
    except Exception:
        pass
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    tax_rates = sm8_tax.rates()
    # the Tax select matches on uuid; legacy numeric-only lines resolve to the
    # everyday SM8 rate for their amount (None -> rendered as a custom option)
    for it in data['items']:
        it['tax_uuid'] = (it.get('sm8_tax_rate_uuid')
                          or sm8_tax.uuid_for_rate(it.get('vat_rate')))
    groups = models.group_items(data['items'], sections=data.get('sections'))
    section_images = models.section_images_by_label(data)
    subs = models.compute_running_subtotals(data['items'])
    raw_stages = models.get_payment_stages(data['version']['id'])
    computed = models.compute_schedule(totals['total'], raw_stages) if raw_stages \
        else models.schedule_for(data['version']['id'], totals['total'])
    stages = [dict(r, amount=c['amount'])
              for r, c in zip(raw_stages, computed['rows'])] if raw_stages else []
    _pay_triggers, _stripe_ok = [], False
    try:
        import schedule_pay as _sp, deposits as _dep
        for _st in stages:
            _rec = _sp.get_by_stage(_st['id'])
            _st['pay_status'] = _rec['status'] if _rec else 'pending'
        _pay_triggers, _stripe_ok = _sp.TRIGGERS, _dep.enabled()
    except Exception:
        pass
    carry = {'s': request.values.get('s', ''),
             'job': request.values.get('job', ''),
             'job_uuid': request.values.get('job_uuid', ''),
             'app': request.values.get('app', '')}
    locked = data['version']['is_locked']
    activity = _friendly_events(models.list_events(pid, limit=30))
    return render_template('builder.html', p=data['proposal'], v=data['version'],
                           pay_triggers=_pay_triggers, stripe_ok=_stripe_ok,
                           groups=groups, subs=subs, section_images=section_images,
                           activity=activity, tax_rates=tax_rates,
                           sched_templates=models.list_schedule_templates(),
                           current_sched_template=data['version'].get('schedule_template_id'),
                           totals=totals, company=config.COMPANY, base_url=config.BASE_URL,
                           text_items=text_items.active_items(),
                           carry=carry, locked=locked, packs=packlib.PACKS,
                           db_packs=packlib.list_db_packs(),
                           stages=stages, sched_total=computed['total'], **extra)


def _require_ctx():
    ctx = sm8_addon.context_from_request(request)
    if not ctx:
        abort(403)
    return ctx


# ---- autosave plumbing ----------------------------------------------------
# The builder autosaves field edits in the background (no per-row Save buttons).
# When JS posts with the X-SHS-Ajax header we return fresh totals as JSON instead
# of redirecting, so the sticky header's live total can update in place.

def _wants_json():
    return request.headers.get('X-SHS-Ajax') == '1'


def _totals_payload(pid):
    """Recomputed money figures for a proposal, formatted for the live header."""
    data = models.get_by_id(pid)
    if not data:
        return {'ok': False}
    m = pdfgen._money
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    groups = models.group_items(data['items'], sections=data.get('sections'))
    raw = models.get_payment_stages(data['version']['id'])
    computed = (models.compute_schedule(totals['total'], raw) if raw
                else models.schedule_for(data['version']['id'], totals['total']))
    return {
        'ok': True,
        'total': m(totals['total']),
        'subtotal': m(totals['subtotal']),
        'vat': m(totals['vat']),
        'cost': m(totals['cost']),
        'margin': m(totals['margin']),
        'margin_pct': '%.1f' % float(totals['margin_pct']),
        'monthly': m(totals['monthly']),
        'sched_total': m(computed['total']),
        'discount_pct': '%g' % float(totals['discount_pct']),
        'discount_amount': m(totals['discount_amount']),
        'sections': {g['section']: m(g['subtotal']) for g in groups},
    }


def _saved(pid, fallback_pid=None):
    """Return JSON totals for an autosave request, else redirect to the builder."""
    if _wants_json():
        return jsonify(_totals_payload(pid))
    return redirect(_builder_url(pid if pid is not None else fallback_pid))


@app.get('/sm8/addon/edit/<int:pid>')
def builder_edit(pid):
    ctx = _require_ctx()
    models.ensure_stages(pid)
    try:
        import mobile_edit
        _bg(mobile_edit.ensure_diary_link, pid)   # diary-note write-back in the background (don't block the page)
    except Exception:
        pass
    q = (request.args.get('q') or '').strip()
    results = catalog.search(q) if q else []
    return _builder_render(ctx, pid, q=q, results=results)


@app.post('/sm8/addon/title')
def builder_title():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    title = (request.form.get('title') or '').strip()
    if title:
        models.set_title(pid, title)
    return _saved(pid)


@app.post('/sm8/addon/settings')
def builder_settings():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    vu = (request.form.get('valid_until') or '').strip()
    if vu:
        models.set_valid_until(pid, vu)
    mode = request.form.get('price_display')
    if mode in ('line', 'subtotals', 'totals', 'hidden'):
        models.set_price_display(pid, mode)
    if 'overall_discount' in request.form:
        models.set_overall_discount(pid, request.form.get('overall_discount') or 0)
    return _saved(pid)


@app.post('/sm8/addon/section/add')
def builder_section_add():
    """Add a new (pricing) section with a sensible default name the user renames
    in the section heading. Starts with one blank price line so the section
    appears in the builder ready to fill."""
    _require_ctx()
    pid = int(request.form['proposal_id'])
    data = models.get_by_id(pid)
    existing = {(sec.get('heading') or '').strip().lower()
                for sec in (data['sections'] if data else [])}
    base, name, n = 'New section', 'New section', 2
    while name.strip().lower() in existing:
        name, n = f'{base} {n}', n + 1
    new_id = models.add_item(pid, {'section': name, 'item_type': 'price',
                                   'qty': 1, 'unit_price': 0, 'vat_rate': 20})
    return redirect(_builder_url(pid) + (f'#i{new_id}' if new_id else ''))


@app.post('/sm8/addon/item/add')
def builder_item_add():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    fields = _item_fields(request.form)
    fields['item_type'] = request.form.get('item_type', 'price')
    new_id = models.add_item(pid, fields)
    # land on the new line rather than snapping back to the top of the page
    return redirect(_builder_url(pid) + (f'#i{new_id}' if new_id else ''))


@app.post('/sm8/addon/item/add-text-item')
def builder_add_text_item():
    """Insert a saved Text Item (from the library) as a text block on the quote."""
    _require_ctx()
    pid = int(request.form['proposal_id'])
    tid = request.form.get('text_item_id', '')
    ti = text_items.get(int(tid)) if tid.isdigit() else None
    if not ti:
        abort(404)
    new_id = models.add_item(pid, {'item_type': 'text',
                                   'heading': ti.get('heading') or '',
                                   'description': ti.get('body') or '',
                                   'section': request.form.get('section') or None})
    if new_id:
        try:
            text_items.copy_files_to_item(int(tid), new_id)
        except Exception:
            pass
    return redirect(_builder_url(pid) + (f'#i{new_id}' if new_id else ''))


def _item_fields(form, updating=True):
    """Shared form->item field mapping for the builder's add/update routes."""
    f = {
        'section': form.get('section') or None,
        'heading': form.get('heading') or '',
        'description': form.get('description') or None,
        'qty': form.get('qty') or 1,
        'unit_price': form.get('unit_price') or 0,
        'cost_price': form.get('cost_price') or 0,
        'vat_rate': form.get('vat_rate') or 20,
        'is_optional': form.get('is_optional') == 'on',
        'item_code': form.get('item_code') or None,
        'category': form.get('category') or None,
        'discount': form.get('discount') or 0,
        'editable_qty': form.get('editable_qty') == 'on',
        'is_subscription': form.get('is_subscription') == 'on',
        'choice_group': (form.get('choice_group') or '').strip() or None,
        'customer_visible': form.get('hidden') != 'on',
        'default_selected': form.get('default_selected') == 'on',
    }
    # Tax select posts "uuid|amount": the SM8 taxrate uuid (for billing
    # write-back) plus the numeric rate that drives the quote maths. Forms
    # without the select (hidden add-line seeds) keep posting plain vat_rate.
    tc = form.get('tax_choice')
    if tc is not None:
        u, _, amt = tc.partition('|')
        f['sm8_tax_rate_uuid'] = u or None
        try:
            f['vat_rate'] = float(amt)
        except ValueError:
            pass
    # a plain (non-optional, non-choice) line must stay "selected"
    if not f['is_optional'] and not f['choice_group']:
        f['default_selected'] = True
    # a line can't be both a choice option and a subscription — choice wins
    if f['choice_group']:
        f['is_subscription'] = False
    return f


@app.post('/sm8/addon/item/update')
def builder_item_update():
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = models.item_proposal_id(item_id)
    models.update_item(item_id, _item_fields(request.form))
    return _saved(pid)


@app.post('/sm8/addon/item/delete')
def builder_item_delete():
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = models.item_proposal_id(item_id)
    models.delete_item(item_id)
    return redirect(_builder_url(pid))


@app.post('/sm8/addon/item/move')
def builder_item_move():
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = models.item_proposal_id(item_id)
    models.move_item(item_id, request.form.get('direction', 'up'))
    return redirect(_builder_url(pid) + f'#i{item_id}')


@app.post('/sm8/addon/item/duplicate')
def builder_item_duplicate():
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = models.item_proposal_id(item_id)
    new_id = models.duplicate_item(item_id)
    return redirect(_builder_url(pid) + (f'#i{new_id}' if new_id else ''))


@app.post('/sm8/addon/item/plus')
def builder_item_plus():
    """The line toolbar's Quotient-style '+' menu: blank price line or text
    block inserted directly after this line."""
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = models.item_proposal_id(item_id)
    kind = request.form.get('kind')
    if kind not in ('text', 'subtotal'):
        kind = 'price'
    new_id = models.insert_blank_after(item_id, kind)
    return redirect(_builder_url(pid) + (f'#i{new_id}' if new_id else ''))


@app.post('/sm8/addon/section/delete')
def builder_section_delete():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.delete_section(pid, request.form.get('section') or None)
    return redirect(_builder_url(pid))


# ---- per-line attachments (Quotient's 🖼 toolbar icon) ----------------------

def _safe_filename(name):
    name = os.path.basename(name or 'file')
    keep = ''.join(ch for ch in name if ch.isalnum() or ch in ' ._-()').strip()
    return keep[:120] or 'file'


@app.post('/sm8/addon/item/file/add')
def builder_item_file_add():
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = models.item_proposal_id(item_id)
    if pid is None:
        abort(404)
    f = request.files.get('file')
    if f and f.filename:
        import secrets as _secrets
        fname = _safe_filename(f.filename)
        Path(config.FILES_DIR).mkdir(parents=True, exist_ok=True)
        stored = os.path.join(config.FILES_DIR, f'{_secrets.token_hex(8)}-{fname}')
        f.save(stored)
        mime = f.mimetype or 'application/octet-stream'
        fid = models.add_item_file(item_id, fname, mime,
                                   os.path.getsize(stored), stored)
        if fid is None:               # locked version: don't keep the orphan
            os.remove(stored)
    return redirect(_builder_url(pid) + f'#i{item_id}')


@app.post('/sm8/addon/item/file/delete')
def builder_item_file_delete():
    _require_ctx()
    fid = int(request.form['file_id'])
    pid = models.file_proposal_id(fid)
    item_id = request.form.get('item_id', '')
    path = models.delete_item_file(fid)
    if path:
        try:
            os.remove(path)
        except OSError:
            pass
    return redirect(_builder_url(pid) + (f'#i{item_id}' if item_id.isdigit() else ''))


@app.post('/sm8/addon/section/image')
def builder_section_image():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    label = request.form.get('section') or None
    f = request.files.get('file')
    if f and f.filename and (f.mimetype or '').startswith('image/'):
        import secrets as _secrets
        fname = _safe_filename(f.filename)
        Path(config.FILES_DIR).mkdir(parents=True, exist_ok=True)
        stored = os.path.join(config.FILES_DIR, f'sec-{_secrets.token_hex(8)}-{fname}')
        f.save(stored)
        old = models.clear_section_image(pid, label)   # replace any existing
        if models.set_section_image(pid, label, stored) is None:
            os.remove(stored)
        elif old and old != stored:
            try:
                os.remove(old)
            except OSError:
                pass
    return redirect(_builder_url(pid))


@app.post('/sm8/addon/section/image/clear')
def builder_section_image_clear():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    old = models.clear_section_image(pid, request.form.get('section') or None)
    if old:
        try:
            os.remove(old)
        except OSError:
            pass
    return redirect(_builder_url(pid))


@app.get('/p/<token>/section-image/<int:sid>')
def section_image(token, sid):
    """Serve a section's header image, scoped to the proposal's secret link."""
    data = models.get_by_token(token)
    if not data:
        abort(404)
    path = models.section_image_path(data['proposal']['id'], sid)
    if not path or not os.path.exists(path):
        abort(404)
    return send_file(path, as_attachment=False)


@app.get('/p/<token>/section-file/<int:fid>/<path:fname>')
def section_file_dl(token, fid, fname):
    """Serve a SECTION attachment (terms-block file copied onto the quote),
    scoped to the proposal's secret link: the file must belong to a section on
    this proposal's current version."""
    data = models.get_by_token(token)
    if not data:
        abort(404)
    f = models.get_section_file(fid)
    sec_ids = {s['id'] for s in data.get('sections', [])}
    if not f or f['section_id'] not in sec_ids or not os.path.exists(f['stored_path']):
        abort(404)
    return send_file(f['stored_path'], mimetype=f.get('mime') or None,
                     as_attachment=not (f.get('mime') or '').startswith('image/'),
                     download_name=f['filename'])


@app.get('/p/<token>/file/<int:fid>/<path:fname>')
def item_file(token, fid, fname):
    """Serve a line attachment, scoped to the proposal's secret link: the file
    must belong to an item on this proposal's current version."""
    data = models.get_by_token(token)
    if not data:
        abort(404)
    f = models.get_item_file(fid)
    if not f or f['item_id'] not in {it['id'] for it in data['items']} \
            or not os.path.exists(f['stored_path']):
        abort(404)
    return send_file(f['stored_path'], mimetype=f.get('mime') or None,
                     as_attachment=not (f.get('mime') or '').startswith('image/'),
                     download_name=f['filename'])


@app.get('/sm8/addon/catalog/search.json')
def catalog_search_json():
    """Inline type-ahead: top catalog matches with ready-to-use line numbers."""
    _require_ctx()
    q = (request.args.get('q') or '').strip()
    out = []
    if len(q) >= 2:
        for it in catalog.search(q)[:8]:
            line = catalog.as_line(it)
            out.append({'id': it['id'], 'code': it.get('item_code') or '',
                        'name': line.get('heading') or it.get('name') or '',
                        'cost': float(line.get('cost_price') or 0),
                        'price': float(line.get('unit_price') or 0)})
    return jsonify(out)


def _friendly_events(events):
    """Quotient-style activity thread: each proposal_event as an icon, a
    human sentence and a timestamp (newest first, as stored)."""
    out = []
    for e in events:
        kind, detail = e['kind'], (e['detail'] or '')
        icon, cls, text = '•', 'grey', kind.replace('_', ' ')
        if kind in ('created', 'created_via_addon'):
            icon, cls = '＋', 'grey'
            text = ('Quote created' if kind == 'created'
                    else f'Created — {detail}' if detail else 'Created')
        elif kind == 'sent':
            icon, cls, text = '✉', 'blue', (f'Sent — {detail}' if detail else 'Sent by email')
        elif kind == 'marked_sent':
            icon, cls, text = '✉', 'blue', 'Marked as sent (no email)'
        elif kind == 'viewed':
            icon, cls, text = '👁', 'blue', 'Viewed by the customer'
        elif kind == 'email_opened':
            icon, cls, text = '✉', 'blue', 'Opened the email'
        elif kind == 'accepted':
            icon, cls, text = '✓', 'green', f'Accepted {detail}'.strip()
        elif kind == 'declined':
            icon, cls = '✕', 'red'
            text = 'Declined' + (f' — “{detail}”' if detail else '')
        elif kind == 'question':
            icon, cls, text = '?', 'amber', f'Customer asked: “{detail}”'
        elif kind == 'billing_written':
            icon, cls, text = '✓', 'green', 'Billing lines + PDF filed on the ServiceM8 job'
        elif kind in ('writeback_error', 'send_error', 'admin_copy_failed'):
            icon, cls = '⚠', 'red'
            text = {'writeback_error': 'ServiceM8 write-back failed',
                    'send_error': 'Email failed to send',
                    'admin_copy_failed': 'Admin copy to the office failed'}[kind] \
                + (f' — {detail}' if detail else '')
        elif kind == 'variation_created':
            icon, cls, text = '⧉', 'grey', (f'Variation created ({detail})'
                                            if detail else 'Variation created')
        elif kind == 'supplier_emailed':
            icon, cls, text = '\U0001F4E6', 'blue', f'Supplier email — {detail}'
        elif kind == 'supplier_email_error':
            icon, cls, text = '\u26a0', 'red', f'Supplier email failed — {detail}'
        elif kind == 'saved_as_template':
            icon, cls, text = '★', 'grey', f'Saved as template “{detail}”'
        elif kind == 'deposit_paid':
            icon, cls = '💳', 'green'
            text = 'Deposit paid — ' + (detail.split(' · ')[0] if detail else '')
        elif kind == 'stage_paid':
            icon, cls = '💳', 'green'
            text = 'Payment received — ' + (detail.split(' · ')[0] if detail else '')
        elif kind == 'stage_sent':
            icon, cls = '✉', 'blue'
            text = 'Payment request sent — ' + (detail.split(' (')[0] if detail else '')
        elif kind.endswith('_checkout'):
            continue  # intermediate "card payment started" — too noisy to show
        elif kind in ('deposit_writeback_error', 'stage_writeback_error',
                      'deposit_checkout_error', 'stage_checkout_error',
                      'deposit_return_error', 'stage_return_error'):
            icon, cls, text = '⚠', 'red', 'Payment recording issue — ' + detail
        out.append({'icon': icon, 'cls': cls, 'text': text,
                    'at': e['at'], 'ip': e.get('ip')})
    return out


# ---- Preview & Send (Phase 6) ---------------------------------------------
# Split view: the real customer doc in an iframe (?preview=1 so it doesn't log
# a customer view) + a send panel gated by models.validate_for_send.

def _email_ctx(prop, totals=None):
    """Merge-tag values for the quote email (<Name>, <quote-no>, <company>, …)."""
    cust = (prop.get('customer_name') or '').strip()
    vu = prop.get('valid_until')
    # site/customer address (1st line + full) — best-effort from the SM8 job
    addr1, addrfull = '', ''
    ju = prop.get('sm8_job_uuid')
    if ju:
        try:
            j = sm8_writeback.client().get_job(ju) or {}
            raw = (j.get('job_address') or '').strip()
            addrfull = raw.replace('\n', ', ')
            addr1 = raw.split('\n')[0].strip().rstrip(',')
        except Exception:
            pass
    # Greeting first name: the SM8 contact we're emailing, else the billing
    # contact, else the job contact, else the customer name's first word.
    greet = ''
    if ju:
        recip = (prop.get('customer_email') or '').strip().lower()
        try:
            cons = sm8_writeback.client()._get(
                'jobcontact.json', {'$filter': "job_uuid eq '%s'" % ju}) or []
            _fn = lambda c: (c.get('first') or '').strip()
            pick = (next((c for c in cons if (c.get('email') or '').strip().lower() == recip and _fn(c)), None)
                    or next((c for c in cons if (c.get('type') or '').upper() == 'BILLING' and _fn(c)), None)
                    or next((c for c in cons if (c.get('type') or '').upper() == 'JOB' and _fn(c)), None))
            if pick:
                greet = _fn(pick)
        except Exception:
            pass
    greet = greet or (cust.split()[0] if cust else '')
    return {
        'name': greet, 'customername': cust, 'customer': cust,
        'firstname': greet,
        'company': config.COMPANY['name'], 'companyname': config.COMPANY['name'],
        'quoteno': prop.get('quote_ref') or prop.get('number'), 'number': prop.get('quote_ref') or prop.get('number'),
        'jobnumber': prop.get('sm8_job_number') or prop.get('number'),
        'total': (f"{float(totals['total']):.2f}" if totals else ''),
        'validuntil': (vu.strftime('%d %B %Y') if hasattr(vu, 'strftime') else (vu or '')),
        'phone': config.COMPANY['phone'],
        'address': addr1, 'customeraddress': addr1, 'siteaddress': addr1, 'jobaddress': addr1,
        'addressfull': addrfull, 'fulladdress': addrfull,
        'email': prop.get('customer_email') or '', 'customeremail': prop.get('customer_email') or '',
    }


def _preview_render(ctx, pid, status_code=200, **extra):
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    problems = models.validate_for_send(data)
    sent_ev = (models.latest_event(pid, 'sent')
               or models.latest_event(pid, 'marked_sent'))
    carry = {'s': request.values.get('s', ''),
             'job': request.values.get('job', ''),
             'job_uuid': request.values.get('job_uuid', ''),
             'app': request.values.get('app', '')}
    _et = models.email_template(); _ec = _email_ctx(data['proposal'], totals)
    email_subject = models.resolve_merge_tags(_et['subject'], _ec)
    email_message = models.resolve_merge_tags(_et['message'], _ec)
    _bill = (data['proposal'].get('billing_email') or '').strip()
    _to = (data['proposal'].get('customer_email') or '').strip()
    email_cc = _bill if (_bill and _bill.lower() != _to.lower()) else ''
    body = render_template('preview.html', p=data['proposal'], v=data['version'],
                           totals=totals, problems=problems, sent_ev=sent_ev,
                           email_cc=email_cc,
                           email_subject=email_subject, email_message=email_message,
                           activity=_friendly_events(models.list_events(pid, limit=30)),
                           company=config.COMPANY, base_url=config.BASE_URL,
                           carry=carry, locked=data['version']['is_locked'],
                           **extra)
    return (body, status_code) if status_code != 200 else body


@app.get('/sm8/addon/preview/<int:pid>')
def builder_preview(pid):
    ctx = _require_ctx()
    return _preview_render(ctx, pid)


def _apply_send_panel_fields(pid):
    """The send panel's To / valid-until / price-display are authoritative —
    persist any edits before validating or sending."""
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    if 'to_email' in request.form:
        to = (request.form.get('to_email') or '').strip()
        if to != (data['proposal'].get('customer_email') or '').strip():
            models.set_customer_email(pid, to or None)
    vu = (request.form.get('valid_until') or '').strip()
    if vu:
        models.set_valid_until(pid, vu)
    mode = request.form.get('price_display')
    if mode in ('line', 'subtotals', 'totals', 'hidden'):
        models.set_price_display(pid, mode)
    return models.get_by_id(pid)


QUOTE_SENT_QUEUE = '35920ab3-b7b4-45fe-92a6-2044d4cc605b'  # ServiceM8 Dispatch queue "3a. Quote Sent"


def _move_job_to_quote_sent(api, job_uuid):
    """Best-effort: drop the ServiceM8 job into the 'Quote Sent' dispatch queue
    once its quote has gone out. Never raises — a queue move must not fail a send."""
    if not job_uuid:
        return
    try:
        api.update_job(job_uuid, {'queue_uuid': QUOTE_SENT_QUEUE})
    except Exception:
        pass


def _file_quote_on_job(api, data, totals, schedule):
    """Send-time job-card filing: attach the quote PDF to the ServiceM8 job and
    write the materials list as a structured note. Returns the attachment uuid
    (None when the upload failed) — also used to attach the PDF to the email."""
    prop = data['proposal']
    pdf_bytes = pdfgen.render_pdf(data, totals, totals['chosen_ids'], None, schedule)
    fname = pdfgen.pdf_filename(prop, suffix='QUOTE')
    att_uuid = sm8_writeback.upload_pdf(api, prop['sm8_job_uuid'], pdf_bytes, fname)
    rows = materials.build(data['items'])
    if rows:
        def q(v):
            return format(v.normalize(), 'f')
        lines = '\n'.join(
            f"• {q(r['qty'])} × {r['description']}"
            + (f"  [{r['part_number']}]" if r['part_number'] else '')
            for r in rows)
        sm8_writeback.job_note(
            api, prop['sm8_job_uuid'],
            f'📦 MATERIALS — QUOTE #{prop["number"]} (as quoted, default options)\n'
            f'{lines}\n'
            f'{len(rows)} part(s) · CSV: {config.BASE_URL}/p/{prop["public_token"]}/materials.csv')
    return att_uuid


def _send_proposal(pid, staff_uuid, subject=None, message=None, cc=None):
    """Send a proposal to its customer: file the quote PDF on the ServiceM8 job,
    email the customer (PDF + accept link), copy the office, record the events and
    mark it sent. Shared by the desktop builder (builder_send) and the mobile
    quick-edit so both send identically. Returns (ok: bool, error: str | None)."""
    data = models.get_by_id(pid)
    if not data:
        return False, 'Proposal not found.'
    prop, ver = data['proposal'], data['version']
    problems = models.validate_for_send(data)
    if problems:
        msgs = '; '.join(pr.get('message', str(pr)) for pr in problems)
        return False, 'Fix before sending: ' + msgs[:300]
    subject = (subject or '').strip() or f'Quote #{prop["number"]} from {config.COMPANY["name"]}'
    message = (message or '').strip()
    link = f'{config.BASE_URL}/p/{prop["public_token"]}'
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(ver['id'], totals['total'])
    try:
        api = sm8_writeback.client()
        # file the PDF + materials note on the job first — the messaging API
        # can only attach files that already exist as job attachments
        att_uuid = _file_quote_on_job(api, data, totals, schedule)
        _et = models.email_template()
        email_heading = models.resolve_merge_tags(_et['heading'], _email_ctx(prop, totals))
        # SM8 swaps this token for the sending staff member's email signature
        sig = '<platform-user-signature />' if staff_uuid else ''
        html_body = render_template('email_quote.html', p=prop, link=link,
                                    message=message, totals=totals,
                                    heading=email_heading, signature=sig,
                                    company=config.COMPANY,
                                    company_logo=f'{config.BASE_URL}/static/logo.png',
                                    attached=bool(att_uuid))
        money_bit = (f' (£{totals["total"]:.2f} inc VAT)'
                     if prop.get('price_display') != 'hidden' else '')
        text_body = ((message + '\n\n') if message else '') + \
            (f'View and accept your quote #{prop["number"]}{money_bit} here:\n{link}\n'
             + ('\nA PDF copy of the quote is attached.\n' if att_uuid else '')
             + (f'\n{sig}' if sig else f'\n{config.COMPANY["name"]} · {config.COMPANY["phone"]}'))
        if att_uuid:
            api.send_email_with_attachment(
                to=prop['customer_email'], subject=subject,
                attachment_uuids=[att_uuid],
                html_body=html_body, text_body=text_body, staff_uuid=staff_uuid,
                reply_to=config.COMPANY['from_email'],
                related_job_uuid=prop['sm8_job_uuid'])
        else:
            api.send_email(to=prop['customer_email'], subject=subject,
                           html_body=html_body, text_body=text_body, staff_uuid=staff_uuid,
                           reply_to=config.COMPANY['from_email'],
                           related_job_uuid=prop['sm8_job_uuid'])
    except Exception as e:
        models.record_event(prop['id'], ver['id'], 'send_error', detail=str(e)[:300])
        return False, f'The email failed to send: {e}'
    # tie into the Gmail admin trail: best-effort copy to the office inbox
    # (a second explicit send — SM8's cc drops intermittently)
    admin_copied = False
    if config.ADMIN_COPY_EMAIL:
        try:
            copy_kw = dict(
                to=config.ADMIN_COPY_EMAIL,
                subject=f'[Quote copy] {subject} → {prop["customer_email"]}',
                html_body=html_body, text_body=text_body, staff_uuid=staff_uuid,
                related_job_uuid=prop['sm8_job_uuid'])
            if att_uuid:
                api.send_email_with_attachment(attachment_uuids=[att_uuid], **copy_kw)
            else:
                api.send_email(**copy_kw)
            admin_copied = True
        except Exception as e:
            models.record_event(prop['id'], ver['id'], 'admin_copy_failed', detail=str(e)[:300])
    # Cc: a reliable, separate copy to the cc address. SM8's inline cc field is
    # delivered only intermittently, so (like the office copy) send an explicit
    # second email to guarantee the cc recipient receives the quote.
    cc = (cc or '').strip()
    if cc:
        try:
            cc_kw = dict(to=cc, subject=subject, html_body=html_body,
                         text_body=text_body, staff_uuid=staff_uuid,
                         related_job_uuid=prop['sm8_job_uuid'])
            if att_uuid:
                api.send_email_with_attachment(attachment_uuids=[att_uuid], **cc_kw)
            else:
                api.send_email(**cc_kw)
        except Exception as e:
            models.record_event(prop['id'], ver['id'], 'cc_failed', detail=str(e)[:300])
    models.record_event(
        prop['id'], ver['id'], 'sent',
        detail=f'emailed to {prop["customer_email"]}'
               + (' · PDF attached + filed on job' if att_uuid
                  else ' · PDF attach failed (sent link only)')
               + (f' · copy to {config.ADMIN_COPY_EMAIL}' if admin_copied else ''))
    _move_job_to_quote_sent(api, prop['sm8_job_uuid'])
    if prop['status'] in ('draft', 'viewed', 'declined'):
        models.mark_status(pid, 'sent')
    # Capture-only feedback/learning loop: record the human-finalised snapshot
    # (+ diff vs the auto-quote original) and learn material prices into the
    # catalogue. Best-effort; never affects the send.
    try:
        from autoquote import feedback
        feedback.capture_final(pid, 'sent')
        feedback.learn_prices(pid)
    except Exception:
        pass
    return True, None


@app.post('/sm8/addon/send/<int:pid>')
def builder_send(pid):
    ctx = _require_ctx()
    _apply_send_panel_fields(pid)
    subject = (request.form.get('subject') or '').strip()
    message = (request.form.get('message') or '').strip()
    cc = (request.form.get('cc') or '').strip()
    ok, err = _send_proposal(pid, ctx.get('staff_uuid'), subject=subject, message=message, cc=cc)
    if not ok:
        code = 400 if (err or '').startswith('Fix the items') else 502
        return _preview_render(ctx, pid, status_code=code, error=err)
    return _preview_render(ctx, pid, sent_now=True)


@app.post('/sm8/addon/accept-behalf/<int:pid>')
def builder_accept_behalf(pid):
    """Quotient's 'Accept on behalf': the customer agreed by phone/email/PO —
    runs the exact accept pipeline (lock, PDF, billing) with basis recorded as
    on_behalf, against the quote's current default selection."""
    ctx = _require_ctx()
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    if data['version']['is_locked'] or data['version']['state'] == 'accepted':
        return _preview_render(ctx, pid, error='Already accepted and locked.')
    name = (request.form.get('customer_name') or '').strip()
    if not name:
        return _preview_render(ctx, pid, status_code=400,
                               error='Type the customer’s name to accept on their behalf.')
    ref = (request.form.get('reference') or '').strip()[:100] or None
    note = (request.form.get('note') or '').strip()[:2000] or None
    basis = f'on_behalf:{ref}' if ref else 'on_behalf'
    _finalise_accept(data, signature=name, basis=basis, ip=client_ip(),
                     comments=note, order_ref=ref)
    return _preview_render(ctx, pid, accepted_now=True)


@app.post('/sm8/addon/variation/<int:pid>')
def builder_variation(pid):
    """The locked banner's promise: a new editable draft version of an
    accepted quote (same number + customer link); the accepted version and
    its PDF stay frozen as the legal record."""
    _require_ctx()
    new_vid = models.create_variation(pid)
    if not new_vid:
        abort(404)
    return redirect(_builder_url(pid))


@app.post('/sm8/addon/proposal/copy')
def addon_proposal_copy():
    """Quotient 'Copy to New Quote' — straight into the new draft's builder."""
    _require_ctx()
    new_pid = models.duplicate_proposal(int(request.form['proposal_id']))
    if not new_pid:
        abort(404)
    return redirect(_builder_url(new_pid))


@app.post('/sm8/addon/proposal/copy-to-job')
def addon_proposal_copy_to_job():
    """Copy a quote onto ANOTHER job — the operator types the target job number."""
    ctx = _require_ctx()
    pid = int(request.form['proposal_id'])
    target = (request.form.get('target_job') or '').strip()
    if not target:
        # blank job # → duplicate onto THIS job (Quotient 'copy to new quote')
        new_pid = models.duplicate_proposal(pid)
        if not new_pid:
            abort(404)
        return redirect(_builder_url(new_pid))
    job = _resolve_job(ctx)
    api = sm8_writeback.client()
    jobs = api.list_jobs_by_number(target)
    if not jobs:
        return _addon_render(ctx, job, error=f'No job #{target} found in ServiceM8.'), 404
    j = jobs[0]
    cust, email = '', ''
    try:
        cust = (api.get_company(j.get('company_uuid', '')) or {}).get('name', '') or ''
        email = api.get_primary_contact_email(j.get('company_uuid', '')) or ''
    except Exception:
        pass
    to_job = {'uuid': j['uuid'], 'number': str(j.get('generated_job_id') or target),
              'customer_name': cust, 'customer_email': email}
    new_pid = models.duplicate_proposal(pid, to_job=to_job)
    if not new_pid:
        abort(404)
    return redirect(_builder_url(new_pid))


@app.post('/sm8/addon/mark-sent/<int:pid>')
def builder_mark_sent(pid):
    ctx = _require_ctx()
    data = _apply_send_panel_fields(pid)
    prop, ver = data['proposal'], data['version']
    # still file the PDF + materials note on the job — only the email is skipped
    att_uuid = None
    try:
        api = sm8_writeback.client()
        totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
        schedule = models.schedule_for(ver['id'], totals['total'])
        att_uuid = _file_quote_on_job(api, data, totals, schedule)
        _move_job_to_quote_sent(api, prop['sm8_job_uuid'])
    except Exception as e:
        models.record_event(prop['id'], ver['id'], 'writeback_error',
                            detail=str(e)[:300])
    models.record_event(prop['id'], ver['id'], 'marked_sent',
                        detail='marked as sent without emailing'
                               + (' · PDF + materials filed on job' if att_uuid else ''))
    if prop['status'] in ('draft', 'viewed', 'declined'):
        models.mark_status(pid, 'sent')
    return _preview_render(ctx, pid, sent_now=True, marked=True)


@app.post('/sm8/addon/proposal/delete')
def addon_proposal_delete():
    _require_ctx()
    # one id (row bin) or several (multi-select) — drafts/viewed only, enforced
    # per id inside models.delete_proposal. Deletion cascades the whole record,
    # so leave a forensic trace in the journal first.
    for pid in request.form.getlist('proposal_id'):
        if str(pid).isdigit():
            data = models.get_by_id(int(pid))
            if data and models.delete_proposal(int(pid)):
                p = data['proposal']
                print(f"DELETED proposal #{p['number']} (id {p['id']}, "
                      f"job {p['sm8_job_number']}, status {p['status']}, "
                      f"title {p['title']!r}) by {client_ip()}", flush=True)
    from urllib.parse import urlencode
    q = {k: v for k, v in {'s': request.form.get('s'), 'job': request.form.get('job'),
                           'job_uuid': request.form.get('job_uuid')}.items() if v}
    return redirect('/sm8/addon' + (('?' + urlencode(q)) if q else ''))


@app.post('/sm8/addon/section/rename')
def builder_section_rename():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.rename_section(pid, request.form.get('old') or None,
                          (request.form.get('name') or '').strip() or None)
    return _saved(pid)


@app.post('/sm8/addon/section/meta')
def builder_section_meta():
    """Save a section's customer-facing description and/or its 'combine into one
    line' toggle. Posted by the builder section header (autosaves)."""
    _require_ctx()
    pid = int(request.form['proposal_id'])
    desc = request.form.get('description')
    bundle = None
    if 'bundle' in request.form or request.form.get('bundle_present') == '1':
        bundle = (request.form.get('bundle') == 'on')
    models.set_section_meta(pid, request.form.get('section') or None,
                            description=desc, bundle=bundle)
    return _saved(pid)


@app.post('/sm8/addon/section/move')
def builder_section_move():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.move_section(pid, request.form.get('section') or None,
                        request.form.get('direction', 'up'))
    return redirect(_builder_url(pid))


@app.post('/sm8/addon/catalog/add')
def builder_catalog_add():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    item = catalog.get(int(request.form['catalog_id']))
    if item:
        try:
            qty = float(request.form.get('qty') or 1)
        except ValueError:
            qty = 1
        models.add_item(pid, catalog.as_line(item, qty=qty))
    return redirect(_builder_url(pid))


@app.post('/sm8/addon/pack/add')
def builder_pack_add():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    pack_id = request.form.get('pack_id') or request.form.get('pack')
    if pack_id and not str(pack_id).isdigit():   # accept a legacy code key too
        pack_id = packlib.db_pack_by_key(pack_id)
    if pack_id:
        try:
            qty = float(request.form.get('quantity') or 1)
        except ValueError:
            qty = 1
        mode = request.form.get('mode', 'bundle')
        vr = (request.form.get('vat_rate') or '').strip()
        vat = float(vr) if vr else None
        for it in packlib.resolve_pack(int(pack_id), quantity=qty, vat_rate=vat, mode=mode):
            models.add_item(pid, it)
    return redirect(_builder_url(pid))


@app.post('/sm8/addon/stage/add')
def builder_stage_add():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.add_stage(pid, {
        'name': request.form.get('name') or 'Payment',
        'description': request.form.get('description') or None,
        'calc_type': request.form.get('calc_type', 'pct_total'),
        'value': request.form.get('value') or 0,
        'is_grant': request.form.get('is_grant') == 'on',
    })
    return redirect(_builder_url(pid) + '#stages')


@app.post('/sm8/addon/stage/update')
def builder_stage_update():
    _require_ctx()
    sid = int(request.form['stage_id'])
    pid = models.stage_proposal_id(sid)
    models.update_stage(sid, {
        'name': request.form.get('name') or 'Payment',
        'description': request.form.get('description') or None,
        'calc_type': request.form.get('calc_type', 'pct_total'),
        'value': request.form.get('value') or 0,
        'is_grant': request.form.get('is_grant') == 'on',
    })
    return _saved(pid)


@app.post('/sm8/addon/stage/delete')
def builder_stage_delete():
    _require_ctx()
    sid = int(request.form['stage_id'])
    pid = models.stage_proposal_id(sid)
    models.delete_stage(sid)
    return redirect(_builder_url(pid) + '#stages')


@app.post('/sm8/addon/stage/move')
def builder_stage_move():
    _require_ctx()
    sid = int(request.form['stage_id'])
    pid = models.stage_proposal_id(sid)
    models.move_stage(sid, request.form.get('direction', 'up'))
    return redirect(_builder_url(pid) + '#stages')


@app.post('/sm8/addon/stage/template')
def builder_stage_template():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    tid = request.form.get('template_id', '')
    if tid.isdigit():
        models.apply_schedule_template_id(pid, int(tid))
    return redirect(_builder_url(pid) + '#stages')


# ---- org settings: saved quote templates ("Copy to Template") --------------

@app.post('/sm8/addon/template/save')
def addon_template_save():
    ctx = _require_ctx()
    pid = int(request.form['proposal_id'])
    tid = models.create_template_from_proposal(pid, request.form.get('name'))
    if not tid:
        abort(404)
    tpl = models.get_org_template(tid)
    models.record_event(pid, models.get_by_id(pid)['version']['id'],
                        'saved_as_template', detail=tpl['name'])
    return _preview_render(ctx, pid, tpl_saved=tpl['name'])


@app.get('/sm8/addon/org/settings')
def org_settings_page():
    _require_ctx()
    return render_template('org_settings.html', carry=_org_carry())


@app.get('/sm8/addon/org/templates')
def org_templates_page():
    _require_ctx()
    return render_template('org_templates.html', tpls=models.list_org_templates(),
                           expiry_days=models.default_expiry_days(),
                           schedules=models.list_schedule_templates(),
                           company=config.COMPANY, carry=_org_carry())


@app.get('/sm8/addon/org/email')
def org_email_page():
    _require_ctx()
    return render_template('org_email.html', et=models.email_template(),
                           company=config.COMPANY, carry=_org_carry(),
                           saved=(request.args.get('saved') == '1'))


@app.post('/sm8/addon/org/email')
def org_email_save():
    _require_ctx()
    models.set_email_template({
        'subject': (request.form.get('subject') or '').strip() or models.EMAIL_TPL_DEFAULTS['email_subject'],
        'heading': (request.form.get('heading') or '').strip() or models.EMAIL_TPL_DEFAULTS['email_heading'],
        'message': request.form.get('message'),
    })
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    q['saved'] = '1'
    return redirect('/sm8/addon/org/email?' + urlencode(q))


@app.post('/sm8/addon/org/email/reset')
def org_email_reset():
    _require_ctx()
    for k, v in models.EMAIL_TPL_DEFAULTS.items():
        models.set_org_setting(k, v)
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return redirect('/sm8/addon/org/email' + (('?' + urlencode(q)) if q else ''))


def _aq_num(v):
    v = (v or '').strip()
    if v == '':
        return None
    try:
        from decimal import Decimal as _D
        return _D(v)
    except Exception:
        return None


@app.get('/sm8/addon/org/autoquote')
def org_autoquote_page():
    _require_ctx()
    import autoquote_settings as aq
    g = aq.get_global()
    tpls = []
    for t in models.list_org_templates():
        row = aq.get_for_template(t['id']) or {}
        tpls.append({'id': t['id'], 'name': t['name'],
                     'enabled': row.get('enabled') is True,
                     'level': row.get('automation_level') or '',
                     'margin': row.get('parts_margin_pct')})
    import autoquote_triggers as atr
    tname = {t['id']: t['name'] for t in models.list_org_templates()}
    triggers = []
    for tr in atr.list_triggers():
        triggers.append({'id': tr['id'], 'name': tr['name'], 'enabled': tr['enabled'],
                         'priority': tr['priority'], 'when': atr.describe(tr),
                         'template_name': tname.get(tr.get('template_id'), 'Repair (default)'),
                         'level': tr.get('automation_level') or '(template default)'})
    return render_template('org_autoquote.html', g=g, tpls=tpls, triggers=triggers,
                           suppliers=supplierlib.list_suppliers(active_only=False),
                           rfq_templates=SUPPLIER_TEMPLATES,
                           company=config.COMPANY, carry=_org_carry(),
                           saved=(request.args.get('saved') == '1'))


@app.post('/sm8/addon/org/autoquote/global')
def org_autoquote_global():
    _require_ctx()
    import autoquote_settings as aq
    f = request.form
    aq.save(0, {
        'enabled': f.get('enabled') == 'on',
        'automation_level': f.get('automation_level') or 'draft',
        'parts_margin_pct': _aq_num(f.get('parts_margin_pct')),
        'trust_websearch': f.get('trust_websearch') == 'on',
        'add_parts_to_db': f.get('add_parts_to_db') == 'on',
        'new_wo_on_completed': f.get('new_wo_on_completed') == 'on',
        'notify_admin': f.get('notify_admin') == 'on',
        'rfq_supplier_id': int(f['rfq_supplier_id']) if (f.get('rfq_supplier_id') or '').isdigit() else None,
        'rfq_email_template': f.get('rfq_email_template') or 'price',
        'valid_until_days': int(f['valid_until_days']) if (f.get('valid_until_days') or '').isdigit() else 30,
        'trigger_flags': ','.join(f.getlist('trigger_flags')),
    })
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    q['saved'] = '1'
    return redirect('/sm8/addon/org/autoquote?' + urlencode(q))


@app.post('/sm8/addon/org/autoquote/template')
def org_autoquote_template():
    _require_ctx()
    import autoquote_settings as aq
    f = request.form
    aq.save(int(f['template_id']), {
        'enabled': f.get('enabled') == 'on',
        'automation_level': (f.get('automation_level') or None),
        'parts_margin_pct': _aq_num(f.get('parts_margin_pct')),
    })
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    q['saved'] = '1'
    return redirect('/sm8/addon/org/autoquote?' + urlencode(q))


@app.get('/sm8/addon/org/autoquote/trigger/<int:tid>')
def org_autoquote_trigger_edit(tid):
    _require_ctx()
    import autoquote_triggers as atr
    import autoquote_forms as aqf
    t = atr.get_trigger(tid) if tid else None
    cond_pairs = []
    if t:
        import json as _json
        _c = t.get('conditions')
        if isinstance(_c, str):
            try:
                _c = _json.loads(_c or '[]')
            except Exception:
                _c = []
        cond_pairs = [{'field': c.get('field', ''), 'value': c.get('value', '')}
                      for c in (_c or [])]
    return render_template('org_autoquote_trigger.html', t=(t or {}), tid=tid,
                           cond_text=(atr.conditions_to_text(t['conditions']) if t else ''),
                           cond_pairs=cond_pairs,
                           templates=models.list_org_templates(),
                           forms=aqf.list_forms(),
                           company=config.COMPANY, carry=_org_carry())


@app.get('/sm8/addon/org/autoquote/form-fields')
def org_autoquote_form_fields():
    """JSON: fields (+ value suggestions) for a form, for the trigger editor's
    dynamic dropdowns. Auth via the same signed context as its sibling routes."""
    _require_ctx()
    import autoquote_forms as aqf
    form_uuid = (request.args.get('form_uuid') or '').strip()
    return jsonify({'fields': aqf.form_fields(form_uuid)})


@app.get('/sm8/addon/org/autoquote/refresh-forms')
def org_autoquote_refresh_forms():
    """Clear the cached SM8 forms/fields so a newly added form or field shows
    immediately. The ~5-min auto-refresh still runs the rest of the time."""
    _require_ctx()
    import autoquote_forms as aqf
    aqf.clear_cache()
    ref = request.referrer or ''
    if '/sm8/addon/' in ref:
        return redirect(ref)
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return redirect('/sm8/addon/org/autoquote?' + urlencode(q))


@app.post('/sm8/addon/org/autoquote/trigger/save')
def org_autoquote_trigger_save():
    _require_ctx()
    import autoquote_triggers as atr
    f = request.form
    fields = {
        'name': (f.get('name') or 'Trigger').strip(),
        'enabled': f.get('enabled') == 'on',
        'priority': int(f['priority']) if (f.get('priority') or '').lstrip('-').isdigit() else 100,
        'form_uuid': (f.get('form_uuid') or '').strip() or None,
        'conditions': atr.parse_conditions_text(f.get('conditions')),
        'match_category': (f.get('match_category') or '').strip() or None,
        'match_status': (f.get('match_status') or '').strip() or None,
        'template_id': int(f['template_id']) if (f.get('template_id') or '').isdigit() else None,
        'automation_level': (f.get('automation_level') or '').strip() or None,
    }
    tid = int(f['tid']) if (f.get('tid') or '').isdigit() and int(f['tid']) > 0 else None
    atr.save_trigger(fields, tid)
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    q['saved'] = '1'
    return redirect('/sm8/addon/org/autoquote?' + urlencode(q))


@app.post('/sm8/addon/org/autoquote/trigger/delete')
def org_autoquote_trigger_delete():
    _require_ctx()
    import autoquote_triggers as atr
    if (request.form.get('tid') or '').isdigit():
        atr.delete_trigger(int(request.form['tid']))
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    q['saved'] = '1'
    return redirect('/sm8/addon/org/autoquote?' + urlencode(q))


@app.get('/sm8/addon/org/terms')
def org_terms_page():
    _require_ctx()
    return render_template('org_terms.html', blocks=models.standard_terms(),
                           files_by_block=models.terms_files_by_block(None),
                           template_id='',
                           company=config.COMPANY, carry=_org_carry(),
                           saved=(request.args.get('saved') == '1'))


@app.post('/sm8/addon/org/terms')
def org_terms_save():
    _require_ctx()
    ids = request.form.getlist('block_id')
    heads = request.form.getlist('heading')
    bodies = request.form.getlist('body')
    blocks = [{'id': i, 'heading': h, 'body': b}
              for i, h, b in zip(ids, heads, bodies)]
    models.set_standard_terms(blocks)
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    q['saved'] = '1'
    return redirect('/sm8/addon/org/terms?' + urlencode(q))


@app.post('/sm8/addon/org/terms/reset')
def org_terms_reset():
    _require_ctx()
    models.set_org_setting('standard_terms', '')
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return redirect('/sm8/addon/org/terms' + (('?' + urlencode(q)) if q else ''))


@app.post('/sm8/addon/org/templates/schedule')
def org_template_schedule():
    _require_ctx()
    tid = int(request.form['template_id'])
    sid = request.form.get('schedule_template_id', '')
    models.set_org_template_schedule(tid, int(sid) if sid.isdigit() and int(sid) > 0 else None)
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return redirect('/sm8/addon/org/templates' + (('?' + urlencode(q)) if q else ''))


@app.post('/sm8/addon/org/settings/expiry')
def org_setting_expiry():
    _require_ctx()
    days = (request.form.get('days') or '').strip()
    if days.isdigit() and 1 <= int(days) <= 365:
        models.set_org_setting('default_expiry_days', int(days))
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return redirect('/sm8/addon/org/templates' + (('?' + urlencode(q)) if q else ''))


@app.post('/sm8/addon/org/templates/rename')
def org_template_rename():
    _require_ctx()
    models.rename_org_template(int(request.form['template_id']),
                               request.form.get('name'))
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return redirect('/sm8/addon/org/templates' + (('?' + urlencode(q)) if q else ''))


@app.post('/sm8/addon/org/templates/delete')
def org_template_delete():
    _require_ctx()
    models.delete_org_template(int(request.form['template_id']))
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return redirect('/sm8/addon/org/templates' + (('?' + urlencode(q)) if q else ''))


# ---- org settings: payment-schedule templates (Phase 5b) -------------------

def _org_carry():
    return {'s': request.values.get('s', ''),
            'job': request.values.get('job', ''),
            'job_uuid': request.values.get('job_uuid', '')}


def _org_url(path=''):
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return f'/sm8/addon/org/schedules{path}' + (('?' + urlencode(q)) if q else '')


@app.get('/sm8/addon/org/schedules')
def org_schedules():
    _require_ctx()
    return render_template('org_schedules.html', tpls=models.list_schedule_templates(),
                           company=config.COMPANY, carry=_org_carry())


@app.post('/sm8/addon/org/schedules/new')
def org_schedule_new():
    _require_ctx()
    tid = models.create_schedule_template()
    return redirect(_org_url(f'/{tid}'))


SAMPLE_TOTAL = 10000  # the editor previews stage amounts against this figure


def _org_tpl_render(tid, **extra):
    tpl = models.get_schedule_template(tid)
    if not tpl:
        abort(404)
    computed = models.compute_schedule(SAMPLE_TOTAL, tpl['stages'])
    stages = [dict(s, amount=c['amount'], basis=c['basis'])
              for s, c in zip(tpl['stages'], computed['rows'])]
    return render_template('org_schedule_edit.html', tpl=tpl, stages=stages,
                           sample_total=SAMPLE_TOTAL, sched_total=computed['total'],
                           company=config.COMPANY, carry=_org_carry(), **extra)


@app.get('/sm8/addon/org/schedules/<int:tid>')
def org_schedule_edit(tid):
    _require_ctx()
    return _org_tpl_render(tid)


def _tpl_saved(tid):
    """Autosave reply for the template editor: fresh sample amounts."""
    if _wants_json():
        tpl = models.get_schedule_template(tid)
        if not tpl:
            return jsonify({'ok': False})
        computed = models.compute_schedule(SAMPLE_TOTAL, tpl['stages'])
        m = pdfgen._money
        return jsonify({'ok': True,
                        'amounts': [m(r['amount']) for r in computed['rows']],
                        'total': m(computed['total']),
                        'warning': tpl['warning'] or ''})
    return redirect(_org_url(f'/{tid}'))


@app.post('/sm8/addon/org/schedules/rename')
def org_schedule_rename():
    _require_ctx()
    tid = int(request.form['template_id'])
    models.rename_schedule_template(tid, request.form.get('name'))
    return _tpl_saved(tid)


@app.post('/sm8/addon/org/schedules/duplicate')
def org_schedule_duplicate():
    _require_ctx()
    new_id = models.duplicate_schedule_template(int(request.form['template_id']))
    return redirect(_org_url(f'/{new_id}' if new_id else ''))


@app.post('/sm8/addon/org/schedules/default')
def org_schedule_default():
    _require_ctx()
    models.set_default_schedule_template(int(request.form['template_id']))
    return redirect(_org_url())


@app.post('/sm8/addon/org/schedules/delete')
def org_schedule_delete():
    _require_ctx()
    models.delete_schedule_template(int(request.form['template_id']))
    return redirect(_org_url())


@app.post('/sm8/addon/org/stage/add')
def org_stage_add():
    _require_ctx()
    tid = int(request.form['template_id'])
    models.add_template_stage(tid, {
        'name': request.form.get('name') or 'Payment',
        'description': request.form.get('description') or None,
        'calc_type': request.form.get('calc_type', 'pct_total'),
        'value': request.form.get('value') or 0,
        'is_grant': request.form.get('is_grant') == 'on',
    })
    return redirect(_org_url(f'/{tid}') + '#stages')


@app.post('/sm8/addon/org/stage/update')
def org_stage_update():
    _require_ctx()
    sid = int(request.form['stage_id'])
    tid = models.template_stage_template_id(sid)
    models.update_template_stage(sid, {
        'name': request.form.get('name') or 'Payment',
        'description': request.form.get('description') or None,
        'calc_type': request.form.get('calc_type', 'pct_total'),
        'value': request.form.get('value') or 0,
        'is_grant': request.form.get('is_grant') == 'on',
    })
    return _tpl_saved(tid)


@app.post('/sm8/addon/org/stage/delete')
def org_stage_delete():
    _require_ctx()
    sid = int(request.form['stage_id'])
    tid = models.template_stage_template_id(sid)
    models.delete_template_stage(sid)
    return redirect(_org_url(f'/{tid}') + '#stages')


@app.post('/sm8/addon/org/stage/move')
def org_stage_move():
    _require_ctx()
    sid = int(request.form['stage_id'])
    tid = models.template_stage_template_id(sid)
    models.move_template_stage(sid, request.form.get('direction', 'up'))
    return redirect(_org_url(f'/{tid}') + '#stages')


@app.post('/sm8/addon/stage/reset')
def builder_stage_reset():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.reset_stages(pid)
    models.ensure_stages(pid)
    return redirect(_builder_url(pid) + '#stages')


def _builder_url(pid):
    from urllib.parse import urlencode
    q = {k: v for k, v in {'s': request.form.get('s'), 'job': request.form.get('job'),
                           'job_uuid': request.form.get('job_uuid')}.items() if v}
    return f'/sm8/addon/edit/{pid}' + (('?' + urlencode(q)) if q else '')


# ---- component swap (change the boiler / pipe on a pack line in one click) -

@app.post('/sm8/addon/item/component/swap')
def builder_component_swap():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.swap_component(int(request.form['item_id']),
                          int(request.form['component_id']),
                          int(request.form['catalog_id']))
    return _saved(pid)




# ---------------------------------------------------------------------------
# Materials editor — a standalone page (reached from the builder) to edit the
# proposal's MATERIALS / supplier order list. Pack components are editable
# here. Pricing rule: a LINE carries the price; a COMPONENT does not. So
# editing a line's qty/price (or adding/removing a line) changes the customer
# quote total, while editing a component only changes the materials/order list.
# ---------------------------------------------------------------------------

# Lines in these sections are never materials to order (they're labour/admin).
_MATERIALS_SKIP_SECTIONS = {'Labour'}


def _is_material_line(it, section_heading):
    """A priced line that belongs on the materials/order editor: any non-text,
    non-labour 'price' line. Pack lines (with components) always qualify. We
    deliberately include heat-pump sections (Hot Water / Underfloor Heating /
    Radiators) that materials.MATERIAL_SECTIONS omits."""
    if it.get('item_type') != 'price':
        return False
    if (section_heading or '') in _MATERIALS_SKIP_SECTIONS:
        return False
    if materials._is_labour(it):
        return False
    return True


def _materials_groups(data):
    """[{heading, lines}] — pricing sections that contain at least one material
    line, in builder order, each line carrying its components."""
    groups = []
    for sec in data.get('sections', []):
        if sec.get('kind') == 'text':
            continue
        lines = [it for it in (sec.get('items') or [])
                 if _is_material_line(it, sec.get('heading'))]
        if lines:
            groups.append({'heading': sec.get('heading') or '', 'lines': lines})
    return groups


def _materials_url(pid):
    """Redirect back to the materials editor, carrying the SM8 ctx params."""
    from urllib.parse import urlencode
    q = {k: v for k, v in {'s': request.form.get('s'), 'job': request.form.get('job'),
                           'job_uuid': request.form.get('job_uuid')}.items() if v}
    return f'/sm8/addon/materials/{pid}' + (('?' + urlencode(q)) if q else '')


@app.get('/sm8/addon/materials/<int:pid>')
def materials_edit(pid):
    """The materials/order editor for one proposal (opened from the builder)."""
    _require_ctx()
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    carry = {'s': request.values.get('s', ''),
             'job': request.values.get('job', ''),
             'job_uuid': request.values.get('job_uuid', '')}
    return render_template('org_materials_edit.html',
                           p=data['proposal'], v=data['version'],
                           groups=_materials_groups(data),
                           locked=data['version']['is_locked'],
                           base_url=config.BASE_URL, carry=carry)


# ---- component edits (order list only — do NOT change the quote price) -----

@app.post('/sm8/addon/materials/component/qty')
def materials_component_qty():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.set_component_qty(int(request.form['component_id']),
                             request.form.get('qty') or 0)
    return redirect(_materials_url(pid))


@app.post('/sm8/addon/materials/component/delete')
def materials_component_delete():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.delete_component(int(request.form['component_id']))
    return redirect(_materials_url(pid))


@app.post('/sm8/addon/materials/component/add')
def materials_component_add():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.add_component(int(request.form['item_id']),
                         request.form.get('heading') or '',
                         qty=request.form.get('qty') or 1,
                         part_number=request.form.get('part_number') or None)
    return redirect(_materials_url(pid))


@app.post('/sm8/addon/materials/reprice')
def materials_reprice():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    res = models.reprice_pack(int(request.form['item_id']))
    if res.get('ok'):
        msg = f"Repriced pack to £{res['new_price']:.2f} from its components."
    elif res.get('reason') == 'unpriced':
        u = res['unpriced']
        msg = (f"Couldn't reprice: {len(u)} part(s) not in your catalogue "
               f"({', '.join(u[:3])}{'…' if len(u) > 3 else ''}). Price them in the catalogue, "
               f"then reprice (would be £{res['would_be']:.2f}). Pack price left unchanged.")
    else:
        msg = 'Could not reprice this pack.'
    from urllib.parse import quote
    return redirect(_materials_url(pid) + '&msg=' + quote(msg))


# ---- line edits (these DO change the quote total) — reuse models.* item ops,
#      but redirect back to the materials page instead of the builder ---------

@app.post('/sm8/addon/materials/line/update')
def materials_line_update():
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = int(request.form.get('proposal_id') or 0) or models.item_proposal_id(item_id)
    fields = {}
    if 'qty' in request.form:
        fields['qty'] = request.form.get('qty') or 1
    if 'unit_price' in request.form:
        fields['unit_price'] = request.form.get('unit_price') or 0
    if 'heading' in request.form:
        fields['heading'] = request.form.get('heading') or ''
    if 'item_code' in request.form:
        fields['item_code'] = request.form.get('item_code') or None
    if fields:
        models.update_item(item_id, fields)
    return redirect(_materials_url(pid))


@app.post('/sm8/addon/materials/line/add')
def materials_line_add():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    models.add_item(pid, {
        'section': request.form.get('section') or None,
        'item_type': 'price',
        'heading': request.form.get('heading') or '',
        'item_code': request.form.get('item_code') or None,
        'qty': request.form.get('qty') or 1,
        'unit_price': request.form.get('unit_price') or 0,
        'vat_rate': 20,
    })
    return redirect(_materials_url(pid))


@app.post('/sm8/addon/materials/line/delete')
def materials_line_delete():
    _require_ctx()
    item_id = int(request.form['item_id'])
    pid = int(request.form.get('proposal_id') or 0) or models.item_proposal_id(item_id)
    models.delete_item(item_id)
    return redirect(_materials_url(pid))


# ---- org settings: material packs (the pack builder) ----------------------

def _packs_url(path=''):
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return f'/sm8/addon/org/packs{path}' + (('?' + urlencode(q)) if q else '')


@app.get('/sm8/addon/org/packs')
def org_packs():
    _require_ctx()
    return render_template('org_packs.html',
                           packs=packlib.list_db_packs(active_only=False),
                           company=config.COMPANY, carry=_org_carry())


@app.post('/sm8/addon/org/packs/new')
def org_pack_new():
    _require_ctx()
    return redirect(_packs_url(f'/{packlib.create_pack()}'))


def _pack_edit_render(pack_id, **extra):
    pack = packlib.get_db_pack(pack_id)
    if not pack:
        abort(404)
    for m in pack['members']:
        if m.get('catalog_item_id'):
            cost, price = packlib._member_cost_price(m)
            m['live_cost'], m['live_price'] = float(cost), float(price)
    preview = packlib.resolve_pack(pack_id, quantity=(pack.get('min_qty') or 1))
    other_packs = [p for p in packlib.list_db_packs(active_only=False)
                   if p['id'] != pack_id]
    return render_template('org_pack_edit.html', pack=pack, preview=preview,
                           other_packs=other_packs, company=config.COMPANY,
                           carry=_org_carry(), **extra)


def _pack_saved(pack_id):
    if _wants_json():
        pack = packlib.get_db_pack(pack_id)
        if not pack:
            return jsonify({'ok': False})
        preview = packlib.resolve_pack(pack_id, quantity=(pack.get('min_qty') or 1))
        sell = sum(float(l['unit_price']) for l in preview)
        cost = sum(float(l['cost_price']) for l in preview)
        return jsonify({'ok': True, 'sell': pdfgen._money(sell),
                        'cost': pdfgen._money(cost)})
    return redirect(_packs_url(f'/{pack_id}'))


@app.get('/sm8/addon/org/packs/<int:pack_id>')
def org_pack_edit(pack_id):
    _require_ctx()
    return _pack_edit_render(pack_id)


@app.post('/sm8/addon/org/packs/update')
def org_pack_update():
    _require_ctx()
    pid = int(request.form['pack_id'])
    fields = {}
    for k in ('name', 'description', 'section', 'unit', 'pricing_mode'):
        if k in request.form:
            fields[k] = request.form.get(k) or None
    for k in ('min_qty', 'flat_sell_price', 'vat_rate'):
        if k in request.form:
            v = (request.form.get(k) or '').strip()
            fields[k] = float(v) if v else None
    if 'active' in request.form:
        fields['active'] = request.form.get('active') == 'on'
    packlib.update_pack(pid, fields)
    return _pack_saved(pid)


@app.post('/sm8/addon/org/packs/delete')
def org_pack_delete():
    _require_ctx()
    packlib.delete_pack(int(request.form['pack_id']))
    return redirect(_packs_url())


@app.post('/sm8/addon/org/packs/duplicate')
def org_pack_duplicate():
    _require_ctx()
    new_id = packlib.duplicate_pack(int(request.form['pack_id']))
    return redirect(_packs_url(f'/{new_id}' if new_id else ''))


@app.post('/sm8/addon/org/packs/member/add')
def org_pack_member_add():
    _require_ctx()
    pid = int(request.form['pack_id'])
    m = {'qty': request.form.get('qty') or 1,
         'heading': request.form.get('heading') or None,
         'swap_group': request.form.get('swap_group') or None}
    cid = (request.form.get('catalog_id') or '').strip()
    child = (request.form.get('child_pack_id') or '').strip()
    if cid.isdigit():
        m['catalog_item_id'] = int(cid)
    elif child.isdigit():
        m['child_pack_id'] = int(child)
        m['as_section'] = True
    else:
        return redirect(_packs_url(f'/{pid}') + '#members')
    sl = (request.form.get('stock_length') or '').strip()
    if sl:
        m['stock_length'] = float(sl)
    packlib.add_pack_member(pid, m)
    return redirect(_packs_url(f'/{pid}') + '#members')


@app.post('/sm8/addon/org/packs/member/update')
def org_pack_member_update():
    _require_ctx()
    mid = int(request.form['member_id'])
    pid = packlib.member_pack_id(mid)
    fields = {}
    if 'heading' in request.form:
        fields['heading'] = request.form.get('heading') or None
    if 'qty' in request.form:
        fields['qty'] = request.form.get('qty') or 1
    for k in ('stock_length', 'margin_pct'):
        if k in request.form:
            v = (request.form.get(k) or '').strip()
            fields[k] = float(v) if v else None
    if 'swap_group' in request.form:
        fields['swap_group'] = request.form.get('swap_group') or None
    if 'as_section' in request.form:
        fields['as_section'] = request.form.get('as_section') == 'on'
    packlib.update_pack_member(mid, fields)
    return _pack_saved(pid)


@app.post('/sm8/addon/org/packs/member/delete')
def org_pack_member_delete():
    _require_ctx()
    mid = int(request.form['member_id'])
    pid = packlib.member_pack_id(mid)
    packlib.delete_pack_member(mid)
    return redirect(_packs_url(f'/{pid}') + '#members')


@app.post('/sm8/addon/org/packs/member/move')
def org_pack_member_move():
    _require_ctx()
    mid = int(request.form['member_id'])
    pid = packlib.member_pack_id(mid)
    packlib.move_pack_member(mid, request.form.get('direction', 'up'))
    return redirect(_packs_url(f'/{pid}') + '#members')


# ---- Stripe deposit collection (gated on PROPOSALS_STRIPE_SECRET_KEY) -------
# Self-contained Blueprint in deposit_routes.py; inert until the Stripe key
# is set in /etc/shs-proposals.env. See DEPOSITS_STRIPE.md.
import deposit_routes  # noqa: E402
deposit_routes.register(app)

import template_admin_routes  # noqa: E402
template_admin_routes.register(app)

import priceitems_routes  # noqa: E402
priceitems_routes.register(app)

import terms_files_routes  # noqa: E402
terms_files_routes.register(app)

import mobile_edit  # noqa: E402
app.register_blueprint(mobile_edit.bp)
import mobile_dash  # noqa: E402
app.register_blueprint(mobile_dash.bp)


# ---- supplier materials: price-request / order emails ---------------------
# The four ServiceM8 "Materials" email templates on the SHS account. We fetch
# the chosen template, substitute {vendor.name}, append the live materials
# table, and send via the Messaging API (job-linked so {job.*} tokens render
# and the email is filed on the job diary).
SUPPLIER_TEMPLATES = [
    ('price',         'Price request',                '8d3bec12-66bf-461f-8af4-2044dfaafadb'),
    ('order_collect', 'Order — to be collected',      '945dc275-35d8-4f0b-9bbe-2044d337fd8b'),
    ('order_job',     'Order — delivered to job',     '24a24d7f-910d-4471-bd99-2044d9f146bb'),
    ('order_office',  'Order — delivered to office',  'eea3cda8-a2b2-42d7-b797-2044d0663a8b'),
]


def _supplier_send_render(pid, status_code=200, **extra):
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    rows = materials.build(data['items'])
    return render_template('supplier_send.html', p=data['proposal'],
                           rows=rows, table=materials.to_html(rows),
                           suppliers=supplierlib.list_suppliers(active_only=True),
                           templates=SUPPLIER_TEMPLATES, company=config.COMPANY,
                           carry=_org_carry(), **extra), status_code


@app.get('/sm8/addon/supplier/send/<int:pid>')
def supplier_send_form(pid):
    _require_ctx()
    return _supplier_send_render(pid)


@app.post('/sm8/addon/supplier/send/<int:pid>')
def supplier_send(pid):
    import html as _html
    ctx = _require_ctx()
    data = models.get_by_id(pid)
    if not data:
        abort(404)
    prop, ver = data['proposal'], data['version']
    rows = materials.build(data['items'])
    sup = supplierlib.get_supplier(int(request.form['supplier_id'])) \
        if request.form.get('supplier_id', '').isdigit() else None
    tpl = next((t for t in SUPPLIER_TEMPLATES if t[0] == request.form.get('template')), None)
    note = (request.form.get('message') or '').strip()
    if not rows:
        return _supplier_send_render(pid, 400, error='This quote has no materials to request.')
    if not sup or not (sup.get('email') or '').strip():
        return _supplier_send_render(pid, 400,
            error='Pick a supplier that has an email address (add one in Manage suppliers).')
    if not tpl:
        return _supplier_send_render(pid, 400, error='Choose a template.')
    try:
        api = sm8_writeback.client()
        t = api.get_email_template(tpl[2])
        subject = (t.get('subject') or f'Materials {tpl[1]}').replace('{vendor.name}', sup['name'])
        body = (t.get('message') or '').replace('{vendor.name}', sup['name'])
        title_bit = f' · {prop["title"]}' if prop.get('title') else ''
        inject = (f'<p>{_html.escape(note)}</p>' if note else '') \
            + f'<p><b>Materials — Quote #{prop["number"]}{_html.escape(title_bit)}:</b></p>' \
            + materials.to_html(rows) \
            + (f'<p style="color:#888;font-size:12px">SHS Quote #{prop["number"]} · '
               f'job #{prop["sm8_job_number"]}</p>')
        body = body + inject
        api.send_email(to=sup['email'].strip(), subject=subject, html_body=body,
                       staff_uuid=ctx.get('staff_uuid'),
                       reply_to=config.COMPANY.get('from_email'),
                       related_job_uuid=prop['sm8_job_uuid'])
        if config.ADMIN_COPY_EMAIL:
            try:
                api.send_email(to=config.ADMIN_COPY_EMAIL,
                               subject=f'[Supplier {tpl[1]}] {subject} → {sup["name"]}',
                               html_body=body, related_job_uuid=prop['sm8_job_uuid'])
            except Exception:
                pass
    except Exception as e:
        models.record_event(prop['id'], ver['id'], 'supplier_email_error', detail=str(e)[:300])
        return _supplier_send_render(pid, 502, error=f'The email failed to send: {e}')
    models.record_event(prop['id'], ver['id'], 'supplier_emailed',
                        detail=f'{tpl[1]} → {sup["name"]} ({sup["email"]}) · {len(rows)} part(s)')
    return _supplier_send_render(pid, 200,
        sent=f'{tpl[1]} sent to {sup["name"]} ({sup["email"]}) — {len(rows)} part(s), filed on the job.')


# ---- org settings: suppliers ----------------------------------------------

def _suppliers_url():
    from urllib.parse import urlencode
    q = {k: v for k, v in _org_carry().items() if v}
    return '/sm8/addon/org/suppliers' + (('?' + urlencode(q)) if q else '')


@app.get('/sm8/addon/org/suppliers')
def org_suppliers():
    _require_ctx()
    return render_template('org_suppliers.html',
                           suppliers=supplierlib.list_suppliers(active_only=False),
                           company=config.COMPANY, carry=_org_carry())


@app.post('/sm8/addon/org/suppliers/new')
def org_supplier_new():
    _require_ctx()
    supplierlib.create_supplier(request.form.get('name') or 'New supplier',
                                request.form.get('email') or None)
    return redirect(_suppliers_url())


@app.post('/sm8/addon/org/suppliers/update')
def org_supplier_update():
    _require_ctx()
    sid = int(request.form['supplier_id'])
    fields = {}
    for k in ('name', 'email', 'notes'):
        if k in request.form:
            fields[k] = request.form.get(k) or None
    if 'active' in request.form:
        fields['active'] = request.form.get('active') == 'on'
    supplierlib.update_supplier(sid, fields)
    return redirect(_suppliers_url())


@app.post('/sm8/addon/org/suppliers/delete')
def org_supplier_delete():
    _require_ctx()
    supplierlib.delete_supplier(int(request.form['supplier_id']))
    return redirect(_suppliers_url())


if __name__ == '__main__':
    app.run(host='127.0.0.1', port=8081, debug=True)
