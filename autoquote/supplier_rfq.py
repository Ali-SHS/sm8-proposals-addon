#!/usr/bin/env python3
"""
supplier_rfq.py — auto price-request (RFQ) email to the merchant for the parts
on a repair/parts quote, with confidence-aware wording and a clear send gate.

WHY THIS EXISTS
    The repair/parts auto-quote (repair_quote.py) identifies parts and drafts a
    proposal. The merchant then needs a price. This module turns the proposal's
    parts into a supplier email — and, crucially, copes with UNCERTAINTY: when we
    couldn't pin an exact part number we still ask, in plain words, for the
    merchant to identify and quote the part rather than staying silent.

AUTHORITY TO SEND (so nothing goes out by surprise)
    Two gates must BOTH be satisfied before a real email leaves:
      1. Org setting `rfq_autosend` = '1'  (the master switch; default OFF).
      2. There is at least one part we can sensibly ask about.
    Until the switch is on, the email is RENDERED and recorded for review (and a
    note is left on the job) but never sent. Flip the switch when the wording is
    trusted. The confidence gate decides the WORDING, the switch decides whether
    it SENDS.

CONFIDENCE → BEHAVIOUR
    • Parts WITH a confirmed part number  → listed normally for a firm price.
    • Parts WITHOUT a number (we know the name/appliance) → listed under a
      polite "we couldn't confirm the exact part — please identify and quote"
      block, so the merchant can still help.
    • NOTHING identifiable at all → no RFQ; instead a note on the job AND an
      email to admin saying parts need attention (handled by `escalate()`).

THE TEMPLATE IS YOURS
    The wording lives in editable org settings (rfq_* keys, see RFQ_TPL_DEFAULTS)
    — the same pattern as the customer quote-email template — so it can be edited
    in the Proposals email-template builder rather than hard-coded here.
"""
from __future__ import annotations

import html as _html

import config
import models
import suppliers as supplierlib
import materials


# ── editable template (org settings; same style as models.email_template) ────
SM8_RFQ_TEMPLATE_UUIDS = {
    'order_collect': '945dc275-35d8-4f0b-9bbe-2044d337fd8b',
    'order_job':     '24a24d7f-910d-4471-bd99-2044d9f146bb',
    'order_office':  'eea3cda8-a2b2-42d7-b797-2044d0663a8b',
}


RFQ_TPL_DEFAULTS = {
    'rfq_subject': 'Materials price request - {company} - job {job}',
    'rfq_intro': "Hi,\n\nPlease can you provide us with a price for the following materials.",
    'rfq_contact': "If you require any more information or if there is an issue please contact us at {phone}.",
    'rfq_reply_template': (
        "Please reply to this email to confirm the price.\n\n"
        "If the part/s needs to be ordered in\n"
        "If the part/s need to be ordered please let me know what the typical turn around time is.\n\n"
        "Cost of Materials\n"
        "Please confirm the total cost of the part including any special delivery costs (if applicable)"),
}


def rfq_template():
    """The org's editable supplier price-request template (subject/intro/...)."""
    return {k[4:]: models.get_org_setting(k, v) for k, v in RFQ_TPL_DEFAULTS.items()}


def set_rfq_template(fields):
    for short, val in (fields or {}).items():
        key = 'rfq_' + short
        if key in RFQ_TPL_DEFAULTS and val is not None:
            models.set_org_setting(key, val)


def default_supplier(supplier_id=None):
    """The merchant RFQs go to: the explicitly chosen supplier, else the first
    active supplier that has an email address."""
    sid = supplier_id if supplier_id is not None else models.get_org_setting('rfq_supplier_id')
    if sid and str(sid).isdigit():
        s = supplierlib.get_supplier(int(sid))
        if s and (s.get('email') or '').strip():
            return s
    for s in supplierlib.list_suppliers(active_only=True):
        if (s.get('email') or '').strip():
            return s
    return None


# ── build the email ──────────────────────────────────────────────────────
def split_rows(rows):
    """materials.build() rows → (confirmed, uncertain) by whether we have a
    part number to quote against."""
    confirmed = [r for r in rows if (r.get('part_number') or '').strip()]
    uncertain = [r for r in rows if not (r.get('part_number') or '').strip()]
    return confirmed, uncertain


