#!/usr/bin/env python3
"""
quote_engine.py — turn a heat-loss/system-design dict into a draft ASHP quote.

This is the deterministic half of the auto-quoter. It takes:
  * a `design` dict  (what the heat-loss report says — heat pump, cylinder,
    UFH area, rooms, emitters). Produced by heat_loss_report.py (LLM) or a
    hand-written fixture.
  * a `rate_card` dict (rate_card.json — Ali's tunable sell prices/rules).

…and produces a `quote` dict with the same shape Ali's Spruce proposal uses:
grouped line items (HEATING SYSTEM, HOT WATER, PARTS, UNDERFLOOR HEATING,
LABOUR, GRANTS), a materials breakdown (BOM), totals with the correct VAT
split, a stage-payment schedule, and a list of `review_flags` — the ~10% a
human still needs to eyeball before sending.

No network, no SM8, no LLM here on purpose: it's pure arithmetic so it's
easy to test, easy to reason about, and easy for Ali to predict.

The point is NOT to send anything — it's to build ~90% of the quote so Ali
opens it already populated and just nudges numbers.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_RATE_CARD = HERE / 'rate_card.json'


# ────────────────────────────────────────────────────────────────────────
# helpers
# ────────────────────────────────────────────────────────────────────────

def load_rate_card(path: str | Path | None = None) -> dict:
    return json.loads(Path(path or DEFAULT_RATE_CARD).read_text())


def _round_to(value: float, step: int) -> float:
    if not step:
        return round(value, 2)
    return round(value / step) * step


def _money(n) -> str:
    if n is None:
        return '—'
    return f'£{n:,.2f}'


# ────────────────────────────────────────────────────────────────────────
# UFH sizing — pipe metres, loops, manifold ports
# ────────────────────────────────────────────────────────────────────────

def size_ufh(design: dict, rc: dict) -> dict:
    """Work out UFH pipe metres and loop/manifold counts from the room areas
    and pipe centres. Returns a dict used for both pricing and the BOM."""
    ufh = rc['ufh']
    sys = design.get('system', {})
    area = sys.get('ufh_new_m2') or 0.0
    if not area:
        return {'area_m2': 0, 'loops': 0, 'pipe_m': 0, 'manifolds': 0, 'per_room': []}

    centres_default = ufh.get('default_pipe_centres_mm', 200)
    m_per_m2_table = ufh['pipe_metres_per_m2']
    max_loop = ufh.get('max_loop_metres', 100)
    wastage = 1 + (ufh.get('wastage_pct', 0) / 100.0)

    # Per-room loops: a room's pipe run = area x metres-per-m2 at its centres,
    # split into loops no longer than max_loop_metres.
    ufh_rooms = [e for e in design.get('emitters', []) if (e.get('type') or '').upper() == 'UFH']
    per_room = []
    total_pipe = 0.0
    total_loops = 0
    # Map room name -> floor area from the rooms table.
    room_area = {r.get('name'): r.get('floor_m2') for r in design.get('rooms', [])}
    for e in ufh_rooms:
        name = e.get('room')
        a = room_area.get(name) or 0.0
        centres = e.get('pipe_centres_mm') or centres_default
        m_per_m2 = m_per_m2_table.get(str(int(centres)), m_per_m2_table.get(str(centres), 5.0))
        run = a * m_per_m2
        loops = max(1, math.ceil(run / max_loop)) if a else 0
        per_room.append({'room': name, 'area_m2': a, 'centres_mm': centres,
                         'pipe_m': round(run, 1), 'loops': loops})
        total_pipe += run
        total_loops += loops

    # If the report didn't itemise rooms, fall back to whole-area estimate.
    if not per_room and area:
        m_per_m2 = m_per_m2_table.get(str(centres_default), 5.0)
        total_pipe = area * m_per_m2
        total_loops = max(1, math.ceil(total_pipe / max_loop))

    manifolds = max(1, len(sys.get('manifolds', []) or [1]))
    return {
        'area_m2': round(area, 1),
        'loops': total_loops,
        'pipe_m': round(total_pipe * wastage),
        'pipe_m_net': round(total_pipe),
        'manifolds': manifolds,
        'per_room': per_room,
    }


# ────────────────────────────────────────────────────────────────────────
# group builders — each returns (group_total, [line_items], [flags])
# ────────────────────────────────────────────────────────────────────────

def _heating_system(design, rc, flags):
    sys = design.get('system', {})
    make = (sys.get('heat_pump_make') or '').strip()
    model = (sys.get('heat_pump_model') or '').strip()
    kw = sys.get('heat_pump_kw')
    key = f'{make} {model}|{int(kw)}' if kw is not None else None
    packs = rc['heat_pump_packs']
    lines = []
    total = 0.0
    if key and key in packs:
        pack = packs[key]
        total = float(pack['price'])
        includes = pack.get('includes', [])
        desc = f'{make} {model} {int(kw)}kW pack'
        if includes:
            desc += '\n' + '\n'.join(f'  • {i} × 1' for i in includes)
        lines.append({'item': desc, 'quantity': 1, 'total': total})
    else:
        flags.append(f'No rate-card pack for heat pump "{key}" — price the HEATING SYSTEM line manually.')
        lines.append({'item': f'{make} {model} {kw}kW pack', 'quantity': 1, 'total': 0.0})
    return total, lines, 'HEATING SYSTEM'


def _hot_water(design, rc, flags):
    sys = design.get('system', {})
    litres = sys.get('cylinder_litres')
    cyl = rc['cylinders']
    lines = []
    total = 0.0
    if litres is not None:
        # nearest size >= requested, else largest
        sizes = sorted(int(k) for k in cyl if k.isdigit())
        pick = next((s for s in sizes if s >= litres), sizes[-1] if sizes else None)
        if pick is not None:
            entry = cyl[str(pick)]
            total = float(entry['price'])
            lines.append({'item': entry.get('label', f'{pick}L cylinder'), 'quantity': 1, 'total': total})
        else:
            flags.append('No cylinder sizes in rate card — price HOT WATER manually.')
    else:
        flags.append('No cylinder in report — confirm whether one is required.')
    return total, lines, 'HOT WATER'


def _parts(design, rc, flags):
    sys = design.get('system', {})
    kw = sys.get('heat_pump_kw')
    parts = rc['parts']
    plant_table = parts['heat_pump_plant_materials']
    plant = plant_table.get(str(int(kw))) if kw is not None else None
    if plant is None:
        # nearest band up
        bands = sorted(int(k) for k in plant_table)
        pick = next((b for b in bands if kw is not None and b >= kw), bands[-1] if bands else None)
        plant = plant_table.get(str(pick)) if pick is not None else 0
        flags.append(f'Heat-pump kW {kw} not in parts table — used nearest band ({pick}kW).')
    plant = float(plant or 0)
    base = float(parts.get('base_materials', 0))
    lines = [
        {'item': 'Heat Pump & Cylinder Materials\nHeating pipework, fittings & accessories to install the heat pump and cylinder only.',
         'quantity': 1, 'total': plant},
        {'item': f'Electric Materials\n{parts.get("electrical_materials_note","")}',
         'quantity': 0, 'total': float(parts.get('electrical_materials', 0))},
        {'item': f'Waste Disposal\n{parts.get("waste_disposal_note","")}',
         'quantity': 0, 'total': float(parts.get('waste_disposal', 0))},
        {'item': f'Heat Pump Base Materials\n{parts.get("base_materials_note","")}',
         'quantity': 1, 'total': base},
    ]
    return plant + base, lines, 'PARTS'


def _underfloor(design, rc, ufh_sizing, flags):
    ufh = rc['ufh']
    area = ufh_sizing['area_m2']
    if not area:
        return 0.0, [], 'UNDERFLOOR HEATING'
    if (design.get('system', {}) or {}).get('ufh_by_others'):
        flags.append('UFH marked "by others" — priced at £0; confirm scope boundary.')
        return 0.0, [{'item': f'UFH — {area}m² (installed by others)', 'quantity': 1, 'total': 0.0}], 'UNDERFLOOR HEATING'
    if ufh.get('use_component_pricing'):
        c = ufh['components']
        total = (
            ufh_sizing['pipe_m'] * c['pipe_per_m']
            + ufh_sizing['manifolds'] * c['manifold_base']
            + ufh_sizing['loops'] * c['manifold_port']
            + area * c['clips_per_m2']
            + area * c['edge_insulation_per_m2']
            + area * c['screed_additive_per_m2']
            + ufh_sizing['manifolds'] * c['blending_pump_pack']
        )
    else:
        total = area * ufh['blended_rate_per_m2']
    desc = (f'UFH — {area}m² new underfloor\n'
            f'  • {ufh_sizing["pipe_m"]}m pipe (incl. wastage), '
            f'{ufh_sizing["loops"]} loops across {ufh_sizing["manifolds"]} manifold(s)')
    lines = [{'item': desc, 'quantity': 1, 'total': round(total, 2)}]
    return total, lines, 'UNDERFLOOR HEATING'


def _radiators(design, rc, flags):
    rads = [e for e in design.get('emitters', [])
            if (e.get('type') or '').lower() in ('radiator', 'rad')
            and (e.get('status') or '').lower() in ('new', 'replace', 'add')]
    if not rads:
        return 0.0, [], 'RADIATORS'
    cfg = rc['radiators']
    # Group identical sizes together (as the real quotes do), listing the rooms.
    groups: dict[str, dict] = {}
    for e in rads:
        size = (e.get('new_rad_size') or 'unspecified').strip()
        g = groups.setdefault(size, {'rooms': [], 'qty': 0})
        g['rooms'].append(e.get('room') or '?')
        g['qty'] += 1
    lines = []
    total = 0.0
    unpriced = 0
    for size, g in groups.items():
        unit = cfg['by_size'].get(size)
        if unit is None:
            unit = cfg['default_each']
            unpriced += g['qty']
        each = float(unit) + float(cfg.get('fit_labour_each', 0))
        line_total = each * g['qty']
        total += line_total
        rooms = ', '.join(g['rooms'])
        lines.append({'item': f'Radiator {size}\n  {rooms}', 'quantity': g['qty'], 'total': round(line_total, 2)})
    if unpriced:
        flags.append(f'{unpriced} radiator(s) priced at the default estimate — confirm against the SM8 price book.')
    flags.append('RADIATORS total is an estimate (sizes itemised from the emitter schedule) — confirm the price.')
    return total, lines, 'RADIATORS'


def _labour(design, rc, ufh_sizing, flags):
    lab = rc['labour']
    survey = float(lab.get('survey_design', 0))
    rads = [e for e in design.get('emitters', [])
            if (e.get('type') or '').lower() in ('radiator', 'rad')]
    days = (lab.get('install_days_base', 0)
            + ufh_sizing['loops'] * lab.get('install_days_per_ufh_loop', 0)
            + len(rads) * lab.get('install_days_per_rad', 0))
    install = days * lab.get('day_rate', 0)
    lines = [
        {'item': 'Survey\nPer property heat loss survey and design', 'quantity': 1, 'total': survey, 'vat': 'survey'},
        {'item': f'Heat Pump Installation\n  • est. {round(days,1)} engineer-days @ £{lab.get("day_rate",0):,.0f}/day',
         'quantity': 1, 'total': round(install, 2)},
        {'item': f'Electrical Installation\n{lab.get("electrical_install_note","")}', 'quantity': 0, 'total': 0.0},
        {'item': f'Heat Pump Base Installation\n{lab.get("base_install_note","")}', 'quantity': 0, 'total': 0.0},
    ]
    return survey + install, lines, 'LABOUR', survey


def _grants(design, rc, flags):
    g = rc['grant']
    prop_type = (design.get('header', {}).get('property_type') or '').lower()
    is_new_build = prop_type in ('new_build', 'newbuild', 'new build')
    # New builds aren't BUS-eligible; existing dwellings / retrofits are (subject
    # to MCS checks). Unknown property type falls back to the rate-card default.
    if is_new_build:
        eligible = False
    elif prop_type in ('existing', 'retrofit'):
        eligible = True
    else:
        eligible = g.get('default_eligible', False)
        flags.append('Property type unknown — BUS grant left at rate-card default; set new_build/retrofit to be sure.')
    if eligible:
        amt = -float(g['bus_amount'])
        lines = [{'item': g.get('eligible_note', 'BUS grant'), 'quantity': 1, 'total': amt}]
        flags.append('BUS grant applied (−£{:,.0f}) — confirm MCS eligibility: existing dwelling, valid EPC, no outstanding loft/cavity recommendations.'.format(g['bus_amount']))
        return amt, lines, 'GRANTS'
    note = g.get('not_eligible_note', '') if is_new_build else 'Not applied — confirm eligibility'
    lines = [{'item': f'Boiler Upgrade Scheme (BUS) grant\n{note}', 'quantity': 1, 'total': 0.0}]
    return 0.0, lines, 'GRANTS'


# ────────────────────────────────────────────────────────────────────────
# public entry point
# ────────────────────────────────────────────────────────────────────────

def build_quote(design: dict, rate_card: dict | None = None) -> dict:
    rc = rate_card or load_rate_card()
    flags: list[str] = []
    step = rc.get('rounding', {}).get('group_total_to', 0)

    ufh_sizing = size_ufh(design, rc)

    groups = []

    def add(builder_result):
        if len(builder_result) == 3:
            total, lines, name = builder_result
            survey_part = 0.0
        else:
            total, lines, name, survey_part = builder_result
        if not lines:
            return 0.0, 0.0
        rounded = _round_to(total, step) if name not in ('GRANTS',) else round(total, 2)
        groups.append({'category': name, 'total': rounded, 'items': lines})
        return rounded, survey_part

    hs, _ = add(_heating_system(design, rc, flags))
    hw, _ = add(_hot_water(design, rc, flags))
    pa, _ = add(_parts(design, rc, flags))
    uf, _ = add(_underfloor(design, rc, ufh_sizing, flags))
    rd, _ = add(_radiators(design, rc, flags))
    lb, survey_part = add(_labour(design, rc, ufh_sizing, flags))
    gr, _ = add(_grants(design, rc, flags))

    # "Items" / subtotal excludes the grant — the grant is deducted after, the
    # same way the real Spruce quotes present it.
    items_subtotal = hs + hw + pa + uf + rd + lb
    grant_amount = gr  # <= 0

    # VAT: survey portion at 20%, everything else 0% (energy-saving install).
    vat = rc['vat']
    survey_vat = round(survey_part * vat.get('survey_rate', 0.20), 2)
    install_vat = round((items_subtotal - survey_part) * vat.get('install_rate', 0.0), 2)
    total_vat = survey_vat + install_vat
    subtotal_inc_vat = round(items_subtotal + total_vat, 2)   # before grant
    grand_total = round(subtotal_inc_vat + grant_amount, 2)   # customer pays

    schedule = _payment_schedule(rc, grand_total, subtotal_inc_vat, grant_amount, flags)

    return {
        'groups': groups,
        'bom': {'ufh': ufh_sizing},
        'totals': {
            'items_subtotal': round(items_subtotal, 2),
            'survey_vat': survey_vat,
            'install_vat': install_vat,
            'total_vat': total_vat,
            'grant': round(grant_amount, 2),
            'subtotal_inc_vat': subtotal_inc_vat,
            'grand_total': grand_total,
        },
        'payment_schedule': schedule,
        'review_flags': flags,
    }


def _payment_schedule(rc, grand_total, subtotal_inc_vat, grant_amount, flags):
    """Pick the right stage-payment template and compute amounts.
    grant template (BUS jobs) when a grant is applied, else standard %-of-total."""
    schedules = rc['payment_schedules']
    if grant_amount < 0 and 'grant' in schedules:
        g = schedules['grant']
        out = []
        paid = 0.0
        for s in g['subtotal_pct_stages']:
            amt = round(subtotal_inc_vat * s['pct'] / 100.0, 2)
            paid += amt
            out.append({'milestone': s['milestone'], 'title': s['title'],
                        'description': s.get('description', ''), 'amount': amt})
        fb = g['final_balance']
        out.append({'milestone': fb['milestone'], 'title': fb['title'],
                    'description': fb.get('description', ''),
                    'amount': round(grand_total - paid, 2)})
        gi = g['grant_info']
        out.append({'milestone': gi['milestone'], 'title': gi['title'],
                    'description': gi.get('description', ''),
                    'amount': round(-grant_amount, 2), 'info_only': True})
        return out
    # standard
    std = schedules['standard']['stages']
    out = []
    for s in std:
        out.append({'milestone': s['milestone'], 'title': s['title'],
                    'description': s.get('description', ''),
                    'amount': round(grand_total * s['pct'] / 100.0, 2)})
    if out:
        drift = round(grand_total - sum(s['amount'] for s in out), 2)
        out[-1]['amount'] = round(out[-1]['amount'] + drift, 2)
    return out


# ────────────────────────────────────────────────────────────────────────
# rendering (plain-text / Slack-ish) for humans
# ────────────────────────────────────────────────────────────────────────

def render_quote_text(design: dict, quote: dict) -> str:
    h = design.get('header', {})
    sys = design.get('system', {})
    out = []
    out.append('DRAFT ASHP QUOTE  (auto-generated — review before sending)')
    out.append('=' * 60)
    out.append(f"Customer : {h.get('customer_name','?')}")
    out.append(f"Property : {h.get('customer_address','?')}")
    hp = f"{sys.get('heat_pump_make','')} {sys.get('heat_pump_model','')} {sys.get('heat_pump_kw','')}kW".strip()
    out.append(f"System   : {hp}  ·  {sys.get('cylinder_litres','?')}L cylinder  ·  {sys.get('ufh_new_m2','?')}m² UFH")
    out.append('')
    for g in quote['groups']:
        out.append(f"{g['category']:<22}{_money(g['total']):>12}")
        for it in g['items']:
            first = it['item'].split('\n')[0]
            qty = it.get('quantity', '')
            out.append(f"   {first[:46]:<46} x{qty:<3}{_money(it['total']):>10}")
        out.append('')
    t = quote['totals']
    out.append('-' * 60)
    out.append(f"{'Items':<22}{_money(t['items_subtotal']):>12}")
    if t.get('survey_vat'):
        out.append(f"{'VAT (20%) — Survey':<22}{_money(t['survey_vat']):>12}")
    out.append(f"{'VAT (0%) — Install':<22}{_money(t['install_vat']):>12}")
    if t.get('grant'):
        out.append(f"{'Subtotal':<22}{_money(t['subtotal_inc_vat']):>12}")
        out.append(f"{'BUS Grant':<22}{_money(t['grant']):>12}")
    out.append(f"{'TOTAL':<22}{_money(t['grand_total']):>12}")
    out.append('')
    out.append('Payment schedule:')
    for s in quote['payment_schedule']:
        tag = '  (info only)' if s.get('info_only') else ''
        out.append(f"   {s['milestone']}  {s['title']:<30}{_money(s['amount']):>10}{tag}")
    bom = quote['bom']['ufh']
    if bom.get('area_m2'):
        out.append('')
        out.append(f"UFH materials (for your check): {bom['pipe_m']}m pipe · "
                   f"{bom['loops']} loops · {bom['manifolds']} manifold(s)")
        for r in bom.get('per_room', []):
            out.append(f"   {r['room']:<24}{r['area_m2']:>5}m²  {r['pipe_m']:>6}m  {r['loops']} loop(s)")
    if quote['review_flags']:
        out.append('')
        out.append('⚠️  Review before sending:')
        for f in quote['review_flags']:
            out.append(f'   • {f}')
    return '\n'.join(out)


def main():
    import sys
    if len(sys.argv) < 2:
        print('Usage: quote_engine.py <design.json> [rate_card.json]')
        raise SystemExit(1)
    design = json.loads(Path(sys.argv[1]).read_text())
    rc = load_rate_card(sys.argv[2]) if len(sys.argv) > 2 else load_rate_card()
    quote = build_quote(design, rc)
    print(render_quote_text(design, quote))
    print('\n--- JSON ---')
    print(json.dumps(quote, indent=2))


if __name__ == '__main__':
    main()
