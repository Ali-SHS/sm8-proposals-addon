#!/usr/bin/env python3
"""
repair_quote.py — Job Sheet → draft repair/parts quote (SHS Proposals).

ONE consolidated workflow that replaces the old split scripts
(repair_quote_workflow.py + completion_review.py + shs-parts-rfq.py). No agent
personas, no Slack. It is triggered per-job by a ServiceM8 Job Sheet webhook and
ends in a DRAFT proposal; the supplier price-request is skipped/staged/sent
according to the matched trigger's automation level.

WHAT TRIGGERS IT
    The engineer's ServiceM8 **Job Sheet form**, not the job's status or
    category. If the latest Job Sheet says any of:
        • Quote Req = Yes
        • Parts Required = Yes
        • Work Still Required = Yes
    the job needs a quote — whether it is a Work Order, a Completed job, or a
    Quote. (The old workflow only fired on `Repair` categories, so service
    jobs like a landlord gas service slipped through.)

WHERE THE QUOTE IS BUILT (Ali's rule)
    • If the source job is **Completed** → create a NEW Work Order job, linked
      back to the source, and build the quote on that new Work Order.
    • If the source job is **not** completed → build the quote on the existing
      job card.

THE QUOTE ITSELF
    Always built on the **Repair template** in the Proposals app (the editable
    "Repair" org template, falling back to the built-in one), so there is one
    structured template to reuse and refine. The automation drops the
    identified parts + a scope summary into that template skeleton.

THE FLOW (per job)
    1. Read the Job Sheet form fields (trigger flags + Quote Description +
       Details of Work Carried Out + Labour Req).
    2. Establish the APPLIANCE (boiler make/model) from this job's gas-safety
       certificate first, then prior jobs, then the data-plate photo.
    3. LLM: turn the engineer's words (form text + notes) into a structured
       parts list (description, manufacturer, part number, qty).
    4. PRICE each part against the Proposals catalogue (live Odoo→price-book→
       margin). Parts not in the catalogue become a blank priced line + a
       review flag, so the operator just types the price.
    5. If parts CANNOT be identified at all → write a note on the SM8 job
       ("couldn't identify parts — need make/model or a part number") and stop.
    6. Otherwise → (completed? make a Work Order) → create a DRAFT proposal from
       the Repair template on the target job, and note the SM8 job(s).

    Today step 6 produces a DRAFT a human reviews and sends. Once the numbers
    are trusted this whole flow can run unattended on a timer.

USAGE
    repair_quote.py --job 14187            # dry run: show what it would do
    repair_quote.py --job 14187 --apply    # make the WO (if completed) + draft
    repair_quote.py --scan --days 2        # find jobs whose Job Sheet triggers
    repair_quote.py --scan --days 2 --apply
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

# ── paths: the Proposals app (models/catalog/config/db) + the SM8 client ──────
PROPOSALS_DIR = '/opt/shs/proposals'
for _p in (PROPOSALS_DIR,):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402  (Proposals app config — loads /etc/shs-proposals.env)

OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions'
MODEL = 'anthropic/claude-sonnet-4-6'

# The Job Sheet form the engineer fills in on every visit. The trigger flags
# and the free-text describing the work live here.
JOB_SHEET_FORM_UUID = '112c4146-a09e-4f1f-84ba-223f1428425b'

# The structured template repair/parts quotes are built on (Ali edits this).
REPAIR_TEMPLATE_NAME = 'Repair'

# A short, machine-authored prefix so our own notes are easy to spot and never
# get re-read as an engineer "further work" signal.
NOTE_PREFIX = '[Auto-quote]'


# ════════════════════════════════════════════════════════════════════════
# 1. Job Sheet — read the trigger flags + the work text
# ════════════════════════════════════════════════════════════════════════

def _parse_fields(field_data):
    """SM8 stores form_response.field_data as a JSON string of {Question,Response}."""
    if isinstance(field_data, list):
        return field_data
    if isinstance(field_data, str) and field_data:
        try:
            return json.loads(field_data)
        except Exception:
            return []
    return []


def _field(fields, question):
    """Case-insensitive lookup of a form field's Response by its Question."""
    ql = question.lower()
    for f in fields:
        if (f.get('Question') or '').lower() == ql:
            return (f.get('Response') or '').strip()
    return ''


def _latest_form(responses, form_uuid):
    matches = [r for r in responses if r.get('form_uuid') == form_uuid]
    matches.sort(key=lambda r: r.get('edit_date') or r.get('date_created') or '',
                 reverse=True)
    return matches[0] if matches else None


def read_job_sheet(responses):
    """Pull the trigger flags + work text out of the latest Job Sheet response."""
    r = _latest_form(responses, JOB_SHEET_FORM_UUID)
    if not r:
        return None
    f = _parse_fields(r.get('field_data'))
    yes = lambda v: (v or '').strip().lower() == 'yes'
    return {
        'quote_req':           yes(_field(f, 'Quote Req')),
        'parts_required':      yes(_field(f, 'Parts Required')),
        'parts_fitted':        yes(_field(f, 'Parts Fitted')),
        'work_still_required': yes(_field(f, 'Work Still Required')),
        'job_completed':       _field(f, 'Job Completed'),
        'labour_req':          _field(f, 'Labour Req'),
        'quote_description':   _field(f, 'Quote Description'),
        'details':             _field(f, 'Details of Work Carried Out'),
    }


def trigger_reasons(js):
    """The Job Sheet flags that mean 'this job needs a quote'."""
    if not js:
        return []
    reasons = []
    if js['quote_req']:
        reasons.append('Quote Req: Yes')
    if js['parts_required']:
        reasons.append('Parts Required: Yes')
    if js['work_still_required']:
        reasons.append('Work Still Required: Yes')
    return reasons


# ════════════════════════════════════════════════════════════════════════
# 2. Appliance — what are the parts FOR? (boiler make/model)
# ════════════════════════════════════════════════════════════════════════