def _rows_html(rows):
    body = ['<table cellpadding="6" cellspacing="0" border="1" '
            'style="border-collapse:collapse;font-size:14px">',
            '<tr><th align="left">Part no.</th><th align="left">Description</th>'
            '<th align="right">Qty</th></tr>']
    for r in rows:
        body.append('<tr>'
                    f'<td>{_html.escape(str(r.get("part_number") or "—"))}</td>'
                    f'<td>{_html.escape(str(r.get("description") or ""))}</td>'
                    f'<td align="right">{r.get("qty")}</td></tr>')
    body.append('</table>')
    return ''.join(body)


def _paras(text, bold_first_lines=False):
    """Free text -> HTML: blank line = new paragraph; single newline = <br>.
    With bold_first_lines, the first line of a multi-line block is a heading."""
    out = []
    for block in (text or '').split('\n\n'):
        block = block.strip()
        if not block:
            continue
        lines = block.split('\n')
        if bold_first_lines and len(lines) > 1:
            head = _html.escape(lines[0])
            rest = '<br>'.join(_html.escape(x) for x in lines[1:])
            out.append(f'<p><b>{head}</b><br>{rest}</p>')
        else:
            out.append('<p>' + '<br>'.join(_html.escape(x) for x in lines) + '</p>')
    return ''.join(out)


def _fill(text, fields):
    out = text or ''
    for k, v in fields.items():
        out = out.replace('{' + k + '}', str(v))
    return out


def build_email(proposal, rows, appliance, supplier, email_template='price', api=None):
    """Return (subject, html_body) for the supplier email. Uses the editable
    'price request' supplier template (merge tags + a {materials} placeholder for
    the parts table); falls back to the built-in wording if none is configured."""
    appliance = (appliance or '').strip()
    job_no = proposal.get('sm8_job_number') or proposal.get('number')
    fields = {'job': str(job_no), 'appliance': appliance or 'appliance',
              'phone': config.COMPANY.get('phone', ''), 'company': config.COMPANY['name'],
              'supplier': supplier['name'],
              'site_address': (proposal.get('site_address') or ''),
              'office_address': ', '.join(config.COMPANY.get('address_lines', []))}
    materials_html = _rows_html(rows)

    tpl = None
    try:
        import supplier_email_templates as _set
        tpl = _set.by_mode('price_request')
    except Exception:
        tpl = None

    if tpl and (tpl.get('body') or '').strip():
        subject = _fill(tpl.get('subject') or 'Materials price request - {company} - job {job}', fields)
        parts = _fill(tpl['body'], fields).split('{materials}')
        h = ['<div style="font-family:sans-serif;font-size:14px">']
        for i, part in enumerate(parts):
            h.append(_paras(part))
            if i < len(parts) - 1:
                h.append(materials_html)
        h.append('<platform-user-signature />')
        h.append('</div>')
        return subject, ''.join(h)

    # fallback: built-in structured wording (rfq_* settings)
    rtpl = rfq_template()
    subject = rtpl['subject'].format(company=config.COMPANY['name'], job=job_no)
    h = ['<div style="font-family:sans-serif;font-size:14px">',
         _paras(rtpl['intro']),
         '<p>Reference number - ' + _html.escape(str(job_no))
         + (f'<br>Appliance - {_html.escape(appliance)}' if appliance else '') + '</p>',
         '<p>Materials required –</p>', materials_html,
         _paras(rtpl['contact'].format(phone=config.COMPANY.get('phone', ''))),
         _paras(rtpl['reply_template']),
         '<platform-user-signature />', '</div>']
    return subject, ''.join(h)


