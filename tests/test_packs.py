"""Material packs: appliance bundles, per-metre scaling, default materials."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import packs  # noqa: E402


def test_appliance_bundle_combines_component_prices():
    b = packs.as_bundle('arotherm-7kw')
    assert b['item_type'] == 'price'
    assert b['section'] == 'Appliances'
    assert float(b['unit_price']) == 5950          # 5400 + 80 + 150 + 320
    assert len(b['components']) == 4               # rendered as a bulleted breakdown


def test_per_metre_pack_scales_with_pipe_doubling():
    b = packs.as_bundle('hp-primary-pipework', quantity=6)
    assert '6m' in b['heading']
    comps = {c['heading']: float(c['qty']) for c in b['components']}
    assert comps['22mm copper pipe'] == 12.0       # 2 m per linear m -> flow + return
    assert comps['Pipe clip'] == 18.0              # 3 per linear m x 6
    assert round(float(b['unit_price']), 2) == 177.12   # £29.52/m x 6


def test_vat_override():
    assert float(packs.as_bundle('arotherm-7kw', vat_rate=0)['vat_rate']) == 0
    assert all(float(l['vat_rate']) == 0
               for l in packs.as_lines('hp-min-materials', vat_rate=0))


def test_as_lines_expands_to_priced_lines_under_section():
    lines = packs.as_lines('hp-min-materials')
    assert len(lines) == 4
    assert all(line['item_type'] == 'price' for line in lines)
    assert all(line['section'] == 'Materials' for line in lines)


def test_appliance_pulls_in_default_minimum_materials():
    items = packs.appliance_with_materials('arotherm-7kw')   # bundle + 4 material lines
    assert items[0]['section'] == 'Appliances'
    assert len(items) == 1 + 4
    assert sum(1 for it in items if it['section'] == 'Materials') == 4


def test_per_metre_rounds_up_to_stock_lengths():
    # copper pipe only comes in 3 m lengths: 5 linear m -> 10 m -> ordered as 12 m
    b5 = packs.as_bundle('hp-primary-pipework', quantity=5)
    pipe5 = next(c for c in b5['components'] if c['heading'] == '22mm copper pipe')
    assert float(pipe5['qty']) == 12.0
    b7 = packs.as_bundle('hp-primary-pipework', quantity=7)
    pipe7 = next(c for c in b7['components'] if c['heading'] == '22mm copper pipe')
    assert float(pipe7['qty']) == 15.0          # 14 m -> 5 x 3 m
    # non-stock fittings still scale exactly
    bend7 = next(c for c in b7['components'] if c['heading'] == '22mm bend')
    assert float(bend7['qty']) == 3.5
