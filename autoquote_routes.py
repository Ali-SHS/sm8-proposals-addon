"""Auto-quote from a heat-loss report — builds a DRAFT proposal on the job.

Self-contained Blueprint (registered via deposit_routes.register, like
intake_routes). Reuses the addon's OWN context/auth + builder helpers via lazy
import inside the handler, so there's no duplication and no circular import at
load time. Top-level imports are deliberately light (flask/config) so
registering this can never break app startup.

  POST /sm8/addon/autoquote/run   (addon-signed context)
     - optional uploaded `report` PDF; otherwise the latest heat-loss-report
       PDF attachment on the SM8 job
     -> heat_loss_report.parse_heat_loss -> design
     -> addon_adapter.create_draft -> a DRAFT proposal
     -> redirect into the builder for review.

Never sends anything — it creates a DRAFT for review (Alice's hard rule). The
engine modules live in /opt/shs/proposals/autoquote (deployed separately).
"""
import sys
import urllib.request
from pathlib import Path

from flask import Blueprint, request, redirect, abort

import config

AQ_DIR = '/opt/shs/proposals/autoquote'
CACHE_DIR = Path('/var/lib/shs/proposals/intake')
REPORT_HINTS = ('heat loss', 'heat-loss', 'heatloss', 'report', 'spruce', 'design')

bp = Blueprint('autoquote', __name__)


def _sm8():
    sys.path.insert(0, config.SM8_LIB)
    from sm8_api import SM8API  # noqa: E402
    return SM8API()


def _find_report_pdf(api, job_uuid):
    """Latest active PDF attachment on the job, preferring report-looking names."""
    try:
        atts = api._get('attachment.json',
                        {'$filter': f"related_object_uuid eq '{job_uuid}'"})
    except Exception:
        return None
    cands = [a for a in (atts or [])
             if a.get('active') == 1 and (a.get('file_type') or '').lower() == '.pdf']
    named = [a for a in cands
             if any(h in (a.get('attachment_name') or '').lower() for h in REPORT_HINTS)]
    pool = named  # report-NAMED only; never fall back to any PDF
    if not pool:
        return None
    pool.sort(key=lambda a: a.get('edit_date', ''), reverse=True)
    return pool[0]


def _download(api, att):
    url = f"https://api.servicem8.com/api_1.0/Attachment/{att['uuid']}.file"
    req = urllib.request.Request(url, headers={'X-Api-Key': api._api_key})
    try:
        data = urllib.request.urlopen(req, timeout=120).read()
    except Exception:
        return None
    if not data.startswith(b'%PDF'):
        return None
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    p = CACHE_DIR / f"{att['uuid']}.pdf"
    p.write_bytes(data)
    return p


def _looks_like_report(design):
    d = design or {}
    sysd = d.get('system') or {}
    return bool(sysd.get('heat_pump_kw') or sysd.get('heat_pump_make')
                or sysd.get('cylinder_litres') or d.get('emitters'))


@bp.post('/sm8/addon/autoquote/run')
def autoquote_run():
    import app as A  # lazy: app is fully loaded by request time
    ctx = A._require_ctx()
    job = A._resolve_job(ctx)
    if not job:
        abort(404)

    # PDF source: an uploaded file wins; otherwise find one on the job.
    pdf_path = None
    up = request.files.get('report')
    if up and up.filename:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        pdf_path = CACHE_DIR / f"upload-{job['uuid']}.pdf"
        up.save(pdf_path)
    else:
        api = _sm8()
        att = _find_report_pdf(api, job['uuid'])
        if not att:
            return A._addon_render(ctx, job,
                                   error='No heat-loss report PDF on this job to auto-quote from. '
                                         'Attach the Spruce report and try again.'), 400
        pdf_path = _download(api, att)
        if not pdf_path:
            return A._addon_render(ctx, job, error='Could not download the report PDF.'), 400

    sys.path.insert(0, AQ_DIR)
    try:
        from heat_loss_report import parse_heat_loss  # noqa: E402
        from addon_adapter import create_draft        # noqa: E402
        design = parse_heat_loss(pdf_path)
        if not _looks_like_report(design):
            return A._addon_render(ctx, job, error="That PDF doesn't look like a heat-loss "
                                   "report (no heat pump or heat-loss figures found) — attach "
                                   "the Spruce report and try again."), 400
        data, flags = create_draft(design, job)
    except Exception as e:
        return A._addon_render(ctx, job, error=f'Auto-quote failed: {e}'), 500

    # Leave a short breadcrumb of what needs review (visible in the event log).
    try:
        A.models.record_event(data['proposal']['id'], data['version']['id'],
                              'auto_quoted', detail='; '.join(flags)[:500])
    except Exception:
        pass
    return redirect(A._builder_url(data['proposal']['id']))