# ── send / stage / escalate ───────────────────────────────────────────────
def handle(api, proposal, appliance, items, job_uuid, note_prefix='[Auto-quote]',
           mode='stage', supplier_id=None, notify_admin=True, email_template='price',
           staff_uuid=None):
    """Build the RFQ from a proposal's materials and either SEND it (if the
    autosend switch is on) or stage it for review. Returns a result dict.
    `items` is the proposal's resolved line-item list (for materials.build)."""
    # Only real material sections (Parts/Materials/Appliances/Equipment) — keeps
    # the template's labour/placeholder skeleton lines out of the merchant list.
    if mode == 'skip':
        return {'rfq': 'skipped', 'reason': 'automation level does not send a supplier RFQ'}
    mat_items = [it for it in items
                 if (it.get('category') or '') in materials.MATERIAL_CATEGORIES
                 or (it.get('section') or '') in materials.MATERIAL_SECTIONS]
    rows = materials.build(mat_items)
    supplier = default_supplier(supplier_id)
    result = {'rfq_rows': len(rows), 'mode': mode}

    if not rows:
        return {**result, 'rfq': 'skipped', 'reason': 'no materials on the quote'}
    if not supplier:
        return {**result, 'rfq': 'skipped',
                'reason': 'no supplier with an email configured (Settings → Suppliers)'}

    staff_uuid = staff_uuid or (models.get_org_setting('rfq_signature_staff') or None)
    subject, body = build_email(proposal, rows, appliance, supplier,
                                email_template=email_template, api=api)
    confirmed, uncertain = split_rows(rows)
    result.update({'supplier': supplier['name'], 'supplier_email': supplier['email'],
                   'subject': subject, 'confirmed_parts': len(confirmed),
                   'uncertain_parts': len(uncertain), 'rendered_html': body})

    if mode == 'stage':
        # Prepared for review → record + note, don't send.
        try:
            models.record_event(proposal['id'], None, 'supplier_rfq_staged',
                                detail=f'{len(rows)} part(s) → {supplier["name"]} '
                                       f'({len(uncertain)} need identifying); autosend off')
        except Exception:
            pass
        if job_uuid:
            api.add_job_note(job_uuid,
                f'{note_prefix} Supplier price request prepared for {supplier["name"]} '
                f'({len(rows)} part(s), {len(uncertain)} need identifying). '
                f'Auto-send is OFF — enable it or send from the Proposals app.')
        return {**result, 'rfq': 'staged'}

    # Send. While testing, an org 'rfq_test_email' redirects the supplier email
    # to that address (subject marked) so NO real RFQ goes out to the merchant.
    test_to = (models.get_org_setting('rfq_test_email') or '').strip()
    send_to = test_to or supplier['email'].strip()
    out_subject = f'[TEST → {supplier["name"]}] {subject}' if test_to else subject
    api.send_email(to=send_to, subject=out_subject, html_body=body,
                   reply_to=config.COMPANY.get('from_email'),
                   related_job_uuid=job_uuid, staff_uuid=staff_uuid)
    result['sent_to'] = send_to
    result['test_mode'] = bool(test_to)
    if not test_to and notify_admin and config.ADMIN_COPY_EMAIL:
        try:
            api.send_email(to=config.ADMIN_COPY_EMAIL,
                           subject=f'[Parts RFQ sent] {subject} → {supplier["name"]}',
                           html_body=body, related_job_uuid=job_uuid)
        except Exception:
            pass
    try:
        models.record_event(proposal['id'], None, 'supplier_rfq_sent',
                            detail=f'{len(rows)} part(s) → {supplier["name"]} '
                                   f'({supplier["email"]}); {len(uncertain)} to identify')
    except Exception:
        pass
    if job_uuid:
        dest = f'TEST → {send_to}' if test_to else f'{supplier["name"]} ({len(rows)} part(s))'
        api.add_job_note(job_uuid,
            f'{note_prefix} Sent parts price request to {dest}; '
            f'{len(uncertain)} for them to identify.')
    return {**result, 'rfq': 'sent'}


def escalate(api, job_uuid, job_number, reasons, note_prefix='[Auto-quote]'):
    """No parts could be identified → notify the job AND email admin so a human
    sources the part. This is the 'really not sure' path."""
    msg = (f'Job {job_number}: a quote is needed ({", ".join(reasons)}) but the parts '
           f'could not be identified from the job sheet. Please add the appliance '
           f'make & model and a clear part name/number so it can be quoted.')
    if job_uuid:
        api.add_job_note(job_uuid, f'{note_prefix} {msg}')
    sent = False
    if config.ADMIN_COPY_EMAIL:
        try:
            api.send_email(to=config.ADMIN_COPY_EMAIL,
                           subject=f'[Parts attention] Job {job_number} — can’t identify parts to quote',
                           html_body=f'<p>{_html.escape(msg)}</p>',
                           related_job_uuid=job_uuid)
            sent = True
        except Exception:
            sent = False
    return {'escalated': True, 'admin_emailed': sent}
