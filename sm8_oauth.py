"""ServiceM8 add-on activation (OAuth).

ServiceM8 requires a self-hosted ("Web Service") add-on to have an Activation URL
that begins an OAuth flow — it won't let you leave it blank (the blank/serverless
option only applies to ServiceM8-hosted functions, which we are not). We don't
actually use the resulting token for data: job/customer reads and the accept
write-back all go through the existing SHS private-app API key. But ServiceM8 needs
the OAuth handshake to complete for the add-on to activate on the account, so we run
the minimal Authorization-Code flow:

  Activation URL  ->  /sm8/activate     -> 302 to ServiceM8's authorize page
  ServiceM8       ->  /sm8/oauth/callback?code=...  -> swap code for a token

The redirect URI is derived from the incoming request host so it always matches the
domain the staff member actually arrived on (avoids a stale BASE_URL mismatch).
"""
import json
import urllib.parse
import urllib.request
from pathlib import Path

import config

AUTHORIZE_URL = 'https://go.servicem8.com/oauth/authorize'
TOKEN_URL = 'https://go.servicem8.com/oauth/access_token'


def redirect_uri(req):
    """The OAuth callback URL on this server, on whatever host the user came in on."""
    host = req.headers.get('X-Forwarded-Host') or req.host
    return f'https://{host}/sm8/oauth/callback'


def authorize_url(redirect):
    q = urllib.parse.urlencode({
        'response_type': 'code',
        'client_id': config.SM8_APP_ID,
        'scope': config.OAUTH_SCOPE,
        'redirect_uri': redirect,
    })
    return f'{AUTHORIZE_URL}?{q}'


def exchange_code(code, redirect):
    """Swap the authorization code for an access token. Returns the token dict.
    Raises on transport failure; returns whatever ServiceM8 sends otherwise."""
    data = urllib.parse.urlencode({
        'grant_type': 'authorization_code',
        'code': code,
        'client_id': config.SM8_APP_ID,
        'client_secret': config.SM8_APP_SECRET,
        'redirect_uri': redirect,
    }).encode()
    req = urllib.request.Request(
        TOKEN_URL, data=data, method='POST',
        headers={'Content-Type': 'application/x-www-form-urlencoded'})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode())


def save_token(tok):
    """Persist the token best-effort. Not required for data access (that uses the
    private app key) — but it confirms activation and is there if we ever want it."""
    try:
        p = Path(config.OAUTH_TOKEN_FILE)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(tok))
        p.chmod(0o600)
    except Exception:
        pass
