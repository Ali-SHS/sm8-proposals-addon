"""Proposals — Flask app (customer-facing page + accept + PDF)."""
import os
from pathlib import Path

from flask import (Flask, abort, render_template, request,
                   send_file, redirect, url_for, jsonify)

import config
import models
import pdf as pdfgen
import sm8_writeback
import materials
import sm8_addon
import sm8_tax
import proposal_templates
import packs as packlib
import suppliers as supplierlib
import catalog
import copy

app = Flask(__name__)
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
    if not preview:
        models.record_event(prop['id'], ver['id'], 'viewed', ip=client_ip())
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


@app.get('/p/<token>/preview.pdf')
def preview_pdf(token):
    data = models.get_by_token(token)
    if not data:
        abort(404)
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(data['version']['id'], totals['total'])
    pdf_bytes = pdfgen.render_pdf(data, totals, totals['chosen_ids'], None, schedule)
    from flask import Response
    return Response(pdf_bytes, mimetype='application/pdf',
                    headers={'Content-Disposition':
                             f'inline; filename="Quote-{data["proposal"]["number"]}-preview.pdf"',
                             # previews must always reflect the live quote —
                             # the proxy was caching these for 4 hours
                             'Cache-Control': 'no-store, max-age=0'})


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

def _resolve_job(ctx):
    """Resolve the add-on context to a job dict {uuid, number, customer, email,
    description} using the ServiceM8 API."""
    import sys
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
    return {
        'uuid': job['uuid'],
        'number': job.get('generated_job_id') or job.get('job_number') or '',
        'customer': cust, 'email': email,
        'description': (job.get('job_description') or '').split('\n')[0][:120].strip(),
        'address': (job.get('job_address') or '').strip(),
    }


