import json
import logging
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from functools import wraps


@contextmanager
def database():
    connection = sqlite3.connect(os.environ.get("MEDINS_DB", "jobs.sqlite3"), timeout=2)
    connection.row_factory = sqlite3.Row
    try:
        with connection:
            connection.execute('PRAGMA busy_timeout=2000')
            connection.execute('PRAGMA synchronous=NORMAL')
            connection.execute("PRAGMA secure_delete=ON")
            yield connection
    finally:
        connection.close()


def retry_busy(operation):
    @wraps(operation)
    def run(*args, **kwargs):
        for retry in range(4):
            try:
                return operation(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if retry == 3 or not any(word in str(exc).lower() for word in ('locked', 'busy')):
                    raise
                time.sleep(0.1 * 2 ** retry)
    return run


@retry_busy
def initialize():
    with database() as db:
        if db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
            raise RuntimeError('SQLite WAL required')
        db.executescript('''
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS jobs (
                task_id TEXT PRIMARY KEY, request_id TEXT UNIQUE, person_id TEXT,
                digest TEXT, status TEXT, total_images INTEGER, completed_images INTEGER DEFAULT 0,
                result TEXT, finished REAL, attempts INTEGER NOT NULL DEFAULT 0, error TEXT, created REAL
            );
            CREATE TABLE IF NOT EXISTS images (task_id TEXT, name TEXT, data BLOB);
            CREATE INDEX IF NOT EXISTS idx_images_task_id ON images(task_id);
            CREATE TABLE IF NOT EXISTS heartbeat (id INTEGER PRIMARY KEY, updated REAL);
            CREATE TABLE IF NOT EXISTS clients (
                name TEXT PRIMARY KEY, scope TEXT UNIQUE NOT NULL, digest TEXT UNIQUE NOT NULL
            );
        ''')
        columns = {row['name'] for row in db.execute('PRAGMA table_info(jobs)')}
        if 'attempts' not in columns:
            db.execute('ALTER TABLE jobs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0')
            db.execute("UPDATE jobs SET attempts=1 WHERE status='processing'")
        if 'error' not in columns:
            db.execute('ALTER TABLE jobs ADD COLUMN error TEXT')
        if 'created' not in columns:
            db.execute('ALTER TABLE jobs ADD COLUMN created REAL')
            db.execute('UPDATE jobs SET created=?', (time.time(),))


def enqueue(request_id, person_id, digest, images):
    with database() as db:
        db.execute("BEGIN IMMEDIATE")
        existing = db.execute("SELECT task_id, digest FROM jobs WHERE request_id=?", (request_id,)).fetchone()
        if existing:
            if existing['digest'] != digest:
                raise ValueError('request conflict')
            return existing['task_id']
        if db.execute("SELECT count(*) FROM jobs WHERE finished IS NULL").fetchone()[0] >= 50:
            raise OverflowError('queue full')
        task = uuid.uuid4().hex
        db.execute("INSERT INTO jobs(task_id,request_id,person_id,digest,status,total_images,created) VALUES(?,?,?,?,'queued',?,?)",
                   (task, request_id, person_id, digest, len(images), time.time()))
        db.executemany("INSERT INTO images VALUES(?,?,?)", [(task, name, data) for name, data in images])
        return task


def healthy():
    try:
        with database() as db:
            return bool(db.execute('SELECT 1 FROM heartbeat WHERE id=1 AND updated BETWEEN ? AND ?',
                                   (time.time() - 60, time.time())).fetchone())
    except sqlite3.Error:
        return False


def expire_images(db):
    cutoff = time.time() - int(os.getenv('IMAGE_RETENTION_SECONDS', '3600'))
    db.execute("UPDATE jobs SET status='failed', error='Image expired', finished=? WHERE status='queued' AND created<?",
               (time.time(), cutoff))
    db.execute('DELETE FROM images WHERE task_id IN (SELECT task_id FROM jobs WHERE finished IS NOT NULL)')


def maintain():
    with database() as db:
        db.execute("INSERT OR REPLACE INTO heartbeat VALUES(1,?)", (time.time(),))
        expire_images(db)
        db.execute('DELETE FROM jobs WHERE finished <= ?', (time.time() - int(os.getenv('RESULT_RETENTION_SECONDS', '14400')),))


@retry_busy
def recover():
    with database() as db:
        db.execute('DELETE FROM heartbeat')
        db.execute("UPDATE jobs SET status='failed', error='Attempt limit reached', finished=? "
                   "WHERE status='processing' AND attempts>=?", (time.time(), int(os.getenv('JOB_MAX_ATTEMPTS', '2'))))
        db.execute("UPDATE jobs SET status='queued', completed_images=0 WHERE status='processing'")
        expire_images(db)


def claim(stopping=None):
    with database() as db:
        db.execute('BEGIN IMMEDIATE')
        if stopping is not None and stopping.is_set():
            return None
        cutoff = time.time() - int(os.getenv('IMAGE_RETENTION_SECONDS', '3600'))
        job = db.execute("SELECT task_id,attempts FROM jobs WHERE status='queued' AND created>=? ORDER BY rowid LIMIT 1",
                         (cutoff,)).fetchone()
        if not job:
            return None
        task = job['task_id']
        db.execute("UPDATE jobs SET status='processing', attempts=attempts+1 WHERE task_id=?", (task,))
        return task, job['attempts'] + 1


def execute(task, attempt, recognize):
    with database() as db:
        job = db.execute("SELECT person_id FROM jobs WHERE task_id=? AND attempts=? AND status='processing'",
                         (task, attempt)).fetchone()
        images = db.execute("SELECT name,data FROM images WHERE task_id=? ORDER BY rowid", (task,)).fetchall()

    def progress(done, total):
        with database() as db:
            db.execute("UPDATE jobs SET completed_images=? WHERE task_id=? AND attempts=? AND status='processing'",
                       (done, task, attempt))

    return json.dumps(recognize(job['person_id'], images, progress), ensure_ascii=False)


@retry_busy
def finish(task, attempt, result=None, error=None):
    with database() as db:
        changed = db.execute("UPDATE jobs SET status=?, result=?, error=?, finished=? "
                             "WHERE task_id=? AND attempts=? AND status='processing'",
                             ('failed' if error else 'completed', result, error, time.time(), task, attempt))
        if changed.rowcount:
            db.execute('DELETE FROM images WHERE task_id=?', (task,))


def run_next(recognize):
    claimed = claim()
    if not claimed:
        return False

    try:
        result = execute(*claimed, recognize)
    except Exception as exc:
        logging.error('Task %s failed: %s', claimed[0], type(exc).__name__)
        finish(*claimed, error='Recognition failed')
    else:
        finish(*claimed, result=result)
    return True
