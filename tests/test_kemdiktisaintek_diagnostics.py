"""Offline checks of safe diagnostic fields and the GET-only runner probe."""
from copy import deepcopy
import hashlib
from io import BytesIO
import json
import socket
import ssl
import sys
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
import requests

import dikti_news_scheduler as scheduler
import kemdiktisaintek_prod_runtime as runtime
import kemdiktisaintek_runner_probe as runner
from kemdiktisaintek_diagnostics import diagnostic_step, failure
from kemdiktisaintek_probe import probe
from kemdiktisaintek_prod_automation import run_poll
from kemdiktisaintek_prod_delivery import observe
from kemdiktisaintek_prod_delivery_state import migrate_official_policy, migrate_operation_schema
from kemdiktisaintek_prod_monitor import CaptureError
from kemdiktisaintek_prod_parser import AnnouncementClient, BASE
from kemdiktisaintek_prod_state import StateError
from test_kemdiktisaintek_production import NOW, FakeGateway, MemoryRemote, enabled_env, new_state
from test_unified_dikti_news import Dataset, HEAD, env, records


SECRET = 'credential-that-must-never-be-logged'
LIST = BASE + '/api/announcement?page=1&size=10&search='


@pytest.fixture
def current_remote():
    state = migrate_operation_schema(new_state(), at=NOW)
    return MemoryRemote(migrate_official_policy(state, at=NOW))


def response(code, body=b'', media='application/json'):
    result = requests.Response()
    result.status_code = code
    result.headers['Content-Type'] = media
    result._content = body
    result._content_consumed = True
    result.raw = BytesIO(body)
    return result


def client_with(*replies):
    session = Mock()
    session.get.side_effect = [response(404, media='text/html'), *replies]
    return AnnouncementClient(session=session, sleep=lambda _: None)


@pytest.mark.parametrize('exception,category', [
    (requests.ConnectionError(socket.gaierror(-2, SECRET)), 'DNS_FAILURE'),
    (requests.ConnectionError(ssl.SSLError(SECRET)), 'TLS_FAILURE'),
    (requests.ConnectionError(SECRET), 'CONNECTION_FAILURE'),
    (requests.ConnectTimeout(SECRET), 'CONNECT_TIMEOUT'),
    (requests.ReadTimeout(SECRET), 'READ_TIMEOUT'),
    (requests.Timeout(SECRET), 'TIMEOUT_UNSPECIFIED'),
], ids=['dns', 'tls', 'connection', 'connect-timeout', 'read-timeout', 'timeout-unspecified'])
def test_transport_categories_from_client_after_retry(exception, category):
    result = probe(client_with(exception, exception))
    detail = result['steps'][-1]
    assert result['status'] == 'FAILED'
    assert (detail['stage'], detail['error_category']) == ('listing', category)
    assert (detail['attempt'], detail['retry_count'], detail['page_number']) == (2, 1, 1)
    assert 'http_status' not in detail and detail['request_elapsed_ms'] >= 0
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize('code,body,media,category,attempt', [
    (503, b'', 'text/html', 'HTTP_ERROR', 2),
    (429, b'', 'text/html', 'RATE_LIMITED', 1),
    (200, b'{}', 'text/html; suspicious=secret', 'CONTENT_TYPE_INVALID', 1),
    (200, b'x' * 5_000_001, 'application/json', 'RESPONSE_TOO_LARGE', 1),
    (200, b'{', 'application/json', 'JSON_PARSE_ERROR', 1),
    (200, b'', 'application/json', 'EMPTY_RESPONSE', 1),
    (200, b'\xff', 'application/json', 'RESPONSE_ENCODING_INVALID', 1),
    (200, b'{"data":[],"total":"0"}', 'application/json', 'SCHEMA_INVALID', 1),
    (200, b'{"data":[],"total":20}', 'application/json', 'PAGINATION_ERROR', 1),
], ids=['http', 'rate-limit', 'content-type', 'size', 'json', 'empty', 'encoding', 'schema', 'pagination'])
def test_http_and_parser_categories(code, body, media, category, attempt):
    client = client_with(response(code, body, media), response(code, body, media))
    result = probe(client)
    detail = result['steps'][-1]
    assert (detail['http_status'], detail['error_category'], detail['attempt']) == (code, category, attempt)
    assert detail['endpoint_path'] == '/api/announcement'
    assert 'suspicious' not in json.dumps(result)
    assert client.session.get.call_count == 1 + attempt


def test_robots_error_preserves_stage_without_misattributing_the_listing():
    session = Mock()
    session.get.return_value = response(200, b'<html>unexpected document</html>', 'text/html')
    result = probe(AnnouncementClient(session=session, sleep=lambda _: None))
    detail = result['steps'][-1]
    assert result['status'] == 'FAILED' and session.get.call_count == 1
    assert detail['stage'] == 'robots' and detail['endpoint_path'] == '/robots.txt'
    assert detail['error_category'] == 'ROBOTS_ERROR' and detail['error_code'] == 'ROBOTS_UNRECOGNIZED'