def _addon_render(ctx, job, **extra):
    proposals = models.list_by_job(job['uuid']) if job else []
    carry = {'s': request.values.get('s', ''),
             'job': request.values.get('job', ''),
             'job_uuid': request.values.get('job_uuid', '')}
    return render_template('addon_home.html', job=job, proposals=proposals,
                           templates=proposal_templates.TEMPLATES,
                           org_templates=models.list_org_templates(),
                           company=config.COMPANY, base_url=config.BASE_URL,
                           carry=carry, **extra)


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
        return ('Proposals is not ready to activate yet — the add-on secret '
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
    if sel.startswith('db:') and sel[3:].isdigit():
        # saved org template (Copy to Template): snapshot already includes the
        # always-include catalog lines from its source quote
        otpl = models.get_org_template(int(sel[3:]))
        if not otpl:
            return _addon_render(ctx, job, error='Unknown template.'), 400
        raw_title = otpl.get('title') or job['description'] or 'Quote'
        items = models.org_template_items(otpl['id'])
        stages = (models.schedule_template_stages(otpl['schedule_template_id'])
                  if otpl.get('schedule_template_id') else None)
        price_display = otpl.get('price_display') or price_display
        tpl_detail = f"saved template: {otpl['name']}"
    else:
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
    import datetime as _dt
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
        price_display=price_display)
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
    groups = models.group_items(data['items'])
    section_images = models.section_images_by_label(data)
    subs = models.compute_running_subtotals(data['items'])
    raw_stages = models.get_payment_stages(data['version']['id'])
    computed = models.compute_schedule(totals['total'], raw_stages) if raw_stages \
        else models.schedule_for(data['version']['id'], totals['total'])
    stages = [dict(r, amount=c['amount'])
              for r, c in zip(raw_stages, computed['rows'])] if raw_stages else []
    carry = {'s': request.values.get('s', ''),
             'job': request.values.get('job', ''),
             'job_uuid': request.values.get('job_uuid', '')}
    locked = data['version']['is_locked']
    activity = _friendly_events(models.list_events(pid, limit=30))
    return render_template('builder.html', p=data['proposal'], v=data['version'],
                           groups=groups, subs=subs, section_images=section_images,
                           activity=activity, tax_rates=tax_rates,
                           sched_templates=models.list_schedule_templates(),
                           totals=totals, company=config.COMPANY, base_url=config.BASE_URL,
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
# When JS posts with the X-Proposals-Ajax header we return fresh totals as JSON instead
# of redirecting, so the sticky header's live total can update in place.

def _wants_json():
    return request.headers.get('X-Proposals-Ajax') == '1'


def _totals_payload(pid):
    """Recomputed money figures for a proposal, formatted for the live header."""
    data = models.get_by_id(pid)
    if not data:
        return {'ok': False}
    m = pdfgen._money
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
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


@app.post('/sm8/addon/item/add')
def builder_item_add():
    _require_ctx()
    pid = int(request.form['proposal_id'])
    fields = _item_fields(request.form)
    fields['item_type'] = request.form.get('item_type', 'price')
    new_id = models.add_item(pid, fields)
    # land on the new line rather than snapping back to the top of the page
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
             'job_uuid': request.values.get('job_uuid', '')}
    body = render_template('preview.html', p=data['proposal'], v=data['version'],
                           totals=totals, problems=problems, sent_ev=sent_ev,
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


@app.post('/sm8/addon/send/<int:pid>')
def builder_send(pid):
    ctx = _require_ctx()
    data = _apply_send_panel_fields(pid)
    prop, ver = data['proposal'], data['version']
    problems = models.validate_for_send(data)
    if problems:
        return _preview_render(ctx, pid, status_code=400,
                               error='Fix the items below before sending.')
    subject = (request.form.get('subject') or '').strip() \
        or f'Quote #{prop["number"]} from {config.COMPANY["name"]}'
    message = (request.form.get('message') or '').strip()
    link = f'{config.BASE_URL}/p/{prop["public_token"]}'
    totals = models.compute_totals(data['items'], overall_discount_pct=models.odp(data['proposal']))
    schedule = models.schedule_for(ver['id'], totals['total'])
    try:
        api = sm8_writeback.client()
        # file the PDF + materials note on the job first — the messaging API
        # can only attach files that already exist as job attachments
        att_uuid = _file_quote_on_job(api, data, totals, schedule)
        html_body = render_template('email_quote.html', p=prop, link=link,
                                    message=message, totals=totals,
                                    company=config.COMPANY,
                                    attached=bool(att_uuid))
        money_bit = (f' (£{totals["total"]:.2f} inc VAT)'
                     if prop.get('price_display') != 'hidden' else '')
        text_body = ((message + '\n\n') if message else '') + \
            (f'View and accept your quote #{prop["number"]}{money_bit} here:\n{link}\n'
             + ('\nA PDF copy of the quote is attached.\n' if att_uuid else '')
             + f'\n{config.COMPANY["name"]} · {config.COMPANY["phone"]}')
        if att_uuid:
            api.send_email_with_attachment(
                to=prop['customer_email'], subject=subject,
                attachment_uuids=[att_uuid],
                html_body=html_body, text_body=text_body,
                reply_to=config.COMPANY['from_email'],
                related_job_uuid=prop['sm8_job_uuid'])
        else:
            api.send_email(to=prop['customer_email'], subject=subject,
                           html_body=html_body, text_body=text_body,
                           reply_to=config.COMPANY['from_email'],
                           related_job_uuid=prop['sm8_job_uuid'])
    except Exception as e:
        models.record_event(prop['id'], ver['id'], 'send_error',
                            detail=str(e)[:300])
        return _preview_render(ctx, pid, status_code=502,
                               error=f'The email failed to send: {e}')
    # tie into the Gmail admin trail: best-effort copy to the office inbox
    # (a second explicit send — SM8's cc drops intermittently)
    admin_copied = False
    if config.ADMIN_COPY_EMAIL:
        try:
            copy_kw = dict(
                to=config.ADMIN_COPY_EMAIL,
                subject=f'[Quote copy] {subject} → {prop["customer_email"]}',
                html_body=html_body, text_body=text_body,
                related_job_uuid=prop['sm8_job_uuid'])
            if att_uuid:
                api.send_email_with_attachment(attachment_uuids=[att_uuid], **copy_kw)
            else:
                api.send_email(**copy_kw)
            admin_copied = True
        except Exception as e:
            models.record_event(prop['id'], ver['id'], 'admin_copy_failed',
                                detail=str(e)[:300])
    models.record_event(
        prop['id'], ver['id'], 'sent',
        detail=f'emailed to {prop["customer_email"]}'
               + (' · PDF attached + filed on job' if att_uuid
                  else ' · PDF attach failed (sent link only)')
               + (f' · copy to {config.ADMIN_COPY_EMAIL}' if admin_copied else ''))
    if prop['status'] in ('draft', 'viewed', 'declined'):
        models.mark_status(pid, 'sent')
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


@app.get('/sm8/addon/org/templates')
def org_templates_page():
    _require_ctx()
    return render_template('org_templates.html', tpls=models.list_org_templates(),
                           expiry_days=models.default_expiry_days(),
                           schedules=models.list_schedule_templates(),
                           company=config.COMPANY, carry=_org_carry())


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
# is set in /etc/proposals.env. See INSTALL.md.
import deposit_routes  # noqa: E402
deposit_routes.register(app)


# ---- supplier materials: price-request / order emails ---------------------
# The four ServiceM8 "Materials" email templates on your ServiceM8 account. We fetch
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
            + (f'<p style="color:#888;font-size:12px">Quote #{prop["number"]} · '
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
