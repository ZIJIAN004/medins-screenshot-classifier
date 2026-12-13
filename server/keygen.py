import argparse
import hashlib
import os
import re
import secrets
import shlex
import sqlite3
import uuid
from getpass import getpass
from pathlib import Path

from . import jobs


def initialize_env():
    if Path('.env').exists():
        raise ValueError('.env already exists; not overwritten')
    token = os.getenv('MINERU_TOKEN', '').strip()
    source = Path.home() / '.mineru_token'
    if not token and source.is_file():
        token = source.read_text(encoding='utf-8').strip()
    if not token:
        token = getpass('MinerU token: ').strip()
    if not token or '\n' in token or '\r' in token:
        raise ValueError('Expected a single-line MinerU token')
    content = f'MEDINS_API_KEY={secrets.token_hex(32)}\nMINERU_TOKEN={shlex.quote(token)}\n'
    descriptor = os.open('.env', os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8', newline='\n') as stream:
        stream.write(content)


def manage(action, name):
    if not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', name):
        raise ValueError('Invalid client name')
    key = secrets.token_urlsafe(32)
    digest = hashlib.sha256(key.encode()).hexdigest()
    with jobs.database() as db:
        if action == 'issue':
            try:
                db.execute('INSERT INTO clients VALUES(?,?,?)', (name, uuid.uuid4().hex, digest))
            except sqlite3.IntegrityError:
                raise ValueError('Client exists; use rotate') from None
        elif action == 'rotate':
            if not db.execute('UPDATE clients SET digest=? WHERE name=?', (digest, name)).rowcount:
                raise ValueError('Unknown client')
        elif action == 'revoke':
            if not db.execute('DELETE FROM clients WHERE name=?', (name,)).rowcount:
                raise ValueError('Unknown client')
            return None
        else:
            raise ValueError('Invalid action')
    return key


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--client-id', help='Stable static client ID to reuse on rotation')
    commands = parser.add_subparsers(dest='action')
    commands.add_parser('init')
    commands.add_parser('list')
    for action in ('issue', 'rotate', 'revoke'):
        commands.add_parser(action).add_argument('name')
    args = parser.parse_args()
    if args.client_id is not None and (args.action or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}', args.client_id)):
        parser.error('Invalid static client ID or incompatible action')
    if args.action:
        try:
            if args.action == 'init':
                initialize_env()
                print('Created .env')
                return
            if not Path(os.getenv('MEDINS_DB', 'jobs.sqlite3')).is_file():
                raise ValueError('Database not found; start the API first and check MEDINS_DB')
            if args.action == 'list':
                with jobs.database() as db:
                    for row in db.execute('SELECT name FROM clients ORDER BY name'):
                        print(row['name'])
                return
            key = manage(args.action, args.name)
            if key:
                print('X-API-Key:', key)
            else:
                print('Revoked:', args.name)
        except (ValueError, OSError, sqlite3.Error) as error:
            parser.error(str(error))
        return
    key = secrets.token_urlsafe(32)
    print('X-API-Key:', key)
    print('MEDINS_CLIENT_HASHES entry:', (args.client_id or uuid.uuid4().hex) + ':' + hashlib.sha256(key.encode()).hexdigest())


if __name__ == '__main__':
    main()
