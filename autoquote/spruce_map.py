"""Phase 2: Spruce 'Report Sent' payload -> a draft proposal.

The captured Zapier payload (see SPRUCE_REPORT_SENT_FIELDS.md) already contains a
full `design.quote_breakdown` (line items + a payment schedule) plus the customer
/ site block. So we convert that directly into an editable DRAFT proposal — staff
review/adjust pricing & margin in the builder, exactly like the PDF auto-quote.

Design decisions (deliberate, safe-by-default):
  - We do NOT auto-match the Spruce job to a ServiceM8 job (wrong-customer risk).
    A human chooses the SM8 job; `create_draft_from_spruce(payload, job)` builds
    onto that job. (Auto-match by reference/postcode can come later, gated.)
  - We use Spruce's own quote_breakdown line items + prices as the starting draft
    (complete & faithful), flagged so the estimator confirms margin. The catalogue
    rebuild path stays available via the PDF auto-quote (addon_adapter).
  - Pure `plan_from_spruce(payload)` does no I/O (testable); `create_draft_*` wraps
    the live addon behind a lazy import.
"""
from __future__ import annotations


def _num(v, default=0.0):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _vat_rate(li):
    """Derive the line VAT rate from Spruce's with/without-VAT costs (snap to a
    sensible UK rate). ASHP supply+install is typically 0%."""
    ex = _num(li.get('cost_without_vat'))
    inc = _num(li.get('cost_with_vat'))
    if ex > 0 and inc >= ex:
        r = round((inc / ex - 1) * 100)
        return min((0, 5, 20), key=lambda x: abs(x - r))
    return 0


def plan_from_spruce(payload: dict) -> dict:
    """Spruce payload -> {title, items[], stages[], customer{}, flags[]}.
    No I/O — safe to unit-test against captured fixtures."""
    design = (payload or {}).get('design') or {}
    job = (payload or {}).get('job') or {}
    qb = design.get('quote_breakdown') or {}
    flags: list[str] = ['Auto-built from a Spruce report — confirm pricing/margin before sending.']

    items: list[dict] = []
    # Scope text
    items.append({
        'item_type': 'text', 'section': 'Scope of works', 'heading': 'Scope of works',
        'description': ('Design, supply and installation of an air source heat pump system to MCS '
                        'standards. Heat loss '
                        + (f"{int(_num(design.get('total_watts'))) } W" if design.get('total_watts') else '(see report)')
                        + (f", flow {design.get('flow_temp_c')}°C" if design.get('flow_temp_c') else '')
                        + (f", floor area {design.get('floor_area_m2')} m²" if design.get('floor_area_m2') else '')
                        + '. Figures per the heat-loss survey.'),
    })

    # Priced line items, grouped by Spruce's group_name (-> a pricing section)
    for li in (qb.get('line_items') or []):
        qty = _num(li.get('quantity'), 1) or 1
        ex_total = _num(li.get('cost_without_vat'))
        unit = round(ex_total / qty, 2) if qty else ex_total
        desc = li.get('description')
        if desc in ('n/a', 'N/A', '', None):
            desc = None
        items.append({
            'item_type': 'price', 'section': (li.get('group_name') or 'Items').strip(),
            'heading': (li.get('name') or 'Item').strip(),
            'description': desc, 'qty': qty,
            'unit_price': unit, 'vat_rate': _vat_rate(li),
        })
    if not (qb.get('line_items')):
        flags.append('Spruce sent no quote line items — add them manually.')

    # Payment schedule -> fixed £ stages (last absorbs the remainder so it always
    # reconciles to our recomputed total)
    sched = qb.get('payment_schedule') or []
    stages: list[dict] = []
    for i, st in enumerate(sched):
        last = (i == len(sched) - 1)
        stages.append({
            'name': (st.get('name') or f'Stage {i + 1}').strip(),
            'description': st.get('description'),
            'calc_type': 'remainder' if last else 'fixed',
            'value': 0 if last else round(_num(st.get('amount')), 2),
            'is_grant': False,
        })
    if sched:
        flags.append('Payment stages imported as fixed £ from Spruce — review against your policy.')

    # Customer / site from the job block (homeowner is the bill-to; address+postcode)
    name = ' '.join(x for x in (job.get('homeowner_first_name'), job.get('homeowner_last_name')) if x).strip() \
        or ' '.join(x for x in (job.get('first_name'), job.get('last_name')) if x).strip()
    email = job.get('homeowner_email') or job.get('email') or ''
    addr = ', '.join(x for x in (job.get('address'), job.get('postcode')) if x)

    return {
        'title': 'Air Source Heat Pump Installation',
        'items': items, 'stages': stages,
        'customer': {'name': name, 'email': email, 'address': addr},
        'flags': flags,
    }


# ── live wrapper (addon only; lazy imports) ────────────────────────────────
def create_draft_from_spruce(payload: dict, job: dict):
    """Build a real DRAFT on the chosen ServiceM8 `job` (dict with at least
    uuid/number). Returns (data, flags)."""
    import models
    plan = plan_from_spruce(payload)
    data = models.create_proposal(
        sm8_job_uuid=job['uuid'], sm8_job_number=str(job.get('number', '')),
        customer_name=plan['customer']['name'] or job.get('customer', ''),
        customer_email=plan['customer']['email'] or job.get('email', ''),
        title=plan['title'], items=plan['items'], stages=plan['stages'])
    try:
        import schedule_pay
        schedule_pay.ensure_addresses(data['proposal']['id'])  # site addr from SM8 job
    except Exception:
        pass
    return data, plan['flags']
