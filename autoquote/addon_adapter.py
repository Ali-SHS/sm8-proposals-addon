#!/usr/bin/env python3
"""
addon_adapter.py — bridge the proven quote_engine to the SHS Proposals addon.

The addon builds a real, editable draft from a flat `items` list + `stages` via
`models.create_proposal(...)` (the SAME entry point its "apply template" route
uses). This module converts a parsed heat-loss `design` into exactly that
payload — choosing pack KEYS and catalogue lookups so the addon prices them LIVE
(Odoo cost -> SM8 price book -> margin), rather than baking prices in here.

So: this emits *what to add and how much* (pack keys, quantities, the radiator
schedule, the UFH metres, sections, VAT, which schedule template); the addon
resolves the money. That keeps pricing in one place (the catalogue/packs) and
makes the auto-quote a normal proposal the moment it lands in the builder.

Pure + testable: `plan_addon_proposal(design)` does no I/O and imports nothing
from the addon, so it runs in CI against the fixtures. The thin
`create_draft(...)` wrapper (calls the live addon) lives behind a lazy import.

Verified against the live addon on 2026-06-14:
  - item dict shape + `_flat_to_sections` (consecutive same-`section` priced
    items group into one pricing section; `item_type:'text'` -> text section)
  - pack keys that exist today: arotherm-5kw / arotherm-7kw / hp-min-materials /
    hp-primary-pipework  (packs.PACKS, moving to data-driven catalog_pack)
  - stage shape: {name, description, calc_type, value, is_grant};
    calc_type in {pct_total, pct_post_grant, fixed, remainder}
  - schedule templates by name via models.schedule_template_stages_by_name
"""
from __future__ import annotations

import re

from quote_engine import size_ufh, load_rate_card

# kW -> catalog_pack key (a setting on the Auto Quote Template; defaults here).
HP_PACK_BY_KW = {5: 'arotherm-5kw', 7: 'arotherm-7kw', 10: 'arotherm-10kw', 12: 'arotherm-12kw'}
MIN_MATERIALS_PACK = 'hp-min-materials'      # rides the appliance; listed for clarity
PIPEWORK_PACK = 'hp-primary-pipework'        # per-metre, min_qty floor enforced by the pack
DEFAULT_PRIMARY_PIPE_M = 6                    # external flow+return run; tune per job

# Section order — drives _flat_to_sections grouping in the addon.
SCOPE = 'Scope of works'


def _cyl_has_size(make_model: str, litres: int) -> bool:
    """True when the make/model text ALREADY names this cylinder's litreage —
    e.g. cylinder_model '250 Litre Cylinder' / '250L' / '250 ltr'. Lets us avoid
    re-stamping the size on top of itself (the 250L catalogue-match quirk)."""
    if not make_model:
        return False
    # any "<litres>" followed by an optional litre/ltr/L word (or bare number)
    return re.search(rf'(?<!\d){litres}\s*(?:l\b|ltr|litre)', make_model, re.IGNORECASE) is not None \
        or re.search(rf'(?<!\d){litres}(?!\d)', make_model) is not None


def _cylinder_terms(make_model: str, litres: int) -> tuple[str, str]:
    """Build (catalog_search, heading) for the cylinder line, keeping the
    make/model but NOT repeating the litre descriptor when the model already
    carries it (case-insensitive). Returns the de-duplicated pair.

    Examples:
      ('Mixergy 250 Litre Cylinder', 250) -> ('Mixergy 250 Litre Cylinder',
                                               'Mixergy 250 Litre Cylinder')
      ('Vaillant uniSTOR', 210)           -> ('Vaillant uniSTOR 210 litre cylinder',
                                               'Vaillant uniSTOR 210L hot water cylinder')
      ('', 250)                            -> ('250 litre cylinder',
                                               '250L hot water cylinder')
    """
    mm = (make_model or '').strip()
    if mm and _cyl_has_size(mm, litres):
        # model already states the size — use it verbatim, don't duplicate.
        return mm, mm
    if mm:
        return f'{mm} {litres} litre cylinder', f'{mm} {litres}L hot water cylinder'
    return f'{litres} litre cylinder', f'{litres}L hot water cylinder'


