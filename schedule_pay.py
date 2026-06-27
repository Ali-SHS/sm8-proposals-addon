"""Scheduled multi-stage payment requests for accepted proposals.

Builds on deposits.py (Stripe Checkout + a jobpayment on the MAIN ServiceM8 job).
Each payment_stage can carry a *trigger*; a daily sweep (schedule_sweep.py) resolves
the due date from the ServiceM8 diary and, when due, either auto-sends the customer a
pay link (global automation ON + the stage's auto_send) or leaves it for a manual
"Send now". Every stage payment is a Stripe prepayment recorded as a jobpayment on
the one job — the single final invoice nets them off. No sub-jobs.

Control model (Ali wants auto-by-default but totally controllable):
  - org_setting 'payment_automation_enabled' (default '0') — global master switch.
  - per-stage `auto_send` — a stage can be made manual even when the switch is on.
  - per-stage `trigger` + `trigger_offset_days` — WHEN it falls due.
  - manual "Send now" works any time, regardless of the switch.

Everything is inert until BOTH a Stripe key is set (deposits.enabled()) AND, for
automatic sending, the master switch is on. Manual sends still need the Stripe key.
"""
from datetime import date, datetime, timedelta, timezone

import config
import db
import deposits

# ---------------------------------------------------------------------------
# Triggers
# ---------------------------------------------------------------------------
# (key, label, needs_offset, help)
TRIGGERS = [
    ('manual',            'Manual only',                     False,
     'Never sent automatically — you send it with “Send now”.'),
    ('on_acceptance',     'On acceptance (deposit)',         False,
     'Taken on the acceptance page when the customer accepts.'),
    ('days_before_start', 'Days before start date',          True,
     'N days before the first scheduled diary date.'),
    ('before_final_day',  'Days before final / commissioning', True,
     'N days before the last scheduled diary date.'),
    ('on_completion',     'On job completion',               False,
     'When the ServiceM8 job is marked Completed.'),
]
TRIGGER_KEYS = {t[0] for t in TRIGGERS}
# on_acceptance is handled by the deposit flow (deposits.py); the sweep only
# drives these date-based triggers.
SWEEP_TRIGGERS = {'days_before_start', 'before_final_day', 'on_completion'}


# ---------------------------------------------------------------------------
# Settings (org_setting key/value via models)
# ---------------------------------------------------------------------------
def _truthy(v):
    return str(v).strip().lower() in ('1', 'true', 'on', 'yes')


def automation_enabled():
    import models
    return _truthy(models.get_org_setting('payment_automation_enabled', '0'))


def set_automation_enabled(on):
    import models
    models.set_org_setting('payment_automation_enabled', '1' if on else '0')


def _int_setting(key, default):
    import models
    try:
        return int(models.get_org_setting(key, str(default)))
    except (TypeError, ValueError):
        return default


def advance_lead_days():
    """Default offset seeded onto new 'days_before_start' stages."""
    return _int_setting('advance_lead_days', 7)


def final_lead_days():
    """Default offset seeded onto new 'before_final_day' stages."""
    return _int_setting('final_lead_days', 2)


# ---------------------------------------------------------------------------
# ServiceM8 diary dates
# ---------------------------------------------------------------------------
def _parse_date(s):
    if not s:
        return None
    s = str(s)
    for fmt in ('%Y-%m-%d %H:%M:%S', '%Y-%m-%d'):
        try:
            return datetime.strptime(s[:len('2026-06-13 00:00:00') if ' ' in s else 10], fmt).date()
        except ValueError:
            continue
    return None


def job_diary_dates(api, job_uuid):
    """Earliest scheduled start and latest scheduled end from the SM8 diary, plus
    the job's completion date/status. Returns {'start','final','completed'} (any
    may be None if not scheduled yet)."""
    out = {'start': None, 'final': None, 'completed': None}
    try:
        acts = api.get_job_activity(job_uuid)
    except Exception:
        acts = []
    starts, ends = [], []
    scheduled = [a for a in acts
                 if str(a.get('active')) in ('1', 'True')
                 and str(a.get('activity_was_scheduled')) in ('1', 'True')
                 and str(a.get('start_date', '')).startswith('20')]
    # fall back to any active activity with a real start if none are flagged
    pool = scheduled or [a for a in acts
                         if str(a.get('active')) in ('1', 'True')
                         and str(a.get('start_date', '')).startswith('20')]
    for a in pool:
        s = _parse_date(a.get('start_date'))
        e = _parse_date(a.get('end_date'))
        if s:
            starts.append(s)
        if e:
            ends.append(e)
    if starts:
        out['start'] = min(starts)
        out['final'] = max(ends) if ends else max(starts)
    try:
        job = api.get_job(job_uuid) if hasattr(api, 'get_job') else None
    except Exception:
        job = None
    if job:
        if str(job.get('status')) == 'Completed':
            out['completed'] = _parse_date(job.get('completion_date')) or date.today()
    return out


