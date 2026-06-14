#!/usr/bin/env python3
"""
Minimal ServiceM8 REST + Messaging API client for the Proposals add-on.

This is a self-contained, generic port of the methods the Proposals app
needs. It uses two ServiceM8 auth mechanisms:

1. Private Application API Key (X-API-Key header) for all REST endpoints
   (jobs, companies, materials, notes, email templates, etc). This is the
   simplest auth: create a Private Application in ServiceM8, copy its API
   key, and set SERVICEM8_API_KEY (see API key loading below).

2. OAuth Bearer for the Messaging API (sending email). ServiceM8 documents
   the Messaging API as "Public Applications Only" — a Private Application
   API Key cannot call it by design. To send email you must register a
   SEPARATE OAuth (Public) Application in ServiceM8, complete its consent
   flow once to obtain a token, and configure the OAuth env vars/files
   described in the email methods below. Until you do, the REST methods work
   but send_email()/send_email_with_attachment() will raise a clear error.

Usage:
    from sm8_api import SM8API
    api = SM8API()
    job = api.get_job(job_uuid)
    api.add_job_note(job_uuid, 'Quote accepted')

API key loading order:
    1. SERVICEM8_API_KEY environment variable, else
    2. a file at SERVICEM8_ENV_FILE (default './.env.servicem8') containing
       a line  SERVICEM8_API_KEY=...
"""
import json
import os
import time
import ssl
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime
from pathlib import Path

# SSL context — prefer certifi's CA bundle, fall back to the system bundle.
try:
    import certifi as _certifi
    _SSL_CTX = ssl.create_default_context(cafile=_certifi.where())
except ImportError:
    try:
        _SSL_CTX = ssl.create_default_context(
            cafile="/etc/ssl/certs/ca-certificates.crt")
    except Exception:
        _SSL_CTX = ssl.create_default_context()

# --- Constants ---
BASE_URL = 'https://api.servicem8.com/api_1.0'

# Messaging API lives at the API root — NO /api_1.0/ prefix, NO .json suffix.
# It is a separate URL space from the REST API and is OAuth-Bearer only.
MESSAGING_BASE_URL = 'https://api.servicem8.com'
OAUTH_REFRESH_URL = 'https://go.servicem8.com/oauth/access_token'
OAUTH_SAFETY_WINDOW_SECS = 300


def _load_api_key() -> str:
    """Load the ServiceM8 REST API key.

    Order: SERVICEM8_API_KEY env var wins; otherwise read it from the file at
    SERVICEM8_ENV_FILE (default ./.env.servicem8) as a SERVICEM8_API_KEY= line.
    """
    key = os.environ.get('SERVICEM8_API_KEY')
    if key:
        return key.strip()
    env_file = Path(os.environ.get('SERVICEM8_ENV_FILE', './.env.servicem8'))
    if env_file.exists():
        for line in env_file.read_text().splitlines():
            if line.startswith('SERVICEM8_API_KEY='):
                return line.split('=', 1)[1].strip().strip('"').strip("'")
    raise RuntimeError(
        "SERVICEM8_API_KEY not set. Export it, or add it to the file at "
        f"{env_file} as 'SERVICEM8_API_KEY=...'."
    )