def _emitter_rads(design):
    """Group new/replace radiators by their exact make·model·size, listing rooms
    (matches how the real Spruce quotes read). Returns [(size, qty, [rooms])]."""
    rads = [e for e in design.get('emitters', [])
            if (e.get('type') or '').lower() in ('radiator', 'rad')
            and (e.get('status') or '').lower() in ('new', 'replace', 'add')]
    groups: dict[str, dict] = {}
    order: list[str] = []
    for e in rads:
        size = (e.get('new_rad_size') or 'unspecified').strip()
        if size not in groups:
            groups[size] = {'qty': 0, 'rooms': []}
            order.append(size)
        groups[size]['qty'] += 1
        groups[size]['rooms'].append(e.get('room') or '?')
    return [(s, groups[s]['qty'], groups[s]['rooms']) for s in order]


def plan_addon_proposal(design: dict, rc: dict | None = None) -> dict:
    """design -> {title, items[], schedule_template, apply_grant, flags[]}.

    Each priced item carries either a `pack_key` (addon resolves via packs) or a
    `catalog_search` (addon matches/creates a catalog_item), plus `qty`,
    `section`, `vat_rate`. No prices here — the addon prices on add.
    """
    rc = rc or load_rate_card()
    sys = design.get('system', {})
    header = design.get('header', {})
    flags: list[str] = []
    items: list[dict] = []

    # 0) Scope text
    items.append({
        'item_type': 'text', 'section': SCOPE, 'heading': 'Scope of works',
        'description': ('Design, supply and installation of an air source heat pump '
                        'system to MCS standards, including all materials, commissioning '
                        'and handover. Final design figures confirmed on the heat-loss survey.'),
    })

    # 1) Heat pump appliance (pack) — kW -> pack key
    kw = sys.get('heat_pump_kw')
    pack = HP_PACK_BY_KW.get(int(kw)) if kw is not None else None
    make = (sys.get('heat_pump_make') or '').strip()
    model = (sys.get('heat_pump_model') or '').strip()
    if pack:
        items.append({'item_type': 'price', 'section': 'Appliances', 'pack_key': pack,
                      'qty': 1, 'vat_rate': 0,
                      'heading': f'{make} {model} {int(kw)}kW'.strip()})
    else:
        flags.append(f'No heat-pump pack mapped for {kw}kW — add the appliance manually.')
        items.append({'item_type': 'price', 'section': 'Appliances', 'qty': 1, 'vat_rate': 0,
                      'heading': f'{make} {model} {kw}kW heat pump'.strip(), 'unit_price': 0})

    # 2) Minimum install materials (rides the appliance; shown so it's explicit)
    items.append({'item_type': 'price', 'section': 'Materials', 'pack_key': MIN_MATERIALS_PACK,
                  'qty': 1, 'vat_rate': 0, 'heading': 'Heat-pump minimum materials'})

    # 3) Primary pipework (per-metre pack; min_qty enforced by the pack) — kept
    #    adjacent to the other Materials lines so they form ONE section.
    items.append({'item_type': 'price', 'section': 'Materials', 'pack_key': PIPEWORK_PACK,
                  'qty': DEFAULT_PRIMARY_PIPE_M, 'vat_rate': 0,
                  'heading': 'HP external primary pipework'})
    flags.append(f'Primary pipework defaulted to {DEFAULT_PRIMARY_PIPE_M}m — confirm the external run length.')

    # 4) Cylinder (catalogue lookup by litres). The make/model from the report
    #    sometimes already contains the size (e.g. '250 Litre Cylinder'); build
    #    the search + heading WITHOUT repeating the litre descriptor — a
    #    duplicated string like "250 Litre ... 250 litre cylinder" fails to match.
    litres = sys.get('cylinder_litres')
    if litres:
        _cyl = ' '.join(filter(None, [sys.get('cylinder_make'), sys.get('cylinder_model')])).strip()
        _search, _heading = _cylinder_terms(_cyl, int(litres))
        items.append({'item_type': 'price', 'section': 'Hot Water',
                      'catalog_search': _search,
                      'qty': 1, 'vat_rate': 0,
                      'heading': _heading,
                      'flag_if_unmatched': True})
    else:
        flags.append('No cylinder in the report — confirm whether one is required.')

    # 5) Underfloor heating (computed BOM; priced by UFH pack or £/m² in the addon)
    ufh = size_ufh(design, rc)
    if ufh.get('area_m2'):
        items.append({'item_type': 'price', 'section': 'Underfloor Heating', 'qty': 1, 'vat_rate': 0,
                      'heading': f'Underfloor heating — {ufh["area_m2"]}m² new',
                      'description': (f'{ufh["pipe_m"]}m pipe (incl. wastage), {ufh["loops"]} loops '
                                      f'across {ufh["manifolds"]} manifold(s)'),
                      'ufh_bom': ufh})
        flags.append(f'UFH ({ufh["area_m2"]}m²) priced at £0 — set the UFH price '
                     '(per-m² or a UFH pack), or mark "by others".')

    # 6) Radiators (itemised by size, rooms listed)
    for size, qty, rooms in _emitter_rads(design):
        items.append({'item_type': 'price', 'section': 'Radiators',
                      'catalog_search': size, 'qty': qty, 'vat_rate': 0,
                      'heading': f'Radiator {size}',
                      'description': ', '.join(rooms), 'flag_if_unmatched': True})

    # 7) Labour — survey is the only 20%-VAT line; install + admin are 0%
    items.append({'item_type': 'price', 'section': 'Labour', 'qty': 1, 'vat_rate': 20,
                  'heading': 'Survey', 'description': 'Per-property heat loss survey and design',
                  'unit_price': 0, 'editable_qty': False})
    items.append({'item_type': 'price', 'section': 'Labour', 'qty': 1, 'vat_rate': 0,
                  'heading': 'Heat pump installation',
                  'description': 'Full installation, commissioning and handover by our MCS engineers.',
                  'unit_price': 0})
    items.append({'item_type': 'price', 'section': 'Labour', 'qty': 1, 'vat_rate': 0,
                  'heading': 'MCS & BUS grant administration',
                  'description': 'MCS certification, BUS grant application and compliance paperwork.',
                  'unit_price': 0})
    flags.append('Labour prices are estimates to set — the catalogue does not price judgement lines.')

    # Grant + schedule template: retrofit/existing -> BUS; new build -> none.
    prop = (header.get('property_type') or '').lower()
    is_new_build = prop in ('new_build', 'newbuild', 'new build')
    apply_grant = not is_new_build
    schedule_template = ('Heat pump — BUS grant staged' if apply_grant
                         else 'Heat pump — new build staged')
    if apply_grant:
        flags.append('BUS grant assumed (existing dwelling) — confirm MCS eligibility.')

    return {
        'title': 'Air Source Heat Pump Installation',
        'items': items,
        'schedule_template': schedule_template,
        'apply_grant': apply_grant,
        'flags': flags,
    }


