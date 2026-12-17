"""One runner experiment using public GETs and a pinned state blob read in memory."""
from datetime import datetime, timezone
import hashlib
from importlib.metadata import version
import json
import os
import platform
import re
import socket
import ssl
import subprocess
from time import monotonic
from urllib.parse import parse_qs, urlsplit

import requests

from kemdiktisaintek_diagnostics import collect_steps, diagnostic_step, failure, record
from kemdiktisaintek_probe import probe
from kemdiktisaintek_prod_monitor import capture_window, validate_capture
from kemdiktisaintek_prod_parser import AnnouncementClient, BASE, normalize_date
from kemdiktisaintek_prod_state import timestamp


STATE_COMMIT = 'dcb95dd0ca99d7d9d4810cd134be9aff9b4eac6b'
STATE_BLOB = '98d5a179e4709ecbe3a7d8c6d1b9abe12a3c932e'
REPOSITORY = 'Galih-Hermawan-Unikom/bima-dikti-news'
MAX_SNAPSHOT_BYTES = 1_048_576


class RequestBudgetExceeded(RuntimeError):
    pass


class PublicSession(requests.Session):
    def __init__(self, limit):
        super().__init__()
        self.trust_env = False
        self.limit = limit
        self.calls = 0

    def get(self, url, **kwargs):
        if self.calls >= self.limit:
            raise RequestBudgetExceeded()
        self.calls += 1
        return super().get(url, **kwargs)


class ListingSampleClient(AnnouncementClient):
    def __init__(self, session):
        super().__init__(session=session)
        self.listing_bodies = {}

    def fetch(self, url):
        body = super().fetch(url)
        parts = urlsplit(url)
        if parts.path == '/api/announcement':
            page = int(parse_qs(parts.query)['page'][0])
            self.listing_bodies.setdefault(page, body)
        return body

    def listing_order(self):
        rows = [row for _, body in sorted(self.listing_bodies.items()) for row in json.loads(body)['data']]
        result = {}
        for field in ('created_at', 'updated_at'):
            dates = [normalize_date(row.get(field)) for row in rows]
            values = [timestamp(date) for date in dates if date is not None]
            result[field] = {
                'comparable': len(values), 'missing_or_invalid': len(dates) - len(values),
                'adjacent_inversions': (sum(left < right for left, right in zip(values, values[1:]))
                                        if len(values) == len(dates) and dates else None),
            }
        return result


