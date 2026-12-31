"""Phase-1 protection regressions against the FCA API, worker and PostgreSQL."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import json
import os
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from psycopg.errors import CheckViolation, InsufficientPrivilege

from backend import acquisitions, evidence, oauth
from backend.acquisition_provenance import account_guard, inventory_findings
from backend.db import connect
from providers.acquisition import WebProvider
from test_acquisitions import enqueue, row, storage
from test_phase1 import client, migration_connection, new_case, synthetic_database


class MicrosoftSource(WebProvider):
    def __init__(self, job, user='source-A', drive='drive-A', initial=False,
                 gaps=(), recover=(), crash=False):
        super().__init__('microsoft', job['case_id'], job['account_id'])
        self.job = job
        self.user = user
        self.drive = drive
        self.initial = initial
        self.gaps = gaps
        self.recover = recover
        self.crash = crash
        self.inventory_calls = 0
        self.downloads = []

    def identity(self):
        return {'id': self.user, 'drive_id': self.drive, 'drive_type': 'business'}

    def json(self, url):
        self.inventory_calls += 1
        if '/synthetic-next' in url:
            if self.crash:
                os._exit(77)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                with connect() as db:
                    done = db.execute(
                        "SELECT 1 FROM acquisition_files WHERE acquisition_id=%s AND source_id='first' AND status='completed'",
                        (self.job['id'],),
                    ).fetchone()
                if done:
                    raise evidence.StorageError('Synthetischer Abbruch bei weiterer Erfassung.')
                time.sleep(.05)
            raise AssertionError('Synthetic first file did not finish')
        assert '/me/drive/root/children' in url
        entries = [{'id': key, 'name': key, 'remoteItem': {}} for key in self.gaps]
        entries.extend({'id': key, 'name': key, 'size': 1}
                       for key in [*self.recover, 'first' if self.initial else 'next'])
        if self.crash:
            entries = entries[:-1]
        result = {'value': entries}
        if self.initial:
            result['@odata.nextLink'] = self.base + '/synthetic-next'
        return result

    def download(self, record, target, reserve, progress):
        self.downloads.append(record['source_id'])
        target.write_bytes(self.user[-1:].encode())
        progress(1)


def microsoft(monkeypatch):
    monkeypatch.setattr(oauth, 'status', lambda *_: {'connection_status': 'connected'})
    c = client()
    case = new_case(c)
    base = '/api/cases/' + case['id']
    account = c.post(base + '/cloud-accounts', json={'provider': 'microsoft', 'label': 'Synthetic'})
    assert account.status_code == 201
    return c, base, base + '/cloud-accounts/' + account.json()['id']


def use_source(monkeypatch, source):
    @contextmanager
    def open_source(*args):
        yield source
    monkeypatch.setattr(acquisitions, 'open_provider', open_source)


def pause_first(monkeypatch, job, **kwargs):
    source = MicrosoftSource(job, initial=True, **kwargs)
    use_source(monkeypatch, source)
    acquisitions.run_job(job['id'])
    assert row(job)['status'] == 'paused'
    return source


def resume_path(base, job):
    return f"{base}/acquisitions/{job['id']}/resume"


def files_and_reports(job):
    root = evidence.root() / row(job)['directory']
    return {str(path.relative_to(root)): path.read_bytes()
            for path in root.rglob('*') if path.is_file()}


def read_report(job):
    return json.loads(files_and_reports(job)['_FCA/Sicherungsbericht.json'])


def findings(job):
    with connect() as db:
        return inventory_findings(db, job['id'])


@pytest.mark.parametrize('user,drive', [('source-B','drive-A'), ('source-A','drive-B'), ('','drive-A')])
def test_resume_refuses_wrong_or_unproven_source_before_access(storage, monkeypatch, user, drive):
    c, base, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    pause_first(monkeypatch, job)
    snapshot = files_and_reports(job)
    assert any(name.startswith('Daten/') for name in snapshot)
    with connect() as db:
        previous = db.execute('SELECT * FROM acquisition_files WHERE acquisition_id=%s', (job['id'],)).fetchall()
    assert c.post(resume_path(base, job), json={}).status_code == 200
    changed = MicrosoftSource(job, user=user, drive=drive)
    use_source(monkeypatch, changed)
    acquisitions.run_job(job['id'])
    current = row(job)
    assert current['status'] == 'failed' and current['source_blocked']
    assert current['source_identity']['id'] == current['account_identity']['id'] == 'source-A'
    assert not changed.inventory_calls and not changed.downloads
    assert files_and_reports(job) == snapshot
    assert read_report(job)['konto']['kennung']['id'] == 'source-A'
    with connect() as db:
        assert db.execute('SELECT * FROM acquisition_files WHERE acquisition_id=%s', (job['id'],)).fetchall() == previous
    assert c.post(resume_path(base, job), json={}).status_code == 409


def test_same_source_resume_persists_gaps_and_deduplicates_findings(storage, monkeypatch):
    c, base, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    pause_first(monkeypatch, job, gaps=('linked1','linked2','linked1'))
    paused = findings(job)
    assert [item['object_id'] for item in paused] == ['linked1','linked2']
    assert read_report(job)['umfangsbilanz']['provider_inventory']['unresolved'] == 2
    assert c.post(resume_path(base,job), json={}).status_code == 200
    current = MicrosoftSource(job, gaps=('linked2',))
    use_source(monkeypatch, current)
    acquisitions.run_job(job['id'])
    assert current.downloads == ['next']
    assert row(job)['status'] == 'incomplete'
    assert findings(job) == paused
    report = read_report(job)
    assert report['inventarbefunde']['quellbindung'] == row(job)['source_identity']
    assert report['inventar_abgeschlossen'] and not report['umfangsbilanz']['inventory_verified']
    assert [item['object_id'] for item in report['inventarbefunde']['befunde']] == ['linked1','linked2']
    assert report['umfangsbilanz']['provider_inventory'] == {
        'unsupported_objects':2,'inaccessible_queries':0,'findings':2,'unresolved':2,'resolved':0,
    }
    previous = files_and_reports(job)
    later_job = enqueue(c, account + '/acquisitions')
    use_source(monkeypatch, MicrosoftSource(later_job))
    acquisitions.run_job(later_job['id'])
    assert row(later_job)['status'] == 'completed'
    assert findings(later_job) == []
    assert files_and_reports(job) == previous


def test_later_verified_object_documents_resolution(storage, monkeypatch):
    c, base, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    pause_first(monkeypatch, job, gaps=('linked',))
    original, = findings(job)
    assert c.post(resume_path(base,job), json={}).status_code == 200
    use_source(monkeypatch, MicrosoftSource(job, recover=('linked',)))
    acquisitions.run_job(job['id'])
    assert row(job)['status'] == 'completed'
    resolved, = findings(job)
    assert resolved['id'] == original['id']
    assert resolved['discovered_at'] == original['discovered_at']
    assert resolved['resolved_at'] > resolved['discovered_at']
    assert resolved['status'] == 'geklärt'
    assert resolved['verification_sha256'] == sha256(b'A').hexdigest()
    report = read_report(job)
    assert not report['einschraenkungen']
    assert report['umfangsbilanz']['inventory_verified']
    assert report['umfangsbilanz']['provider_inventory']['resolved'] == 1


def test_hard_crash_after_discovery_and_fresh_worker_check(storage, monkeypatch):
    c, base, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    program = """
