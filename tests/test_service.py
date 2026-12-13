import hashlib
import io
import signal
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from server import jobs, keygen, worker
from server.main import app, base


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('MEDINS_DB', str(tmp_path / 'test.sqlite3'))
    monkeypatch.setenv('MEDINS_API_KEY', 'a' * 32)
    monkeypatch.setenv('MEDINS_CLIENT_HASHES', hashlib.sha256(b'b' * 32).hexdigest())
    with TestClient(app) as session:
        assert session.get('/health').status_code == 200
        assert session.get('/ready').status_code == 503
        session.headers['X-API-Key'] = 'a' * 32
        yield session


def upload(client, person='p1', data=None):
    if data is None:
        buffer = io.BytesIO()
        Image.new('RGB', (30, 30), 'white').save(buffer, 'PNG')
        data = buffer.getvalue()
    return client.post(base, data={'request_id': 'req1', 'person_id': person},
                       files={'files': ('private.png', data, 'image/png')})


def test_lifecycle(client, monkeypatch):
    assert client.get('/ready').status_code == 503
    jobs.maintain()
    assert client.get('/ready').status_code == 200
    assert upload(client, data=b'bad').status_code == 422
    response = upload(client)
    assert response.status_code == 202
    assert upload(client).json() == response.json()
    assert upload(client, person='p2').status_code == 409
    url = base + '/' + response.json()['task_id']
    assert client.get(url + '/result').status_code == 409
    calls = []
    monkeypatch.setattr(worker.Runner, '_parse', lambda *args: calls.append(True) or '')
    monkeypatch.setattr(worker.Runner, '_parse_std', lambda *args: calls.append(True) or '')
    assert jobs.run_next(worker.recognize)
    assert not calls
    assert client.get(url).json()['completed_images'] == 1
    result = client.get(url + '/result').json()['result']
    assert result['person']['person_id'] == 'p1'
    assert result['per_image'][0]['status']['process'] == 'skipped'
    assert 'private.png' not in str(result)
    with jobs.database() as db:
        assert not db.execute('SELECT * FROM images').fetchall()
    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404


def test_recovery_failure_and_expiry(client, monkeypatch):
    monkeypatch.delenv('RESULT_RETENTION_SECONDS', raising=False)
    url = base + '/' + upload(client).json()['task_id']
    with jobs.database() as db:
        db.execute("UPDATE jobs SET status='processing'")
    assert client.delete(url).status_code == 409
    jobs.recover()
    assert client.get(url).json()['status'] == 'queued'

    def fail(*args):
        raise RuntimeError('private')

    assert jobs.run_next(fail)
    assert client.get(url).json()['status'] == 'failed'
    with jobs.database() as db:
        assert not db.execute('SELECT * FROM images').fetchall()
        finished = db.execute('SELECT finished FROM jobs').fetchone()[0]
    monkeypatch.setattr(jobs.time, 'time', lambda: finished + 14399)
    jobs.maintain()
    assert client.get(url).status_code == 200
    monkeypatch.setattr(jobs.time, 'time', lambda: finished + 14400)
    jobs.maintain()
    assert client.get(url).status_code == 404


def test_upload_and_queue_limits(client):
    files = [('files', ('sample.png', b'data'))] * 51
    assert client.post(base, files=files).status_code == 400
    first = upload(client).json()['task_id']
    for index in range(49):
        jobs.enqueue(str(index), 'person', 'digest', [('a.png', b'data')])
    assert upload(client).json()['task_id'] == first
    with jobs.database() as db:
        db.execute("UPDATE jobs SET request_id='other', status='processing' WHERE task_id=?", (first,))
    assert upload(client).status_code == 429


def test_parallel_claims(client):
    barrier = Barrier(4, timeout=10)
    seen = []

    def recognize(person, images, progress):
        seen.append(person)
        barrier.wait()
        return {}

    for index in range(4):
        jobs.enqueue(str(index), str(index), 'digest', [('a.png', b'data')])
    with ThreadPoolExecutor(4) as pool:
        futures = [pool.submit(jobs.run_next, recognize) for _ in range(4)]
        assert all(future.result() for future in futures)
    assert sorted(seen) == ['0', '1', '2', '3']
    with jobs.database() as db:
        assert db.execute("SELECT count(*) FROM jobs WHERE status='completed'").fetchone()[0] == 4


def test_client_isolation(client):
    first = upload(client).json()['task_id']
    client.headers['X-API-Key'] = 'b' * 32
    second = upload(client).json()['task_id']
    assert first != second
    assert client.get(base + '/' + first).status_code == 404
    assert client.get(base + '/' + first + '/result').status_code == 404
    assert client.delete(base + '/' + first).status_code == 404
    assert client.get(base + '/' + second).status_code == 200
    client.headers['X-API-Key'] = 'a' * 32
    assert client.delete(base + '/' + second).status_code == 404