def stage_due_date(trigger, offset_days, dates):
    """Pure: the date a stage falls due, given resolved diary dates. None when the
    inputs aren't known yet (e.g. job not scheduled) or the stage is manual."""
    offset = int(offset_days or 0)
    if trigger == 'on_acceptance':
        return dates.get('accepted')
    if trigger == 'days_before_start':
        s = dates.get('start')
        return (s - timedelta(days=offset)) if s else None
    if trigger == 'before_final_day':
        f = dates.get('final')
        return (f - timedelta(days=offset)) if f else None
    if trigger == 'on_completion':
        return dates.get('completed')
    return None  # manual / unknown


# ---------------------------------------------------------------------------
# Amounts — map each payment_stage row to its computed £ from the live schedule
# ---------------------------------------------------------------------------
def proposal_total(data):
    import models
    return models.compute_totals(
        data['items'], overall_discount_pct=models.odp(data['proposal']))['total']


def stage_amount(version_id, stage_id, total):
    """The £ amount for one stage (Decimal), matched by row order to
    models.compute_schedule. Returns None if the stage isn't found."""
    import models
    stages = models.get_payment_stages(version_id)
    rows = models.compute_schedule(total, stages)['rows']
    for st, row in zip(stages, rows):
        if st['id'] == stage_id:
            return row['amount']
    return None


# ---------------------------------------------------------------------------
# schedule_payment persistence
# ---------------------------------------------------------------------------
import re as _re
_DEPOSIT_RE = _re.compile(r'deposit|on acceptance|upfront|on order', _re.I)
_ADVANCE_RE = _re.compile(r'advance|before start|prior to start|before commenc', _re.I)
_FINAL_RE   = _re.compile(r'before (final|commission)|prior to commission', _re.I)
_COMPLETE_RE= _re.compile(r'completion|on complete|final balance|balance', _re.I)


def _default_trigger_for(stage):
    """Pick a sensible trigger from a stage's name/description when materialising
    a quote's schedule for the first time. Falls back to 'manual'."""
    text = f"{stage.get('name','')} {stage.get('description','')}"
    if _DEPOSIT_RE.search(text):
        return ('on_acceptance', 0)
    if _ADVANCE_RE.search(text):
        return ('days_before_start', advance_lead_days())
    if _FINAL_RE.search(text):
        return ('before_final_day', final_lead_days())
    if _COMPLETE_RE.search(text):
        return ('on_completion', 0)
    return ('manual', 0)


def ensure_materialised(proposal_id):
    """If an accepted quote has no persisted payment_stage rows (it used the policy
    default), write the effective schedule into real rows so each stage has a stable
    id + a sensible default trigger. Display-neutral (identical amounts). Idempotent."""
    import models
    data = models.get_by_id(proposal_id)
    if not data:
        return
    ver = data['version']
    if models.get_payment_stages(ver['id']):
        return
    total = proposal_total(data)
    stages = models.default_stages(total)
    with db.get_conn() as c, c.cursor() as cur:
        for i, st in enumerate(stages):
            trig, off = _default_trigger_for(st)
            cur.execute(
                """INSERT INTO payment_stage
                       (version_id, sort_order, name, description, calc_type, value,
                        is_grant, trigger, trigger_offset_days, auto_send)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,true)""",
                (ver['id'], i, st.get('name') or 'Payment', st.get('description'),
                 st.get('calc_type', 'pct_total'), st.get('value', 0),
                 bool(st.get('is_grant')), trig, off))


