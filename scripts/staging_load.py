"""Run bounded HTTP load against an operator-controlled SCYTHE staging origin."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
from threading import Barrier
import time
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import requests


def request_json(session, method, url, token, verify, timeout, payload=None):
    response = session.request(
        method, url, headers={'Authorization': f'Bearer {token}'}, json=payload,
        timeout=(min(timeout, 5), timeout), verify=verify, allow_redirects=False,
    )
    try:
        body = response.json()
    except ValueError:
        body = {}
    return response, body if isinstance(body, dict) else {}


def deep_scan(base, fixture, token, other_token, verify, expected_release):
    started = time.monotonic()
    deadline = started + 60
    url = f'{fixture}{"&" if urlsplit(fixture).query else "?"}scythe_load={uuid4().hex}'
    attempts = []
    result = {'attempts': attempts, 'scan_id': None, 'report_ms': None,
              'scored': False, 'cross_account_http': None}
    with requests.Session() as session:
        session.trust_env = False
        try:
            for _ in range(5):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return result
                response, body = request_json(session, 'POST', base + '/api/scans/full',
                                              token, verify, remaining, {'url': url})
                attempts.append(response.status_code)
                if response.status_code in (200, 202):
                    try:
                        result['scan_id'] = str(UUID(body['scan_id']))
                    except (ValueError, TypeError, KeyError, AttributeError):
                        return result
                    break
                retry = response.headers.get('Retry-After', '')
                if response.status_code not in (429, 503) or not retry.isascii() or not retry.isdecimal() or len(retry) > 2:
                    return result
                delay = int(retry) + 0.25 + (int(url[-2:], 16) / 256)
                if time.monotonic() + delay >= deadline:
                    return result
                time.sleep(delay)
            if result['scan_id'] is None:
                return result

            report_url = f'{base}/api/scans/{result["scan_id"]}'
            while (remaining := deadline - time.monotonic()) > 0:
                response, body = request_json(session, 'GET', report_url, token, verify, min(remaining, 8))
                if response.status_code != 200:
                    result['report_http'] = response.status_code
                    return result
                report = body.get('risk_report')
                if isinstance(report, dict) and report:
                    result['report_ms'] = (time.monotonic() - started) * 1000
                    result['scored'] = (
                        report.get('is_placeholder') is False
                        and report.get('availability') == 'observed'
                        and report.get('release_manifest_sha256') == expected_release
                    )
                    break
                if 'failed' in str(body.get('status', '')):
                    return result
                time.sleep(min(1, max(0, deadline - time.monotonic())))

            response, _ = request_json(session, 'GET', report_url, other_token, verify, 8)
            result['cross_account_http'] = response.status_code
        except requests.RequestException as exc:
            result['error'] = type(exc).__name__
    return result


def summarize_burst(rows):
    durations = sorted(row['report_ms'] for row in rows if row['scored'] and row['report_ms'] is not None)
    timely = sum(duration <= 60_000 for duration in durations)
    percentile_index = math.ceil(0.95 * len(rows)) - 1
    admitted = [row for row in rows if row['scan_id']]
    return {
        'submitted': len(rows),
        'accepted': len(admitted),
        'reports': sum(row['report_ms'] is not None for row in rows),
        'timely_scored_reports': timely,
        'missing_or_late_scored_reports': len(rows) - timely,
        'scored_report_p95_ms': round(durations[percentile_index], 2) if 0 <= percentile_index < len(durations) else None,
        'status_counts': dict(Counter(str(code) for row in rows for code in row['attempts'])),
        'passed': (
            len(rows) == 20 and timely >= 19
            and len({row['scan_id'] for row in admitted}) == len(admitted)
            and all(row['cross_account_http'] == 404 for row in admitted)
        ),
    }


def write_result(path, result):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open('x', encoding='utf-8') as output:
        json.dump(result, output, indent=2)
        output.write('\n')
    print(json.dumps(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--confirm-staging', action='store_true', required=True)
    parser.add_argument('--fixture-url', action='append', help='Operator-controlled public fixture. Repeat to rotate targets.')
    parser.add_argument('--tokens-file', type=Path, help='Ignored JSON array of staging bearer tokens')
    parser.add_argument('--requests', type=int, default=50)
    parser.add_argument('--concurrency', type=int, default=4)
    parser.add_argument('--ca-bundle', type=Path)
    parser.add_argument('--deep-burst', action='store_true', help='Evaluate one 20-user deep launch burst')
    parser.add_argument('--release-manifest-sha256', help='Expected qualified release manifest digest for --deep-burst')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    origin = urlsplit(args.origin)
    if (origin.scheme != 'https' or not origin.hostname or origin.username or origin.password
            or origin.path not in ('', '/') or origin.query or origin.fragment):
        parser.error('origin must be a dedicated HTTPS staging origin')
    if not 1 <= args.concurrency <= min(args.requests, 64) or args.requests > 10_000:
        parser.error('use 1–64 concurrent clients and at most 10,000 requests')
    if bool(args.tokens_file) != bool(args.fixture_url):
        parser.error('mixed load requires both the test fixture and the staging tokens file')
    for url in args.fixture_url or []:
        fixture = urlsplit(url)
        if fixture.scheme != 'https' or not fixture.hostname or fixture.username or fixture.password or fixture.fragment:
            parser.error('test fixtures must be HTTPS URLs without credentials or fragments')
    tokens = [None]
    if args.tokens_file:
        tokens = json.loads(args.tokens_file.read_text(encoding='utf-8'))
        if not isinstance(tokens, list) or not tokens or not all(isinstance(t, str) and t.strip() for t in tokens):
            parser.error('provide a nonempty JSON array of staging tokens')
    verify = os.fspath(args.ca_bundle) if args.ca_bundle else True
    base = args.origin.rstrip('/')
    if args.deep_burst:
        digest = args.release_manifest_sha256 or ''
        if not args.tokens_file or len(tokens) != 20 or len(set(tokens)) != 20:
            parser.error('the deep burst requires exactly 20 distinct tokens from different staging accounts')
        if len(digest) != 64 or any(c not in '0123456789abcdef' for c in digest):
            parser.error('the deep burst requires a lowercase release manifest SHA-256 digest')
        if args.output.exists():
            parser.error('output already exists')
        ready = Barrier(20)

        def submit(index):
            ready.wait(timeout=10)
            return deep_scan(base, args.fixture_url[index % len(args.fixture_url)], tokens[index],
                             tokens[(index + 1) % 20], verify, digest)

        with ThreadPoolExecutor(20) as executor:
            rows = list(executor.map(submit, range(20)))
        burst = summarize_burst(rows)
        write_result(args.output, {'profile': 'deep_burst', 'release_manifest_sha256': digest, **burst})
        return int(not burst['passed'])
    if args.release_manifest_sha256:
        parser.error('--release-manifest-sha256 requires --deep-burst')

    def request(index):
        route_index, client_index = divmod(index, len(tokens))
        token = tokens[client_index]
        route = ('history', 'quick', 'quick', 'history', 'full')[route_index % 5] if token else 'health'
        method, suffix = {
            'health': ('GET', '/nginx-health'), 'history': ('GET', '/api/scans?limit=10'),
            'quick': ('POST', '/api/scans/quick'), 'full': ('POST', '/api/scans/full'),
        }[route]
        headers = {'Authorization': f'Bearer {token}'} if token else {}
        payload = {'url': args.fixture_url[(route_index // 5 + client_index) % len(args.fixture_url)]} if method == 'POST' else None
        started = time.monotonic()
        try:
            with requests.Session() as session:
                session.trust_env = False
                response = session.request(method, base + suffix, json=payload, headers=headers,
                                           timeout=(5, 100 if route == 'full' else 20),
                                           verify=verify, allow_redirects=False)
                status = str(response.status_code)
        except requests.RequestException as exc:
            status = type(exc).__name__
        return route, status, (time.monotonic() - started) * 1000

    started = time.monotonic()
    with ThreadPoolExecutor(args.concurrency) as executor:
        results = list(executor.map(request, range(args.requests)))
    elapsed = time.monotonic() - started
    routes = {}
    unexpected = 0
    for route in sorted({row[0] for row in results}):
        rows = [(status, ms) for name, status, ms in results if name == route]
        statuses = Counter(status for status, _ in rows)
        durations = sorted(ms for _, ms in rows)
        routes[route] = {'statuses': dict(statuses), **{
            f'p{p}_ms': round(durations[math.ceil(p / 100 * len(rows)) - 1], 2) for p in (50, 95, 99)
        }}
        allowed = {'200', '202'} if route != 'full' else {'200', '202', '429', '503'}
        unexpected += sum(count for status, count in statuses.items() if status not in allowed)
    result = {'profile': 'mixed_http' if args.tokens_file else 'health_only',
              'requests': args.requests, 'concurrency': args.concurrency,
              'seconds': round(elapsed, 3), 'requests_per_second': round(args.requests / elapsed, 2),
              'unexpected_responses': unexpected, 'routes': routes}
    write_result(args.output, result)
    return int(bool(unexpected))


if __name__ == '__main__':
    raise SystemExit(main())