def _resolve_schedule_template_id(models, plan: dict):
    """Pick which stored schedule template the heat-pump draft should record, so
    the builder's payment-schedule dropdown shows its NAME (not "keep current").

    Priority:
      1) the schedule template the heat-pump proposal template is configured to
         use (org_proposal_template.schedule_template_id on an ASHP/heat-pump
         saved template);
      2) a schedule template whose name matches the plan's chosen name;
      3) the org's DEFAULT schedule template, if one is set.
    Returns an int template id, or None when nothing applicable exists.
    """
    # 1) the heat-pump / ASHP saved proposal template's configured schedule
    try:
        for t in models.list_org_templates():
            name = (t.get('name') or '').lower()
            if t.get('schedule_template_id') and (
                    'heat pump' in name or 'heat-pump' in name or 'ashp'
                    in name or 'bus' in name or 'air source' in name):
                return int(t['schedule_template_id'])
    except Exception:
        pass
    # 2) a stored schedule template that matches the plan's chosen name exactly
    try:
        with __import__('db').cursor() as cur:
            cur.execute("SELECT id FROM schedule_template WHERE name=%s "
                        "ORDER BY id LIMIT 1", (plan.get('schedule_template'),))
            row = cur.fetchone()
        if row:
            return int(row['id'] if isinstance(row, dict) else row[0])
    except Exception:
        pass
    # 3) the org default schedule template, if any
    try:
        d = models.default_schedule_template()
        if d:
            return int(d['id'])
    except Exception:
        pass
    return None