def ensure_addresses(proposal_id):
    """Backfill a proposal's site address (job_address) and customer/billing
    address (company.address) from ServiceM8 if not already stored. Office-side
    only (needs SM8); the public page just reads the stored values."""
    import models
    data = models.get_by_id(proposal_id)
    if not data:
        return
    prop = data['proposal']
    if (prop.get('site_address') or '').strip() and (prop.get('customer_address') or '').strip():
        return
    import sm8_writeback
    try:
        api = sm8_writeback.client()
        job = api.get_job(prop['sm8_job_uuid']) or {}
        site = (job.get('job_address') or '').strip()
        # The customer/billing address is the JOB's billing address when set — a
        # job can bill a different party (e.g. a landlord/company) than the site.
        # Fall back to the company record only when the job has no billing address.
        cust = (job.get('billing_address') or '').strip()
        cuid = job.get('company_uuid')
        if not cust and cuid:
            comp = api.get_company(cuid) or {}
            cust = (comp.get('address') or comp.get('billing_address') or '').strip()
        # normalise multi-line addresses to a single comma-separated line
        cust = ', '.join(x.strip() for x in cust.splitlines() if x.strip())
    except Exception:
        return
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""UPDATE proposal
                          SET site_address = COALESCE(NULLIF(site_address,''), %s),
                              customer_address = COALESCE(NULLIF(customer_address,''), %s)
                        WHERE id=%s""", (site or None, cust or None, proposal_id))


def proposal_for_stage(stage_id):
    """(proposal_id, version_id) that a payment_stage belongs to, or (None, None)."""
    with db.cursor() as cur:
        cur.execute("""SELECT pv.proposal_id, pv.id AS version_id
                       FROM payment_stage ps JOIN proposal_version pv ON pv.id=ps.version_id
                       WHERE ps.id=%s""", (stage_id,))
        r = cur.fetchone()
        return (r['proposal_id'], r['version_id']) if r else (None, None)


def get_by_stage(stage_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM schedule_payment WHERE stage_id=%s", (stage_id,))
        return cur.fetchone()


def get_by_session(session_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM schedule_payment WHERE stripe_session_id=%s",
                    (session_id,))
        return cur.fetchone()


def list_for_proposal(proposal_id):
    with db.cursor() as cur:
        cur.execute("SELECT * FROM schedule_payment WHERE proposal_id=%s ORDER BY id",
                    (proposal_id,))
        return cur.fetchall()


def _seed_sent(proposal_id, version_id, stage_id, trigger, due_date,
               amount_pence, mode):
    """Mark a stage as 'sent' (request emailed). Idempotent per stage."""
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            """INSERT INTO schedule_payment
                   (proposal_id, version_id, stage_id, trigger, due_date,
                    amount_pence, status, mode, sent_at)
               VALUES (%s,%s,%s,%s,%s,%s,'sent',%s, now())
               ON CONFLICT (stage_id) DO NOTHING""",
            (proposal_id, version_id, stage_id, trigger, due_date,
             amount_pence, mode))


def _set_session(stage_id, session_id):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("UPDATE schedule_payment SET stripe_session_id=%s WHERE stage_id=%s",
                    (session_id, stage_id))


def _mark_paid(session_id, jobpayment_uuid):
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute(
            """UPDATE schedule_payment
                  SET status='paid', paid_at=COALESCE(paid_at, now()),
                      sm8_jobpayment_uuid=COALESCE(%s, sm8_jobpayment_uuid)
                WHERE stripe_session_id=%s""",
            (jobpayment_uuid, session_id))


# ---------------------------------------------------------------------------
# Stripe checkout for a stage (reuses deposits._request / Stripe plumbing)
# ---------------------------------------------------------------------------
def create_stage_checkout(prop, ver, stage, amount_pence, token):
    company = config.COMPANY['name']
    label = f'{stage["name"]} — Quote #{prop["number"]} · {company}'
    params = {
        'mode': 'payment',
        'success_url': f'{config.BASE_URL}/p/{token}/pay/{stage["id"]}/return'
                       '?session_id={CHECKOUT_SESSION_ID}',
        'cancel_url': f'{config.BASE_URL}/p/{token}/pay/{stage["id"]}/cancel',
        'client_reference_id': str(prop['id']),
        'customer_email': (prop.get('customer_email') or None),
        'line_items': [{
            'quantity': 1,
            'price_data': {
                'currency': 'gbp',
                'unit_amount': amount_pence,
                'product_data': {'name': label[:127]},
            },
        }],
        'payment_intent_data': {
            'description': f'{stage["name"]} Quote #{prop["number"]} '
                           f'{prop.get("customer_name") or ""}'.strip(),
            'metadata': {'kind': 'stage', 'proposal_id': str(prop['id']),
                         'stage_id': str(stage['id']),
                         'sm8_job_uuid': prop['sm8_job_uuid']},
        },
        'metadata': {
            'kind': 'stage',
            'proposal_id': str(prop['id']),
            'version_id': str(ver['id']),
            'stage_id': str(stage['id']),
            'job_uuid': prop['sm8_job_uuid'],
            'token': token,
            'quote_number': str(prop['number']),
            'stage_name': stage['name'],
        },
    }
    return deposits._request('POST', '/checkout/sessions', params)


def record_stage_if_needed(session):
    """Idempotently record a paid stage Checkout Session as a jobpayment on the
    main job. Mirrors deposits.record_payment_if_needed but for stage payments.
    Returns 'recorded' | 'already' | 'unpaid'."""
    import models
    sid = session.get('id')
    if not sid:
        return 'unpaid'
    rec = get_by_session(sid)
    if rec and rec['status'] == 'paid':
        return 'already'
    if session.get('payment_status') != 'paid':
        return 'unpaid'
    md = session.get('metadata') or {}
    job_uuid = md.get('job_uuid')
    pid = int(md['proposal_id']) if md.get('proposal_id') else (rec and rec['proposal_id'])
    vid = int(md['version_id']) if md.get('version_id') else (rec and rec['version_id'])
    qnum = md.get('quote_number') or '?'
    stage_name = md.get('stage_name') or 'Payment'
    amount = (session.get('amount_total') or 0) / 100.0
    pi = session.get('payment_intent')
    if isinstance(pi, dict):
        pi = pi.get('id')
    stage_id_md = int(md['stage_id']) if md.get('stage_id') else None
    jobpayment_uuid = None
    if job_uuid:
        import sm8_writeback
        try:
            api = sm8_writeback.client()
            note = f'{stage_name} · Quote #{qnum} · Stripe {pi or ""} · paid online'
            jobpayment_uuid = deposits.record_job_payment(api, job_uuid, amount, note=note)
            ts = datetime.now(timezone.utc).strftime('%d %b %Y %H:%M UTC')
            sm8_writeback.job_note(
                api, job_uuid,
                f'💳 STAGE PAYMENT RECEIVED — {stage_name} · Quote #{qnum}\n'
                f'Amount:    £{amount:.2f} (paid online by card)\n'
                f'Processor: Stripe{" [TEST]" if deposits.is_test_mode() else ""} '
                f'{pi or ""}\n'
                f'Recorded:  jobpayment on this job (no sub-job) · {ts}\n'
                f'Prepayment will sync to Xero; the final invoice nets all stages off.')
        except Exception as e:
            if pid:
                models.record_event(pid, vid, 'stage_writeback_error', detail=str(e)[:300])
    _mark_paid(sid, jobpayment_uuid)
    if pid:
        models.record_event(pid, vid, 'stage_paid',
                            detail=f'{stage_name} £{amount:.2f} · Stripe {pi or "?"} · '
                                   f'jobpayment={jobpayment_uuid or "WRITE FAILED"}')
        tok = md.get('token')
        if tok and stage_id_md:
            deposits.email_receipt(pid, tok, f'/p/{tok}/receipt/stage/{stage_id_md}',
                                   amount, stage_name)
            try:
                import sm8_writeback
                rb = receipt_pdf(pid, 'stage', tok, stage_id_md)
                if rb and job_uuid:
                    sm8_writeback.upload_pdf(sm8_writeback.client(), job_uuid, rb,
                                             f'SHS-Receipt-{qnum}-{stage_name}.pdf'[:90])
            except Exception:
                pass
    return 'recorded'


# ---------------------------------------------------------------------------
# Sending a stage request (manual "Send now" or the auto sweep both call this)
# ---------------------------------------------------------------------------
def send_stage_request(proposal_id, stage_id, mode='manual'):
    """Email the customer a link to pay one stage. Seeds the schedule_payment
    row (status 'sent'). Returns (ok, message). Does NOT pre-create a Stripe
    session — the link opens our pay page which mints a fresh session on click,
    exactly like the deposit. Idempotent: a stage already sent/paid is skipped."""
    import models
    if not deposits.enabled():
        return False, 'Stripe not configured'
    data = models.get_by_id(proposal_id)
    if not data:
        return False, 'proposal not found'
    prop, ver = data['proposal'], data['version']
    if ver['state'] != 'accepted':
        return False, 'quote not accepted yet'
    rec = get_by_stage(stage_id)
    if rec and rec['status'] in ('sent', 'paid'):
        return False, f'already {rec["status"]}'
    stages = {s['id']: s for s in models.get_payment_stages(ver['id'])}
    st = stages.get(stage_id)
    if not st:
        return False, 'stage not found'
    total = proposal_total(data)
    amount = stage_amount(ver['id'], stage_id, total)
    if not amount or float(amount) <= 0:
        return False, 'stage amount is zero'
    pence = deposits.to_pence(amount)
    token = prop['public_token']
    link = f'{config.BASE_URL}/p/{token}/pay/{stage_id}'
    # email the customer
    try:
        import sm8_writeback
        api = sm8_writeback.client()
        subject = f'{st["name"]} due — Quote #{prop["number"]} · {config.COMPANY["name"]}'
        body = (f'Hi {prop.get("customer_name") or ""},\n\n'
                f'A payment is now due on your accepted quote #{prop["number"]}:\n\n'
                f'  {st["name"]}: £{float(amount):.2f}\n\n'
                f'You can pay securely by card here:\n{link}\n\n'
                f'Thank you,\n{config.COMPANY["name"]} · {config.COMPANY["phone"]}')
        api.send_email(to=prop['customer_email'], subject=subject, text_body=body,
                       reply_to=config.COMPANY['from_email'],
                       related_job_uuid=prop['sm8_job_uuid'])
    except Exception as e:
        return False, f'email failed: {e}'
    _seed_sent(prop['id'], ver['id'], stage_id, st.get('trigger'),
               rec['due_date'] if rec else None, pence, mode)
    models.record_event(prop['id'], ver['id'], 'stage_sent',
                        detail=f'{st["name"]} £{float(amount):.2f} ({mode}) → '
                               f'{prop["customer_email"]}')
    return True, f'sent {st["name"]} (£{float(amount):.2f})'


def set_stage_trigger(stage_id, trigger, offset_days, auto_send):
    """Set a stage's trigger/offset/auto from the control page (validated)."""
    if trigger not in TRIGGER_KEYS:
        return False
    with db.get_conn() as c, c.cursor() as cur:
        cur.execute("""UPDATE payment_stage
                          SET trigger=%s, trigger_offset_days=%s, auto_send=%s,
                              trigger_configured=true
                        WHERE id=%s""",
                    (trigger, int(offset_days or 0), bool(auto_send) and trigger != 'manual', stage_id))
    return True


