"""Render a proposal to a branded PDF via WeasyPrint."""
import os

from jinja2 import Environment, FileSystemLoader, select_autoescape
from weasyprint import HTML

import config

TPL_DIR = os.path.join(os.path.dirname(__file__), 'templates')
_env = Environment(loader=FileSystemLoader(TPL_DIR),
                   autoescape=select_autoescape(['html']))


def _money(v):
    try:
        return f'{float(v):,.2f}'
    except (TypeError, ValueError):
        return '0.00'


_env.filters['money'] = _money


def _ukdate(d):
    if not d:
        return ''
    try:
        return d.strftime('%d %B %Y')
    except AttributeError:
        return str(d)


def _qty(v):
    from decimal import Decimal
    try:
        return format(Decimal(str(v)).normalize(), 'f')
    except Exception:
        return str(v)


_env.filters['ukdate'] = _ukdate
_env.filters['qty'] = _qty


def render_pdf(data, totals, chosen_ids, accepted_meta=None, schedule=None):
    """Return PDF bytes for the (accepted) proposal — customer view, no margins."""
    import models
    _design = models.get_org_setting('quote_design', 'sm8')
    tpl = _env.get_template('pdf_sm8.html' if _design == 'sm8' else 'pdf.html')
    chosen = set(chosen_ids)
    sections = []
    for sec in data.get('sections', []):
        fsec = dict(sec)
        # same visibility rule as the web page: a chosen line must have a
        # heading or a price — blank seed lines never reach the PDF, so an
        # otherwise-empty section can't render as "EXTRAS £0.00". In-section
        # text blocks print whenever they have content.
        fsec['items'] = [
            it for it in sec.get('items', [])
            if (it['id'] in chosen
                and ((it.get('heading') or '').strip()
                     or models._d(it.get('unit_price'))))
            or (it.get('item_type') == 'text'
                and ((it.get('heading') or '').strip()
                     or (it.get('description') or '').strip()))
            or it.get('item_type') == 'subtotal']
        fsec['subtotal'] = models._section_subtotal(fsec['items'], selected_ids=chosen)
        if fsec['kind'] == 'text' or fsec['items']:
            sections.append(fsec)
    # the "pick your options" note only belongs on quotes that have options
    has_options = any(
        it['item_type'] == 'price' and it.get('customer_visible', True)
        and (it.get('is_optional') or it.get('choice_group'))
        for it in data.get('items', []))
    import datetime as _dt
    prop = data['proposal']
    def _fmt(d):
        if not d:
            return None
        if isinstance(d, str):
            return d
        return d.strftime('%d %B %Y')
    pdate = _fmt(prop.get('created_at')) or _dt.date.today().strftime('%d %B %Y')
    expiry = _fmt(prop.get('valid_until'))
    html = tpl.render(p=prop, v=data['version'], sections=sections,
                      totals=totals, company=config.COMPANY, accepted=accepted_meta,
                      date=pdate, expiry=expiry, schedule=schedule,
                      has_options=has_options,
                      subs=models.compute_running_subtotals(
                          data.get('items', []), selected_ids=chosen))
    return HTML(string=html, base_url=TPL_DIR).write_pdf()


def pdf_filename(proposal, suffix='ACCEPTED'):
    cust = (proposal.get('customer_name') or 'Customer').replace('/', '-')
    title = (proposal.get('title') or 'Quote').replace('/', '-')
    safe = lambda s: ''.join(ch for ch in s if ch.isalnum() or ch in ' -_').strip()
    ref = proposal.get('quote_ref') or proposal['number']
    # the name already starts with "Quote", so only tag non-quote variants (ACCEPTED)
    tag = '' if (suffix or '').upper() in ('', 'QUOTE') else f' - {suffix}'
    return f"Quote {ref} - {safe(cust)[:40]} - {safe(title)[:50]}{tag}.pdf"