def appliance_from_forms(responses):
    """Read the boiler make/model off a gas-safety certificate on THIS job."""
    best = {}
    for r in responses:
        f = _parse_fields(r.get('field_data'))
        make = _field(f, 'Appliance make')
        model = _field(f, 'Appliance model')
        atype = _field(f, 'Appliance type')
        if make and model and model.lower() not in ('not visible', 'data not visible'):
            best = {'make': make, 'model': model,
                    'type': (atype or 'boiler').lower(), 'source': 'gas certificate (this job)'}
    return best


def appliance_from_history(api, job):
    """Escalation: read certs on the property's PRIOR jobs (service jobs first)."""
    try:
        hist = [h for h in api.list_jobs(company_uuid=job.get('company_uuid', ''),
                                         active_only=False)
                if h.get('uuid') != job.get('uuid')]
    except Exception:
        return {}
    hist.sort(key=lambda h: h.get('edit_date', ''), reverse=True)
    hist.sort(key=lambda h: 'service' not in (h.get('job_description', '') or '').lower())
    for h in hist[:6]:
        try:
            found = appliance_from_forms(api.get_form_responses(h['uuid']))
        except Exception:
            found = {}
        if found:
            found['source'] = f"gas certificate (job #{h.get('generated_job_id')})"
            return found
    return {}


def appliance_from_photos(api, job_uuid):
    """Scan ALL data-plate photos on the job for make/model and — the prize —
    the GC number, the definitive boiler identifier. Returns the first read that
    carries a GC number, else the first that at least has make/model."""
    try:
        from dataplate_parts_finder import parse_dataplate
    except Exception:
        return {}
    try:
        atts = api._get('attachment.json',
                        {'$filter': f"related_object_uuid eq '{job_uuid}'"}) or []
    except Exception:
        return {}
    import base64
    import urllib.request
    imgs = [a for a in atts if a.get('active') == 1
            and (a.get('file_type') or '').lower() in ('.jpg', '.jpeg', '.png', '.heic')]
    best = {}
    for a in imgs[:8]:
        try:
            url = f"https://api.servicem8.com/api_1.0/Attachment/{a['uuid']}.file"
            req = urllib.request.Request(url, headers={'X-Api-Key': api._api_key})
            data = urllib.request.urlopen(req, timeout=60).read()
            media = 'image/png' if (a.get('file_type') or '').lower() == '.png' else 'image/jpeg'
            dp = parse_dataplate(base64.b64encode(data).decode(), media) or {}
        except Exception:
            continue
        if dp.get('manufacturer') and dp.get('model'):
            res = {'make': dp['manufacturer'], 'model': dp['model'], 'type': 'boiler',
                   'gc_number': dp.get('gc_number'), 'serial': dp.get('serial_number'),
                   'source': 'data-plate photo'}
            if dp.get('gc_number'):
                return res
            best = best or res
    return best


# ════════════════════════════════════════════════════════════════════════
# 3. Parts — turn the engineer's words into a structured list (LLM)
# ════════════════════════════════════════════════════════════════════════

def _openrouter_key():
    v = os.environ.get('OPENROUTER_API_KEY')
    if v:
        return v
    for envf in ('/etc/shs-proposals.env', '/etc/shs-agents.env'):
        try:
            for line in Path(envf).read_text().splitlines():
                if line.startswith('OPENROUTER_API_KEY='):
                    return line.split('=', 1)[1].strip().strip('"').strip("'")
        except FileNotFoundError:
            continue
    raise RuntimeError('OPENROUTER_API_KEY not set (env, /etc/shs-proposals.env or /etc/shs-agents.env)')


def gather_work_text(api, job, js):
    """Everything that describes the required work. CRUCIALLY this includes the
    Job Sheet FORM fields (where the engineer actually writes the quote/parts),
    not just the job notes — the old parts script only read notes and so missed
    form-only jobs entirely."""
    bits = [f"Job description: {job.get('job_description', '')}"]
    if js:
        for label, key in (('Quote description', 'quote_description'),
                           ('Details of work carried out', 'details'),
                           ('Labour requirement', 'labour_req')):
            if js.get(key):
                bits.append(f"{label}: {js[key]}")
    try:
        for r in api.get_form_responses(job['uuid']):
            for f in _parse_fields(r.get('field_data')):
                q = (f.get('Question') or '').lower()
                resp = (f.get('Response') or '').strip()
                if resp and ('defect' in q or 'further comment' in q or 'remedial' in q):
                    bits.append(f"{f.get('Question')}: {resp}")
    except Exception:
        pass
    try:
        for n in api.get_job_notes(job['uuid']):
            txt = (n.get('note') or '').strip()
            if txt and not txt.startswith('['):
                bits.append(f"Note: {txt}")
    except Exception:
        pass
    return '\n'.join(bits)[:8000]