def apply_default_triggers(version_id):
    """Give every NOT-yet-configured stage a sensible trigger inferred from its
    name (Deposit→on_acceptance, Advance→days_before_start, Final/Balance→…). This
    is what makes stages you ADD in the builder auto-work, not just the policy
    default. Explicit choices on the control page (trigger_configured=true) are
    never touched. Idempotent."""
    import models
    for st in models.get_payment_stages(version_id):
        if st.get('trigger_configured') or st.get('is_grant'):
            continue
        trig, off = _default_trigger_for(st)
        if trig == 'manual' or trig == st.get('trigger'):
            continue
        with db.get_conn() as c, c.cursor() as cur:
            cur.execute("""UPDATE payment_stage SET trigger=%s, trigger_offset_days=%s
                            WHERE id=%s AND NOT trigger_configured""",
                        (trig, off, st['id']))


def accepted_overview():
    """For the control page: each accepted quote with its stages (amount, trigger,
    auto, status). Read-only; resolves £ from the live schedule, not the diary."""
    import models
    with db.cursor() as cur:
        cur.execute("""SELECT p.id, p.number, p.customer_name, p.sm8_job_number,
                              pv.id AS version_id
                       FROM proposal p
                       JOIN proposal_version pv ON pv.proposal_id=p.id
                       WHERE p.status='accepted' AND pv.state='accepted'
                       ORDER BY p.number DESC""")
        props = cur.fetchall()
    out = []
    for p in props:
        ensure_materialised(p['id'])
        apply_default_triggers(p['version_id'])
        data = models.get_by_id(p['id'])
        if not data:
            continue
        total = proposal_total(data)
        stages = models.get_payment_stages(p['version_id'])
        rows = models.compute_schedule(total, stages)['rows']
        items = []
        for st, row in zip(stages, rows):
            rec = get_by_stage(st['id'])
            items.append({
                'id': st['id'], 'name': st['name'],
                'amount': float(row['amount']),
                'trigger': st.get('trigger') or 'manual',
                'offset': st.get('trigger_offset_days') or 0,
                'auto': bool(st.get('auto_send', True)) and (st.get('trigger') or 'manual') != 'manual',
                'is_grant': bool(st.get('is_grant')),
                'status': (rec['status'] if rec else 'pending'),
            })
        out.append({'id': p['id'], 'number': p['number'],
                    'customer': p['customer_name'], 'job': p['sm8_job_number'],
                    'stages': items})
    return out