class PublicFixture:
    def __init__(self, *, order_valid=True, shift_head=False, bad_html=False, pdf_code=206, overlap=False):
        self.rows = records(21)
        if not order_valid:
            self.rows[1], self.rows[2] = self.rows[2], self.rows[1]
        if overlap:
            self.rows[10] = self.rows[9]
        self.shift_head = shift_head
        self.bad_html = bad_html
        self.pdf_code = pdf_code
        self.calls = []
        self.pdf_prefix = Mock(wraps=BytesIO(b'%PDF-' + b'x' * 507))

    def get(self, url, **kwargs):
        assert kwargs['allow_redirects'] is False
        assert kwargs['timeout'] == (10, 30)
        parts = urlsplit(url)
        assert parts.netloc == 'kemdiktisaintek.go.id'
        self.calls.append(parts.path)
        if parts.path == '/robots.txt':
            return response(404, media='text/html')
        if parts.path == '/api/announcement':
            page = int(parse_qs(parts.query)['page'][0])
            items = self.rows[(page - 1) * 10:page * 10]
            if self.shift_head and self.calls.count(parts.path) == 3:
                items = list(reversed(items))
            return response(200, json.dumps({'data': items, 'total': len(self.rows)}).encode())
        first = self.rows[0]
        pdf_path = f'/api/file/humas-production/announcements/2026/10/files/{first["id"]}/sample.pdf'
        if parts.path.startswith('/announcement/article/'):
            if self.bad_html:
                return response(200, b'<h1>Wrong template</h1>', 'text/html')
            listing = next(row for row in self.rows if parts.path.endswith('/' + row['slug']))
            data = json.dumps({'props': {'pageProps': {'data': dict(listing, datetime=NOW)}}})
            html = (f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'
                    f'<section><h1>{listing["title"]}</h1><article class="rich-content">'
                    f'<a href="{pdf_path}">PDF</a></article></section>')
            return response(200, html.encode(), 'text/html')
        assert parts.path == pdf_path
        assert kwargs['stream'] is True and kwargs['headers']['Range'] == 'bytes=0-511'
        result = response(self.pdf_code, media='application/pdf')
        result.headers['Content-Range'] = 'bytes 0-511/1000'
        result.raw = self.pdf_prefix
        return result


@pytest.mark.parametrize('order,overlap,status', [
    (True, False, 'HEALTHY'), (False, False, 'DEGRADED'), (True, True, 'DEGRADED'),
])
def test_probe_is_get_only_and_cannot_touch_state_or_telegram(tmp_path, monkeypatch, order, overlap, status):
    fake = PublicFixture(order_valid=order, overlap=overlap)
    state = tmp_path / 'state.json'
    state.write_text(json.dumps(new_state()), encoding='utf-8')
    before = state.read_bytes()
    monkeypatch.setenv('GITHUB_TOKEN', SECRET)
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', SECRET)
    forbidden = Mock(side_effect=AssertionError('Probe touched state or delivery'))
    for path in ('kemdiktisaintek_prod_runtime.RemoteState', 'kemdiktisaintek_prod_runtime.run_poll',
                 'kemdiktisaintek_prod_monitor.initialize', 'kemdiktisaintek_prod_monitor.apply_poll',
                 'kemdiktisaintek_prod_telegram.TelegramGateway'):
        monkeypatch.setattr(path, forbidden)
    result = probe(AnnouncementClient(session=fake, sleep=lambda _: None))
    forbidden.assert_not_called()
    assert state.read_bytes() == before
    assert result['status'] == status
    assert result['listing_order_valid'] is order
    assert result['total_consistent'] and result['head_rechecked']
    assert result['duplicate_uuid_count'] == result['cross_page_overlap_count'] == int(overlap)
    assert result['captured_pages'] == 2 and result['detail_count'] == 1
    assert result['known_boundary'] == 'UNKNOWN' and result['boundary_reached'] is False
    assert result['pdf_status'] == 'VERIFIED_RANGE'
    assert len(fake.calls) == 6
    fake.pdf_prefix.read.assert_called_once_with(512)
    assert SECRET not in json.dumps(result)


@pytest.mark.parametrize('options,stage,category', [
    ({'bad_html': True}, 'detail', 'HTML_PARSE_ERROR'),
    ({'shift_head': True}, 'head_recheck', 'HEAD_RECHECK_ERROR'),
    ({'pdf_code': 200}, 'pdf', 'DETAIL_ERROR'),
    ({'pdf_code': 429}, 'pdf', 'RATE_LIMITED'),
])
def test_probe_reports_failed_stage(options, stage, category):
    result = probe(AnnouncementClient(session=PublicFixture(**options), sleep=lambda _: None))
    assert result['status'] == 'FAILED'
    assert (result['steps'][-1]['stage'], result['steps'][-1]['error_category']) == (stage, category)


