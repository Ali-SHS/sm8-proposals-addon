"""autoquote_forms.py — discover ServiceM8 forms and their fields for the
auto-quote trigger editor.

ServiceM8's ``form.json`` lists the org's forms (uuid, name, active) but does
NOT expose each form's field structure (``template_fields`` is only a bool). The
real field names + values come from **form responses**: each response carries a
``field_data`` list of ``{FieldType, Question, Response, UUID, SortOrder}``.

So to learn a form's fields we fetch a sample of recent responses for that
form_uuid and collect the distinct ``Question`` values (in SortOrder), plus, per
question, a handful of distinct non-empty ``Response`` values seen — those become
value suggestions in the trigger editor's dropdowns.

Everything here is best-effort and defensive: any API hiccup returns [] rather
than raising into a Flask request. Results are cached in-process for ~5 minutes
because forms and their shapes change rarely.
"""
import json
import sys
import time

import config

JOB_SHEET_FORM_UUID = '112c4146-a09e-4f1f-84ba-223f1428425b'

# field types whose Response is an opaque id / blob, not a pickable value
_NO_VALUE_TYPES = {'signature', 'photo', 'photos', 'image', 'drawing', 'sketch',
                   'file', 'attachment'}

_CACHE_TTL = 300  # seconds (~5 min)
_forms_cache = {'ts': 0.0, 'data': None}      # keyed by active_only below via dict
_fields_cache = {}                            # form_uuid -> (ts, [fields])


def _api():
    """Return an SM8API instance, importing the lib lazily (as app.py does)."""
    sys.path.insert(0, config.SM8_LIB)
    from sm8_api import SM8API
    return SM8API()


def _parse_fields(field_data):
    if isinstance(field_data, list):
        return field_data
    if isinstance(field_data, str) and field_data:
        try:
            return json.loads(field_data)
        except Exception:
            return []
    return []


def list_forms(active_only=True):
    """Return ``[{uuid, name}]`` of forms, sorted by name with Job Sheet first.

    Cached in-process for ~5 min. Returns [] on any failure.
    """
    now = time.time()
    c = _forms_cache.get(active_only)
    if isinstance(c, tuple) and (now - c[0]) < _CACHE_TTL:
        return c[1]
    out = []
    try:
        forms = _api()._get('form.json') or []
        for f in forms:
            if active_only and str(f.get('active')) not in ('1', 'True', 'true'):
                continue
            uuid = f.get('uuid')
            name = (f.get('name') or '').strip() or '(unnamed form)'
            if uuid:
                out.append({'uuid': uuid, 'name': name})
        # sort by name, but float Job Sheet to the top
        out.sort(key=lambda x: (x['uuid'] != JOB_SHEET_FORM_UUID, x['name'].lower()))
    except Exception:
        out = []
    _forms_cache[active_only] = (now, out)
    return out


def form_fields(form_uuid, sample=25):
    """Return ``[{question, field_type, values:[...]}]`` for a form.

    Derived from recent form responses' ``field_data``: distinct Questions in
    SortOrder, each with up to ~12 distinct non-empty Response values (skipped for
    signature/photo-style field types). Forms with no responses yet → []. Cached
    per form_uuid for ~5 min. Never raises.
    """
    form_uuid = form_uuid or JOB_SHEET_FORM_UUID
    now = time.time()
    hit = _fields_cache.get(form_uuid)
    if hit and (now - hit[0]) < _CACHE_TTL:
        return hit[1]

    fields = []  # ordered list of dicts, mirrors `order` below
    try:
        api = _api()
        resp = api._get('formresponse.json',
                        {'$filter': "form_uuid eq '%s'" % form_uuid,
                         '$top': str(sample)}) or []
        # the API may return more than $top; only look at the freshest `sample`
        resp = sorted(
            resp,
            key=lambda r: r.get('edit_date') or r.get('date_created') or '',
            reverse=True,
        )[:max(sample, 1)]

        order = {}     # question -> {field_type, sort, values:set, list_ref}
        seq = 0
        for r in resp:
            for f in _parse_fields(r.get('field_data')):
                q = (f.get('Question') or '').strip()
                if not q:
                    continue
                ftype = (f.get('FieldType') or '').strip()
                try:
                    sort = float(f.get('SortOrder'))
                except (TypeError, ValueError):
                    sort = None
                slot = order.get(q)
                if slot is None:
                    seq += 1
                    slot = {'field_type': ftype, 'sort': sort,
                            'seen': seq, 'values': []}
                    order[q] = slot
                else:
                    if slot['field_type'] == '' and ftype:
                        slot['field_type'] = ftype
                    if slot['sort'] is None and sort is not None:
                        slot['sort'] = sort
                # collect value suggestions (skip opaque field types)
                if (slot['field_type'] or '').lower() not in _NO_VALUE_TYPES:
                    val = (f.get('Response') or '').strip()
                    if val and val not in slot['values'] and len(slot['values']) < 12:
                        slot['values'].append(val)

        def _key(item):
            q, slot = item
            s = slot['sort']
            return (s is None, s if s is not None else 0, slot['seen'])

        for q, slot in sorted(order.items(), key=_key):
            fields.append({'question': q,
                           'field_type': slot['field_type'],
                           'values': slot['values']})
    except Exception:
        fields = []

    _fields_cache[form_uuid] = (now, fields)
    return fields


def clear_cache():
    """Drop the in-process forms/fields caches so the next read re-fetches live
    from ServiceM8. Backs the trigger editor's "Refresh forms" button; the ~5-min
    auto-cache still applies the rest of the time."""
    _forms_cache.clear()
    _fields_cache.clear()
