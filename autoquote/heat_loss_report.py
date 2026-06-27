#!/usr/bin/env python3
"""
heat_loss_report.py — extract system-design data from a heat-loss report PDF.

This is the FORWARD-direction sibling of spruce_proposal.py. Where
spruce_proposal.py reads a *finished* proposal (to build a job brief), this
reads the *heat-loss report* that comes BEFORE the quote exists, so the
quote engine can build a draft from it.

Same engine-room design as spruce_proposal.py on purpose:
  * pull the PDF text with pypdf
  * hand it to an LLM (Claude Sonnet via OpenRouter) for structured
    extraction — Spruce/other tools vary too much for regex
  * cache by file hash so re-runs are free
  * normalise over a stable schema so missing sections are safe

"Adaptable, not Spruce-only": the prompt asks for the design facts any MCS
heat-loss report contains (heat pump, cylinder, emitters, room heat loss),
not Spruce-specific layout. A Heat Geek / Vaillant / other report should map
to the same shape.

Output shape == the `design` dict that quote_engine.build_quote() consumes.

Usage:
    from heat_loss_report import parse_heat_loss
    design = parse_heat_loss('/path/to/heat_loss_report.pdf')

CLI:
    python3 heat_loss_report.py report.pdf [--no-cache]
    python3 heat_loss_report.py report.pdf --quote      # also print a draft quote
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import urllib.request
from pathlib import Path

try:
    from pypdf import PdfReader
except ImportError:
    raise SystemExit('pypdf not installed; run: pip install pypdf --break-system-packages')

CACHE_DIR = Path(os.environ.get('PROPOSALS_CACHE_DIR', '/var/lib/proposals/cache/heat_loss_reports'))
OPENROUTER_URL = 'https://openrouter.ai/api/v1/chat/completions'
MODEL = 'anthropic/claude-sonnet-4.5'
MAX_PDF_TEXT_CHARS = 60000

# Stable schema — mirrors the fixture in fixtures/ and feeds quote_engine.
EMPTY_SCHEMA = {
    'header': {
        'customer_name': None, 'customer_address': None,
        'customer_email': None, 'customer_phone': None,
        'property_type': None,            # new_build | existing | retrofit
        'report_date': None,
    },
    'system': {
        'floor_area_m2': None, 'total_heat_loss_kw': None, 'avg_heat_load_w_m2': None,
        'design_outdoor_c': None, 'design_flow_temp_c': None, 'design_indoor_c': None,
        'heat_pump_make': None, 'heat_pump_model': None, 'heat_pump_kw': None,
        'capacity_at_design_kw': None, 'scop': None, 'refrigerant': None,
        'cylinder_make': None, 'cylinder_model': None, 'cylinder_litres': None,
        'ufh_new_m2': None, 'ufh_retained_m2': None,
        'sound_assessment_result': None, 'mounting_location': None,
        'base_built_by': None, 'condensate': None,
        'manifolds': [],                  # [{name, mwt_c}]
    },
    'rooms': [],      # [{name, temp_c, floor_m2, heat_loss_w}]
    'emitters': [],   # [{room, status, type, output_w, demand_w, demand_met_pct,
                      #   pipe_centres_mm, new_rad_size, existing_rad_size, floor_finish}]
}

EXTRACTION_PROMPT = """You are extracting system-design data from a domestic heat-pump HEAT LOSS REPORT (MCS heat loss survey / system design). It may be produced by Spruce, Heat Geek, a manufacturer tool, or a spreadsheet — extract the underlying facts, not a specific layout.

Return ONLY a JSON object with this exact shape (null for missing scalars, [] for missing lists):

{
  "header": {
    "customer_name": "string",
    "customer_address": "string (single line)",
    "customer_email": "string",
    "customer_phone": "string",
    "property_type": "new_build | existing | retrofit (best guess from context, e.g. 'New build 2023' fabric, 'Plot' addresses, multiple dwellings -> new_build)",
    "report_date": "DD/MM/YYYY"
  },
  "system": {
    "floor_area_m2": number,
    "total_heat_loss_kw": number,
    "avg_heat_load_w_m2": number,
    "design_outdoor_c": number,
    "design_flow_temp_c": number,
    "design_indoor_c": number,
    "heat_pump_make": "string e.g. Vaillant",
    "heat_pump_model": "string e.g. aroTHERM plus",
    "heat_pump_kw": number (nominal kW, e.g. 5, 7, 10, 12),
    "capacity_at_design_kw": number,
    "scop": number,
    "refrigerant": "string e.g. R290",
    "cylinder_make": "string",
    "cylinder_model": "string",
    "cylinder_litres": number,
    "ufh_new_m2": number (new underfloor heating area),
    "ufh_retained_m2": number,
    "sound_assessment_result": "Pass | Fail | null",
    "mounting_location": "string e.g. Ground | Wall",
    "base_built_by": "string e.g. Builder | SHS",
    "condensate": "string e.g. Soakaway",
    "manifolds": [ {"name": "string", "mwt_c": number} ]
  },
  "rooms": [
    {"name": "string", "temp_c": number, "floor_m2": number, "heat_loss_w": number}
  ],
  "emitters": [
    {"room": "string", "status": "New|Existing|Replace|Retain|Add",
     "type": "UFH|Radiator|Fan coil",
     "output_w": number, "demand_w": number, "demand_met_pct": number,
     "pipe_centres_mm": number (UFH only, e.g. 100/150/200/300; null for rads),
     "new_rad_size": "string e.g. '600x1200 K2' when installing a new rad; null otherwise",
     "existing_rad_size": "string when keeping an existing rad; null otherwise",
     "floor_finish": "string e.g. 'Medium pile carpet' | 'Ceramic tiles' (UFH only)"}
  ]
}

