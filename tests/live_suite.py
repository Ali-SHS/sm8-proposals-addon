#!/usr/bin/env python3
"""SHS Proposals — LIVE functional regression suite.

Runs against the real app + database on the server (not collected by pytest:
it needs Postgres and creates scratch rows). All ServiceM8 / email side
effects are stubbed — NOTHING external is sent — and every proposal,
template, file and setting this suite creates is removed afterwards.

Usage (on the VPS):  cd /opt/shs/proposals && ./venv/bin/python tests/live_suite.py
"""
import datetime
import io
import os
import struct
import sys
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.chdir(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import config            # noqa: E402
import db                # noqa: E402
import models            # noqa: E402
import sm8_addon         # noqa: E402
import sm8_tax           # noqa: E402
import sm8_writeback     # noqa: E402
import app as appmod     # noqa: E402
import pdf as pdfgen     # noqa: E402

PASS, FAIL = [], []


def ok(name, cond, detail=''):
    (PASS if cond else FAIL).append(name)
    print(('  OK   ' if cond else '  FAIL ') + name + ('' if cond else f'  [{detail}]'))


class FakeAPI:
    def __init__(self):
        self.sent, self.materials, self.notes = [], [], []
        self.lines = {}          # uuid -> jobmaterial fields (active flag etc.)
        self._n = 0

    def send_email(self, **kw):
        self.sent.append(('plain', kw))
        return {'messageID': 'fake'}

    def send_email_with_attachment(self, **kw):
        self.sent.append(('attach', kw))
        return {'messageID': 'fake'}

    def get_email_template(self, uuid):
        return {'uuid': uuid,
                'subject': 'Materials price request - {vendor.name} for job {job.generated_job_id}',
                'message': '<p>Hi {vendor.name}, please can you price the following.</p>'}

    def add_job_material(self, job_uuid, fields):
        self._n += 1
        uuid = f'mat-{self._n}'
        self.lines[uuid] = dict(fields, uuid=uuid, job_uuid=job_uuid, active=1)
        self.materials.append(fields)
        return uuid

    def update_job_material(self, uuid, fields):
        if uuid in self.lines:
            self.lines[uuid].update(fields)
            return True
        return False

    def list_job_materials(self, job_uuid):
        return [m for m in self.lines.values() if m['job_uuid'] == job_uuid]

    def add_job_note(self, job_uuid, text):
        self.notes.append(text)
        return True


def make_png(w=60, h=40):
    raw = b''.join(b'\x00' + b'\x1a\x7f\x37' * w for _ in range(h))
    def chunk(t, d):
        c = t + d
        return struct.pack('>I', len(d)) + c + struct.pack('>I', zlib.crc32(c))
    return (b'\x89PNG\r\n\x1a\n'
            + chunk(b'IHDR', struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(raw)) + chunk(b'IEND', b''))


def main():
    fake = FakeAPI()
    sm8_writeback.client = lambda: fake
    sm8_writeback.upload_pdf = lambda api, job, b, fn: 'fake-att'

    with db.cursor() as cur:
        cur.execute("SELECT sm8_job_uuid FROM proposal WHERE sm8_job_number='14110' LIMIT 1")
        row = cur.fetchone()
    JOB = row['sm8_job_uuid'] if row else '11cc5404-bb08-4f72-9c66-24190d73ceab'
    S = sm8_addon.mint_token({'jobUUID': JOB}, config.ADDON_SECRET)
    c = appmod.app.test_client()
    pids, tpl_ids, sched_ids, fpaths = [], [], [], []
    expiry_before = models.get_org_setting('default_expiry_days')
    default_before = models.default_schedule_template()

    def scratch(**kw):
        args = dict(
            sm8_job_uuid=JOB, sm8_job_number='14110', customer_name='Suite T',
            customer_email='suite@example.com', title='LIVE-SUITE',
            items=[{'item_type': 'price', 'heading': 'Labour', 'section': 'Works',
                    'qty': 1, 'unit_price': 100, 'cost_price': 45, 'vat_rate': 20}])
        args.update(kw)
        d = models.create_proposal(**args)
        pids.append(d['proposal']['id'])
        return d

    try:
        # ---- tax rates + catalog --------------------------------------------
        rates = sm8_tax.rates(force=True)
        u20 = sm8_tax.uuid_for_rate(20)
        ok('SM8 tax rates fetched, default 20% mapped', bool(rates) and bool(u20))
        import catalog
        ok('catalog search works', len(catalog.search('filter')) > 0)

        # ---- send gate -------------------------------------------------------
        d = scratch(customer_email='')
        probs = [p['code'] for p in models.validate_for_send(models.get_by_id(d['proposal']['id']))]
        ok('gate: missing email blocks', probs == ['email'], str(probs))
        models.set_customer_email(d['proposal']['id'], 'suite@example.com')
        models.set_valid_until(d['proposal']['id'],
                               (datetime.date.today() - datetime.timedelta(days=1)).isoformat())
        probs = [p['code'] for p in models.validate_for_send(models.get_by_id(d['proposal']['id']))]
        ok('gate: expired blocks', probs == ['expired'], str(probs))
        models.set_valid_until(d['proposal']['id'],
                               (datetime.date.today() + datetime.timedelta(days=30)).isoformat())

        # ---- send: PDF filed + attached, materials note, admin copy ----------
        pid, tok = d['proposal']['id'], d['proposal']['public_token']
        r = c.post(f'/sm8/addon/send/{pid}', data={'s': S, 'to_email': 'suite@example.com',
                                                   'subject': 'Suite', 'message': 'Hi'})
        kinds = [k for k, _ in fake.sent]
        ok('send: 200, email + admin copy, PDF attached',
           r.status_code == 200 and kinds == ['attach', 'attach']
           and fake.sent[1][1]['to'] == config.ADMIN_COPY_EMAIL
           and fake.sent[1][1]['subject'].startswith('[Quote copy]'))
        ok('send: status sent + event filed',
           models.get_by_id(pid)['proposal']['status'] == 'sent'
           and 'PDF attached' in (models.latest_event(pid, 'sent')['detail'] or ''))

        # ---- customer view tracking + timeline -------------------------------
        n0 = len(models.list_events(pid, limit=100))
        c.get(f'/p/{tok}?preview=1')
        ok('preview view not tracked', len(models.list_events(pid, limit=100)) == n0)
        c.get(f'/p/{tok}')
        ok('real view tracked + status viewed',
           len(models.list_events(pid, limit=100)) == n0 + 1
           and models.get_by_id(pid)['proposal']['status'] == 'viewed')
        rp = c.get(f'/sm8/addon/preview/{pid}?s={S}')
        ok('activity timeline renders friendly entries',
           b'Viewed by the customer' in rp.data and b'class="tl"' in rp.data)

        # ---- decline + question ----------------------------------------------
        r = c.post(f'/p/{tok}/decline', data={'reason': 'too dear'}, follow_redirects=True)
        ok('decline: status + banner + office email',
           models.get_by_id(pid)['proposal']['status'] == 'declined'
           and b'You declined this quote' in r.data
           and any('declined' in kw.get('subject', '') for _, kw in fake.sent))
        r = c.post(f'/p/{tok}/question', data={'question': 'Inc flush?'}, follow_redirects=True)
        ok('question recorded + rendered', b'Inc flush?' in r.data)

        # ---- accept online: consent + comments/ref + billing parity ----------
        r = c.post(f'/p/{tok}/accept', data={'signature': 'Suite Person'})
        ok('accept without consent box -> 400', r.status_code == 400)
        fake.materials.clear()
        # a pre-existing FOREIGN billing line: must be flagged, never touched
        fake.add_job_material(JOB, {'name': 'Pre-existing diary line',
                                    'quantity': 1, 'price': 95.0})
        fake.materials.clear()
        r = c.post(f'/p/{tok}/accept', data={'signature': 'Suite Person', 'agree': 'on',
                                             'order_ref': 'PO-1', 'comments': 'ring first'})
        ver = models.get_by_id(pid)['version']
        ok('accept: locked + comments/ref stored',
           r.status_code == 200 and ver['is_locked']
           and ver['accept_order_ref'] == 'PO-1' and ver['accept_comments'] == 'ring first')
        if ver.get('pdf_path'):
            fpaths.append(ver['pdf_path'])
        ok('billing: tax uuid set on lines',
           fake.materials and all(f.get('tax_rate_uuid') == u20 for f in fake.materials))
        ok('billing: foreign line flagged for review, not touched',
           any('⚠ Review' in n and '95.00' in n for n in fake.notes)
           and fake.lines and any(m['name'] == 'Pre-existing diary line'
                                  and m['active'] == 1 for m in fake.lines.values()))
        n_lines_after_accept = len(fake.materials)
        r2 = c.post(f'/p/{tok}/accept', data={'signature': 'Suite Person', 'agree': 'on'})
        ok('double accept: no duplicate billing (route + atomic lock)',
           r2.status_code == 302 and len(fake.materials) == n_lines_after_accept)
        ok('atomic lock: second lock_accept refused',
           models.lock_accept(ver['id'], 'X', '1.1.1.1', 'X', 'online') is False)

        # ---- locked version is immutable --------------------------------------
        it0 = models.get_by_id(pid)['items'][0]
        models.update_item(it0['id'], {'unit_price': 9999})
        models.delete_item(it0['id'])
        after = models.get_by_id(pid)['items'][0]
        ok('locked: item edits refused', float(after['unit_price']) == 100.0)

        # ---- variation + re-accept supersedes v1 billing -------------------------
        v1_uuids = models.billing_uuid_history(pid)
        r = c.post(f'/sm8/addon/variation/{pid}', data={'s': S})
        d2 = models.get_by_id(pid)
        ok('variation: v2 draft at same number',
           r.status_code == 302 and d2['version']['version_no'] == 2
           and not d2['version']['is_locked'] and d2['proposal']['status'] == 'draft')
        r = c.post(f'/sm8/addon/accept-behalf/{pid}',
                   data={'s': S, 'customer_name': 'Suite Person', 'reference': 'V2'})
        v2 = models.get_by_id(pid)['version']
        if v2.get('pdf_path'):
            fpaths.append(v2['pdf_path'])
        ok('variation re-accept: v1 lines deactivated, note says Superseded',
           v2['is_locked'] and v1_uuids
           and all(fake.lines[u]['active'] == 0 for u in v1_uuids if u in fake.lines)
           and any('Superseded' in n for n in fake.notes))

        # ---- copy to new quote -------------------------------------------------
        r = c.post('/sm8/addon/proposal/copy', data={'s': S, 'proposal_id': str(pid)})
        new_pid = int(r.headers['Location'].split('/edit/')[1].split('?')[0])
        pids.append(new_pid)
        ok('copy to new quote', models.get_by_id(new_pid)['proposal']['status'] == 'draft')

        # ---- attachments --------------------------------------------------------
        item_id = models.get_by_id(new_pid)['items'][0]['id']
        r = c.post('/sm8/addon/item/file/add',
                   data={'s': S, 'item_id': str(item_id),
                         'file': (io.BytesIO(make_png()), 'pic.png', 'image/png')},
                   content_type='multipart/form-data')
        files = models.get_by_id(new_pid)['items'][0]['files']
        ok('attachment upload', r.status_code == 302 and len(files) == 1 and files[0]['is_image'])
        fpaths.append(files[0]['stored_path'])
        tok2 = models.get_by_id(new_pid)['proposal']['public_token']
        rf = c.get(f"/p/{tok2}/file/{files[0]['id']}/pic.png")
        ok('attachment serve (token scoped)', rf.status_code == 200
           and c.get(f"/p/WRONG/file/{files[0]['id']}/x").status_code == 404)

        # ---- subtotal insert ----------------------------------------------------
        r = c.post('/sm8/addon/item/add', data={'s': S, 'proposal_id': str(new_pid),
                                                'section': 'Works', 'item_type': 'subtotal',
                                                'heading': 'Subtotal'})
        sub_id = int(r.headers['Location'].split('#i')[1])
        subs = models.compute_running_subtotals(models.get_by_id(new_pid)['items'])
        ok('subtotal sums lines above', float(subs[sub_id]) == 100.0, str(subs))

        # ---- overall (whole-quote) discount: maths + billing reconcile ----------
        dd = scratch(title='LIVE-SUITE discount',
                     items=[{'item_type': 'price', 'heading': 'Boiler', 'section': 'M',
                             'qty': 1, 'unit_price': 1000, 'cost_price': 600, 'vat_rate': 20},
                            {'item_type': 'price', 'heading': 'Grant works', 'section': 'M',
                             'qty': 1, 'unit_price': 1000, 'cost_price': 600, 'vat_rate': 0}])
        dpid, dtok = dd['proposal']['id'], dd['proposal']['public_token']
        c.post('/sm8/addon/settings', data={'s': S, 'proposal_id': str(dpid),
                                            'overall_discount': '10'})
        dt = models.compute_totals(models.get_by_id(dpid)['items'],
                                   overall_discount_pct=models.odp(models.get_by_id(dpid)['proposal']))
        ok('discount: mixed-rate VAT exact (2000 -> 1980 with 10% off)',
           float(dt['discount_amount']) == 200.0 and float(dt['vat']) == 180.0
           and float(dt['total']) == 1980.0)
        rc = c.get(f'/p/{dtok}?preview=1')
        ok('discount: customer page shows discount row + ODP const',
           b'Discount <span class="discpct">10</span>%' in rc.data and b'const ODP=10' in rc.data)
        models.set_customer_email(dpid, 'd@example.com')
        models.set_valid_until(dpid, (datetime.date.today() + datetime.timedelta(days=30)).isoformat())
        fake.materials.clear()
        before_lines = dict(fake.lines)
        r = c.post(f'/p/{dtok}/accept', data={'signature': 'D Person', 'agree': 'on'})
        dver = models.get_by_id(dpid)['version']
        if dver.get('pdf_path'):
            fpaths.append(dver['pdf_path'])
        new_lines = [m for u, m in fake.lines.items() if u not in before_lines
                     and m['job_uuid'] == JOB]
        disc_lines = [m for m in new_lines if 'Quote discount' in m['name']]
        billed_total = sum(float(m['displayed_amount']) for m in new_lines)
        ok('discount: 2 negative billing lines (one per VAT rate), invoice nets to 1800 ex VAT',
           r.status_code == 200 and len(disc_lines) == 2
           and abs(billed_total - 1800.0) < 0.01, str([(m['name'], m['displayed_amount']) for m in new_lines]))

        # ---- section header image: upload, serve (scoped), render -----------------
        si = make_png(w=120, h=70)
        r = c.post('/sm8/addon/section/image',
                   data={'s': S, 'proposal_id': str(new_pid), 'section': 'Works',
                         'file': (io.BytesIO(si), 'hero.png', 'image/png')},
                   content_type='multipart/form-data')
        secs = {(s.get('heading') or ''): s for s in models.get_by_id(new_pid)['sections']}
        works = secs.get('Works')
        ok('section image: stored + path on the section',
           r.status_code == 302 and works and works.get('image_path')
           and os.path.exists(works['image_path']))
        if works and works.get('image_path'):
            fpaths.append(works['image_path'])
        ntok = models.get_by_id(new_pid)['proposal']['public_token']
        rsi = c.get(f"/p/{ntok}/section-image/{works['id']}")
        ok('section image: served (token scoped), wrong token 404s',
           rsi.status_code == 200 and rsi.data[:8] == b'\x89PNG\r\n\x1a\n'
           and c.get(f"/p/WRONG/section-image/{works['id']}").status_code == 404)
        rc = c.get(f'/p/{ntok}?preview=1')
        ok('section image: rendered on the customer page',
           f'/p/{ntok}/section-image/{works["id"]}'.encode() in rc.data
           and b'class="secimg"' in rc.data)
        old_path = works['image_path']
        c.post('/sm8/addon/section/image/clear',
               data={'s': S, 'proposal_id': str(new_pid), 'section': 'Works'})
        cleared = {(s.get('heading') or ''): s for s in models.get_by_id(new_pid)['sections']}
        ok('section image: clear removes path + file',
           not cleared['Works'].get('image_path') and not os.path.exists(old_path))

        # ---- email-open pixel ------------------------------------------------------
        tokv = models.get_by_id(pid)['proposal']['public_token']
        rg = c.get(f'/p/{tokv}/open.gif')
        ok('email-open pixel: gif served + event + timeline entry',
           rg.status_code == 200 and rg.data[:6] == b'GIF89a'
           and models.latest_event(pid, 'email_opened') is not None
           and b'Opened the email' in c.get(f'/sm8/addon/preview/{pid}?s={S}').data)

        # ---- merge tags -----------------------------------------------------------
        out = models.resolve_merge_tags('For <Name> at <install-address>',
                                        models.merge_ctx({'customer': 'A B', 'address': 'X st',
                                                          'number': '1', 'description': '',
                                                          'email': ''}))
        ok('merge tags resolve', out == 'For A B at X st')

        # ---- saved quote templates -----------------------------------------------
        r = c.post('/sm8/addon/template/save', data={'s': S, 'proposal_id': str(new_pid),
                                                     'name': 'LIVE-SUITE tpl'})
        tid = next(t['id'] for t in models.list_org_templates() if t['name'] == 'LIVE-SUITE tpl')
        tpl_ids.append(tid)
        # per-template schedule pick: quotes from this template start with it
        sid_pick = models.create_schedule_template('LIVE-SUITE picksched')
        sched_ids.append(sid_pick)
        c.post('/sm8/addon/org/templates/schedule',
               data={'s': S, 'template_id': str(tid),
                     'schedule_template_id': str(sid_pick)})
        r = c.post('/sm8/addon/new', data={'s': S, 'template': f'db:{tid}'})
        from_tpl = int(r.headers['Location'].split('/edit/')[1].split('?')[0])
        pids.append(from_tpl)
        picked = models.get_payment_stages(models.get_by_id(from_tpl)['version']['id'])
        ok('per-template schedule pick applied',
           [s['name'] for s in picked] == ['Initial Deposit', 'Final Balance'])
        ftpl_files = [f for it in models.get_by_id(from_tpl)['items'] for f in it.get('files', [])]
        fpaths += [f['stored_path'] for f in ftpl_files]
        ok('save-as-template + create-from round trip',
           len(models.org_template_items(tid)) >= 2
           and models.get_by_id(from_tpl) is not None)

        # ---- schedule templates + org default --------------------------------------
        sid = models.create_schedule_template('LIVE-SUITE sched')
        sched_ids.append(sid)
        tplx = models.get_schedule_template(sid)
        ok('schedule template seeded 25%+remainder, no warning',
           [s['calc_type'] for s in tplx['stages']] == ['pct_total', 'remainder']
           and not tplx['warning'])
        models.set_default_schedule_template(sid)
        ok('exactly one default + undeletable',
           models.default_schedule_template()['id'] == sid
           and models.delete_schedule_template(sid) is False)
        models.set_default_schedule_template(0)   # revert to company policy
        ok('revert to policy', models.default_schedule_template() is None)

        # ---- expiry setting (must go through the real create flow) -------------------
        c.post('/sm8/addon/org/settings/expiry', data={'s': S, 'days': '45'})
        r = c.post('/sm8/addon/new', data={'s': S, 'template': 'blank'})
        exp_pid = int(r.headers['Location'].split('/edit/')[1].split('?')[0])
        pids.append(exp_pid)
        ok('expiry setting applied to new quotes',
           models.get_by_id(exp_pid)['proposal']['valid_until']
           == datetime.date.today() + datetime.timedelta(days=45))
        d3 = scratch(title='LIVE-SUITE pdfprobe')

        # ---- schedule maths: basis labels + remainder reconciles ---------------------
        sched = models.compute_schedule(480, [
            {'name': 'Dep', 'calc_type': 'pct_total', 'value': 25},
            {'name': 'Bal', 'calc_type': 'remainder', 'value': 0}])
        ok('schedule reconciles + basis labels',
           float(sched['rows'][0]['amount']) == 120.0
           and float(sched['rows'][1]['amount']) == 360.0
           and sched['rows'][0]['basis'] == '25% of the total')

        # ---- PDF rules ----------------------------------------------------------------
        data3 = models.get_by_id(d3['proposal']['id'])
        totals3 = models.compute_totals(data3['items'])
        probe = []
        _orig = pdfgen.HTML
        class PH(_orig):
            def __init__(self, string=None, **kw):
                probe.append(string)
                super().__init__(string=string, **kw)
        pdfgen.HTML = PH
        pdfgen.render_pdf(data3, totals3, totals3['chosen_ids'], None,
                          models.schedule_for(data3['version']['id'], totals3['total']))
        pdfgen.HTML = _orig
        ok('PDF: plain VAT label, no options boilerplate on plain quotes',
           '>VAT<' in probe[0] and 'optional items / choices' not in probe[0])

        # ===== Pack builder: data-driven packs, min-qty, swap, persistence =====
        import packs as packlib
        ppd = models.create_proposal(
            sm8_job_uuid=JOB, sm8_job_number='PACKT', customer_name='Pack Test',
            customer_email='pack@example.com', title='Pack test', items=[],
            number=None, valid_until=datetime.date.today() + datetime.timedelta(days=30))
        ppid = ppd['proposal']['id']; pids.append(ppid)
        ap_id = packlib.db_pack_by_key('arotherm-7kw')
        pw_id = packlib.db_pack_by_key('hp-primary-pipework')

        res = packlib.resolve_pack(ap_id, quantity=1, vat_rate=0, mode='bundle')
        ok('pack engine: appliance bundle + nested min-materials line',
           len(res) == 2 and res[0]['section'] == 'Appliances'
           and any(l['section'] == 'Materials' for l in res))

        pw = packlib.resolve_pack(pw_id, quantity=1, vat_rate=0)[0]
        pipe = next(cc for cc in pw['components'] if 'copper' in cc['heading'].lower())
        ok('pack engine: per-metre min floor + 3m stock round-up',
           '3m (min)' in pw['heading'] and float(pipe['qty']) == 6.0)

        c.post('/sm8/addon/pack/add',
               data={'proposal_id': ppid, 'pack_id': ap_id, 'quantity': 1,
                     'mode': 'bundle', 'vat_rate': 0, 's': S})
        d2 = models.get_by_id(ppid)
        appline = next((it for it in d2['items'] if it['section'] == 'Appliances'), None)
        swappable = [comp for it in d2['items'] for comp in (it.get('components') or [])
                     if comp.get('swap_group')]
        ok('pack add: appliance + materials lines persisted via builder route',
           appline is not None and any(it['section'] == 'Materials' for it in d2['items']))
        ok('pack add: component carries catalogue link + swap group',
           bool(swappable) and swappable[0].get('catalog_item_id'))

        comp = next(cm for cm in appline['components'] if cm.get('swap_group') == 'ashp')
        five_pack = packlib.get_db_pack(packlib.db_pack_by_key('arotherm-5kw'))
        five_item = five_pack['members'][0]['catalog_item_id']
        before = float(appline['unit_price'])
        okswap = models.swap_component(appline['id'], comp['id'], five_item)
        appline3 = next(it for it in models.get_by_id(ppid)['items'] if it['id'] == appline['id'])
        ok('pack swap: component replaced + bundle re-priced from components',
           okswap and float(appline3['unit_price']) != before
           and any('5kW' in (cc['heading'] or '') for cc in appline3['components']))

        np = packlib.create_pack('ZZ scratch pack', 'Materials', 'each')
        packlib.add_pack_member(np, {'catalog_item_id': five_item, 'qty': 2})
        crud_ok = len(packlib.get_db_pack(np)['members']) == 1
        packlib.delete_pack(np)
        ok('pack CRUD: create + add member + delete',
           crud_ok and packlib.get_db_pack(np) is None)

        # ===== Supplier materials email (price request / order) =====
        import suppliers as supplierlib
        sup_id = supplierlib.create_supplier('Test Merchant', 'merchant@example.com')
        before_n = len(fake.sent)
        rsup = c.post('/sm8/addon/supplier/send/%d' % ppid,
                      data={'template': 'price', 'supplier_id': sup_id,
                            'message': 'please price', 's': S})
        new_sends = fake.sent[before_n:]
        ok('supplier email: sent to the merchant with a parts table, job-linked',
           rsup.status_code == 200
           and any(e[1].get('to') == 'merchant@example.com'
                   and '<table' in (e[1].get('html_body') or '')
                   and e[1].get('related_job_uuid') == JOB for e in new_sends))
        ok('supplier email: recorded on the quote timeline',
           any(e['kind'] == 'supplier_emailed' for e in models.list_events(ppid)))
        # refuses a supplier with no email
        nomail = supplierlib.create_supplier('No Email Co', None)
        rbad = c.post('/sm8/addon/supplier/send/%d' % ppid,
                      data={'template': 'price', 'supplier_id': nomail, 's': S})
        ok('supplier email: refuses a supplier with no email', rbad.status_code == 400)
        supplierlib.delete_supplier(sup_id); supplierlib.delete_supplier(nomail)


    finally:
        # ---- cleanup: restore settings, remove every scratch row + file -------------
        if expiry_before is None:
            with db.get_conn() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM org_setting WHERE key='default_expiry_days'")
        else:
            models.set_org_setting('default_expiry_days', expiry_before)
        models.set_default_schedule_template(default_before['id'] if default_before else 0)
        with db.get_conn() as conn, conn.cursor() as cur:
            if pids:
                cur.execute("DELETE FROM proposal WHERE id = ANY(%s)", (pids,))
            if tpl_ids:
                cur.execute("DELETE FROM org_proposal_template WHERE id = ANY(%s)", (tpl_ids,))
            if sched_ids:
                cur.execute("DELETE FROM schedule_template WHERE id = ANY(%s)", (sched_ids,))
        for p in set(fpaths):
            if p and os.path.exists(p):
                os.remove(p)
        print(f'cleanup: {len(pids)} proposals, {len(tpl_ids)} quote templates, '
              f'{len(sched_ids)} schedule templates, {len(set(fpaths))} files removed; '
              f'settings restored')

    print(f'\n{len(PASS)}/{len(PASS) + len(FAIL)} passed'
          + (f' — FAILURES: {FAIL}' if FAIL else ''))
    return 1 if FAIL else 0


if __name__ == '__main__':
    sys.exit(main())
