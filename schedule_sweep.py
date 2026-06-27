#!/usr/bin/env python3
"""Daily scheduled-payment sweep for the SHS Proposals add-on.

Finds payment stages on accepted quotes that have fallen due (based on the
ServiceM8 diary dates) and, when the global master switch is ON and the stage is
set to auto, emails the customer a card pay link. Safe no-op when automation is
off, when Stripe isn't configured, or when nothing is due. Intended for a systemd
timer; `--dry-run` reports what WOULD happen without sending.
"""
import sys
from datetime import datetime, timezone

import schedule_pay


def main():
    dry = '--dry-run' in sys.argv
    rep = schedule_pay.run_sweep(apply=not dry)
    ts = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    print(f'{ts} sweep: due={rep["due"]} sent={len(rep["sent"])} '
          f'held={len(rep["held"])} automation={rep["automation_enabled"]} '
          f'applied={rep["applied"]}{" (dry-run)" if dry else ""}')
    for s in rep['sent']:
        print(f'  SENT  stage={s["stage_id"]} prop={s["proposal_id"]} '
              f'{s["stage_name"]} £{float(s["amount"]):.2f} :: {s["result"]}')
    for h in rep['held']:
        print(f'  HELD  stage={h["stage_id"]} prop={h["proposal_id"]} '
              f'{h["stage_name"]} £{float(h["amount"]):.2f} :: {h["result"]}')
    return 0


if __name__ == '__main__':
    sys.exit(main())
