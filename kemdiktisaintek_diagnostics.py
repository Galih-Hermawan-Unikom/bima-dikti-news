"""Bounded diagnostics for Kemdiktisaintek. Never serialize exception text or raw URLs."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
import json
import re
import socket
import ssl
from time import monotonic
from urllib.parse import urlsplit

import requests
from urllib3 import exceptions as urllib3_errors


HOST = 'kemdiktisaintek.go.id'
PATHS = {'/robots.txt', '/api/announcement', '/announcement',
         '/announcement/article/<slug>', '/api/file/<pdf>'}
STAGES = {'robots', 'capture', 'listing', 'pagination', 'detail', 'head_recheck',
          'pdf', 'continuity', 'state', 'checkpoint', 'delivery', 'scheduler'}
REASONS = {
    'CONTENT_TYPE_INVALID': {'UNEXPECTED_CONTENT_TYPE'},
    'RESPONSE_TOO_LARGE': {'RESPONSE_TOO_LARGE'},
    'JSON_PARSE_ERROR': {'INVALID_API_JSON', 'INVALID_EMBEDDED_JSON'},
    'HTML_PARSE_ERROR': {'DETAIL_STRUCTURE_CHANGED', 'DETAIL_SCOPE_CHANGED',
                         'LIST_STRUCTURE_CHANGED', 'LIST_STRUCTURE_CHANGED_OR_EMPTY'},
    'SCHEMA_INVALID': {'INVALID_API_SCHEMA', 'INVALID_LIST_SCHEMA', 'INVALID_ITEM',
                       'MISSING_TITLE_OR_SLUG', 'INVALID_UUID', 'INVALID_CATEGORY',
                       'DETAIL_IDENTITY_CONFLICT', 'LIST_DETAIL_IDENTITY_CONFLICT'},
    'PAGINATION_ERROR': {'INVALID_PAGINATION', 'INVALID_API_PAGINATION', 'INCOMPLETE_API_PAGE',
                         'TOTAL_CHANGED_DURING_CAPTURE', 'PARTIAL_API_PAGE',
                         'CONFLICTING_DUPLICATE'},
    'HEAD_RECHECK_ERROR': {'PAGINATION_CHANGED_DURING_CAPTURE'},
    'ROBOTS_ERROR': {'ROBOTS_DISALLOWED', 'ROBOTS_UNRECOGNIZED'},
    'RESPONSE_ENCODING_INVALID': {'INVALID_RESPONSE_ENCODING'},
    'EMPTY_RESPONSE': {'EMPTY_RESPONSE'},
}
CATEGORIES = set(REASONS) | {
    'DNS_FAILURE', 'TLS_FAILURE', 'CONNECTION_FAILURE', 'CONNECT_TIMEOUT', 'READ_TIMEOUT', 'TIMEOUT_UNSPECIFIED',
    'HTTP_ERROR', 'RATE_LIMITED', 'LISTING_ERROR', 'DETAIL_ERROR', 'LISTING_ORDER_UNVERIFIED',
    'UNHEALTHY_POLL_GAP', 'STATE_ERROR', 'CHECKPOINT_ERROR', 'DELIVERY_ERROR',
    'AMBIGUOUS_DELIVERY', 'CAPTURE_VALIDATION_ERROR', 'UNKNOWN_ERROR',
}
EXCEPTION_TYPES = {
    'FetchError', 'ParseError', 'CaptureError', 'StateError', 'StateConflict',
    'ReconciliationRequired', 'RuntimeError', 'ValueError', 'TypeError', 'KeyError',
    'Timeout', 'ConnectTimeout', 'ReadTimeout', 'ConnectionError', 'SSLError',
    'RequestException', 'HTTPError', 'JSONDecodeError', 'UnicodeDecodeError',
    'gaierror', 'OSError', 'TimeoutError',
}
ERROR_CODES = set().union(*REASONS.values(), {
    'NETWORK_TIMEOUT_OR_CONNECTION_FAILURE', 'NETWORK_FAILURE', 'REQUEST_OUTSIDE_SOURCE_SCOPE',
    'INVALID_URL', 'INVALID_ARTICLE_URL', 'REMOTE_GET_FAILED', 'REMOTE_STATE_UNAVAILABLE',
    'REMOTE_STATE_CONTENT_INVALID', 'REMOTE_CAS_CONFLICT', 'REMOTE_CHECKPOINT_OUTCOME_UNKNOWN',
    'REMOTE_CHECKPOINT_RECEIPT_INVALID', 'PDF_HTTP_ERROR', 'PDF_RANGE_NOT_HONORED',
    'PDF_CONTENT_RANGE_INVALID', 'PDF_PREFIX_INVALID', 'UNHEALTHY_OR_PARTIAL_CAPTURE',
    'INVALID_CAPTURE_COVERAGE', 'INCOMPLETE_CAPTURE', 'UNHEALTHY_OR_FILTERED_PAGE',
    'CAPTURE_ITEMS_MISSING', 'INVALID_DETAIL_COVERAGE', 'INVALID_ADAPTIVE_COVERAGE',
    'CAPTURE_DUPLICATES_NOT_RECONCILED', 'INVALID_CAPTURE_ITEM',
})
VALUES = {
    'stage': STAGES, 'error_category': CATEGORIES, 'exception_type': EXCEPTION_TYPES | {'Other'},
    'error_code': ERROR_CODES,
    'endpoint_host': {HOST}, 'endpoint_path': PATHS,
    'capture_health': {'HEALTHY', 'FAILED', 'UNKNOWN'},
    'checkpoint_status': {'ACKNOWLEDGED', 'UNACKNOWLEDGED', 'NOT_REACHED'},
    'delivery_status': {'DELIVERED', 'FAILED', 'AMBIGUOUS', 'PARTIAL', 'NOT_ATTEMPTED', 'UNKNOWN'},
    'response_content_type': {'application/json', 'text/html', 'text/plain', 'application/pdf',
                              'application/octet-stream', 'other'},
}
NUMBERS = {'http_status': (100, 599), 'page_number': (1, 10), 'elapsed_ms': (0, 86_400_000),
           'request_elapsed_ms': (0, 86_400_000),
           'attempt': (1, 2), 'retry_count': (0, 1), 'response_size': (0, 2**63 - 1)}
FLAGS = {'listing_order_valid', 'boundary_reached', 'head_rechecked'}
UUID = re.compile(r'[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}')
UTC = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00')
_active = ContextVar('kemdiktisaintek_diagnostic_step', default=None)
_records = ContextVar('kemdiktisaintek_diagnostic_records', default=None)


def safe_record(fields):
    result = {'source': 'kemdiktisaintek'}
    for key, choices in VALUES.items():
        value = fields.get(key)
        if type(value) is str and value in choices:
            result[key] = value
    for key, (low, high) in NUMBERS.items():
        value = fields.get(key)
        if type(value) is int and low <= value <= high:
            result[key] = value
    for key in FLAGS:
        if type(fields.get(key)) is bool:
            result[key] = fields[key]
    for key, pattern in [('announcement_uuid', UUID), ('timestamp_utc', UTC)]:
        value = fields.get(key)
        if type(value) is str and pattern.fullmatch(value):
            result[key] = value
    return result


def record(stage, **fields):
    return safe_record(dict(fields, stage=stage, timestamp_utc=datetime.now(timezone.utc).isoformat()))


def _exception_chain(exc):
    pending, seen = [exc], set()
    while pending and len(seen) < 16:
        current = pending.pop()
        if not isinstance(current, BaseException) or id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        pending.extend([current.__cause__, current.__context__, getattr(current, 'reason', None)])
        pending.extend(arg for arg in current.args[:8] if isinstance(arg, BaseException))


def _category(exc, fields, default):
    # Responses take precedence over any exception left in Python's implicit context.
    status = fields.get('http_status')
    if status == 429:
        return 'RATE_LIMITED'
    if type(exc).__name__ in {'FetchError', 'ParseError', 'CaptureError'} and exc.args:
        reason = exc.args[0]
        for category, reasons in REASONS.items():
            if type(reason) is str and reason in reasons:
                return category
    if type(status) is int and status not in (200, 206) and type(exc).__name__ in {'FetchError', 'HTTPError'}:
        return 'HTTP_ERROR'
    chain = tuple(_exception_chain(exc))
    dns_types = (socket.gaierror, getattr(urllib3_errors, 'NameResolutionError', socket.gaierror))
    if any(isinstance(e, dns_types) for e in chain):
        return 'DNS_FAILURE'
    if any(isinstance(e, (ssl.SSLError, requests.exceptions.SSLError, urllib3_errors.SSLError)) for e in chain):
        return 'TLS_FAILURE'
    if any(isinstance(e, (requests.exceptions.ReadTimeout, urllib3_errors.ReadTimeoutError)) for e in chain):
        return 'READ_TIMEOUT'
    if any(isinstance(e, requests.exceptions.ConnectTimeout)
           or type(e) is urllib3_errors.ConnectTimeoutError for e in chain):
        return 'CONNECT_TIMEOUT'
    if any(isinstance(e, (requests.exceptions.Timeout, TimeoutError)) for e in chain):
        return 'TIMEOUT_UNSPECIFIED'
    if any(isinstance(e, (requests.exceptions.ConnectionError, urllib3_errors.NewConnectionError,
                          ConnectionError)) for e in chain):
        return 'CONNECTION_FAILURE'
    return default


def failure(exc, stage='capture', default='UNKNOWN_ERROR', **fields):
    existing = getattr(exc, '_kemdiktisaintek_diagnostic', None)
    if type(existing) is dict:
        return safe_record({**fields, **existing})
    name = type(exc).__name__
    reason = exc.args[0] if exc.args else None
    if type(reason) is str and reason in ERROR_CODES:
        fields['error_code'] = reason
    return record(stage, **fields, error_category=_category(exc, dict(fields, stage=stage), default),
                  exception_type=name if name in EXCEPTION_TYPES else 'Other')


@contextmanager
def diagnostic_step(stage, default, **fields):
    started = monotonic()
    active = _active.set(fields)
    recorded = _records.get()
    try:
        yield fields
    except Exception as exc:
        _finish_request(fields)
        fields['elapsed_ms'] = round((monotonic() - started) * 1000)
        detail = failure(exc, stage, default, **fields)
        if recorded is not None and not hasattr(exc, '_kemdiktisaintek_diagnostic'):
            recorded.append(detail)
        exc._kemdiktisaintek_diagnostic = detail
        raise
    else:
        if recorded is not None:
            recorded.append(record(stage, **fields, elapsed_ms=round((monotonic() - started) * 1000)))
    finally:
        _active.reset(active)


@contextmanager
def collect_steps():
    records = []
    token = _records.set(records)
    try:
        yield records
    finally:
        _records.reset(token)


def endpoint_fields(url):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != HOST:
        return {}
    path = parts.path
    if path.startswith('/announcement/article/'):
        path = '/announcement/article/<slug>'
    elif path.startswith('/api/file/'):
        path = '/api/file/<pdf>'
    return {'endpoint_host': HOST, 'endpoint_path': path} if path in PATHS else {}


def note_attempt(attempt):
    fields = _active.get()
    if fields is not None:
        for key in ('http_status', 'response_content_type', 'response_size', 'request_elapsed_ms'):
            fields.pop(key, None)
        fields.update(attempt=attempt, retry_count=attempt - 1, _request_started=monotonic())


def _finish_request(fields):
    started = fields.pop('_request_started', None)
    if started is not None:
        fields['request_elapsed_ms'] = round((monotonic() - started) * 1000)


def note_response(response, *, size=None):
    fields = _active.get()
    if fields is not None:
        _finish_request(fields)
        value = getattr(response, 'headers', {}).get('Content-Type', '')
        value = value.split(';', 1)[0].strip().lower() if type(value) is str else ''
        choices = VALUES['response_content_type']
        fields.update(http_status=response.status_code,
                      response_content_type=value if value in choices else 'other')
        if type(size) is int:
            fields['response_size'] = size


def emit_diagnostics(records):
    for fields in records:
        print('KEMDIKTISAINTEK_DIAGNOSTIC=' + json.dumps(safe_record(fields), sort_keys=True))


def report_diagnostics(report):
    details = report.get('diagnostics')
    if type(details) is list:
        records = [safe_record(row) for row in details[:8] if type(row) is dict]
        records = [row for row in records if 'stage' in row]
        if records:
            return records
    if report.get('api_health') == 'FAILED':
        return [record('capture', error_category='UNKNOWN_ERROR', capture_health='FAILED',
                       exception_type=report.get('capture_error'))]
    if report.get('ambiguous_this_poll'):
        return [record('delivery', error_category='AMBIGUOUS_DELIVERY', delivery_status='AMBIGUOUS')]
    if report.get('delivery_error'):
        return [record('delivery', error_category='DELIVERY_ERROR', delivery_status='UNKNOWN')]
    return []