def extract_parts(work_text):
    """LLM: establish the appliance + a concrete parts list a supplier can price."""
    schema = {
        'job_type': 'string — one of: repair, install, service, plumbing, other',
        'scope_summary': 'string — ONE concise, customer-facing sentence describing the works to quote',
        'appliance': {'type': 'string|null', 'make': 'string|null', 'model': 'string|null'},
        'is_repair': 'bool — repairing an existing appliance (parts are make/model specific)',
        'parts_identified': 'bool — true only if at least one concrete part/material is named',
        'parts': [{'description': 'string', 'manufacturer': 'string|null',
                   'spec': 'string|null — the part\'s own model/spec, e.g. "V4043H 28mm 2-port"',
                   'appliance_specific': 'bool — true if specific to a boiler make/model; '
                                         'false for a standalone item (valve, pump, water meter, TRV, cylinder, pipe)',
                   'part_number': 'string|null — only if actually stated',
                   'qty': 'int (default 1)',
                   'unit_price': 'float|null — ONLY if a price for THIS item is explicitly stated'}],
        'labour': {'hours': 'float|null — if stated', 'amount_gbp': 'float|null — ONLY if a labour price is stated'},
        'materials_total_gbp': 'float|null — a single stated materials/parts total, ONLY if given as a lump (not per item)',
        'confidence': 'float 0-1',
    }
    system = (
        'You support a UK heating & plumbing firm preparing a customer quote for ANY job type '
        "(repair, install, service, general plumbing). From the engineer's job sheet and notes:\n"
        '1) SCOPE: summarise the works to quote in one plain, customer-facing sentence.\n'
        '2) MATERIALS: extract ONLY the physical parts/materials a SUPPLIER must price. Do not '
        'invent items; ignore travel and van-stock consumables unless explicitly listed.\n'
        '3) PRICES: capture any prices the engineer has ALREADY stated — labour (£ and/or hours) '
        'and materials (a price per item if itemised, otherwise a single lump materials total). '
        'Never invent or estimate a price; only report figures actually written.\n'
        '4) APPLIANCE: identify a boiler/appliance make & model ONLY if an appliance is being '
        'repaired; otherwise leave appliance null. For each material say whether it is '
        'appliance_specific (a boiler-specific spare) or a standalone item.\n'
        'Only fill make/model/part_number/prices when actually stated — never guess. Return ONLY JSON.')
    _examples = ''
    try:
        import models as _m
        if str(_m.get_org_setting('autoquote_fewshot', '0')).strip() in ('1', 'true', 'on', 'yes'):
            import feedback as _fb
            _ex = _fb.recent_examples(limit=3)
            if _ex:
                _examples = ('\n\nRECENT EXAMPLES — how we priced similar jobs '
                             '(use to guide pricing/wording):\n' + json.dumps(_ex, indent=2))
    except Exception:
        _examples = ''
    payload = {
        'model': MODEL, 'temperature': 0, 'max_tokens': 1500,
        'response_format': {'type': 'json_object'},
        'messages': [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': f'JOB TEXT:\n{work_text}{_examples}\n\n'
             f'SCHEMA:\n{json.dumps(schema, indent=2)}\n\nReturn JSON only.'}],
    }
    req = urllib.request.Request(
        OPENROUTER_URL, data=json.dumps(payload).encode(),
        headers={'Authorization': f'Bearer {_openrouter_key()}',
                 'Content-Type': 'application/json', 'X-Title': 'SHS Repair Quote'})
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read())
    content = data['choices'][0]['message']['content'].strip()
    if content.startswith('```'):
        content = content.split('```', 2)[1].lstrip('json').strip()
    return json.loads(content)


def enrich_part_numbers(parts, appliance):
    """Web-search a manufacturer part number for parts that lack one. ROUTING:
      • appliance-specific spares (a boiler PCB, fan, PRV) are identified via the
        BOILER make/model — the part is only meaningful against that boiler.
      • standalone branded parts (a Honeywell 28mm 2-port valve, a Grundfos pump,
        a TRV) are identified by their OWN make + spec, independent of the boiler.
      • if neither make/model nor a brand is known, we don't guess — the part is
        left for the supplier to identify from a clear description.
    Best-effort; mutates parts in place."""
    try:
        from dataplate_parts_finder import find_part
    except Exception:
        return
    boiler_known = bool(appliance.get('make') and appliance.get('model'))
    boiler = {'manufacturer': appliance.get('make'), 'model': appliance.get('model'),
              'gc_number': appliance.get('gc_number'), 'serial_number': appliance.get('serial')}
    for p in parts:
        if p.get('part_number'):
            p['part_number_route'] = 'stated by engineer'
            continue
        is_appliance = p.get('appliance_specific', True)
        if is_appliance and boiler_known:
            ident, route = boiler, f"boiler {appliance['make']} {appliance['model']}"
        elif p.get('manufacturer'):
            ident = {'manufacturer': p['manufacturer'],
                     'model': p.get('spec') or p.get('description') or ''}
            route = f"part brand {p['manufacturer']}"
        elif boiler_known:
            ident, route = boiler, f"boiler {appliance['make']} {appliance['model']} (fallback)"
        else:
            p['part_number_route'] = 'no make/model or brand — supplier to identify from description'
            continue
        try:
            res = find_part(ident, p.get('description', '')) or {}
        except Exception:
            continue
        if res.get('part_found') and res.get('part_number') and res.get('confidence') in ('high', 'medium'):
            p['part_number'] = res['part_number']
            p['part_number_source'] = f"web search via {route} ({res['confidence']})"
            p['source_site'] = res.get('pricing_source')
            p['confidence_level'] = res.get('confidence')
        else:
            p['part_number_route'] = f"searched via {route}; none confirmed — supplier to identify"


# ════════════════════════════════════════════════════════════════════════
# 4. The Repair template + building the draft items
# ════════════════════════════════════════════════════════════════════════

def _repair_template_id():
    import db
    try:
        with db.cursor() as cur:
            cur.execute("SELECT id FROM org_proposal_template WHERE lower(name)=lower(%s) "
                        "ORDER BY id LIMIT 1", (REPAIR_TEMPLATE_NAME,))
            row = cur.fetchone()
        return (row['id'] if isinstance(row, dict) else row[0]) if row else None
    except Exception:
        return None


def _template_id_by_name(name):
    import db
    try:
        with db.cursor() as cur:
            cur.execute("SELECT id FROM org_proposal_template WHERE lower(name)=lower(%s) "
                        "ORDER BY id LIMIT 1", (name,))
            row = cur.fetchone()
        return (row['id'] if isinstance(row, dict) else row[0]) if row else None
    except Exception:
        return None


def _commercial_template_id(category):
    """Map an SM8 'Commercial - …' job category to its matching org template
    id (fixed-rate commercial templates). None for non-commercial jobs, or when
    no matching template exists yet (caller falls back to the Repair template)."""
    cl = (category or '').lower()
    if 'commercial' not in cl:
        return None
    for kw, name in (('repair', 'Commercial Repair'),
                     ('install', 'Commercial Install'),
                     ('service', 'Commercial Service'),
                     ('callout', 'Commercial Repair')):
        if kw in cl:
            return _template_id_by_name(name)
    return None