from contextlib import contextmanager
from backend import acquisitions, evidence, oauth
from test_acquisition_provenance import MicrosoftSource
from test_acquisitions import row
from sys import argv

job = row({'id': argv[1]})
mode = argv[2]
@contextmanager
def source(*args):
    yield MicrosoftSource(job, initial=mode=='crash', crash=mode=='crash',
                          gaps=('linked',) if mode=='crash' else ())
acquisitions.open_provider = source
evidence.space = lambda *_: None
oauth.load = lambda *_: {}
if mode == 'crash':
    acquisitions.run_job(argv[1])
else:
    acquisitions.main()
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((os.getcwd(), os.path.abspath('tests'), os.environ.get('PYTHONPATH',''))))
    args = [sys.executable, '-c', program, job['id']]
    assert subprocess.run([*args,'crash'], env=env, timeout=15).returncode == 77
    assert row(job)['status'] == 'running'
    recorded, = findings(job)
    assert recorded['object_id'] == 'linked' and recorded['status'] == 'offen'
    # A new coordinator resets the abandoned running job and processes it.
    process = subprocess.Popen([*args,'restart'],env=env)
    try:
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline and row(job)['status'] not in ('incomplete','failed','completed'):
            assert process.poll() is None
            time.sleep(.05)
        assert row(job)['status'] == 'incomplete'
        assert findings(job) == [recorded]
        assert read_report(job)['inventarbefunde']['befunde'][0]['object_id'] == 'linked'
    finally:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def test_fresh_worker_revalidates_source_after_api_resume(storage, monkeypatch):
    c, base, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    pause_first(monkeypatch, job)
    previous = files_and_reports(job)
    assert c.post(resume_path(base, job), json={}).status_code == 200
    program = """
from contextlib import contextmanager
from sys import argv
from backend import acquisitions, evidence
from test_acquisition_provenance import MicrosoftSource
from test_acquisitions import row

# The storage fixture's free-space stub does not reach this fresh process. The
# 32 MiB test tmpfs would pause the run before its source is ever compared.
evidence.space = lambda *_: None
fixture = MicrosoftSource(row({'id': argv[1]}), user='source-B')
@contextmanager
def source(*args):
    yield fixture
acquisitions.open_provider = source
acquisitions.run_job(argv[1])
assert not fixture.inventory_calls and not fixture.downloads
"""
    env = dict(os.environ, PYTHONPATH=os.pathsep.join((os.getcwd(), os.path.abspath('tests'), os.environ.get('PYTHONPATH',''))))
    subprocess.run([sys.executable,'-c',program,job['id']],env=env,timeout=15,check=True)
    current = row(job)
    assert current['source_blocked'], current['reason']
    assert current['status'] == 'failed'
    assert current['source_identity']['id'] == 'source-A'
    assert files_and_reports(job) == previous


