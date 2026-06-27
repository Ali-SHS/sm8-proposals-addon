#!/usr/bin/env python3
"""
part_vision.py — Job photos → identified plumbing/heating PARTS (SHS Proposals).

Phase 2 of the auto-quote. On many jobs the engineer photographs the part(s)
to be quoted (a water meter, a boiler data-plate, a valve, a pump, a price
ticket on the shelf). This helper looks at the job's image attachments with a
vision model and pulls out anything that is a PLUMBING/HEATING PART or MATERIAL
worth quoting — with a part number or price ONLY when one is actually printed
on a visible label/ticket in the photo (never invented).

It reuses the exact OpenRouter wiring from repair_quote.py (the same model, the
same base URL, the same API-key helper, JSON response mode) so there is one
place that owns "how we talk to the LLM". It is defensive end to end: any
failure returns [] and never raises, so a flaky photo or a model hiccup can
never break the quote flow that calls it.

PUBLIC API
    scan_job_images(api, job_uuid, max_images=6) -> list[dict]
        Each part: {description, manufacturer, spec, part_number, price_gbp,
                    qty, confidence, source}
        part_number / price_gbp are set ONLY if visible on a label/ticket,
        else None. confidence is 0-1. source is a short note (e.g. "photo").

CLI (for testing)
    python3 autoquote/part_vision.py --job 14289   # water-meter photo
    python3 autoquote/part_vision.py --job 14187   # boiler data-plate photos
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
import urllib.request

# ── paths: the Proposals app (config) + the SM8 client ───────────────────────
PROPOSALS_DIR = '/opt/shs/proposals'
AUTOQUOTE_DIR = '/opt/shs/proposals/autoquote'
for _p in (PROPOSALS_DIR, AUTOQUOTE_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import config  # noqa: E402  (Proposals app config — loads /etc/shs-proposals.env)

# Reuse the EXACT OpenRouter wiring from repair_quote (same model, URL, key
# helper). repair_quote imports config at module load only, no side effects.
from repair_quote import MODEL, OPENROUTER_URL, _openrouter_key  # noqa: E402


# A short, focused brief for the vision model. It must only report what it can
# actually see, must not invent part numbers or prices, and must ignore tools,
# vans, hands and general scenery.
VISION_PROMPT = (
    "You are helping a UK heating & plumbing firm quote. Look at these job "
    "photos. Identify any PLUMBING/HEATING PARTS or MATERIALS to be quoted "
    "(valves, pumps, meters, cylinders, boiler spares, fittings, etc.). For "
    "each: a short description, manufacturer if legible, model/spec if legible, "
    "a part number ONLY if printed on a visible label, and a price ONLY if a "
    "price ticket is visible. Ignore tools, vans, hands, general scenery. Do "
    "not invent anything. Return ONLY JSON {\"parts\":[...]}. Each part object "
    "must use these keys: description (string), manufacturer (string or null), "
    "spec (string or null), part_number (string or null), price_gbp (number or "
    "null), qty (integer, default 1), confidence (number 0-1)."
)


def _list_job_images(api, job_uuid, max_images):
    """Active image attachments on the job, newest first, capped at max_images.

    Returns a list of (attachment_dict, media_type) tuples. Best-effort: any
    SM8 error yields []."""
    try:
        atts = api._get('attachment.json',
                        {'$filter': f"related_object_uuid eq '{job_uuid}'"}) or []
    except Exception:
        return []
    imgs = []
    for a in atts:
        if a.get('active') != 1:
            continue
        ft = (a.get('file_type') or '').lower()
        if ft not in ('.jpg', '.jpeg', '.png'):
            continue
        media = 'image/png' if ft == '.png' else 'image/jpeg'
        imgs.append((a, media))
    # Newest first by edit/created date, then cap.
    imgs.sort(key=lambda t: t[0].get('edit_date') or t[0].get('date_created') or '',
              reverse=True)
    return imgs[:max(0, int(max_images))]


def _download_b64(api, att):
    """Download one attachment's bytes and return base64 text, or None on error."""
    try:
        url = f"https://api.servicem8.com/api_1.0/Attachment/{att['uuid']}.file"
        req = urllib.request.Request(url, headers={'X-Api-Key': api._api_key})
        data = urllib.request.urlopen(req, timeout=90).read()
        if not data:
            return None
        return base64.b64encode(data).decode()
    except Exception:
        return None