def resolve_template(template_id=None):
    """Load a proposal template's structure to build on. With no id, defaults to
    the editable "Repair" org template (then the built-in one). Returns
    {items, stages, margin, id, source}."""
    import models
    tid = template_id if template_id is not None else _repair_template_id()
    if tid:
        otpl = models.get_org_template(tid) or {}
        items = models.org_template_items(tid)
        stages = (models.schedule_template_stages(otpl['schedule_template_id'])
                  if otpl.get('schedule_template_id') else None)
        return {'items': items, 'stages': stages, 'margin': otpl.get('default_margin_pct'),
                'id': tid, 'source': f'DB template "{otpl.get("name", tid)}" (#{tid})'}
    import proposal_templates
    tpl = proposal_templates.get('repair') or {'items': [], 'stages': None}
    stages = (models.schedule_template_stages_by_name(tpl.get('schedule_template'))
              if tpl.get('schedule_template') else None) or tpl.get('stages')
    return {'items': copy.deepcopy(tpl.get('items', [])), 'stages': stages, 'margin': None,
            'id': None, 'source': 'built-in "repair" template'}


def build_items(api, target_job, js, parts, appliance, create=False, settings=None, extract=None):
    """Repair-template skeleton + a scope summary + the identified parts (priced
    against the catalogue). Returns (items, flags, est_total, template_source)."""
    import catalog
    import models

    tpl = resolve_template(settings.get('template_id') if settings else None)
    items, flags = [], []

    # Resolve any <merge tags> in the template against the target job (best-effort).
    base_items = copy.deepcopy(tpl['items'])
    try:
        mctx = models.merge_ctx(_merge_job(target_job))
        for it in base_items:
            it['heading'] = models.resolve_merge_tags(it.get('heading'), mctx)
            it['description'] = models.resolve_merge_tags(it.get('description'), mctx)
    except Exception:
        pass

    make_model = ' '.join(filter(None, [appliance.get('make'), appliance.get('model')])).strip()
    # Single bundled "Works" section: the template skeleton (Labour - 1st hour)
    # then the parts below. The work description is written onto the section in
    # process_job, and the section shows to the customer as one line + total.
    items += base_items
    # Price-aware: if the engineer stated a labour PRICE, use it on the labour line
    # instead of the 1st-hour placeholder (these are the figures to charge, no margin).
    labour = (extract or {}).get('labour') or {}
    lab_amt = labour.get('amount_gbp')
    if lab_amt not in (None, '') and not (settings and settings.get('commercial')):
        applied = False
        for it in base_items:
            # Match the template's labour line by heading (don't require a 'Works'
            # section tag — the editable templates don't all set one).
            if it.get('item_type', 'price') != 'text' and 'labour' in (it.get('heading') or '').lower():
                it['unit_price'] = float(lab_amt); it['qty'] = 1; it['heading'] = 'Labour'
                flags.append(f'Labour set to £{float(lab_amt):.2f} as quoted on the job.')
                applied = True
                break
        if not applied:
            # Template has no labour line (e.g. a bare quote template) — add one so
            # the labour the engineer quoted actually appears on the draft. Added to
            # base_items too so it rolls into the estimate total once.
            lab_line = {'item_type': 'price', 'section': 'Works', 'category': 'Labour',
                        'heading': 'Labour', 'description': None, 'qty': 1,
                        'unit_price': float(lab_amt), 'vat_rate': 20}
            items.append(lab_line); base_items.append(lab_line)
            flags.append(f'Labour line added at £{float(lab_amt):.2f} as quoted on the job.')
    # Parts margin = the template's default (materials only); the global default
    # applies if the template has none. Labour/text lines are never margined here.
    if settings and settings.get('parts_margin_pct') is not None:
        parts_margin = models.resolve_parts_margin(section_default=settings['parts_margin_pct'])
    else:
        parts_margin = models.resolve_parts_margin(template_default=tpl.get('margin'))

    # Then the identified parts. We NEVER assert a web-found part number as fact:
    # the merchant sites are JavaScript-rendered, so a number cannot be
    # deterministically verified from here. A number counts as CONFIRMED only if
    # the org dial `rfq_trust_websearch` is on AND the web search located it at
    # City Plumbing / DHS at high/medium confidence. Everything else is
    # PROVISIONAL: shown as a candidate the merchant must confirm against the
    # boiler (GC number), and never written to the materials DB.
    if settings is not None:
        trust_web = bool(settings.get('trust_websearch'))
    else:
        trust_web = str(models.get_org_setting('rfq_trust_websearch', '0')).strip() in ('1', 'true', 'yes', 'on')
    gc = (appliance.get('gc_number') or '').strip()
    est_total = Decimal('0')
    for p in parts:
        desc = (p.get('description') or '').strip()
        manuf = (p.get('manufacturer') or '').strip()
        qty = int(p.get('qty') or 1)
        heading = ' '.join(filter(None, [manuf, desc])) or 'Part (see job sheet)'
        number = (p.get('part_number') or '').strip() or None
        confirmed = bool(number) and trust_web \
            and p.get('source_site') in ('City Plumbing', 'DHS Spares') \
            and p.get('confidence_level') in ('high', 'medium')

        if confirmed:
            context = f'Boiler part for {make_model}' if make_model else None
            if create:
                item, created, _ = catalog.find_or_create_part(
                    desc, part_number=number, manufacturer=manuf, context=context)
            else:
                hit = catalog.search(number, limit=1)
                item, created = (dict(hit[0]) if hit else None), (not hit)
            if item is not None:
                line = catalog.as_line(item, qty=qty, vat_rate=20, margin=parts_margin)
                line['section'] = 'Works'
                line['category'] = 'Parts'
                line['heading'] = heading
                items.append(line)
                unit = Decimal(str(line.get('unit_price') or 0))
                est_total += unit * qty
                if created:
                    flags.append(f'Added "{heading}" [{number}] to the materials database — set its price.')
                if unit == 0:
                    flags.append(f'Set the price for "{heading}" [{number}].')
                continue

        # PROVISIONAL or no number → a plain Parts line, NOT written to the
        # materials DB. Any candidate number is shown for the merchant to confirm.
        if number:
            rfq_head = f'{heading} — poss. part {number} (please confirm)'
            flags.append(f'Provisional part number {number} for "{desc or heading}" — '
                         f'merchant to confirm against the boiler' + (f' (GC {gc})' if gc else '')
                         + '; not added to the materials DB.')
        else:
            rfq_head = heading
            flags.append(f'No part number for "{desc or heading}" — merchant to identify from the '
                         f'description' + (f' (GC {gc})' if gc else '') + '.')
        unit = p.get('unit_price')
        unit = float(unit) if unit not in (None, '') else 0
        items.append({'item_type': 'price', 'section': 'Works', 'category': 'Parts',
                      'heading': rfq_head, 'description': None, 'qty': qty,
                      'unit_price': unit, 'vat_rate': 20})
        if unit:
            est_total += Decimal(str(unit)) * qty
            flags.append(f'Priced "{desc or heading}" at £{unit:.2f} as quoted.')

    # A stated lump materials total (e.g. "£250 for pipe, valves, fittings") becomes a
    # single priced "Materials (as quoted)" line — only when no per-item prices were given.
    mat_total = (extract or {}).get('materials_total_gbp')
    if mat_total not in (None, '') and not any(p.get('unit_price') not in (None, '') for p in parts):
        items.append({'item_type': 'price', 'section': 'Works', 'category': 'Materials',
                      'heading': 'Materials (as quoted)', 'description': None, 'qty': 1,
                      'unit_price': float(mat_total), 'vat_rate': 20})
        est_total += Decimal(str(mat_total))
        flags.append(f'Materials allowance set to £{float(mat_total):.2f} as quoted.')

    # Labour note: only nudge for the hours if NO labour price was stated above.
    if js.get('labour_req') and (extract or {}).get('labour', {}).get('amount_gbp') in (None, ''):
        flags.append(f'Labour Req on the job sheet = "{js["labour_req"]}" — set the labour line to match.')

    # Roll the template's own priced lines into the estimate too.
    for it in base_items:
        if it.get('item_type', 'price') != 'text':
            est_total += Decimal(str(it.get('unit_price') or 0)) * Decimal(str(it.get('qty') or 1))

    return items, flags, est_total, tpl['source']