@bp.post('/sm8/addon/autoquote/spruce/<int:intake_id>')
def autoquote_spruce(intake_id):
    """Build a DRAFT from a captured Spruce report onto the CURRENT job (human
    picks the job — we never auto-match)."""
    import app as A
    import db
    ctx = A._require_ctx()
    job = A._resolve_job(ctx)
    if not job:
        abort(404)
    with db.cursor() as cur:
        cur.execute("SELECT payload FROM spruce_intake WHERE id=%s", (intake_id,))
        row = cur.fetchone()
    if not row or not row['payload']:
        return A._addon_render(ctx, job, error='That Spruce report capture was not found.'), 404
    sys.path.insert(0, AQ_DIR)
    try:
        from spruce_map import create_draft_from_spruce  # noqa: E402
        data, flags = create_draft_from_spruce(row['payload'], job)
    except Exception as e:
        return A._addon_render(ctx, job, error=f'Spruce auto-quote failed: {e}'), 500
    try:
        A.models.record_event(data['proposal']['id'], data['version']['id'],
                              'auto_quoted',
                              detail=f'Spruce capture #{intake_id}; ' + '; '.join(flags)[:470])
        with db.get_conn() as c, c.cursor() as cur:
            cur.execute("UPDATE spruce_intake SET status='drafted', matched_job_uuid=%s "
                        "WHERE id=%s", (job['uuid'], intake_id))
    except Exception:
        pass
    return redirect(A._builder_url(data['proposal']['id']))


def _refine_design_from_notes(api, job_uuid, design):
    """Read the job notes and apply explicit adjustments to a heat-pump design
    before building — e.g. 'add a 210 Vaillant uniSTOR cylinder' / 'no cylinder
    required'. Best-effort: returns (design, flags); never raises."""
    import json as _json
    try:
        notes = '\n'.join((n.get('note') or '').strip()
                           for n in (api.get_job_notes(job_uuid) or [])
                           if (n.get('note') or '').strip()
                           and not (n.get('note') or '').startswith('['))
    except Exception:
        notes = ''
    if not notes.strip():
        return design, []
    sysd = (design or {}).get('system') or {}
    cur_cyl = sysd.get('cylinder_litres')
    summary = (f"heat pump {sysd.get('heat_pump_make','')} {sysd.get('heat_pump_model','')}, "
               f"cylinder: {(str(cur_cyl)+'L') if cur_cyl else 'none'}, "
               f"emitters: {len((design or {}).get('emitters') or [])}")
    try:
        sys.path.insert(0, AQ_DIR)
        from repair_quote import MODEL, OPENROUTER_URL, _openrouter_key  # noqa: E402
        system = ('You refine a heat-pump quote from a UK installer\'s job notes. The quote was '
                  'built from a heat-loss report and currently has: ' + summary + '. From the '
                  'NOTES, extract ONLY explicit adjustments — focus on the hot water CYLINDER '
                  '(the installer may say to ADD one with a size/brand, or that none is required). '
                  'Return ONLY JSON: {"cylinder": {"action": "add|remove|none", "litres": int|null, '
                  '"make": string|null, "model": string|null}, "summary": string}. Default action '
                  '"none" when the notes say nothing about it.')
        payload = {'model': MODEL, 'temperature': 0, 'max_tokens': 400,
                   'response_format': {'type': 'json_object'},
                   'messages': [{'role': 'system', 'content': system},
                                {'role': 'user', 'content': 'NOTES:\n' + notes}]}
        req = urllib.request.Request(
            OPENROUTER_URL, data=_json.dumps(payload).encode(),
            headers={'Authorization': f'Bearer {_openrouter_key()}',
                     'Content-Type': 'application/json', 'X-Title': 'SHS HP notes refine'})
        with urllib.request.urlopen(req, timeout=60) as r:
            content = _json.loads(r.read())['choices'][0]['message']['content'].strip()
        if content.startswith('```'):
            content = content.split('```', 2)[1].lstrip('json').strip()
        ov = _json.loads(content)
    except Exception:
        return design, []
    flags = []
    cyl = ov.get('cylinder') or {}
    sd = (design or {}).setdefault('system', {})
    if cyl.get('action') == 'add' and cyl.get('litres'):
        sd['cylinder_litres'] = int(cyl['litres'])
        if cyl.get('make'):
            sd['cylinder_make'] = cyl['make']
        if cyl.get('model'):
            sd['cylinder_model'] = cyl['model']
        flags.append('Cylinder added from the job notes: ' + ' '.join(filter(None, [
            str(cyl.get('litres')) + 'L', cyl.get('make'), cyl.get('model')])).strip()
            + ' — confirm the model & price.')
    elif cyl.get('action') == 'remove':
        sd['cylinder_litres'] = None
        flags.append('No cylinder included — per the job notes.')
    return design, flags


