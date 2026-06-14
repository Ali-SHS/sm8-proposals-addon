"""Unit tests for schedule_pay pure logic (no network / no DB)."""
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import schedule_pay as sp  # noqa: E402


# ---- stage_due_date --------------------------------------------------------
DATES = {'start': date(2026, 7, 10), 'final': date(2026, 7, 18),
         'completed': date(2026, 7, 20), 'accepted': date(2026, 6, 1)}


def test_days_before_start():
    assert sp.stage_due_date('days_before_start', 7, DATES) == date(2026, 7, 3)


def test_before_final_day():
    assert sp.stage_due_date('before_final_day', 2, DATES) == date(2026, 7, 16)


def test_on_completion():
    assert sp.stage_due_date('on_completion', 0, DATES) == date(2026, 7, 20)


def test_on_acceptance():
    assert sp.stage_due_date('on_acceptance', 0, DATES) == date(2026, 6, 1)


def test_manual_has_no_due_date():
    assert sp.stage_due_date('manual', 0, DATES) is None


def test_offset_zero_is_the_day_itself():
    assert sp.stage_due_date('days_before_start', 0, DATES) == date(2026, 7, 10)


def test_unknown_dates_return_none():
    empty = {'start': None, 'final': None, 'completed': None}
    assert sp.stage_due_date('days_before_start', 7, empty) is None
    assert sp.stage_due_date('before_final_day', 2, empty) is None
    assert sp.stage_due_date('on_completion', 0, empty) is None


def test_offset_none_treated_as_zero():
    assert sp.stage_due_date('days_before_start', None, DATES) == date(2026, 7, 10)


# ---- _parse_date -----------------------------------------------------------
def test_parse_date_formats():
    assert sp._parse_date('2026-07-10 09:00:00') == date(2026, 7, 10)
    assert sp._parse_date('2026-07-10') == date(2026, 7, 10)
    assert sp._parse_date('') is None
    assert sp._parse_date(None) is None
    assert sp._parse_date('0000-00-00') is None


# ---- trigger config sanity -------------------------------------------------
def test_sweep_triggers_exclude_acceptance_and_manual():
    assert 'on_acceptance' not in sp.SWEEP_TRIGGERS
    assert 'manual' not in sp.SWEEP_TRIGGERS
    assert sp.SWEEP_TRIGGERS == {'days_before_start', 'before_final_day', 'on_completion'}
    # every sweep trigger is a known trigger
    assert sp.SWEEP_TRIGGERS <= sp.TRIGGER_KEYS


def test_truthy():
    assert sp._truthy('1') and sp._truthy('on') and sp._truthy('TRUE')
    assert not sp._truthy('0') and not sp._truthy('') and not sp._truthy('off')
