"""Offline coverage for the launch burst acceptance gate."""
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID


spec = importlib.util.spec_from_file_location('staging_load', Path(__file__).parents[1] / 'staging_load.py')
staging_load = importlib.util.module_from_spec(spec)
spec.loader.exec_module(staging_load)


def test_burst_counts_late_and_unscored_reports_against_all_submissions():
    rows = [
        {'scan_id': str(UUID(int=i + 1)), 'scored': True, 'report_ms': 59_000,
         'attempts': [503, 200], 'cross_account_http': 404}
        for i in range(20)
    ]
    rows[0]['report_ms'] = 60_001
    assert staging_load.summarize_burst(rows)['passed']
    rows[1]['scored'] = False
    report = staging_load.summarize_burst(rows)
    assert report['timely_scored_reports'] == 18
    assert report['reports'] == 20
    assert report['scored_report_p95_ms'] == 60_001
    assert not report['passed']
    rows[1]['scored'] = True
    rows[2]['cross_account_http'] = 200
    assert not staging_load.summarize_burst(rows)['passed']


def test_burst_checks_expected_release_and_never_resubmits_accepted_scan(monkeypatch):
    digest = 'a' * 64
    scan_id = str(UUID(int=1))
    response_rows = iter([
        (SimpleNamespace(status_code=503, headers={'Retry-After': '0'}), {}),
        (SimpleNamespace(status_code=200), {'scan_id': scan_id}),
        (SimpleNamespace(status_code=200), {'risk_report': {
            'is_placeholder': False, 'availability': 'observed', 'release_manifest_sha256': digest,
        }}),
        (SimpleNamespace(status_code=404), {}),
    ])
    requests = []

    def capture(_session, method, url, token, _verify, _timeout, payload=None):
        requests.append((method, url, token, payload))
        return next(response_rows)

    monkeypatch.setattr(staging_load, 'request_json', capture)
    monkeypatch.setattr(staging_load.time, 'sleep', lambda _delay: None)
    result = staging_load.deep_scan('https://stage.test', 'https://fixture.test/?x=1', 'owner', 'other', True, digest)
    assert result['scored']
    assert result['cross_account_http'] == 404
    assert [r[0] for r in requests] == ['POST', 'POST', 'GET', 'GET']
    assert requests[0][3] == requests[1][3]
    assert requests[0][3]['url'].startswith('https://fixture.test/?x=1&scythe_load=')
    assert requests[2][1] == requests[3][1] == f'https://stage.test/api/scans/{scan_id}'
    assert [r[2] for r in requests] == ['owner', 'owner', 'owner', 'other']