@pytest.mark.parametrize('via_api', [True, False])
def test_historical_source_is_never_adopted(storage, monkeypatch, via_api):
    c, base, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    with migration_connection() as db:
        historic = db.execute("""
            INSERT INTO acquisitions(case_id,account_id,category,requested_by,
                operator_initials,directory,status,source_identity,account_identity,started_at)
            SELECT case_id,account_id,category,requested_by,operator_initials,
                directory||'_legacy','failed',NULL,'{"id":"legacy-display-only"}',now()
            FROM acquisitions WHERE id=%s RETURNING id
        """, (job['id'],)).fetchone()
    source = MicrosoftSource(job)
    use_source(monkeypatch, source)
    if via_api:
        assert c.post(resume_path(base,historic), json={}).status_code == 409
    else:
        with migration_connection() as db:
            db.execute("UPDATE acquisitions SET status='failed' WHERE id=%s", (job['id'],))
            db.execute("UPDATE acquisitions SET status='queued' WHERE id=%s", (historic['id'],))
        acquisitions.run_job(historic['id'])
    current = row(historic)
    assert current['source_blocked'] and current['status'] == 'failed'
    assert current['source_identity'] is None and current['account_identity'] == {'id':'legacy-display-only'}
    assert not source.inventory_calls and not source.downloads


def test_reauthorization_and_competing_resumes_cannot_change_source(storage, monkeypatch, tmp_path):
    c, base, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    pause_first(monkeypatch, job)
    monkeypatch.setenv('FCA_OAUTH_CONFIG_FILE',str(tmp_path / 'absent.json'))
    oauth.save_configuration('microsoft','synthetic-client','synthetic-config','https://fca.test/api/oauth/callback')
    state = c.post(account + '/oauth/begin', json={})
    assert state.status_code == 200
    query = parse_qs(urlsplit(state.json()['url']).query)
    monkeypatch.setattr(oauth,'exchange',lambda *_: {
        'access_token':'synthetic-reconnected','refresh_token':'synthetic-refresh','expires_in':3600,
    })
    body = {'case_id':job['case_id'],'account_id':job['account_id'],'state':query['state'][0],'code':'synthetic'}
    with account_guard(job['account_id']) as held:
        assert held
        assert c.post('/api/oauth/complete',json=body).status_code == 409
    assert c.post('/api/oauth/complete',json=body).status_code == 200
    peers = [c,client()]
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(lambda peer:peer.post(resume_path(base,job),json={}).status_code,peers))
    assert sorted(statuses) == [200,409]
    changed = MicrosoftSource(job,user='source-B')
    use_source(monkeypatch,changed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(acquisitions.run_job,[job['id']]*2))
    assert row(job)['source_blocked']
    assert not changed.inventory_calls and not changed.downloads


def test_database_refuses_rebinding_completion_and_invalid_resolution(storage, monkeypatch):
    c, _, account = microsoft(monkeypatch)
    job = enqueue(c, account + '/acquisitions')
    pause_first(monkeypatch,job,gaps=('linked',))
    gap, = findings(job)
    checks = [
        (CheckViolation,"UPDATE acquisitions SET source_identity='{}' WHERE id=%s",(job['id'],)),
        (CheckViolation,"UPDATE acquisitions SET account_identity='{}' WHERE id=%s",(job['id'],)),
        (CheckViolation,"UPDATE acquisitions SET status='completed',inventory_complete=true WHERE id=%s",(job['id'],)),
        (InsufficientPrivilege,"DELETE FROM acquisition_inventory_gaps WHERE id=%s",(gap['id'],)),
        (CheckViolation,"INSERT INTO acquisition_inventory_resolutions(gap_id,file_id,sha256) SELECT %s,id,sha256 FROM acquisition_files WHERE acquisition_id=%s", (gap['id'],job['id'])),
    ]
    for kind, sql, args in checks:
        with pytest.raises(kind), connect() as db:
            db.execute(sql,args)
