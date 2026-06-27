#!/usr/bin/env python3
"""SHS Proposals CLI — init DB and create proposals from a ServiceM8 job."""
import argparse
import copy
import sys

import config
import db
import models
import proposal_templates
import catalog

sys.path.insert(0, config.SM8_LIB)


def cmd_init_db(_):
    db.init_schema()
    n = models.seed_schedule_templates()
    print(f'schema applied. {n} schedule templates seeded.')


def cmd_seed_schedules(_):
    n = models.seed_schedule_templates()
    print(f'{n} schedule templates seeded (0 = already present).')


def cmd_create_from_job(args):
    from sm8_api import SM8API
    api = SM8API()
    jobs = api.list_jobs_by_number(str(args.job))
    if not jobs:
        print(f'No job #{args.job}', file=sys.stderr)
        return 1
    job = jobs[0]
    try:
        comp = api.get_company(job.get('company_uuid', ''))
        cust = comp.get('name', '?')
        email = comp.get('email') or api.get_primary_contact_email(job['company_uuid'])
    except Exception:
        cust, email = '?', None

    tpl = proposal_templates.get(args.template)
    if not tpl:
        print(f'Unknown template {args.template!r}. Options: '
              f'{", ".join(proposal_templates.names())}', file=sys.stderr)
        return 1

    job_desc = (job.get('job_description') or 'Quote').split('\n')[0][:80]
    mctx = models.merge_ctx({'customer': cust, 'email': email, 'number': str(args.job),
                             'description': job_desc,
                             'address': (job.get('job_address') or '').strip()})
    title = models.resolve_merge_tags(args.title or tpl.get('title') or job_desc, mctx)
    items = copy.deepcopy(tpl['items'])
    for it in items:
        it['heading'] = models.resolve_merge_tags(it.get('heading'), mctx)
        it['description'] = models.resolve_merge_tags(it.get('description'), mctx)
    if args.scope:  # let the caller override the scope text
        for it in items:
            if it['item_type'] == 'text' and it['heading'] == 'Scope of works':
                it['description'] = args.scope
    stages = models.schedule_template_stages_by_name(tpl.get('schedule_template')) \
        or (copy.deepcopy(tpl['stages']) if tpl.get('stages') else None)

    import datetime as _dt
    valid_until = _dt.date.today() + _dt.timedelta(days=models.default_expiry_days())
    data = models.create_proposal(
        sm8_job_uuid=job['uuid'], sm8_job_number=str(args.job),
        customer_name=cust, customer_email=email, title=title, items=items,
        number=int(args.job) if str(args.job).isdigit() else None,
        valid_until=valid_until, stages=stages, price_display=args.price_display)
    url = f"{config.BASE_URL}/p/{data['proposal']['public_token']}"
    print(f"Created proposal #{data['proposal']['number']} for job #{args.job} "
          f"({cust}) from template '{args.template}'")
    print(f"  URL: {url}")
    return 0


def cmd_sync_catalog(_):
    from sm8_api import SM8API
    added, updated, deactivated = catalog.sync_from_sm8(SM8API())
    seeded = catalog.seed_packs_from_code()
    print(f'catalog: {added} added, {updated} updated, {deactivated} deactivated '
          f'from ServiceM8; {seeded} packs seeded')
    return 0


def cmd_usage_refresh(_):
    from sm8_api import SM8API
    n = catalog.refresh_usage(SM8API())
    print(f'usage: use_count refreshed for {n} materials (6-month window)')
    return 0


def cmd_templates(_):
    for k, t in proposal_templates.TEMPLATES.items():
        print(f"  {k:12} {t['label']}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    sub.add_parser('init-db').set_defaults(func=cmd_init_db)
    sub.add_parser('seed-schedules').set_defaults(func=cmd_seed_schedules)
    sub.add_parser('templates').set_defaults(func=cmd_templates)
    sub.add_parser('sync-catalog').set_defaults(func=cmd_sync_catalog)
    sub.add_parser('usage-refresh').set_defaults(func=cmd_usage_refresh)
    c = sub.add_parser('create-from-job')
    c.add_argument('--job', required=True)
    c.add_argument('--title')
    c.add_argument('--scope')
    c.add_argument('--template', default='repair',
                   help='proposal template (default: repair)')
    c.add_argument('--price-display', default='line',
                   choices=['line', 'subtotals', 'totals', 'hidden'],
                   help='what price detail the customer sees (default: line)')
    c.set_defaults(func=cmd_create_from_job)
    args = ap.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == '__main__':
    main()