@bp.post('/sm8/addon/autoquote/job')
def autoquote_job():
    """One 'Auto-quote this job': scan the whole job and route automatically — a
    heat-loss / Spruce report → the heat-pump path; otherwise the universal
    repair/works path (job sheet + notes + photos)."""
    import app as A
    ctx = A._require_ctx()
    job = A._resolve_job(ctx)
    if not job:
        abort(404)

    # 1) Heat-loss path when a report is uploaded or already on the job.
    pdf_path = None
    up = request.files.get('report')
    if up and up.filename:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        pdf_path = CACHE_DIR / f"upload-{job['uuid']}.pdf"
        up.save(pdf_path)
    else:
        try:
            att = _find_report_pdf(_sm8(), job['uuid'])
            if att:
                pdf_path = _download(_sm8(), att)
        except Exception:
            pdf_path = None
    if pdf_path:
        sys.path.insert(0, AQ_DIR)
        try:
            from heat_loss_report import parse_heat_loss  # noqa: E402
            from addon_adapter import create_draft        # noqa: E402
            design = parse_heat_loss(pdf_path)
            if _looks_like_report(design):
                design, _note_flags = _refine_design_from_notes(_sm8(), job['uuid'], design)
                data, flags = create_draft(design, job)
                flags = (flags or []) + (_note_flags or [])
                try:
                    A.models.record_event(data['proposal']['id'], data['version']['id'],
                                          'auto_quoted', detail='; '.join(flags)[:500])
                except Exception:
                    pass
                return redirect(A._builder_url(data['proposal']['id']))
        except Exception:
            pass  # not a heat-loss report → fall through to the repair path

    # 2) Repair / works path — job sheet, notes and photos.
    sys.path.insert(0, AQ_DIR)
    try:
        import repair_quote  # noqa: E402
        res = repair_quote.process_job(str(job['number']), apply=True, manual=True)
    except Exception as e:
        return A._addon_render(ctx, job, error=f'Auto-quote failed: {e}'), 500
    if res.get('action') == 'drafted' and res.get('proposal_id'):
        return redirect(A._builder_url(res['proposal_id']))
    return A._addon_render(
        ctx, job, error='Auto-quote: ' + (res.get('reason')
                          or 'could not find anything on this job to quote.')), 200


def register(app):
    app.register_blueprint(bp)
