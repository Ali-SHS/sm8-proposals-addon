"""ServiceM8 add-on event handling: JWT mint/verify, expiry, callback parsing."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import config  # noqa: E402
import sm8_addon  # noqa: E402

SECRET = 'test-secret'

# the documented shape of a ServiceM8 add-on event (developer.servicem8.com "Event Data")
EVENT = {
    'eventVersion': '1.0',
    'eventName': 'open_proposal_builder',
    'auth': {'accountUUID': 'acc-1', 'staffUUID': 'staff-1',
             'accessToken': 'tok', 'accessTokenExpiry': 900},
    'eventArgs': {'jobUUID': 'job-123'},
}


class FakeRequest:
    def __init__(self, method='POST', body=''):
        self.method = method
        self._body = body

    def get_data(self, as_text=False):
        return self._body if as_text else self._body.encode()


def test_mint_verify_roundtrip():
    tok = sm8_addon.mint_token({'jobUUID': 'j1', 'staffUUID': 's1'}, SECRET)
    p = sm8_addon.verify_token(tok, SECRET)
    assert p['jobUUID'] == 'j1' and p['staffUUID'] == 's1'
    assert p['exp'] > time.time()


def test_verify_rejects_tamper_and_wrong_secret():
    tok = sm8_addon.mint_token({'jobUUID': 'j1'}, SECRET)
    assert sm8_addon.verify_token(tok, 'other-secret') is None
    h, p, s = tok.split('.')
    assert sm8_addon.verify_token(f'{h}.{p}.AAAA{s[4:]}', SECRET) is None


def test_verify_rejects_expired():
    tok = sm8_addon.mint_token({'jobUUID': 'j1'}, SECRET, ttl=-5)
    assert sm8_addon.verify_token(tok, SECRET) is None


def test_event_from_request_accepts_signed_post():
    old = config.ADDON_SECRET
    config.ADDON_SECRET = SECRET
    try:
        body = sm8_addon.mint_token(EVENT, SECRET)
        ev = sm8_addon.event_from_request(FakeRequest('POST', body))
        assert ev and ev['eventArgs']['jobUUID'] == 'job-123'
        assert sm8_addon._job_uuid_from_payload(ev) == 'job-123'
        # GET, form bodies and unsigned junk are not events
        assert sm8_addon.event_from_request(FakeRequest('GET', body)) is None
        assert sm8_addon.event_from_request(FakeRequest('POST', f's={body}&job=1')) is None
        assert sm8_addon.event_from_request(FakeRequest('POST', 'a.b.c')) is None
    finally:
        config.ADDON_SECRET = old


def test_event_job_uuid_via_json_event_args():
    # eventArgs sometimes arrives JSON-encoded; both forms must resolve
    assert sm8_addon._job_uuid_from_payload(
        {'eventArgs': '{"jobUUID": "job-9"}'}) == 'job-9'


if __name__ == '__main__':
    for name, fn in sorted(globals().items()):
        if name.startswith('test_'):
            fn()
            print(f'  OK {name}')
    print('all tests passed')
