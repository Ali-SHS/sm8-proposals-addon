"""Supplier materials list: bundles expanded to parts, aggregated, labour excluded."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import materials  # noqa: E402
import packs  # noqa: E402


def test_build_expands_bundles_and_excludes_labour():
    items = [
        {'item_type': 'text', 'heading': 'Scope'},
        packs.as_bundle('arotherm-7kw'),                       # bundle -> 4 parts
        *packs.as_lines('hp-min-materials'),                   # 4 material lines
        {'item_type': 'price', 'heading': 'Installation labour',
         'section': 'Labour', 'qty': 1, 'is_optional': False},  # excluded
    ]
    rows = materials.build(items)
    descs = [r['description'] for r in rows]
    assert 'Vaillant aroTHERM plus 7kW' in descs               # from the bundle
    assert 'Magnetic system filter' in descs                   # from material lines
    assert 'Installation labour' not in descs                  # labour excluded
    assert 'Scope' not in descs                                # text excluded
    # part numbers carried through
    hp = next(r for r in rows if r['description'] == 'Vaillant aroTHERM plus 7kW')
    assert hp['part_number'] == '0010047895'


def test_build_aggregates_duplicates():
    items = packs.as_lines('hp-primary-pipework', quantity=3) + \
        packs.as_lines('hp-primary-pipework', quantity=3)
    rows = materials.build(items)
    pipe = next(r for r in rows if r['description'] == '22mm copper pipe')
    assert float(pipe['qty']) == 12.0          # 6 m + 6 m, each rounded to 6 m of pipe


def test_to_csv_has_header_and_rows():
    csv_text = materials.to_csv(materials.build(packs.as_lines('hp-min-materials')))
    lines = csv_text.strip().splitlines()
    assert lines[0] == 'Part Number,Description,Quantity'
    assert len(lines) == 1 + 4