@pytest.mark.parametrize('report,code,category', [
    ({'api_health': 'FAILED', 'capture_error': 'FetchError'}, 1, 'UNKNOWN_ERROR'),
    ({'api_health': 'HEALTHY', 'delivery_error': SECRET}, 1, 'DELIVERY_ERROR'),
    ({'api_health': 'HEALTHY', 'ambiguous_this_poll': 1}, 1, 'AMBIGUOUS_DELIVERY'),
    ({'api_health': 'HEALTHY', 'diagnostics': [{'stage': 'continuity',
      'error_category': 'UNHEALTHY_POLL_GAP'}]}, 0, 'UNHEALTHY_POLL_GAP'),
])
def test_scheduler_exit_status_and_fallback_diagnostics(monkeypatch, capsys, report, code, category):
    monkeypatch.setattr(sys, 'argv', ['scheduler', 'kemdiktisaintek'])
    monkeypatch.setattr(scheduler, 'run_source', lambda *_: real_run(
        'kemdiktisaintek', env(), read_head=HEAD, kemdikti=lambda *_: report))
    assert scheduler.main() == code
    output = capsys.readouterr().out
    assert SECRET not in output and f'"error_category": "{category}"' in output
    if code:
        assert output.splitlines()[-1] == 'DIKTI_NEWS_PRODUCTION_BLOCKED=KEMDIKTISAINTEK_POLL_REQUIRES_ATTENTION'


real_run = scheduler.run_source


def test_scheduler_preserves_capture_detail_and_drops_untrusted_fields(monkeypatch, capsys, current_remote):
    remote = current_remote
    baseline = deepcopy(remote.state)
    client = client_with(response(429, SECRET.encode(), 'text/html'))
    report = run_poll(enabled_env(), backend=remote, source=client, clock=lambda: NOW)
    assert remote.state == baseline
    report['diagnostics'][0].update(token=SECRET, endpoint_path='/api/file/' + SECRET,
                                    response_content_type=SECRET, announcement_uuid=SECRET)
    monkeypatch.setattr(sys, 'argv', ['scheduler', 'kemdiktisaintek'])
    monkeypatch.setattr(scheduler, 'run_source', lambda *_: real_run(
        'kemdiktisaintek', env(), read_head=HEAD, kemdikti=lambda *_: report))
    assert scheduler.main() == 1
    lines = capsys.readouterr().out.splitlines()
    detail = json.loads(lines[0].split('=', 1)[1])
    assert detail['error_category'] == 'RATE_LIMITED' and detail['http_status'] == 429
    assert detail['checkpoint_status'] == 'NOT_REACHED' and detail['delivery_status'] == 'NOT_ATTEMPTED'
    assert SECRET not in '\n'.join(lines)


@pytest.mark.parametrize('stage,category', [('state', 'STATE_ERROR'), ('checkpoint', 'CHECKPOINT_ERROR'),
                                            ('listing', 'LISTING_ERROR')])
def test_scheduler_logs_propagated_exception_without_message(monkeypatch, capsys, stage, category):
    def runtime_failure(*_):
        with diagnostic_step(stage, category):
            raise StateError(SECRET)

    monkeypatch.setattr(sys, 'argv', ['scheduler', 'kemdiktisaintek'])
    monkeypatch.setattr(scheduler, 'run_source', runtime_failure)
    assert scheduler.main() == 1
    output = capsys.readouterr().out
    assert f'"error_category": "{category}"' in output and SECRET not in output
    assert output.splitlines()[-1] == 'DIKTI_NEWS_PRODUCTION_BLOCKED=StateError'


def test_runtime_preserves_manual_exit_for_delivery_error_and_sanitizes_log(monkeypatch, capsys):
    monkeypatch.setattr(runtime, 'run', lambda *_: {'api_health': 'HEALTHY', 'delivery_error': SECRET})
    assert runtime.main(['POLL']) == 0
    output = capsys.readouterr().out
    assert 'DELIVERY_ERROR' in output and SECRET not in output


def test_hold_diagnostics_preserve_policy_and_skip_delivery(current_remote):
    backend = current_remote
    before = deepcopy(backend.state['observation_state'])
    gateway = FakeGateway()
    report = run_poll(enabled_env(), backend=backend, source=Dataset(records(3)[::-1]),
                      gateway=gateway, clock=lambda: '2026-10-26T08:00:00+00:00')
    assert report['status_counts']['HOLD'] == 3 and not gateway.posts
    assert {'LISTING_ORDER_UNVERIFIED', 'UNHEALTHY_POLL_GAP'} <= set(report['capture_warnings'])
    assert {row['error_category'] for row in report['diagnostics']} >= {
        'LISTING_ORDER_UNVERIFIED', 'UNHEALTHY_POLL_GAP'}
    for key in ('baseline', 'activation_at', 'last_healthy_poll_at'):
        assert backend.state['observation_state'].get(key) == before.get(key)