def test_fifty_images(client):
    buffer = io.BytesIO()
    Image.new('RGB', (30, 30)).save(buffer, 'PNG')
    files = [('files', ('sample.png', buffer.getvalue()))] * 50
    response = client.post(base, files=files, data={'person_id': 'p', 'request_id': 'full'})
    assert response.status_code == 202
    assert response.json()['total_images'] == 50


def test_live_client_keys(client):
    first = keygen.manage('issue', 'partner')
    with pytest.raises(ValueError):
        keygen.manage('issue', 'partner')
    client.headers['X-API-Key'] = first
    url = base + '/' + upload(client).json()['task_id']
    second = keygen.manage('rotate', 'partner')
    assert client.get(url).status_code == 401
    client.headers['X-API-Key'] = second
    assert client.get(url).status_code == 200
    keygen.manage('revoke', 'partner')
    assert client.get(url).status_code == 401
    client.headers['X-API-Key'] = keygen.manage('issue', 'partner')
    assert client.get(url).status_code == 404


def test_init_preserves_secrets(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('MINERU_TOKEN', 'test-token')
    keygen.initialize_env()
    content = (tmp_path / '.env').read_text()
    assert 'MINERU_TOKEN=test-token' in content
    assert len(content.splitlines()[0].split('=')[1]) == 64
    with pytest.raises(ValueError):
        keygen.initialize_env()
    assert (tmp_path / '.env').read_text() == content


def test_ready_without_key(client, monkeypatch, tmp_path):
    client.headers.clear()
    jobs.maintain()
    assert client.get('/ready').json() == {'ready': True}
    with jobs.database() as db:
        db.execute('UPDATE heartbeat SET updated=0')
    assert client.get('/ready').status_code == 503
    monkeypatch.setenv('MEDINS_DB', str(tmp_path))
    response = client.get('/ready')
    assert response.status_code == 503 and response.json() == {'ready': False}


def test_concurrent_startup(tmp_path, monkeypatch):
    monkeypatch.setenv('MEDINS_DB', str(tmp_path / 'startup.db'))
    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(jobs.initialize) for index in range(2)]
        for future in futures:
            future.result()
    with jobs.database() as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'


def test_migrate_and_bound_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv('MEDINS_DB', str(tmp_path / 'old.db'))
    monkeypatch.setenv('JOB_MAX_ATTEMPTS', '2')
    with jobs.database() as db:
        db.execute('CREATE TABLE jobs(task_id TEXT, status TEXT, completed_images INTEGER, finished REAL, result TEXT)')
        db.execute("INSERT INTO jobs(task_id,status) VALUES('task','processing')")
    jobs.initialize()
    jobs.initialize()
    with jobs.database() as db:
        assert db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert db.execute('PRAGMA synchronous').fetchone()[0] == 1
        assert db.execute('PRAGMA busy_timeout').fetchone()[0] > 0
        db.execute("INSERT INTO images VALUES('task','sample',?)", (b'data',))
    jobs.recover()
    assert jobs.claim() == ('task', 2)
    jobs.finish('task', 1, result='{}')
    jobs.recover()
    assert jobs.claim() is None
    with jobs.database() as db:
        row = db.execute('SELECT status,error,attempts FROM jobs').fetchone()
        assert tuple(row) == ('failed', 'Attempt limit reached', 2)
        assert not db.execute('SELECT * FROM images').fetchall()


def test_finish_retries_lock(client, monkeypatch):
    upload(client)
    claimed = jobs.claim()
    original = jobs.database
    attempts = []

    def locked_once():
        attempts.append(True)
        if len(attempts) == 1:
            raise sqlite3.OperationalError('database is locked')
        return original()

    monkeypatch.setattr(jobs, 'database', locked_once)
    jobs.finish(*claimed, result='{}')
    assert len(attempts) == 2
    assert client.get(base + '/' + claimed[0]).json()['status'] == 'completed'


def test_timeout_kills_group_and_rejects_late_write(client, monkeypatch):
    task = upload(client).json()['task_id']
    monkeypatch.setenv('JOB_TIMEOUT_SECONDS', '0')
    killed = []

    class Process:
        pid = 123

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def poll(self):
            return None

    monkeypatch.setattr(worker.subprocess, 'Popen', lambda *args, **kwargs: Process())
    monkeypatch.setattr(worker.os, 'killpg', lambda pid, sig: killed.append(pid), raising=False)
    monkeypatch.setattr(signal, 'SIGKILL', 9, raising=False)
    worker.consume(worker.Shutdown())
    assert killed == [123]
    jobs.finish(task, 1, result='{}')
    row = client.get(base + '/' + task).json()
    assert row['status'] == 'failed' and row['error'] == 'Job timeout'
    with jobs.database() as db:
        assert not db.execute('SELECT * FROM images').fetchall()


