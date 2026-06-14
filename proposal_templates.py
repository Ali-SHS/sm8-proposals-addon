"""Reusable whole-proposal templates (DESIGN §7).

A template is a named starting point: a default title, a set of sections/items,
and a default payment schedule. Creating a proposal from a template gives you
90% of the document; you then refine prices/quantities for the specific job.

Templates are universal — the Heat-Pump one is just the first worked example
(grant-aware, Spruce-style 4-stage schedule). Add more by appending to TEMPLATES.
"""

import packs

# Current Boiler Upgrade Scheme grant (info-only stage, paid to us by OFGEM).
BUS_GRANT = 7500

TEMPLATES = {
    # ---- Quotient's "Empty Quote": one blank line to start from -----------
    'blank': {
        'label': 'Empty quote',
        'title': None,  # use the job description
        'items': [
            {'item_type': 'price', 'heading': '', 'qty': 1, 'unit_price': 0,
             'cost_price': 0, 'vat_rate': 20, 'category': 'Sales'},
        ],
        'stages': None,
    },

    # ---- Universal repair / small works (the day-one default) -------------
    'repair': {
        'label': 'Repair',
        'title': None,  # use the job description
        'items': [
            {'item_type': 'text', 'heading': 'Scope of works',
             'description': 'Works as discussed during our visit, detailed below.'},
            {'item_type': 'price', 'heading': 'Labour — first visit',
             'description': 'Initial visit to carry out the works described.',
             'qty': 1, 'unit_price': 100, 'cost_price': 45, 'vat_rate': 20,
             'is_optional': False},
            {'item_type': 'price', 'heading': 'Supply & fit replacement part',
             'description': 'Optional — supply and fit of the replacement component.',
             'qty': 1, 'unit_price': 200, 'cost_price': 130, 'vat_rate': 20,
             'is_optional': True, 'default_selected': True},
        ],
        # Stages omitted -> the app applies the company-policy default
        # (50/50 deposit+balance over £1,000, else full payment on completion).
        'stages': None,
    },

    # ---- Heat-pump install with BUS grant (Spruce-style schedule) ---------
    'heat-pump': {
        'label': 'Heat-pump install (BUS grant)',
        'title': 'Air Source Heat Pump Installation',
        # org-editable schedule template (Settings → Payment schedules) takes
        # precedence; the literal 'stages' below stay as seed + fallback
        'schedule_template': 'Heat pump — BUS grant staged',
        'items': [
            {'item_type': 'text', 'heading': 'Scope of works',
             'description': 'Design, supply and installation of an air source heat '
                            'pump system to MCS standards, including all materials, '
                            'commissioning and handover. Final design figures confirmed '
                            'on the heat-loss survey.'},
            # Appliance (combined bundle) + its always-required minimum materials
            packs.as_bundle('arotherm-7kw', vat_rate=0),
            *packs.as_lines('hp-min-materials', vat_rate=0),
            # Per-metre primary pipework: 6 linear m -> 12 m of pipe + fittings
            packs.as_bundle('hp-primary-pipework', quantity=6, vat_rate=0),
            {'item_type': 'price', 'heading': 'Installation labour', 'section': 'Labour',
             'description': 'Full installation, commissioning and handover by our '
                            'MCS-certified engineers.',
             'qty': 1, 'unit_price': 4580, 'cost_price': 2600, 'vat_rate': 0,
             'is_optional': False},
            {'item_type': 'price', 'heading': 'MCS & BUS grant administration', 'section': 'Labour',
             'description': 'MCS certification, BUS grant application and all '
                            'compliance paperwork handled on your behalf.',
             'qty': 1, 'unit_price': 820, 'cost_price': 250, 'vat_rate': 0,
             'is_optional': False},
        ],
        'stages': [
            {'name': 'Initial Deposit', 'calc_type': 'pct_total', 'value': 25,
             'description': 'Due upon acceptance of proposal. Covers admin, insurance '
                            'and MCS fees as well as initial procurement of materials.'},
            {'name': 'Advanced Payment', 'calc_type': 'pct_total', 'value': 25,
             'description': '25% due to be paid no later than 7 days prior to start date.'},
            {'name': 'Final Balance', 'calc_type': 'remainder', 'value': 0,
             'description': 'Payable on completion, or refundable to you if you elect '
                            'to claim the BUS grant directly.'},
            {'name': 'BUS Grant', 'calc_type': 'fixed', 'value': BUS_GRANT,
             'is_grant': True,
             'description': 'This will be paid directly to us from OFGEM and is for '
                            'information only.'},
        ],
    },
}


def get(name):
    return TEMPLATES.get(name)


def names():
    return list(TEMPLATES.keys())