def _merge_job(job):
    """A minimal job dict shaped the way the app's merge_ctx expects."""
    return {
        'uuid': job.get('uuid'),
        'number': job.get('generated_job_id'),
        'customer': job.get('_customer_name', ''),
        'email': job.get('_customer_email', ''),
        'description': job.get('job_description', ''),
        'address': (job.get('job_address') or '').replace('\n', ', '),
    }


# ════════════════════════════════════════════════════════════════════════
# 5. Target job — completed ⇒ new Work Order, else the existing card
# ════════════════════════════════════════════════════════════════════════

def ensure_target_job(api, source_job, js, apply, new_wo=True):
    """Decide which job the quote is built on. Completed source ⇒ a NEW Work
    Order linked back to it; otherwise the source job itself. Returns
    (target_job_or_None, info)."""
    status = (source_job.get('status') or '').strip().lower()
    src_no = source_job.get('generated_job_id')
    if status != 'completed' or not new_wo:
        return source_job, {'mode': 'existing_card', 'job_number': src_no}

    summary = js.get('quote_description') or js.get('details') \
        or 'Further works / parts identified on the job sheet.'
    desc = f'Quote / further works from completed job {src_no}.\n\n{summary}'
    if not apply:
        return None, {'mode': 'new_work_order', 'created': False, 'linked_to': src_no}

    new_uuid = api.create_job({
        'company_uuid': source_job.get('company_uuid'),
        'job_address': source_job.get('job_address') or '',
        'status': 'Quote',
        'category_uuid': source_job.get('category_uuid'),
        'job_description': desc,
    })
    if not new_uuid:
        return None, {'mode': 'new_quote', 'created': False, 'error': 'create_job returned no uuid'}
    # Carry the job contact(s) across from the source job — create_job does NOT
    # copy them, so without this the new quote has no customer contact details.
    contacts_copied = 0
    try:
        for c in (api.list_job_contacts(source_job['uuid']) or []):
            if str(c.get('active', 1)) in ('0', 'False'):
                continue
            fields = {k: c[k] for k in ('first', 'last', 'email', 'phone', 'mobile', 'type')
                      if c.get(k)}
            if fields:
                api.add_job_contact(new_uuid, {**fields, 'active': 1})
                contacts_copied += 1
    except Exception:
        pass
    new_job = api.get_job(new_uuid)
    new_no = new_job.get('generated_job_id')
    api.add_job_note(new_uuid, f'{NOTE_PREFIX} Created from completed job {src_no} to quote '
                               f'the further works / parts.')
    api.add_job_note(source_job['uuid'], f'{NOTE_PREFIX} Created new Quote #{new_no} to '
                                         f'quote the further works / parts.')
    return new_job, {'mode': 'new_quote', 'created': True,
                     'job_number': new_no, 'job_uuid': new_uuid, 'linked_to': src_no,
                     'contacts_copied': contacts_copied}


# ════════════════════════════════════════════════════════════════════════
# 6. The end-to-end flow for one job
# ════════════════════════════════════════════════════════════════════════

def _sm8():
    from sm8_api import SM8API
    return SM8API()


def _already_handled(api, source_job):
    """Idempotency: have WE already auto-quoted this source? We check our own
    [Auto-quote] note markers — NOT any pre-existing manual proposal, so a job
    with old quotes can still get a fresh repair quote."""
    completed = (source_job.get('status') or '').strip().lower() == 'completed'
    markers = ((f'{NOTE_PREFIX} Created new Quote', f'{NOTE_PREFIX} Created new Work Order')
               if completed else (f'{NOTE_PREFIX} Draft quote',))
    try:
        for n in api.get_job_notes(source_job['uuid']):
            note = (n.get('note') or '')
            if any(note.startswith(m) for m in markers):
                return True
    except Exception:
        pass
    return False


def _category_name(api, job):
    """The SM8 job's dispatch category name (e.g. 'Domestic - Repair'), '' if none."""
    cu = (job.get('category_uuid') or '').strip()
    if not cu:
        return ''
    try:
        for c in (api._get('category.json') or []):
            if c.get('uuid') == cu:
                return (c.get('name') or '').strip()
    except Exception:
        pass
    return ''


