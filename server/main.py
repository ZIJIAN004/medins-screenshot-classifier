import hashlib
import io
import json
import os
import re
import secrets
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from PIL import Image
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from . import jobs


@asynccontextmanager
async def lifespan(app):
    key = os.environ.get('MEDINS_API_KEY', '')
    if len(key) < 32 or not key.isascii() or key.strip() != key:
        raise RuntimeError('Set MEDINS_API_KEY to a random ASCII key of at least 32 characters')
    app.state.key = key.encode()
    app.state.clients = {}
    for entry in filter(None, os.getenv('MEDINS_CLIENT_HASHES', '').split(',')):
        client_id, separator, digest = entry.rpartition(':')
        if not separator:
            client_id = digest
        if (not re.fullmatch('[0-9a-f]{64}', digest) or digest in app.state.clients
                or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', client_id)):
            raise RuntimeError('Invalid MEDINS_CLIENT_HASHES')
        scope = client_id if re.fullmatch('[0-9a-f]{64}', client_id) else 'static-' + client_id
        app.state.clients[digest] = scope + ':'
    jobs.initialize()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
base = '/api/v1/recognitions'
limit = 1024 * 1024


def client_scope(digest):
    with jobs.database() as db:
        row = db.execute('SELECT scope FROM clients WHERE digest=?', (digest,)).fetchone()
    return row['scope'] + ':' if row else None


@app.middleware('http')
async def authenticate(request, call_next):
    if request.url.path not in ('/health', '/ready'):
        key = request.headers.get('X-API-Key', '').encode()
        digest = hashlib.sha256(key).hexdigest()
        if secrets.compare_digest(key, app.state.key):
            request.state.scope = ''
        elif len(key) >= 32 and digest in app.state.clients:
            request.state.scope = app.state.clients[digest]
        elif len(key) >= 32:
            request.state.scope = await run_in_threadpool(client_scope, digest)
        else:
            request.state.scope = None
        if request.state.scope is None:
            return JSONResponse({'detail': 'Unauthorized'}, status_code=401)
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    return response


@app.get('/health')
def health():
    return {'status': 'ok'}


@app.get('/ready')
def ready():
    healthy = jobs.healthy()
    return JSONResponse({'ready': healthy}, status_code=200 if healthy else 503)


def submit(form, scope):
    request_id, person_id = form.get('request_id'), form.get('person_id')
    for value in (request_id, person_id):
        if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,100}', value):
            raise HTTPException(422, 'Invalid request_id or person_id')
    files = form.getlist('files')
    if not files or not all(isinstance(upload, UploadFile) for upload in files):
        raise HTTPException(422, 'Expected files')
    digest = hashlib.sha256(person_id.encode())
    images = []
    pixels = 0
    for index, upload in enumerate(files, 1):
        data = upload.file.read(20 * limit + 1)
        if len(data) > 20 * limit:
            raise HTTPException(413, 'Image too large')
        try:
            with Image.open(io.BytesIO(data), formats=['JPEG', 'PNG']) as image:
                pixels += image.width * image.height
                if max(image.size) > 32768 or image.width * image.height > 30000000 or pixels > 250000000:
                    raise HTTPException(413, 'Pixel limit exceeded')
                extension = image.format.lower()
                if extension == 'png':
                    image.verify()
                else:
                    image.load()
            if extension == 'png':
                with Image.open(io.BytesIO(data), formats=['PNG']) as image:
                    image.load()
        except Image.DecompressionBombError:
            raise HTTPException(413, 'Pixel limit exceeded') from None
        except (OSError, ValueError, SyntaxError, EOFError):
            raise HTTPException(422, 'Invalid JPEG or PNG') from None
        images.append((f'{index:03}.{extension}', data))
        digest.update(hashlib.sha256(data).digest())
    try:
        task = jobs.enqueue(scope + request_id, person_id, digest.hexdigest(), images)
    except ValueError:
        raise HTTPException(409, 'request_id already used for different input') from None
    except OverflowError:
        raise HTTPException(429, 'Queue full') from None
    return lookup(task, scope)


@app.post(base, status_code=202)
async def create(request: Request):
    length = request.headers.get('content-length', '')
    if not length.isdigit() or len(length) > 10 or 'transfer-encoding' in request.headers:
        raise HTTPException(411, 'Content-Length required')
    if int(length) > 128 * limit:
        raise HTTPException(413, 'Request too large')
    async with request.form(max_files=50, max_fields=2, max_part_size=1024) as form:
        return await run_in_threadpool(submit, form, request.state.scope)


def lookup(task_id, scope, include_result=False):
    columns = 'task_id,status,total_images,completed_images,error'
    if include_result:
        columns += ',result'
    with jobs.database() as db:
        row = db.execute(f'SELECT request_id, {columns} FROM jobs WHERE task_id=?', (task_id,)).fetchone()
    if not row or row['request_id'].rpartition(':')[0] != scope.rstrip(':'):
        raise HTTPException(404, 'Task not found')
    return {name: row[name] for name in row.keys() if name != 'request_id' and row[name] is not None}


@app.get(base + '/{task_id}')
def status(task_id: str, request: Request):
    return lookup(task_id, request.state.scope)


@app.get(base + '/{task_id}/result')
def result(task_id: str, request: Request):
    row = lookup(task_id, request.state.scope, True)
    if row['status'] != 'completed':
        raise HTTPException(409, row['status'])
    row['result'] = json.loads(row['result'])
    return row


@app.delete(base + '/{task_id}', status_code=204)
def delete(task_id: str, request: Request):
    lookup(task_id, request.state.scope)
    with jobs.database() as db:
        if not db.execute("DELETE FROM jobs WHERE task_id=? AND status!='processing'", (task_id,)).rowcount:
            if db.execute('SELECT 1 FROM jobs WHERE task_id=?', (task_id,)).fetchone():
                raise HTTPException(409, 'Task in progress')
            raise HTTPException(404, 'Task not found')
        db.execute('DELETE FROM images WHERE task_id=?', (task_id,))
