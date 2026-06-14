"""ServiceM8 write-back: billing lines, PDF attachment, audit note, status."""
import os
import sys
import urllib.request

import config

sys.path.insert(0, config.SM8_LIB)
from sm8_api import SM8API  # noqa: E402

# Optional ServiceM8 staff UUID to attribute write-backs to. Empty by
# default; set PROPOSALS_SM8_STAFF_UUID to your own staff UUID if needed.
STAFF_UUID = os.environ.get('PROPOSALS_SM8_STAFF_UUID', '')
ATTACH_FILE_URL = 'https://api.servicem8.com/api_1.0/Attachment/{uuid}.file'


def client():
    return SM8API()


def write_billing_lines(api, job_uuid, items):
    """Create a ServiceM8 jobmaterial billing line per chosen price item.
    Returns the list of created material UUIDs."""
    import sm8_tax
    created = []
    for it in items:
        if it['item_type'] != 'price':
            continue
        # blank seed lines (no heading, no price) never reach the customer doc
        # or the PDF — keep them off the invoice too
        if not (it.get('heading') or '').strip() and not float(it.get('unit_price') or 0):
            continue
        qty = float(it.get('qty') or 1)
        unit = float(it.get('unit_price') or 0)
        disc = float(it.get('discount') or 0)
        # the billed unit price honours the quote's % discount — the invoice
        # must charge what was accepted, not the pre-discount price
        eff_unit = round(unit * (100 - disc) / 100, 2) if disc else unit
        name = (it.get('heading') or it.get('description') or 'Item')
        if disc:
            name = f'{name} (less {disc:g}%)'
        fields = {
            'name': name[:255],
            'quantity': qty,
            'price': eff_unit,
            'cost': float(it.get('cost_price') or 0),
            'displayed_amount': round(eff_unit * qty, 2),  # SM8 wants the line total
        }
        # carry the quote's tax rate onto the billing line, or invoicing falls
        # back to the account default and charges the wrong VAT
        tax_uuid = (it.get('sm8_tax_rate_uuid')
                    or sm8_tax.uuid_for_rate(it.get('vat_rate')))
        if tax_uuid:
            fields['tax_rate_uuid'] = tax_uuid
        if it.get('sm8_material_uuid'):
            fields['material_uuid'] = it['sm8_material_uuid']
        try:
            uuid = api.add_job_material(job_uuid, fields)
            if uuid:
                created.append(uuid)
        except Exception as e:
            print(f'  ! billing line failed ({fields["name"]}): {e}')
    return created


def write_discount_lines(api, job_uuid, items, overall_discount_pct):
    """A whole-quote discount becomes one NEGATIVE jobmaterial line per VAT
    rate present in the chosen lines — so the invoice shows the discount
    transparently AND each rate's VAT reconciles exactly. Returns created
    UUIDs."""
    import sm8_tax
    from collections import OrderedDict
    pct = float(overall_discount_pct or 0)
    if pct <= 0:
        return []
    by_rate = OrderedDict()                       # rate -> [ex-VAT base, uuid]
    for it in items:
        if it['item_type'] != 'price':
            continue
        if not (it.get('heading') or '').strip() and not float(it.get('unit_price') or 0):
            continue
        qty = float(it.get('qty') or 1)
        unit = float(it.get('unit_price') or 0)
        disc = float(it.get('discount') or 0)
        base = round(unit * (100 - disc) / 100, 2) * qty if disc else unit * qty
        rate = it.get('vat_rate') or 0
        slot = by_rate.setdefault(rate, [0.0, None])
        slot[0] += base
    created = []
    for rate, (base, _) in by_rate.items():
        amount = -round(base * pct / 100, 2)
        if amount == 0:
            continue
        fields = {
            'name': f'Quote discount ({pct:g}%)'[:255],
            'quantity': 1, 'price': amount, 'cost': 0,
            'displayed_amount': amount,
        }
        tax_uuid = sm8_tax.uuid_for_rate(rate)
        if tax_uuid:
            fields['tax_rate_uuid'] = tax_uuid
        try:
            uuid = api.add_job_material(job_uuid, fields)
            if uuid:
                created.append(uuid)
        except Exception as e:
            print(f'  ! discount line failed ({rate}%): {e}')
    return created


def list_active_lines(api, job_uuid):
    """Active billing lines currently on the job (empty list on API failure —
    callers only use this to warn, never to act)."""
    try:
        return [m for m in api.list_job_materials(job_uuid)
                if int(m.get('active') or 0)]
    except Exception as e:
        print(f'  ! listing job billing lines failed: {e}')
        return []


def deactivate_lines(api, uuids):
    """Deactivate previously-written quote lines (variation re-accept).
    Returns how many were switched off."""
    done = 0
    for u in uuids:
        try:
            if api.update_job_material(u, {'active': 0}):
                done += 1
        except Exception as e:
            print(f'  ! deactivating line {u} failed: {e}')
    return done


def upload_pdf(api, job_uuid, pdf_bytes, filename):
    """Create an attachment record on the job and upload the PDF bytes.
    Returns the attachment UUID, or None on failure."""
    auuid = api._post_get_uuid('attachment.json', {
        'related_object': 'job',
        'related_object_uuid': job_uuid,
        'attachment_name': filename,
        'file_type': '.pdf',
        'active': 1,
    })
    if not auuid:
        return None
    req = urllib.request.Request(
        ATTACH_FILE_URL.format(uuid=auuid),
        data=pdf_bytes, method='POST',
        headers={'X-Api-Key': api._api_key, 'Content-Type': 'application/pdf'})
    try:
        urllib.request.urlopen(req, timeout=120)
        return auuid
    except Exception as e:
        print(f'  ! PDF upload failed: {e}')
        return None


def job_note(api, job_uuid, text):
    """Write a clean job note (no agent prefix)."""
    try:
        return api.add_job_note(job_uuid, text)
    except Exception as e:
        print(f'  ! job note failed: {e}')
        return False