def _words(s):
    return {w for w in ''.join(c if c.isalpha() else ' '
            for c in (s or '').lower()).split() if len(w) >= 4}


def _desc_match(a, b):
    return bool(_words(a) & _words(b))


def _merge_vision(text_parts, vision_parts, appliance, min_conf=0.8):
    """Fold photo-identified parts into the text list: enrich a matching part's
    price from a visible ticket, and add clearly-photographed priced/high-conf
    parts. A 'GC ...' value is a boiler identifier, not an orderable part."""
    out = list(text_parts or [])
    for v in (vision_parts or []):
        try:
            conf = float(v.get('confidence') or 0)
        except (TypeError, ValueError):
            conf = 0
        desc = (v.get('description') or '').strip()
        if conf < min_conf or not desc:
            continue
        pn = (v.get('part_number') or '').strip()
        if pn and 'GC' in pn.upper():
            pn = ''
        try:
            price = float(v.get('price_gbp')) if v.get('price_gbp') not in (None, '') else None
        except (TypeError, ValueError):
            price = None
        match = next((p for p in out if _desc_match(p.get('description', ''), desc)), None)
        if match:
            if price and not match.get('unit_price'):
                match['unit_price'] = price
                match['_priced_from_photo'] = True
            continue
        if price is not None or conf >= 0.9:
            out.append({'description': desc, 'manufacturer': (v.get('manufacturer') or None),
                        'spec': (v.get('spec') or None), 'part_number': (pn or None),
                        'qty': int(v.get('qty')) if str(v.get('qty') or '1').isdigit() else 1,
                        'unit_price': price, 'appliance_specific': False, '_from_photo': True})
    return out