class SM8API:
    """ServiceM8 REST API client using Private App API Key auth."""

    def __init__(self, api_key: str = None):
        # Install an SSL-aware opener (needed inside containers without a
        # default CA bundle on the global opener).
        _https_handler = urllib.request.HTTPSHandler(context=_SSL_CTX)
        urllib.request.install_opener(
            urllib.request.build_opener(_https_handler))
        # Exposed as an attribute — callers (e.g. PDF upload) read api._api_key.
        self._api_key = api_key or _load_api_key()

    # =========================================================
    # Auth / Headers
    # =========================================================

    def _headers(self, extra: dict = None) -> dict:
        h = {
            'X-API-Key': self._api_key,
            'Accept': 'application/json',
            'Content-Type': 'application/json',
        }
        if extra:
            h.update(extra)
        return h

    # =========================================================
    # Core HTTP Helpers
    # =========================================================

    # Transient failures worth retrying. GETs are idempotent, so we retry them
    # on any of these statuses plus connection/timeout errors. POSTs are NOT
    # idempotent on ServiceM8 (no idempotency-key support), so a 5xx or timeout
    # on a POST might mean the write actually landed — retrying could duplicate
    # a record. We therefore only retry POSTs on 429 (rate-limited = the server
    # rejected it before processing, so a retry is safe).
    _RETRY_GET_CODES = {429, 500, 502, 503, 504}
    _RETRY_POST_CODES = {429}
    _RETRY_MAX = 3
    _RETRY_BACKOFF = 1.5  # seconds, multiplied by attempt number

    def _open(self, req, timeout: int, retry_codes: set, retry_network: bool):
        """urlopen with bounded retry + linear backoff.

        retry_codes:   HTTP status codes to retry on.
        retry_network: also retry connection/timeout errors. Safe only for
                       idempotent GETs — never set True for a POST.
        """
        last = None
        for attempt in range(self._RETRY_MAX):
            try:
                return urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                last = e
                if e.code in retry_codes and attempt < self._RETRY_MAX - 1:
                    time.sleep(self._RETRY_BACKOFF * (attempt + 1))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, ssl.SSLError, OSError) as e:
                last = e
                if retry_network and attempt < self._RETRY_MAX - 1:
                    time.sleep(self._RETRY_BACKOFF * (attempt + 1))
                    continue
                raise
        if last:
            raise last

    def _get(self, endpoint: str, params: dict = None):
        """GET /api_1.0/{endpoint}. endpoint may already include a query string."""
        url = f'{BASE_URL}/{endpoint}'
        if params:
            sep = '&' if '?' in url else '?'
            url += sep + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self._headers())
        resp = self._open(req, 30, self._RETRY_GET_CODES, retry_network=True)
        return json.loads(resp.read())

    def _get_with_headers(self, endpoint: str, params: dict = None):
        """GET that returns (body, response_headers) — for cursor pagination."""
        url = f'{BASE_URL}/{endpoint}'
        if params:
            sep = '&' if '?' in url else '?'
            url += sep + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers=self._headers())
        resp = self._open(req, 30, self._RETRY_GET_CODES, retry_network=True)
        return json.loads(resp.read()), dict(resp.headers)

    def _post(self, endpoint: str, data: dict, base: str = None) -> dict:
        url = f'{base or BASE_URL}/{endpoint}'
        req = urllib.request.Request(
            url, data=json.dumps(data).encode(),
            headers=self._headers(), method='POST')
        try:
            resp = self._open(req, 15, self._RETRY_POST_CODES, retry_network=False)
            body = resp.read()
            if not body.strip():
                return {'ok': True}
            try:
                return json.loads(body)
            except Exception:
                text = body.decode('utf-8', 'replace').strip()
                return {'ok': True, 'raw': text}
        except urllib.error.HTTPError as e:
            raise RuntimeError(
                f'POST {endpoint} failed {e.code}: {e.read().decode()[:400]}')

    def _post_get_uuid(self, endpoint: str, data: dict):
        """POST and return the x-record-uuid response header."""
        url = f'{BASE_URL}/{endpoint}'
        req = urllib.request.Request(
            url, data=json.dumps(data).encode(),
            headers=self._headers(), method='POST')
        try:
            resp = self._open(req, 15, self._RETRY_POST_CODES, retry_network=False)
            return resp.headers.get('x-record-uuid')
        except urllib.error.HTTPError as e:
            raise RuntimeError(
                f'POST {endpoint} failed {e.code}: {e.read().decode()[:400]}')

    def paginate(self, endpoint: str, filter_expr: str = None, max_pages: int = 20):
        """Cursor-based paginator yielding records from an endpoint.

        Example:
            for job in api.paginate('job.json', "active eq 1"):
                ...
        """
        cursor = '-1'
        pages = 0
        while pages < max_pages:
            params = {'cursor': cursor}
            if filter_expr:
                params['$filter'] = filter_expr
            body, headers = self._get_with_headers(endpoint, params)
            if not isinstance(body, list):
                return
            for record in body:
                yield record
            next_cursor = headers.get('x-next-cursor') or headers.get('X-Next-Cursor')
            if not next_cursor:
                return
            cursor = next_cursor
            pages += 1

    # =========================================================
    # Jobs
    # =========================================================

    def get_job(self, job_uuid: str) -> dict:
        return self._get(f'job/{job_uuid}.json')

    def list_jobs_by_number(self, job_number) -> list:
        # generated_job_id isn't an indexed filterable field; keep client-side.
        jobs = self._get('job.json')
        return [j for j in jobs
                if str(j.get('generated_job_id', '')) == str(job_number)]

    def update_job(self, job_uuid: str, fields: dict) -> bool:
        result = self._post(f'job/{job_uuid}.json', fields)
        return result.get('errorCode', 1) == 0

    def set_job_status(self, job_uuid: str, status: str) -> bool:
        return self.update_job(job_uuid, {'status': status})

    # =========================================================
    # Job Notes
    # =========================================================

    def add_job_note(self, job_uuid: str, note: str,
                     staff_uuid: str = None) -> bool:
        """Add an audit note to a job via the REST /note.json endpoint."""
        payload = {
            'active': 1,
            'related_object': 'job',
            'related_object_uuid': job_uuid,
            'note': note,
        }
        if staff_uuid:
            payload['edit_by_staff_uuid'] = staff_uuid
        result = self._post('note.json', payload)
        return result.get('errorCode', 1) == 0 or result.get('ok') is True

    # =========================================================
    # Job Activity (Time on Site)
    # =========================================================

    def get_job_activity(self, job_uuid: str) -> list:
        """Return all activity records for a job."""
        return self._get('jobactivity.json',
                         {'$filter': f"job_uuid eq '{job_uuid}'"})

    # =========================================================
    # Job Materials
    # =========================================================

    def list_job_materials(self, job_uuid: str) -> list:
        return self._get('jobmaterial.json',
                         {'$filter': f"job_uuid eq '{job_uuid}'"})

    def add_job_material(self, job_uuid: str, fields: dict):
        """Add a material line to a job. Returns new record UUID."""
        fields['job_uuid'] = job_uuid
        return self._post_get_uuid('jobmaterial.json', fields)

    def update_job_material(self, material_uuid: str, fields: dict) -> bool:
        result = self._post(f'jobmaterial/{material_uuid}.json', fields)
        return result.get('errorCode', 1) == 0

    def list_materials(self, active_only: bool = True) -> list:
        if active_only:
            return self._get('material.json', {'$filter': 'active eq 1'})
        return self._get('material.json')

    # =========================================================
    # Companies / Customers
    # =========================================================

    def get_company(self, company_uuid: str) -> dict:
        return self._get(f'company/{company_uuid}.json')

    def get_company_contacts(self, company_uuid: str) -> list:
        """Get all active contacts for a company via server-side filter."""
        return self._get('companycontact.json', {
            '$filter': f"company_uuid eq '{company_uuid}' and active eq 1"
        })

    def get_primary_contact_email(self, company_uuid: str):
        """Primary billing contact email, fallback to first contact with email."""
        contacts = self.get_company_contacts(company_uuid)
        for c in contacts:
            if c.get('is_primary_contact') == '1' and c.get('email'):
                return c['email']
        for c in contacts:
            if c.get('email'):
                return c['email']
        return None

    # =========================================================
    # Email Templates
    # =========================================================

    def get_email_template(self, template_uuid: str) -> dict:
        """Fetch an email template by UUID. Returns subject + message fields."""
        return self._get(f'emailtemplate/{template_uuid}.json')

    # =========================================================
    # Messaging API  (OAuth Bearer)
    # =========================================================
    #
    # IMPORTANT: The ServiceM8 Messaging API requires a SEPARATE OAuth (Public)
    # Application — the Private Application API Key used everywhere else cannot
    # call it. Before email sending works you must:
    #   1. Register a Public Application in ServiceM8 and note its App ID/Secret.
    #   2. Complete the OAuth consent flow once to obtain an access_token +
    #      refresh_token, and save them as JSON to the OAuth token file.
    #   3. Configure these env vars:
    #        SERVICEM8_OAUTH_TOKEN_FILE   (default ./sm8_oauth.json)
    #        SERVICEM8_OAUTH_APP_ID
    #        SERVICEM8_OAUTH_APP_SECRET
    # ServiceM8 rotates the refresh_token on every refresh and invalidates the
    # old one, so the rotated token is persisted back to the token file here.
    # =========================================================

    # In-memory cache so repeat calls in one process don't re-read the file.
    _oauth_token_cache = None

    def _oauth_token_file(self) -> Path:
        return Path(os.environ.get('SERVICEM8_OAUTH_TOKEN_FILE', './sm8_oauth.json'))

    def _load_oauth_token(self) -> dict:
        """Load the cached OAuth token for the Messaging app from disk."""
        if self._oauth_token_cache:
            return self._oauth_token_cache
        token_file = self._oauth_token_file()
        if not token_file.exists():
            raise RuntimeError(
                f"OAuth token file missing: {token_file}. The Messaging API "
                "needs a separate OAuth (Public) Application — register one in "
                "ServiceM8, run its consent flow, and save the resulting token "
                "JSON here (set SERVICEM8_OAUTH_TOKEN_FILE)."
            )
        self._oauth_token_cache = json.loads(token_file.read_text())
        return self._oauth_token_cache

    def _load_oauth_app_creds(self):
        """Load the Messaging OAuth app id + secret for token refresh."""
        app_id = os.environ.get('SERVICEM8_OAUTH_APP_ID')
        app_secret = os.environ.get('SERVICEM8_OAUTH_APP_SECRET')
        if not app_id or not app_secret:
            raise RuntimeError(
                "SERVICEM8_OAUTH_APP_ID / SERVICEM8_OAUTH_APP_SECRET not set. "
                "These are the credentials of your ServiceM8 Messaging (Public) "
                "Application and are required to refresh the OAuth token."
            )
        return app_id, app_secret

    def _refresh_oauth_token(self) -> dict:
        """Refresh the OAuth access token and persist the rotated refresh_token.

        ServiceM8 rotates refresh_token on every call and invalidates the old
        one. If the new one isn't persisted, the next refresh fails with 401.
        """
        existing = self._load_oauth_token()
        app_id, app_secret = self._load_oauth_app_creds()

        data = urllib.parse.urlencode({
            'grant_type':    'refresh_token',
            'refresh_token': existing['refresh_token'],
            'client_id':     app_id,
            'client_secret': app_secret,
        }).encode()
        req = urllib.request.Request(OAUTH_REFRESH_URL, data=data, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                new_tok = json.loads(r.read())
        except urllib.error.HTTPError as e:
            body = e.read().decode('utf-8', 'replace')
            raise RuntimeError(
                f"OAuth refresh failed {e.code}: {body[:300]}. If this is 401, "
                "the refresh_token may have been rotated by an earlier call "
                "without being persisted, or it has expired from idleness "
                "(re-run the consent flow)."
            )

        # Merge + persist BEFORE returning so a crash here doesn't lose it.
        merged = {**existing, **new_tok}
        merged['_last_refreshed_at'] = datetime.now().astimezone().isoformat()
        token_file = self._oauth_token_file()
        token_file.write_text(json.dumps(merged, indent=2))
        try:
            token_file.chmod(0o600)
        except OSError:
            pass
        self._oauth_token_cache = merged
        return merged

    def _oauth_token_needs_refresh(self, token: dict) -> bool:
        """Return True if the cached token is stale or about to expire."""
        last_refreshed = token.get('_last_refreshed_at')
        expires_in = int(token.get('expires_in', 3600))
        if not last_refreshed:
            return True
        try:
            then = datetime.fromisoformat(last_refreshed)
            now = datetime.now().astimezone()
            age_secs = (now - then).total_seconds()
            return age_secs > (expires_in - OAUTH_SAFETY_WINDOW_SECS)
        except Exception:
            return True

    def _get_oauth_access_token(self) -> str:
        """Return a currently-valid access token, refreshing if needed."""
        token = self._load_oauth_token()
        if self._oauth_token_needs_refresh(token):
            token = self._refresh_oauth_token()
        return token['access_token']

    def _messaging_post(self, endpoint: str, body: dict,
                        impersonate_uuid: str = None,
                        expect_binary: bool = False):
        """POST to a Messaging API endpoint with OAuth Bearer auth.

        Handles auto-refresh on 401, token rotation persistence, and both JSON
        and binary response bodies.
        """
        url = f'{MESSAGING_BASE_URL}/{endpoint.lstrip("/")}'

        def _do_post(access_token):
            headers = {
                'Authorization': f'Bearer {access_token}',
                'Content-Type':  'application/json',
                'Accept':        'application/json' if not expect_binary else '*/*',
            }
            if impersonate_uuid:
                headers['x-impersonate-uuid'] = impersonate_uuid
            req = urllib.request.Request(
                url,
                data=json.dumps(body).encode(),
                method='POST',
                headers=headers,
            )
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                ct = r.headers.get('Content-Type', '')
            if expect_binary or 'application/pdf' in ct or 'octet-stream' in ct:
                return raw
            try:
                return json.loads(raw)
            except Exception:
                return {'ok': True, 'raw': raw.decode('utf-8', 'replace')[:500]}

        # First attempt with current token.
        try:
            access_token = self._get_oauth_access_token()
            return _do_post(access_token)
        except urllib.error.HTTPError as e:
            if e.code == 401:
                # Force-refresh and retry exactly once.
                self._refresh_oauth_token()
                try:
                    return _do_post(self._oauth_token_cache['access_token'])
                except urllib.error.HTTPError as e2:
                    body_text = e2.read().decode('utf-8', 'replace')[:500]
                    raise RuntimeError(
                        f'Messaging POST {endpoint} failed after refresh '
                        f'{e2.code}: {body_text}')
            body_text = e.read().decode('utf-8', 'replace')[:500]
            raise RuntimeError(
                f'Messaging POST {endpoint} failed {e.code}: {body_text}')

    def send_email(self, to: str, subject: str, html_body: str = None,
                   text_body: str = None, staff_uuid: str = None,
                   reply_to: str = None, cc: str = None,
                   related_job_uuid: str = None) -> dict:
        """Send an email via the ServiceM8 Messaging API.

        NOTE: The Messaging API requires a separate OAuth (Public) Application —
        see the Messaging API section above for the env vars/token file you
        must configure before this works.

        Supported payload fields (per the platform_service_email spec): to, cc,
        replyTo, subject, htmlBody, textBody, regardingJobUUID, attachments.
        Setting related_job_uuid (regardingJobUUID) triggers server-side merge
        token rendering on the email body.
        """
        if not html_body and not text_body:
            raise ValueError("send_email: must supply html_body or text_body")

        payload = {'to': to, 'subject': subject}
        if html_body:
            payload['htmlBody'] = html_body
        if text_body:
            payload['textBody'] = text_body
        if reply_to:
            payload['replyTo'] = reply_to
        if cc:
            payload['cc'] = cc
        if related_job_uuid:
            payload['regardingJobUUID'] = related_job_uuid

        return self._messaging_post(
            'platform_service_email', payload, impersonate_uuid=staff_uuid)

    def send_email_with_attachment(self, to: str, subject: str,
                                   attachment_uuids,
                                   html_body: str = None,
                                   text_body: str = None,
                                   staff_uuid: str = None,
                                   reply_to: str = None,
                                   cc: str = None,
                                   related_job_uuid: str = None) -> dict:
        """Send an email with one or more ServiceM8 attachment references.

        NOTE: The Messaging API requires a separate OAuth (Public) Application —
        see the Messaging API section above for configuration.

        ServiceM8's Messaging API does NOT accept raw bytes or inline base64.
        Attachments must reference pre-existing ServiceM8 attachment records by
        UUID. To attach a freshly-produced PDF, create the attachment record
        and upload the bytes first, then pass its UUID here.
        """
        if isinstance(attachment_uuids, str):
            attachment_uuids = [attachment_uuids]
        if not attachment_uuids:
            raise ValueError(
                "send_email_with_attachment: attachment_uuids is required "
                "(use send_email for unattached messages)")
        if not html_body and not text_body:
            raise ValueError(
                "send_email_with_attachment: must supply html_body or text_body")

        payload = {
            'to': to,
            'subject': subject,
            'attachments': list(attachment_uuids),
        }
        if html_body:
            payload['htmlBody'] = html_body
        if text_body:
            payload['textBody'] = text_body
        if reply_to:
            payload['replyTo'] = reply_to
        if cc:
            payload['cc'] = cc
        if related_job_uuid:
            payload['regardingJobUUID'] = related_job_uuid

        return self._messaging_post(
            'platform_service_email', payload, impersonate_uuid=staff_uuid)