# ---------------------------------------------------------------------------
# Customer payment tracker — unified view of the schedule + what's paid.
# ---------------------------------------------------------------------------
def _when_text(trigger, offset):
    off = int(offset or 0)
    return {
        'on_acceptance': 'On acceptance',
        'on_completion': 'On completion of the works',
        'manual': 'By arrangement',
    }.get(trigger, (f'{off} days before work starts' if trigger == 'days_before_start'
                    else f'{off} days before completion' if trigger == 'before_final_day'
                    else 'By arrangement'))


def customer_payments(proposal_id, token):
    """Unified, customer-facing payment list for an accepted quote: each stage with
    its amount, when it's due, paid/outstanding status, and pay/receipt links.
    The deposit (on_acceptance) reads its paid status from deposit_payment; other
    stages from schedule_payment."""
    import models
    import deposits
    from decimal import Decimal
    ensure_materialised(proposal_id)
    data = models.get_by_id(proposal_id)
    if not data:
        return None
    prop, ver = data['proposal'], data['version']
    apply_default_triggers(ver['id'])
    total = proposal_total(data)
    stages = models.get_payment_stages(ver['id'])
    calc = models.compute_schedule(total, stages)['rows']
    dep = deposits.latest_for_proposal(proposal_id)
    rows, paid_sum, payable_sum = [], Decimal('0'), Decimal('0')
    for st, row in zip(stages, calc):
        amt = Decimal(str(row['amount']))
        item = {'name': st['name'], 'amount': float(amt),
                'when': _when_text(st.get('trigger'), st.get('trigger_offset_days')),
                'is_grant': bool(st.get('is_grant')),
                'status': 'outstanding', 'paid_on': None,
                'pay_url': None, 'receipt_url': None}
        if st.get('is_grant'):
            item.update(status='grant', when='Paid directly to us by OFGEM (BUS grant)')
            rows.append(item)
            continue
        payable_sum += amt
        if (st.get('trigger') or '') == 'on_acceptance':
            paid = bool(dep and dep['status'] == 'recorded')
            item['pay_url'] = f'/p/{token}/deposit'
            if paid:
                item.update(status='paid', paid_on=dep['paid_at'],
                            receipt_url=f'/p/{token}/receipt/deposit')
        else:
            rec = get_by_stage(st['id'])
            paid = bool(rec and rec['status'] == 'paid')
            item['pay_url'] = f'/p/{token}/pay/{st["id"]}'
            if paid:
                item.update(status='paid', paid_on=rec['paid_at'],
                            receipt_url=f'/p/{token}/receipt/stage/{st["id"]}')
            elif rec and rec['status'] == 'sent':
                item['status'] = 'requested'
        if item['status'] == 'paid':
            paid_sum += amt
        rows.append(item)
    return {'rows': rows, 'total_payable': float(payable_sum),
            'paid': float(paid_sum), 'outstanding': float(payable_sum - paid_sum),
            'prop': prop}