def process_job(job_ref, apply=False, manual=False):
    """Run the whole workflow for one job (by number or uuid)."""
    api = _sm8()
    if isinstance(job_ref, str) and '-' in job_ref and len(job_ref) > 20:
        job = api.get_job(job_ref)
    else:
        jobs = api.list_jobs_by_number(str(job_ref))
        job = jobs[0] if jobs else None
    if not job:
        return {'ok': False, 'error': f'job {job_ref} not found'}

    job_uuid = job['uuid']
    job_no = str(job.get('generated_job_id', job_ref))
    address = (job.get('job_address') or '').split('\n')[0].rstrip(',').strip()
    result = {'ok': True, 'job_number': job_no, 'address': address,
              'status': job.get('status', ''), 'applied': apply}

    responses = api.get_form_responses(job_uuid)
    js = read_job_sheet(responses)
    reasons = trigger_reasons(js)
    js = js or {}   # no Job-Sheet form -> downstream (build_items etc.) treats it as an empty dict
    if not reasons and manual:
        reasons = ['Manual auto-quote']
    result['triggers'] = reasons
    if not reasons:
        result['action'] = 'skip'
        result['reason'] = 'no Job Sheet trigger (Quote Req / Parts Required / Work Still Required)'
        return result

    # Route the job via the configurable triggers (WHEN -> DO).
    import autoquote_settings
    import autoquote_triggers
    if not autoquote_settings.master_enabled() and not manual:
        result['action'] = 'skip'
        result['reason'] = 'auto-quote master switch is off'
        return result
    trig = autoquote_triggers.match(job, responses)
    if not trig:
        if manual:
            trig = {'name': 'Manual auto-quote', 'template_id': None,
                    'automation_level': 'draft'}
        else:
            result['action'] = 'skip'
            result['reason'] = 'no auto-quote trigger matched this job sheet'
            return result
    result['trigger'] = trig['name']
    template_id = trig.get('template_id')
    # Category-aware: commercial jobs build on their matching 'Commercial …'
    # template (fixed rates); otherwise the standard Repair template is used.
    is_commercial = False
    if template_id is None:
        _catnm = _category_name(api, job)
        _cid = _commercial_template_id(_catnm)
        if _cid:
            template_id = _cid
            is_commercial = True
        elif 'commercial' in (_catnm or '').lower():
            result.setdefault('notes', []).append(
                f'No specific template for "{_catnm}" yet — used the standard Repair template.')
    tpl = resolve_template(template_id)
    settings = autoquote_settings.get_effective(template_id or tpl.get('id'))
    if is_commercial:
        settings['commercial'] = True
    level = trig.get('automation_level') or settings.get('automation_level')
    if manual:
        level = 'draft'  # the manual 'Auto-quote this job' button only drafts — never auto-sends
    if level == 'off':
        result['action'] = 'skip'
        result['reason'] = f"trigger '{trig['name']}' is set to off"
        return result
    settings['automation_level'] = level
    settings['rfq_mode'] = autoquote_settings.RFQ_MODE.get(level, 'skip')
    result['template'] = tpl['source']
    result['automation_level'] = level

    if _already_handled(api, job) and not manual:
        result['action'] = 'skip'
        result['reason'] = 'already handled (a Work Order / proposal exists for this job)'
        return result

    # Appliance: this job's cert → history for make/model. ALWAYS scan the
    # data-plate photos for the GC number — the definitive boiler identifier that
    # makes the part lookup reliable and that the supplier RFQ quotes against.
    appliance = appliance_from_forms(responses) or appliance_from_history(api, job) or {}
    if not appliance.get('gc_number'):
        photo = appliance_from_photos(api, job_uuid)
        if not appliance:
            appliance = photo
        else:
            for k in ('gc_number', 'serial'):
                if photo.get(k):
                    appliance[k] = photo[k]
    mk = ' '.join(filter(None, [appliance.get('make'), appliance.get('model')])).strip()
    if mk and appliance.get('gc_number'):
        mk += f" (GC {appliance['gc_number']})"
    result['appliance'] = mk or None

    # Parts.
    work_text = gather_work_text(api, job, js)
    extract = extract_parts(work_text)
    parts = extract.get('parts') or []
    # Phase 2: read the job's photos for parts + visible prices (e.g. a price
    # ticket beside the meter) and merge them in.
    try:
        import part_vision
        vparts = part_vision.scan_job_images(api, job_uuid)
    except Exception:
        vparts = []
    if vparts:
        parts = _merge_vision(parts, vparts, appliance)
        extract['parts'] = parts
        result['vision_parts'] = len(vparts)
        if parts:
            extract['parts_identified'] = True
    if not (extract.get('parts_identified') and parts):
        # Only block when the job genuinely needs a spare PART we couldn't pin
        # down (an appliance repair). A works/labour job — a reconfiguration, a
        # design change, general plumbing — has no discrete part to name, so if
        # there is a clear scope and/or a stated price, draft the works quote
        # instead of blocking and demanding an irrelevant appliance make/model.
        needs_parts = bool(extract.get('is_repair')
                           or any(p.get('appliance_specific') for p in parts))
        has_quotable = bool(
            (extract.get('scope_summary') or js.get('quote_description') or js.get('details'))
            or (extract.get('labour') or {}).get('amount_gbp') not in (None, '')
            or extract.get('materials_total_gbp') not in (None, ''))
        if needs_parts or not has_quotable:
            result['action'] = 'blocked'
            result['reason'] = ('could not identify parts for the appliance repair'
                                if needs_parts
                                else 'nothing quotable on the job sheet (no parts, scope or price)')
            if apply:
                import supplier_rfq
                result['escalation'] = supplier_rfq.escalate(api, job_uuid, job_no, reasons, NOTE_PREFIX)
            return result
        # Works/labour quote: proceed with no discrete parts. build_items handles
        # an empty parts list (template skeleton + scope + any stated labour /
        # materials lump). No supplier RFQ is sent when there are no parts.
        result['works_only'] = True
        parts = []
        extract['parts'] = []

    # Non-appliance jobs (e.g. plumbing): if the text names no appliance, no
    # boiler-specific part, and it isn't a repair, drop any on-site boiler pulled
    # from job history so it never reaches the customer quote or the supplier RFQ.
    _exa = extract.get('appliance') or {}
    if not (_exa.get('make') or _exa.get('model') or extract.get('is_repair')
            or any(p.get('appliance_specific') for p in parts)):
        appliance = {}
        result['appliance'] = None

    enrich_part_numbers(parts, appliance)
    result['parts'] = [{'qty': p.get('qty', 1),
                        'item': ' '.join(filter(None, [p.get('manufacturer'), p.get('description')])),
                        'part_number': p.get('part_number')} for p in parts]

    # Target job: completed ⇒ new Work Order; else the existing card.
    target_job, wo_info = ensure_target_job(api, job, js, apply,
                                            new_wo=bool(settings.get('new_wo_on_completed')))
    result['target'] = wo_info
    tj = target_job or job  # for titles/merge in dry-run

    # Attach resolved customer so merge tags + the proposal carry it.
    try:
        _comp = api.get_company(tj.get('company_uuid', '')) or {}
        _bname = _comp.get('name', '') or ''
        # a per-site/property company bills to its PARENT (landlord/company) — show
        # the parent's name as the customer, matching ServiceM8's billing party.
        if _comp.get('parent_company_uuid'):
            _pc = api.get_company(_comp['parent_company_uuid']) or {}
            if (_pc.get('name') or '').strip():
                _bname = _pc['name']
        tj['_customer_name'] = _bname
        tj['_customer_email'] = api.get_primary_contact_email(tj.get('company_uuid', '')) or ''
    except Exception:
        tj['_customer_name'] = tj.get('_customer_name', '')
        tj['_customer_email'] = tj.get('_customer_email', '')

    items, flags, est_total, tpl_source = build_items(api, tj, js, parts, appliance,
                                                      create=apply, settings=settings, extract=extract)
    result['template'] = tpl_source
    result['review_flags'] = flags
    tgt_no = tj.get('generated_job_id', job_no)
    _cat = _category_name(api, job)
    title = f'Quote {tgt_no} - {_cat}' if _cat else f'Quote {tgt_no}'
    result['proposal_title'] = title

    if not apply:
        result['action'] = 'dry-run'
        result['would_create'] = {'on_job': tgt_no, 'title': title,
                                  'line_count': len(items),
                                  'est_priced_subtotal': float(est_total)}
        return result

    import models
    stages = tpl['stages'] or models.default_stages(est_total)
    vu_days = int(settings.get('valid_until_days') or 30)
    valid_until = (datetime.now(timezone.utc) + timedelta(days=vu_days)).date()
    data = models.create_proposal(
        sm8_job_uuid=tj['uuid'], sm8_job_number=str(tgt_no),
        customer_name=tj.get('_customer_name', ''), customer_email=tj.get('_customer_email', ''),
        title=title, items=items, stages=stages, valid_until=valid_until,
        template_id=tpl.get('id'))
    pid = data['proposal']['id']
    number = data['proposal']['number']
    result['action'] = 'drafted'
    result['proposal_id'] = pid
    result['proposal_number'] = number
    # Inherit the template's price display (e.g. consolidated 'subtotals') so the
    # customer sees it the template's way, not create_proposal's 'line' default.
    try:
        _pd = (models.get_org_template(tpl.get('id')) or {}).get('price_display') if tpl.get('id') else None
        if _pd:
            models.set_price_display(pid, _pd)
    except Exception:
        pass
    try:
        models.set_proposal_source(pid, 'auto')
    except Exception:
        pass
    # Capture-only: store the as-drafted snapshot for the feedback/learning loop.
    # Best-effort — must never affect the auto-quote. `feedback` resolves to
    # autoquote/feedback.py via the sys.path insert at the top of this module.
    try:
        import feedback
        feedback.capture_original(pid)
    except Exception:
        pass
    # Populate the customer (billing) + job (site) addresses from SM8, same as the
    # manual addon flow does, so they show on the quote.
    try:
        import schedule_pay
        schedule_pay.ensure_addresses(pid)
    except Exception:
        pass

    # Collapse the Works section to one customer-facing line (description + total).
    try:
        scope = (js.get('quote_description') or js.get('details')
                 or extract.get('scope_summary') or 'Works as per the job sheet.')
        # NB: never put the appliance make/model on the customer-facing section
        # description — it is internal context for the part lookup / supplier RFQ only.
        models.set_section_meta(pid, 'Works', description=scope, bundle=True)
    except Exception:
        pass

    try:
        models.record_event(pid, data['version']['id'], 'auto_quoted',
                            detail='Repair/parts auto-quote; ' + '; '.join(flags)[:480])
    except Exception:
        pass
    parts_summary = '; '.join(
        ' '.join(filter(None, [f"{p.get('qty', 1)}x", p.get('item'),
                               (f"[{p['part_number']}]" if p.get('part_number') else '')]))
        for p in result.get('parts', [])) or 'see job sheet'
    token = (data['proposal'].get('public_token') or '').strip()
    link = f'{config.BASE_URL}/p/{token}' if token else ''
    result['proposal_link'] = link or None
    # Staff "Edit & Send" link — opens the phone-friendly quick-edit (no addon).
    edit_link = ''
    try:
        import mobile_edit
        _tok, edit_link = mobile_edit.mint_staff_edit(data['proposal']['id'])
        result['edit_link'] = edit_link
    except Exception:
        pass
    note = (f'{NOTE_PREFIX} Draft quote #{number} created for review ({", ".join(reasons)}). '
            f'Parts: {parts_summary}. '
            + (f'View: {link} . ' if link else '')
            + (f'Edit & Send (staff): {edit_link} . ' if edit_link
               else ('Open the SHS Proposals app to check prices and send. ' if not link else ''))
            + f'{len(flags)} item(s) need a price/eyeball.')
    api.add_job_note(tj['uuid'], note)
    result['note_written'] = True

    # Final step: the supplier parts price-request (RFQ) — the automation level
    # decides whether it is skipped, staged for review, or auto-sent.
    try:
        import supplier_rfq
        result['rfq'] = supplier_rfq.handle(api, data['proposal'], result.get('appliance'),
                                            items, tj['uuid'], NOTE_PREFIX,
                                            mode=('skip' if result.get('works_only')
                                                  else settings.get('rfq_mode', 'stage')),
                                            supplier_id=settings.get('rfq_supplier_id'),
                                            notify_admin=bool(settings.get('notify_admin')),
                                            email_template=settings.get('rfq_email_template') or 'price')
    except Exception as e:
        result['rfq'] = {'rfq': 'error', 'error': str(e)}
    return result


