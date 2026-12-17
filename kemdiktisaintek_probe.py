"""Anonymous, read-only probe of the first two Kemdiktisaintek listing pages."""
from datetime import datetime, timezone
import json
import re

import requests

from kemdiktisaintek_diagnostics import (
    collect_steps, diagnostic_step, endpoint_fields, failure, note_attempt, note_response, record,
)
from kemdiktisaintek_prod_monitor import capture_window, validate_capture
from kemdiktisaintek_prod_parser import AnnouncementClient, FetchError, USER_AGENT
from kemdiktisaintek_prod_telegram import safe_pdf_url


def _check_pdf(client, url, identifier):
    with diagnostic_step('pdf', 'DETAIL_ERROR', announcement_uuid=identifier, **endpoint_fields(url)):
        if not client.robots.can_fetch(USER_AGENT, url):
            raise FetchError('ROBOTS_DISALLOWED')
        client.sleep(max(0, client.interval - (client.monotonic() - client.last_request)))
        client.last_request = client.monotonic()
        note_attempt(1)
        with client.session.get(url, headers={'User-Agent': USER_AGENT, 'Range': 'bytes=0-511',
                                              'Accept-Encoding': 'identity'},
                                timeout=(10, 30), allow_redirects=False, stream=True) as response:
            note_response(response)
            if response.status_code not in (200, 206):
                raise FetchError('PDF_HTTP_ERROR')
            if response.status_code != 206:
                raise ValueError('PDF_RANGE_NOT_HONORED')
            if response.headers.get('Content-Type', '').split(';', 1)[0].strip().lower() != 'application/pdf':
                raise FetchError('UNEXPECTED_CONTENT_TYPE')
            match = re.fullmatch(r'bytes 0-(\d{1,3})/([1-9]\d{0,18})', response.headers.get('Content-Range', ''))
            if not match or int(match[1]) != min(512, int(match[2])) - 1:
                raise ValueError('PDF_CONTENT_RANGE_INVALID')
            prefix = response.raw.read(512)
            note_response(response, size=len(prefix))
            if not prefix.startswith(b'%PDF-') or len(prefix) != int(match[1]) + 1:
                raise ValueError('PDF_PREFIX_INVALID')


def probe(client):
    """Use production parsing/validation without a state backend or a delivery gateway."""
    at = datetime.now(timezone.utc).isoformat()
    result = {'source': 'kemdiktisaintek', 'timestamp_utc': at,
              'capture_health': 'FAILED', 'pdf_status': 'NOT_CHECKED',
              'known_boundary': 'UNKNOWN', 'status': 'FAILED'}
    with collect_steps() as steps:
        try:
            capture = capture_window(client, at=at, pages=2, detail_budget=1, verify_prefix=True)
            with diagnostic_step('capture', 'CAPTURE_VALIDATION_ERROR'):
                validate_capture(capture)
        except Exception as exc:
            detail = failure(exc, capture_health='FAILED')
            steps[:] = [item for item in steps if 'error_category' not in item]
            steps.append(detail)
        else:
            coverage = capture.coverage
            result.update(capture_health='HEALTHY', **{key: coverage[key] for key in (
                'total_reported', 'captured_pages', 'listing_count', 'detail_count',
                'duplicate_uuid_count', 'cross_page_overlap_count', 'listing_order_valid',
                'boundary_reached', 'head_rechecked')})
            result['total_consistent'] = True
            result['status'] = 'HEALTHY'
            if not coverage['listing_order_valid']:
                steps.append(record('continuity', error_category='LISTING_ORDER_UNVERIFIED',
                                    capture_health='HEALTHY', listing_order_valid=False))
                result['status'] = 'DEGRADED'
            if coverage['duplicate_uuid_count']:
                result['status'] = 'DEGRADED'
            attachment = next(((item['id'], doc['url']) for item in capture.items
                               for doc in item.get('attachments', []) if doc.get('kind') == 'pdf'
                               and safe_pdf_url(doc['url']) and endpoint_fields(doc['url'])), None)
            if attachment is None:
                result['pdf_status'] = 'NO_OFFICIAL_PDF_IN_SAMPLE'
                result['status'] = 'DEGRADED'
            else:
                identifier, url = attachment
                try:
                    _check_pdf(client, url, identifier)
                except Exception:
                    result.update(pdf_status='FAILED', status='FAILED')
                else:
                    result['pdf_status'] = 'VERIFIED_RANGE'
    return {**result, 'steps': steps}


def main():
    with requests.Session() as session:
        session.trust_env = False  # Anonymous requests, including on machines with a netrc file.
        result = probe(AnnouncementClient(session=session))
    print('KEMDIKTISAINTEK_PROBE=' + json.dumps(result, sort_keys=True))
    return int(result['status'] == 'FAILED')


if __name__ == '__main__':
    raise SystemExit(main())