def receipt_context(proposal_id, kind, token, stage_id=None):
    """Data for a payment receipt PDF (deposit or a stage). Returns None if that
    payment isn't actually paid."""
    import models
    import deposits
    data = models.get_by_id(proposal_id)
    if not data:
        return None
    prop, ver = data['proposal'], data['version']
    if kind == 'deposit':
        dep = deposits.latest_for_proposal(proposal_id)
        if not dep or dep['status'] != 'recorded':
            return None
        amount = dep['amount_pence'] / 100.0
        paid_on, ref, name = dep['paid_at'], dep['stripe_payment_intent'], 'Deposit'
    else:
        rec = get_by_stage(stage_id)
        if not rec or rec['status'] != 'paid':
            return None
        st = {s['id']: s for s in models.get_payment_stages(ver['id'])}.get(stage_id)
        amount = rec['amount_pence'] / 100.0
        paid_on, ref = rec['paid_at'], rec['stripe_payment_intent']
        name = st['name'] if st else 'Payment'
    total = proposal_total(data)
    cp = customer_payments(proposal_id, token)
    return {'prop': prop, 'stage_name': name, 'amount': amount, 'paid_on': paid_on,
            'reference': ref, 'quote_total': float(total),
            'paid_to_date': cp['paid'] if cp else amount,
            'outstanding': cp['outstanding'] if cp else 0.0}