def test_observation_checkpoint_error_keeps_fail_closed(monkeypatch, current_remote):
    backend = current_remote
    before = deepcopy(backend.state)
    gateway = FakeGateway()
    monkeypatch.setattr(backend, 'checkpoint', Mock(side_effect=StateError(SECRET)))
    with pytest.raises(StateError) as caught:
        run_poll(enabled_env(), backend=backend, source=Dataset(records(1)),
                 gateway=gateway, clock=lambda: NOW)
    detail = failure(caught.value)
    assert detail['error_category'] == 'CHECKPOINT_ERROR' and detail['checkpoint_status'] == 'UNACKNOWLEDGED'
    assert backend.state == before and not gateway.posts


def test_invalid_capture_cannot_reach_observation_checkpoint(current_remote, monkeypatch):
    checkpoint = Mock()
    monkeypatch.setattr(current_remote, 'checkpoint', checkpoint)
    with pytest.raises(CaptureError) as caught:
        observe(current_remote, object())
    checkpoint.assert_not_called()
    detail = failure(caught.value)
    assert detail['error_category'] == 'CAPTURE_VALIDATION_ERROR'
    assert detail['error_code'] == 'UNHEALTHY_OR_PARTIAL_CAPTURE'
    assert detail['capture_health'] == 'FAILED' and detail['checkpoint_status'] == 'NOT_REACHED'


def test_healthy_eligible_delivery_keeps_one_post_and_receipt(current_remote):
    gateway = FakeGateway()
    report = run_poll(enabled_env(), backend=current_remote, source=Dataset(records(1)),
                      gateway=gateway, clock=lambda: NOW)
    assert report['delivered_this_poll'] == 1 and len(gateway.posts) == 1
    assert report['diagnostics'][0]['delivery_status'] == 'DELIVERED'
    assert report['diagnostics'][0]['checkpoint_status'] == 'ACKNOWLEDGED'
    operation = next(iter(current_remote.state['outbox'].values()))['operations'][0]
    assert operation['status'] == 'DELIVERED' and operation['receipt']['ok'] is True


def test_adaptive_runner_uses_known_boundary_and_rotates_details_without_writes():
    fake = PublicFixture()
    for row in fake.rows:
        row['updated_at'] = row['created_at']
    fake.rows[1]['updated_at'], fake.rows[2]['updated_at'] = (
        fake.rows[2]['updated_at'], fake.rows[1]['updated_at'])
    observations = {row['id']: {'detail_checked_at': None} for row in fake.rows}
    before = deepcopy(observations)
    client = runner.ListingSampleClient(fake)
    client.sleep = lambda _: None
    result = runner.adaptive_probe(client, observations)
    assert result['capture_health'] == 'HEALTHY' and result['known_boundary'] == 'REACHED'
    assert result['captured_pages'] == 2 and result['detail_count'] == 3
    assert result['listing_timestamp_order']['created_at']['adjacent_inversions'] == 0
    assert result['listing_timestamp_order']['updated_at']['adjacent_inversions'] == 1
    assert len(fake.calls) == 7 and observations == before


def test_runner_pinned_snapshot_scope_and_integrity(monkeypatch):
    identifier = records(1)[0]['id']
    raw = json.dumps({'source': 'kemdiktisaintek', 'outbox': {'sample': SECRET},
                      'observation_state': {'observations': {identifier: {'detail_checked_at': NOW}}}}).encode()
    blob = hashlib.sha1(b'blob ' + str(len(raw)).encode() + b'\0' + raw).hexdigest()
    session = Mock()
    session.get.side_effect = [response(200, raw), response(200, raw + b' ')]
    context = Mock()
    context.__enter__ = Mock(return_value=session)
    context.__exit__ = Mock(return_value=False)
    monkeypatch.setattr(runner.requests, 'Session', lambda: context)
    monkeypatch.setattr(runner, 'STATE_BLOB', blob)
    assert runner.read_pinned_observations('test') == ({identifier: {'detail_checked_at': NOW}}, 200)
    args, options = session.get.call_args
    assert args[0].endswith('/contents/.bot-state/kemdiktisaintek_production.json')
    assert urlsplit(args[0]).hostname == 'api.github.com'
    assert options['params'] == {'ref': runner.STATE_COMMIT}
    assert options['allow_redirects'] is False
    with pytest.raises(ValueError):
        runner.read_pinned_observations('test')