def _call_vision(image_blocks):
    """One OpenRouter call with all image blocks batched into a single user
    message. Returns the parsed {"parts":[...]} dict, or {} on any failure.

    Uses the SAME model / URL / key helper as repair_quote, and JSON response
    mode (the Anthropic-via-OpenRouter vision message format)."""
    content = [{"type": "text", "text": VISION_PROMPT}]
    content.extend(image_blocks)
    payload = {
        'model': MODEL, 'temperature': 0, 'max_tokens': 1500,
        'response_format': {'type': 'json_object'},
        'messages': [{'role': 'user', 'content': content}],
    }
    try:
        req = urllib.request.Request(
            OPENROUTER_URL, data=json.dumps(payload).encode(),
            headers={'Authorization': f'Bearer {_openrouter_key()}',
                     'Content-Type': 'application/json',
                     'X-Title': 'SHS Part Vision'})
        with urllib.request.urlopen(req, timeout=90) as resp:
            data = json.loads(resp.read())
        text = data['choices'][0]['message']['content'].strip()
        if text.startswith('```'):
            text = text.split('```', 2)[1].lstrip('json').strip()
        return json.loads(text) or {}
    except Exception:
        return {}


def _clean_part(raw):
    """Normalise one raw model part into our fixed shape, or None to drop it."""
    if not isinstance(raw, dict):
        return None
    desc = (raw.get('description') or '').strip()
    if not desc:
        return None

    def _txt(v):
        v = (str(v).strip() if v is not None else '')
        if not v or v.lower() in ('null', 'none', 'n/a', 'na', 'not visible',
                                  'not legible', 'unknown', '-'):
            return None
        return v

    def _num(v):
        if v in (None, ''):
            return None
        try:
            return float(str(v).replace('£', '').replace(',', '').strip())
        except Exception:
            return None

    try:
        qty = int(float(raw.get('qty') or 1))
    except Exception:
        qty = 1
    if qty < 1:
        qty = 1

    conf = _num(raw.get('confidence'))
    if conf is None:
        conf = 0.5
    conf = max(0.0, min(1.0, conf))

    return {
        'description': desc,
        'manufacturer': _txt(raw.get('manufacturer')),
        'spec': _txt(raw.get('spec')),
        'part_number': _txt(raw.get('part_number')),
        'price_gbp': _num(raw.get('price_gbp')),
        'qty': qty,
        'confidence': conf,
        'source': 'photo',
    }


def _dedupe(parts):
    """Drop trivially identical entries (same desc+manufacturer+part_number)."""
    seen = set()
    out = []
    for p in parts:
        key = (
            (p.get('description') or '').strip().lower(),
            (p.get('manufacturer') or '').strip().lower(),
            (p.get('part_number') or '').strip().lower(),
        )
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def scan_job_images(api, job_uuid, max_images=6):
    """Look at the job's photos and return identified plumbing/heating parts.

    Defensive: returns [] on any failure and never raises. All images are sent
    in ONE batched vision request for efficiency; if that request fails we fall
    back to []."""
    try:
        imgs = _list_job_images(api, job_uuid, max_images)
        if not imgs:
            return []

        image_blocks = []
        for att, media in imgs:
            b64 = _download_b64(api, att)
            if not b64:
                continue
            image_blocks.append({
                'type': 'image_url',
                'image_url': {'url': f'data:{media};base64,{b64}'},
            })
        if not image_blocks:
            return []

        result = _call_vision(image_blocks)
        raw_parts = result.get('parts') if isinstance(result, dict) else None
        if not isinstance(raw_parts, list):
            return []

        parts = []
        for r in raw_parts:
            cp = _clean_part(r)
            if cp:
                parts.append(cp)
        return _dedupe(parts)
    except Exception:
        return []


# ════════════════════════════════════════════════════════════════════════
# CLI
# ════════════════════════════════════════════════════════════════════════

def _sm8():
    from sm8_api import SM8API
    return SM8API()


def main():
    ap = argparse.ArgumentParser(
        description='Job photos -> identified plumbing/heating parts (JSON)')
    ap.add_argument('--job', required=True, help='SM8 job number or uuid')
    ap.add_argument('--max-images', type=int, default=6,
                    help='cap on number of photos to look at (default 6)')
    args = ap.parse_args()

    api = _sm8()
    ref = args.job
    if isinstance(ref, str) and '-' in ref and len(ref) > 20:
        job = api.get_job(ref)
    else:
        jobs = api.list_jobs_by_number(str(ref))
        job = jobs[0] if jobs else None
    if not job:
        print(json.dumps({'error': f'job {ref} not found', 'parts': []}, indent=2))
        return 1

    parts = scan_job_images(api, job['uuid'], max_images=args.max_images)
    print(json.dumps({
        'job_number': job.get('generated_job_id'),
        'job_uuid': job['uuid'],
        'count': len(parts),
        'parts': parts,
    }, indent=2, default=str))
    return 0


if __name__ == '__main__':
    sys.exit(main())
