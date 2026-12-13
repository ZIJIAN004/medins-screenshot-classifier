import logging
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import redirect_stdout
from multiprocessing import set_start_method

from medins.mineru import load_token
from medins.pipeline import ImageInput, PersonInput, Runner
from . import jobs


def recognize(person_id, images, progress):
    person = PersonInput(person_id, images=[ImageInput(*row) for row in images])
    runner = Runner(prep_workers=int(os.getenv('PREP_WORKERS', '2')),
                    api_workers=int(os.getenv('AGENT_WORKERS', '8')),
                    std_workers=int(os.getenv('STD_WORKERS', '4')))
    return runner.run([person], progress=progress)['persons'][0]


class Shutdown:
    def __init__(self):
        self.stopping = threading.Event()
        self.grace = int(os.getenv('WORKER_GRACE_SECONDS', '60'))
        self.deadline = float('inf')

    def stop(self, signum, frame):
        self.deadline = min(self.deadline, time.monotonic() + self.grace)
        self.stopping.set()


def supervise(task, attempt, shutdown):
    deadline = time.monotonic() + int(os.getenv('JOB_TIMEOUT_SECONDS', '900'))
    command = [sys.executable, '-m', 'server.worker', task, str(attempt)]
    with subprocess.Popen(command, stdout=subprocess.PIPE, start_new_session=True) as process:
        try:
            while True:
                remaining = min(deadline, shutdown.deadline) - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    data, _ = process.communicate(timeout=min(remaining, 0.25))
                except subprocess.TimeoutExpired:
                    continue
                if time.monotonic() >= min(deadline, shutdown.deadline):
                    break
                if process.returncode or not data:
                    return None, 'Recognition failed'
                return data.decode('utf-8'), None
            return None, 'Job timeout' if deadline <= shutdown.deadline else 'Shutdown timeout'
        finally:
            if process.poll() is None or process.returncode:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass


def consume(shutdown):
    if shutdown.stopping.is_set():
        return
    claimed = jobs.claim(shutdown.stopping)
    if not claimed:
        shutdown.stopping.wait(0.2)
        return
    try:
        result, error = supervise(*claimed, shutdown)
    except Exception as exc:
        logging.error('Task %s failed: %s', claimed[0], type(exc).__name__)
        result, error = None, 'Worker error'
    while True:
        try:
            jobs.finish(*claimed, result=result, error=error)
            return
        except sqlite3.Error:
            logging.exception('Cannot persist task %s', claimed[0])
            if shutdown.stopping.wait(1):
                return


def serve(shutdown):
    workers = int(os.getenv('TASK_WORKERS', '1'))
    with ThreadPoolExecutor(workers) as executor:
        pending = set()
        next_tick = 0
        while not shutdown.stopping.is_set() or pending:
            try:
                if not shutdown.stopping.is_set() and time.monotonic() >= next_tick:
                    jobs.maintain()
                    next_tick = time.monotonic() + 15
                while len(pending) < workers and not shutdown.stopping.is_set():
                    pending.add(executor.submit(consume, shutdown))
                done, pending = wait(pending, timeout=1, return_when=FIRST_COMPLETED)
                for future in done:
                    try:
                        future.result()
                    except Exception:
                        logging.exception('Worker task failed')
                        shutdown.stopping.wait(1)
            except Exception:
                logging.exception('Worker scheduling failed')
                time.sleep(1)


def main():
    try:
        load_token()
    except Exception as exc:
        logging.error('Cannot load MINERU_TOKEN; check environment or ~/.mineru_token (%s)', type(exc).__name__)
        return 2
    import fcntl

    shutdown = Shutdown()
    signal.signal(signal.SIGTERM, shutdown.stop)
    signal.signal(signal.SIGINT, shutdown.stop)
    with open(os.getenv('MEDINS_DB', 'jobs.sqlite3') + '.lock', 'a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        jobs.initialize()
        jobs.recover()
        try:
            serve(shutdown)
        finally:
            try:
                with jobs.database() as db:
                    db.execute('DELETE FROM heartbeat')
            except sqlite3.Error:
                logging.exception('Cannot clear worker heartbeat')


if __name__ == '__main__':
    if len(sys.argv) == 1:
        sys.exit(main())
    set_start_method('spawn')
    try:
        with redirect_stdout(sys.stderr):
            output = jobs.execute(sys.argv[1], int(sys.argv[2]), recognize)
        sys.stdout.buffer.write(output.encode('utf-8'))
    except Exception as exc:
        logging.error('Recognition failed: %s', type(exc).__name__)
        sys.exit(1)