def receipt_pdf(proposal_id, kind, token, stage_id=None):
    """Render a payment-receipt PDF (bytes) for a paid deposit/stage, or None.
    Shared by the download route and the on-payment job-card filing."""
    ctx = receipt_context(proposal_id, kind, token, stage_id)
    if not ctx:
        return None
    from flask import render_template
    from weasyprint import HTML
    import pdf as pdfgen
    html = render_template('receipt.html', company=config.COMPANY, **ctx)
    return HTML(string=html, base_url=pdfgen.TPL_DIR).write_pdf()


# ---------------------------------------------------------------------------
# Sweep planner — which accepted quotes have a stage due today?
# ---------------------------------------------------------------------------
def plan_due_stages(today=None):
    """Return a list of due-but-unsent stage candidates across accepted quotes:
    {proposal_id, stage_id, stage_name, amount, due_date, trigger, auto_send}.
    Read-only — does not send anything."""
    import models
    today = today or date.today()
    with db.cursor() as cur:
        cur.execute("""SELECT p.id AS proposal_id, p.sm8_job_uuid, pv.id AS version_id
                       FROM proposal p
                       JOIN proposal_version pv ON pv.proposal_id=p.id
                       WHERE p.status='accepted' AND pv.state='accepted'""")
        accepted = cur.fetchall()
    out = []
    api = None
    for ap in accepted:
        ensure_materialised(ap['proposal_id'])
        apply_default_triggers(ap['version_id'])
        stages = models.get_payment_stages(ap['version_id'])
        sweepable = [s for s in stages
                     if (s.get('trigger') in SWEEP_TRIGGERS) and not s.get('is_grant')]
        if not sweepable:
            continue
        if api is None:
            import sm8_writeback
            try:
                api = sm8_writeback.client()
            except Exception:
                return out
        dates = job_diary_dates(api, ap['sm8_job_uuid'])
        data = models.get_by_id(ap['proposal_id'])
        total = proposal_total(data)
        rows = models.compute_schedule(total, stages)['rows']
        for st, row in zip(stages, rows):
            if st.get('trigger') not in SWEEP_TRIGGERS or st.get('is_grant'):
                continue
            rec = get_by_stage(st['id'])
            if rec and rec['status'] in ('sent', 'paid', 'skipped'):
                continue
            due = stage_due_date(st['trigger'], st.get('trigger_offset_days'), dates)
            if not due or due > today:
                continue
            if float(row['amount']) <= 0:
                continue
            out.append({'proposal_id': ap['proposal_id'], 'stage_id': st['id'],
                        'stage_name': st['name'], 'amount': row['amount'],
                        'due_date': due, 'trigger': st['trigger'],
                        'auto_send': bool(st.get('auto_send', True))})
    return out


def run_sweep(apply=False, today=None):
    """Find due stages and (when apply=True) auto-send those whose stage is
    auto_send AND the global master switch is on. Returns a report dict.
    With apply=False it's a dry run (sends nothing)."""
    plan = plan_due_stages(today=today)
    auto_on = automation_enabled() and deposits.enabled()
    sent, held = [], []
    for c in plan:
        will_auto = apply and auto_on and c['auto_send']
        if will_auto:
            ok, msg = send_stage_request(c['proposal_id'], c['stage_id'], mode='auto')
            (sent if ok else held).append({**c, 'result': msg})
        else:
            reason = ('master switch off' if not auto_on
                      else 'stage set to manual' if not c['auto_send']
                      else 'dry run')
            held.append({**c, 'result': reason})
    return {'due': len(plan), 'sent': sent, 'held': held,
            'automation_enabled': auto_on, 'applied': apply}
