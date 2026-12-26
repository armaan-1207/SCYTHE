"""Run bounded HTTP load against an operator-controlled SCYTHE staging origin."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import time
from urllib.parse import urlsplit

import requests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--confirm-staging', action='store_true', required=True)
    parser.add_argument('--fixture-url', action='append', help='Operator-controlled public fixture. Repeat to rotate targets.')
    parser.add_argument('--tokens-file', type=Path, help='Ignored JSON array of staging bearer tokens')
    parser.add_argument('--requests', type=int, default=50)
    parser.add_argument('--concurrency', type=int, default=4)
    parser.add_argument('--ca-bundle', type=Path)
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
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(result, output, indent=2)
        output.write('\n')
    print(json.dumps(result))
    return int(bool(unexpected))


if __name__ == '__main__':
    raise SystemExit(main())