def read_pinned_observations(token):
    """Read the exact file at the fixed commit and verify its git blob before parsing."""
    url = (f'https://api.github.com/repos/{REPOSITORY}/contents/'
           '.bot-state/kemdiktisaintek_production.json')
    with requests.Session() as session:
        session.trust_env = False
        with session.get(url, params={'ref': STATE_COMMIT}, timeout=(10, 20),
                         headers={'Authorization': 'Bearer ' + token,
                                  'Accept': 'application/vnd.github.raw+json',
                                  'Accept-Encoding': 'identity'},
                         allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                return None, response.status_code
            raw = response.raw.read(MAX_SNAPSHOT_BYTES + 1)
    if len(raw) > MAX_SNAPSHOT_BYTES:
        raise ValueError()
    blob = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
    if blob != STATE_BLOB:
        raise ValueError()
    state = json.loads(raw)
    observations = state['observation_state']['observations']
    if state['source'] != 'kemdiktisaintek' or not isinstance(observations, dict):
        raise ValueError()
    return {key: {'detail_checked_at': row.get('detail_checked_at')} for key, row in observations.items()}, 200


def adaptive_probe(client, observations):
    at = datetime.now(timezone.utc).isoformat()
    result = {'source': 'kemdiktisaintek', 'timestamp_utc': at, 'capture_health': 'FAILED',
              'status': 'FAILED', 'known_boundary': 'UNKNOWN'}
    with collect_steps() as steps:
        try:
            capture = capture_window(client, {'observations': observations}, at=at, pages=2,
                                     detail_budget=100, adaptive=True, verify_prefix=True)
            with diagnostic_step('capture', 'CAPTURE_VALIDATION_ERROR'):
                validate_capture(capture)
        except Exception as exc:
            detail = failure(exc, capture_health='FAILED')
            if isinstance(exc, RequestBudgetExceeded):
                detail['probe_limit_reached'] = True
            steps[:] = [row for row in steps if 'error_category' not in row]
            steps.append(detail)
        else:
            coverage = capture.coverage
            archive_end = coverage['total_reported'] <= coverage['captured_pages'] * 10
            result.update(capture_health='HEALTHY', total_consistent=True,
                          known_boundary='REACHED' if coverage['boundary_reached'] and not archive_end
                          else 'ARCHIVE_END' if archive_end else 'NOT_REACHED',
                          **{key: coverage[key] for key in (
                              'total_reported', 'captured_pages', 'listing_count', 'detail_count',
                              'duplicate_uuid_count', 'cross_page_overlap_count', 'listing_order_valid',
                              'boundary_reached', 'head_rechecked')})
            result['listing_timestamp_order'] = client.listing_order()
            result['status'] = ('HEALTHY' if coverage['listing_order_valid'] and coverage['boundary_reached']
                                and not coverage['duplicate_uuid_count'] else 'DEGRADED')
            if not coverage['listing_order_valid']:
                steps.append(record('continuity', error_category='LISTING_ORDER_UNVERIFIED',
                                    capture_health='HEALTHY', listing_order_valid=False))
    return {**result, 'steps': steps}


def _environment():
    checkout = subprocess.check_output(['git', 'rev-parse', 'HEAD'], text=True).strip()
    return {
        'timestamp_utc': datetime.now(timezone.utc).isoformat(),
        'checkout_sha': checkout,
        'event_sha': os.environ.get('GITHUB_SHA') if re.fullmatch('[a-f0-9]{40}', os.environ.get('GITHUB_SHA', '')) else None,
        'pr_head_sha': os.environ.get('DIAGNOSTIC_PR_HEAD') if re.fullmatch('[a-f0-9]{40}', os.environ.get('DIAGNOSTIC_PR_HEAD', '')) else None,
        'image_os': os.environ.get('ImageOS'), 'image_version': os.environ.get('ImageVersion'),
        'os': platform.freedesktop_os_release().get('PRETTY_NAME') if platform.system() == 'Linux' else platform.system(),
        'python': platform.python_version(), 'openssl': ssl.OPENSSL_VERSION,
        'packages': {name: version(name) for name in ('requests', 'urllib3', 'beautifulsoup4', 'certifi')},
    }


def _print(label, report):
    print(label + '=' + json.dumps(report, sort_keys=True), flush=True)


def _health_fields(report):
    if report['capture_health'] != 'HEALTHY':
        return {'endpoint_health': 'UNKNOWN', 'data_health': 'UNKNOWN'}
    return {
        'endpoint_health': 'HEALTHY',
        'data_health': ('DEGRADED' if not report['listing_order_valid']
                        or report['duplicate_uuid_count'] else 'HEALTHY'),
    }


def main():
    read_token = os.environ.pop('DIAGNOSTIC_READ_TOKEN', None)
    _print('KEMDIKTISAINTEK_RUNNER', _environment())
    started = monotonic()
    try:
        socket.getaddrinfo(urlsplit(BASE).hostname, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        dns = failure(exc, 'capture', endpoint_host=urlsplit(BASE).hostname,
                      elapsed_ms=round((monotonic() - started) * 1000))
    else:
        dns = {'endpoint_host': urlsplit(BASE).hostname, 'status': 'RESOLVED',
               'elapsed_ms': round((monotonic() - started) * 1000)}
    _print('KEMDIKTISAINTEK_DNS', dns)

    with PublicSession(limit=11) as session:
        client = ListingSampleClient(session)
        simple = probe(client)
        simple['request_count'] = session.calls
        simple.update(_health_fields(simple))
        if simple['capture_health'] == 'HEALTHY':
            simple['listing_timestamp_order'] = client.listing_order()
        _print('KEMDIKTISAINTEK_PROBE', simple)

    snapshot = {'commit': STATE_COMMIT, 'blob': STATE_BLOB}
    if not read_token:
        _print('KEMDIKTISAINTEK_ADAPTIVE', {'status': 'SKIPPED', 'reason': 'NO_READ_TOKEN', **snapshot})
        return int(simple['status'] == 'FAILED')
    try:
        observations, status = read_pinned_observations(read_token)
    except Exception as exc:
        _print('KEMDIKTISAINTEK_ADAPTIVE', {'status': 'SKIPPED',
               'diagnostic': failure(exc, 'state', 'STATE_ERROR'), **snapshot})
        return int(simple['status'] == 'FAILED')
    if observations is None:
        _print('KEMDIKTISAINTEK_ADAPTIVE', {'status': 'SKIPPED', 'http_status': status, **snapshot})
        return int(simple['status'] == 'FAILED')

    with PublicSession(limit=16) as session:
        adaptive = adaptive_probe(ListingSampleClient(session), observations)
        _print('KEMDIKTISAINTEK_ADAPTIVE', {**adaptive, **_health_fields(adaptive), 'request_count': session.calls,
                                             'snapshot_observations': len(observations), **snapshot})
    return int(simple['status'] == 'FAILED' or adaptive['status'] == 'FAILED')


if __name__ == '__main__':
    raise SystemExit(main())
