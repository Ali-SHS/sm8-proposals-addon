"""Config for the Proposals add-on — loads DB creds + app settings.

All company-identifying values are env-driven with neutral placeholder
defaults, so this file is safe to share. Set the PROPOSALS_* env vars
(in an env file pointed at by ENV_FILE, or in the process environment)
to brand it for your own company.
"""
import os
from pathlib import Path

# Optional env file. Lines of KEY=value; comments (#) and blanks ignored.
# Override the path with PROPOSALS_ENV_FILE. Existing env vars always win.
ENV_FILE = os.environ.get('PROPOSALS_ENV_FILE', '/etc/proposals.env')


def _load_env():
    p = Path(ENV_FILE)
    if not p.exists():
        return
    for line in p.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith('#') or '=' not in line:
            continue
        k, v = line.split('=', 1)
        os.environ.setdefault(k.strip(), v.strip())


_load_env()

# Public base URL the customer sees (real domain once DNS is set).
BASE_URL = os.environ.get('PROPOSALS_BASE_URL',
                          'https://proposals.example.com')

# Where accepted PDFs are stored on disk (also backed up off-server).
PDF_DIR = os.environ.get('PROPOSALS_PDF_DIR', '/var/lib/proposals/pdf')

# Per-line attachments (images/PDFs/any file) uploaded from the builder.
FILES_DIR = os.environ.get('PROPOSALS_FILES_DIR', '/var/lib/proposals/files')
MAX_UPLOAD_MB = int(os.environ.get('PROPOSALS_MAX_UPLOAD_MB', '25'))

# Every sent quote is copied here so the admin mailbox has the customer
# email (SM8's cc is unreliable — we send a second explicit email). Empty
# by default (disabled); set the env var to enable.
ADMIN_COPY_EMAIL = os.environ.get('PROPOSALS_ADMIN_COPY', '')

# ServiceM8 helper library location. Defaults to this file's directory so the
# bundled sm8_api.py is importable out of the box; override to point at your
# own copy if you keep it elsewhere.
SM8_LIB = os.environ.get('PROPOSALS_SM8_LIB',
                         os.path.dirname(os.path.abspath(__file__)))

# ServiceM8 add-on (set after registering the add-on in ServiceM8).
# The signed-request secret ServiceM8 issues for the add-on; until it's set
# (or ADDON_DEV=1) the add-on endpoint runs in a local test mode.
ADDON_SECRET = os.environ.get('PROPOSALS_ADDON_SECRET', '')
ADDON_DEV = os.environ.get('PROPOSALS_ADDON_DEV', '') == '1'

# ServiceM8 add-on OAuth (activation flow). App Id is public; App Secret is NOT —
# keep it in your env file, never in the repo. Scope mirrors the manifest.
SM8_APP_ID = os.environ.get('PROPOSALS_SM8_APP_ID', '')
SM8_APP_SECRET = os.environ.get('PROPOSALS_SM8_APP_SECRET', '')
OAUTH_SCOPE = os.environ.get('PROPOSALS_OAUTH_SCOPE', 'read_jobs read_customers')
OAUTH_TOKEN_FILE = os.environ.get('PROPOSALS_OAUTH_TOKEN_FILE',
                                  '/var/lib/proposals/sm8_oauth.json')

# Company default margin %, used to derive a sell price for catalog items
# that carry cost only (price = cost / (1 - margin/100)). Tune to taste.
DEFAULT_MARGIN_PCT = float(os.environ.get('PROPOSALS_DEFAULT_MARGIN', '40'))

# Company identity shown on quotes/PDFs/emails. All env-driven with neutral
# placeholder defaults. PROPOSALS_COMPANY_ADDRESS_LINES is comma-separated.
COMPANY = {
    'name': os.environ.get('PROPOSALS_COMPANY_NAME', 'Your Company Ltd'),
    'legal_name': os.environ.get('PROPOSALS_COMPANY_LEGAL_NAME',
                                 'Your Company Ltd'),
    'web': os.environ.get('PROPOSALS_COMPANY_WEB', 'example.com'),
    'phone': os.environ.get('PROPOSALS_COMPANY_PHONE', '+44 0000 000000'),
    'from_email': os.environ.get('PROPOSALS_COMPANY_FROM_EMAIL',
                                 'accounts@example.com'),
    'address_lines': [
        s.strip() for s in os.environ.get(
            'PROPOSALS_COMPANY_ADDRESS_LINES',
            '1 Example Street,Townsville,County,AB1 2CD',
        ).split(',') if s.strip()
    ],
    'company_number': os.environ.get('PROPOSALS_COMPANY_NUMBER', '00000000'),
    'vat_number': os.environ.get('PROPOSALS_COMPANY_VAT_NUMBER', 'GB000000000'),
    'sort_code': os.environ.get('PROPOSALS_COMPANY_SORT_CODE', '00-00-00'),
    'account_number': os.environ.get('PROPOSALS_COMPANY_ACCOUNT_NUMBER', '00000000'),
}

# Optional key gating the lightweight mobile dashboard (mobile_dash.py). Empty = disabled.
DASH_KEY = os.environ.get('PROPOSALS_DASH_KEY', '')

DB = {
    'host': os.environ.get('PGHOST', '127.0.0.1'),
    'port': os.environ.get('PGPORT', '5432'),
    'dbname': os.environ.get('PGDATABASE', 'proposals'),
    'user': os.environ.get('PGUSER', 'proposals'),
    'password': os.environ.get('PGPASSWORD', ''),
}