# ════════════════════════════════════════════════════════════════════════
# 7. Scan — find jobs whose Job Sheet has triggered (any status/category)
# ════════════════════════════════════════════════════════════════════════

def scan(api, days=2):
    since = datetime.now(timezone.utc).strftime('%Y-%m-%d')
    try:
        jobs = api.list_jobs(since_date=since) or []
    except TypeError:
        jobs = api.list_jobs() or []
    out = []
    for job in jobs:
        try:
            js = read_job_sheet(api.get_form_responses(job['uuid']))
        except Exception:
            continue
        if trigger_reasons(js):
            out.append(job)
    return out


# ════════════════════════════════════════════════════════════════════════
# CLI
# ════════════════════════════════════════════════════════════════════════

def _intake_token():
    v = os.environ.get('PROPOSALS_INTAKE_TOKEN')
    if v:
        return v
    try:
        for line in Path('/etc/shs-proposals.env').read_text().splitlines():
            if line.startswith('PROPOSALS_INTAKE_TOKEN='):
                return line.split('=', 1)[1].strip()
    except Exception:
        pass
    return ''


def _callback_url():
    base = config.BASE_URL.rstrip('/')
    return f'{base}/sm8/jobsheet-webhook?token={_intake_token()}'


def manage_webhook(action, uuid=None):
    """Subscribe/list/unsubscribe the SM8 'formresponse' webhook that triggers
    the auto-quote when a Job Sheet is submitted."""
    api = _sm8()
    if action == 'list':
        return api.list_webhook_subscriptions()
    if action == 'unsubscribe':
        return {'deleted': api.delete_webhook_subscription(uuid)}
    # subscribe: formresponse (precise) — fall back to job if unsupported
    url = _callback_url()
    try:
        return {'object': 'formresponse', 'fields': ['field_data', 'edit_date'], 'url': url,
                'result': api.subscribe_webhook('formresponse', url,
                                                fields=['field_data', 'edit_date'])}
    except Exception as e:
        return {'object': 'formresponse', 'error': str(e),
                'hint': "if formresponse is unsupported, subscribe 'job' instead"}


def main():
    ap = argparse.ArgumentParser(description='Job Sheet → draft repair/parts quote')
    ap.add_argument('--job', help='SM8 job number or uuid')
    ap.add_argument('--scan', action='store_true', help='find all triggered jobs')
    ap.add_argument('--days', type=int, default=2, help='scan window in days')
    ap.add_argument('--apply', action='store_true',
                    help='actually create the WO/draft + SM8 notes (default: dry run)')
    ap.add_argument('--subscribe-webhook', action='store_true', help='register the SM8 Job Sheet trigger')
    ap.add_argument('--list-webhooks', action='store_true', help='list SM8 webhook subscriptions')
    ap.add_argument('--unsubscribe-webhook', metavar='UUID', help='delete an SM8 webhook subscription')
    args = ap.parse_args()

    if args.subscribe_webhook:
        print(json.dumps(manage_webhook('subscribe'), indent=2, default=str)); return 0
    if args.list_webhooks:
        print(json.dumps(manage_webhook('list'), indent=2, default=str)); return 0
    if args.unsubscribe_webhook:
        print(json.dumps(manage_webhook('unsubscribe', args.unsubscribe_webhook), indent=2, default=str)); return 0

    if args.scan:
        api = _sm8()
        jobs = scan(api, days=args.days)
        print(f'{len(jobs)} job(s) with a Job Sheet trigger in the last {args.days} day(s):')
        for job in jobs:
            res = process_job(job.get('generated_job_id'), apply=args.apply)
            print(f"  #{res.get('job_number')} {res.get('address','')}: "
                  f"{res.get('action')} — {res.get('reason') or res.get('proposal_number') or ''}")
        return 0

    if not args.job:
        ap.error('pass --job <number|uuid> or --scan')
    res = process_job(args.job, apply=args.apply)
    print(json.dumps(res, indent=2, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