def test_graceful_stop_and_loop_errors(client, monkeypatch, caplog):
    monkeypatch.setenv('TASK_WORKERS', '1')
    shutdown = worker.Shutdown()
    first = upload(client).json()['task_id']
    jobs.enqueue('other', 'p', 'd', [('sample', b'data')])
    original = jobs.claim
    calls = []

    def claim(stopping):
        calls.append(True)
        if len(calls) == 1:
            raise RuntimeError('transient')
        return original(stopping)

    def supervise(task, attempt, control):
        control.stop(signal.SIGTERM, None)
        assert control.deadline > time.monotonic()
        return '{}', None

    monkeypatch.setattr(jobs, 'claim', claim)
    monkeypatch.setattr(worker, 'supervise', supervise)
    worker.serve(shutdown)
    assert 'Worker task failed' in caplog.text and len(calls) == 2
    assert client.get(base + '/' + first).json()['status'] == 'completed'
    assert original()[1] == 1


def test_missing_token(monkeypatch, caplog):
    def missing():
        raise RuntimeError('private')

    monkeypatch.setattr(worker, 'load_token', missing)
    assert worker.main() == 2
    assert 'MINERU_TOKEN' in caplog.text and 'private' not in caplog.text


def test_decode_and_dimension_limits(client):
    buffer = io.BytesIO()
    Image.new('RGB', (128, 128)).save(buffer, 'JPEG')
    assert upload(client, data=buffer.getvalue()[:-40]).status_code == 422
    buffer = io.BytesIO()
    Image.new('RGB', (128, 128)).save(buffer, 'PNG')
    raw_png = buffer.getvalue()
    assert upload(client, data=raw_png[:-40]).status_code == 422
    # Corrupt IDAT CRC while keeping pixel data decodable (verify() catches this)
    idat = raw_png.index(b'IDAT')
    length = int.from_bytes(raw_png[idat - 4:idat], 'big')
    crc_pos = idat + 4 + length
    corrupted_crc = bytearray(raw_png)
    corrupted_crc[crc_pos] ^= 0xFF
    assert upload(client, data=bytes(corrupted_crc)).status_code == 422
    buffer = io.BytesIO()
    Image.new('L', (32769, 1)).save(buffer, 'PNG')
    assert upload(client, data=buffer.getvalue()).status_code == 413
    with jobs.database() as db:
        assert not db.execute('SELECT * FROM jobs').fetchall()
        indexes = {row['name'] for row in db.execute("PRAGMA index_list('images')")}
        assert 'idx_images_task_id' in indexes


@pytest.mark.parametrize('legacy', [True, False])
def test_static_key_rotation(tmp_path, monkeypatch, legacy):
    monkeypatch.setenv('MEDINS_DB', str(tmp_path / 'static.db'))
    monkeypatch.setenv('MEDINS_API_KEY', 'a' * 32)
    digest = hashlib.sha256(b'b' * 32).hexdigest()
    client_id = digest if legacy else 'partner01'
    monkeypatch.setenv('MEDINS_CLIENT_HASHES', digest if legacy else client_id + ':' + digest)
    with TestClient(app) as session:
        session.headers['X-API-Key'] = 'b' * 32
        url = base + '/' + upload(session).json()['task_id']
    monkeypatch.setenv('MEDINS_CLIENT_HASHES', client_id + ':' + hashlib.sha256(b'c' * 32).hexdigest())
    with TestClient(app) as session:
        session.headers['X-API-Key'] = 'b' * 32
        assert session.get(url).status_code == 401
        session.headers['X-API-Key'] = 'c' * 32
        assert session.get(url).status_code == 200
        assert session.delete(url).status_code == 204
        with jobs.database() as db:
            assert not db.execute('SELECT * FROM images').fetchall()


def test_retention(client, monkeypatch):
    monkeypatch.setenv('IMAGE_RETENTION_SECONDS', '10')
    monkeypatch.setenv('RESULT_RETENTION_SECONDS', '20')
    url = base + '/' + upload(client).json()['task_id']
    with jobs.database() as db:
        db.execute('UPDATE jobs SET created=?', (time.time() - 11,))
    assert jobs.claim() is None
    jobs.maintain()
    assert client.get(url).json()['error'] == 'Image expired'
    with jobs.database() as db:
        assert not db.execute('SELECT * FROM images').fetchall()
        db.execute('UPDATE jobs SET finished=?', (time.time() - 21,))
    jobs.maintain()
    assert client.get(url).status_code == 404