# ── live wrapper (runs inside the addon only; lazy imports) ────────────────
def create_draft(design: dict, job: dict, rc: dict | None = None):
    """Build a real draft proposal on `job` in the addon. Imports the addon's
    own modules lazily so this file stays importable/testable outside it."""
    import models                      # addon
    import packs as packlib            # addon
    import catalog                     # addon

    plan = plan_addon_proposal(design, rc)
    resolved: list[dict] = []
    for it in plan['items']:
        if it.get('pack_key'):
            # DB pack (live-priced); fall back to the code pack if needed
            try:
                line = packlib.resolve_pack(it['pack_key'], quantity=it.get('qty', 1),
                                            vat_rate=it.get('vat_rate'))
            except Exception:
                line = packlib.as_bundle(it['pack_key'], quantity=it.get('qty', 1),
                                         vat_rate=it.get('vat_rate'))
            line.setdefault('section', it.get('section'))
            resolved.append(line)
        elif it.get('catalog_search'):
            hits = catalog.search(it['catalog_search'], limit=1)
            if hits:
                line = catalog.as_line(hits[0], qty=it.get('qty', 1), vat_rate=it.get('vat_rate'))
                line['section'] = it.get('section')
                resolved.append(line)
            else:
                # not in catalogue -> blank priced line for the operator (and a flag)
                plan['flags'].append(f'Not in catalogue: "{it["catalog_search"]}" — add/price manually.')
                resolved.append({**it, 'unit_price': 0})
        else:
            resolved.append(it)

    # Schedule template id chosen so the builder shows its NAME. Prefer the
    # template's own stages by id; fall back to the plan's name-based lookup.
    sched_tid = _resolve_schedule_template_id(models, plan)
    stages = (models.schedule_template_stages(sched_tid) if sched_tid
              else None) or models.schedule_template_stages_by_name(plan['schedule_template'])
    data = models.create_proposal(
        sm8_job_uuid=job['uuid'], sm8_job_number=str(job.get('number', '')),
        customer_name=job.get('customer', ''), customer_email=job.get('email', ''),
        title=plan['title'], items=resolved, stages=stages)

    # Record the schedule_template_id on the draft version so the builder's
    # payment-schedule dropdown defaults to its NAME instead of "keep current".
    if sched_tid:
        try:
            models.apply_schedule_template_id(data['proposal']['id'], sched_tid)
        except Exception as e:
            plan['flags'].append(f'Could not stamp schedule template #{sched_tid}: {e}')
    else:
        plan['flags'].append('No schedule template recorded (no configured '
                             'heat-pump schedule and no org default) — set the '
                             'payment schedule manually.')

    return data, plan['flags']


if __name__ == '__main__':
    import json
    import sys
    design = json.loads(open(sys.argv[1]).read())
    plan = plan_addon_proposal(design)
    for it in plan['items']:
        ref = it.get('pack_key') or it.get('catalog_search') or '—'
        print(f"  [{it.get('section',''):<20}] {it.get('heading','')[:42]:<42} "
              f"qty={it.get('qty','')} vat={it.get('vat_rate','')}  ({ref})")
    print(f"\nschedule: {plan['schedule_template']}   grant: {plan['apply_grant']}")
    print('flags:'); [print('  •', f) for f in plan['flags']]