Rules:
- Extract EVERY room from the heat-loss-by-room table and EVERY emitter row — do not skip any.
- Preserve room names with slashes exactly (e.g. "Kitchen/Diner/Lounge").
- heat_pump_kw is the nominal model size (the number in the model name, e.g. "aroTHERM plus 5kW" -> 5), NOT the capacity-at-design.
- Numbers only, no units or symbols.
- Do NOT invent data. Use null / [] when absent.
- Return ONLY the JSON object — no markdown fences, no commentary.

Here is the heat loss report text:

"""


def _extract_pdf_text(pdf_path: str | Path) -> str:
    r = PdfReader(str(pdf_path))
    pages = []
    for i, page in enumerate(r.pages):
        txt = page.extract_text() or ''
        if txt.strip():
            pages.append(f'--- Page {i+1} ---\n{txt}')
    full = '\n\n'.join(pages)
    return full[:MAX_PDF_TEXT_CHARS] + ('\n\n[...truncated]' if len(full) > MAX_PDF_TEXT_CHARS else '')


def _api_key() -> str:
    key = os.environ.get('OPENROUTER_API_KEY')
    if not key:
        env_file = Path('/etc/shs-agents.env')
        if env_file.exists():
            for line in env_file.read_text().splitlines():
                if line.startswith('OPENROUTER_API_KEY='):
                    key = line.split('=', 1)[1].strip()
                    break
    if not key:
        raise RuntimeError('OPENROUTER_API_KEY not set')
    return key


def _llm_extract(pdf_text: str) -> dict:
    payload = {
        'model': MODEL,
        'messages': [{'role': 'user', 'content': EXTRACTION_PROMPT + pdf_text}],
        'temperature': 0,
        'max_tokens': 8000,
    }
    req = urllib.request.Request(
        OPENROUTER_URL,
        data=json.dumps(payload).encode('utf-8'),
        headers={
            'Authorization': f'Bearer {_api_key()}',
            'Content-Type': 'application/json',
            'HTTP-Referer': 'https://example.com',
            'X-Title': 'SHS Heat Loss Report Parser',
        },
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        body = json.loads(resp.read())
    content = body['choices'][0]['message']['content'].strip()
    content = re.sub(r'^```(?:json)?\s*', '', content)
    content = re.sub(r'\s*```$', '', content)
    try:
        return json.loads(content)
    except json.JSONDecodeError as e:
        raise RuntimeError(f'LLM returned invalid JSON: {e}\n--- raw ---\n{content[:800]}')


def _normalise(data: dict) -> dict:
    out = json.loads(json.dumps(EMPTY_SCHEMA))
    if isinstance(data.get('header'), dict):
        out['header'].update({k: v for k, v in data['header'].items() if k in out['header']})
    if isinstance(data.get('system'), dict):
        out['system'].update({k: v for k, v in data['system'].items() if k in out['system']})
    for key in ('rooms', 'emitters'):
        if isinstance(data.get(key), list):
            out[key] = data[key]
    return out


def _file_hash(pdf_path: str | Path) -> str:
    h = hashlib.sha1()
    with open(pdf_path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            h.update(chunk)
    return h.hexdigest()


def parse_heat_loss(pdf_path: str | Path, use_cache: bool = True) -> dict:
    """Extract a `design` dict from a heat-loss report PDF. Cached by file hash."""
    pdf_path = Path(pdf_path)
    if not pdf_path.exists():
        raise FileNotFoundError(pdf_path)
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_file = CACHE_DIR / f'{_file_hash(pdf_path)}.json'
    if use_cache and cache_file.exists():
        try:
            return json.loads(cache_file.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    data = _normalise(_llm_extract(_extract_pdf_text(pdf_path)))
    try:
        cache_file.write_text(json.dumps(data, indent=2))
    except OSError:
        pass
    return data


def main():
    args = sys.argv[1:]
    use_cache = '--no-cache' not in args
    want_quote = '--quote' in args
    args = [a for a in args if not a.startswith('--')]
    if not args:
        print('Usage: heat_loss_report.py <report.pdf> [--no-cache] [--quote]')
        raise SystemExit(1)
    design = parse_heat_loss(args[0], use_cache=use_cache)
    if want_quote:
        from quote_engine import build_quote, render_quote_text
        print(render_quote_text(design, build_quote(design)))
    else:
        print(json.dumps(design, indent=2))


if __name__ == '__main__':
    main()
