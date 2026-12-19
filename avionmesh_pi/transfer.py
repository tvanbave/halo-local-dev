"""Move one lighting installation to another Pi without overlapping radio owners.

A durable, local transmit fence is committed *before* the live service exits.
Only a subsequent, offline service lifetime can produce the portable copy.
"""
import asyncio
import base64
import hashlib
from pathlib import Path
import secrets
import sqlite3
import os

from aiohttp import web

from .backup_manager import (BackupManagerError, digest, export_settings, fail, now, portable_settings,
                             snapshot_db, trusted_lan_backup_access)
from .installation_backup import InstallationBackupError, encode_backup, decode_backup, inspect_database
from .restore_state import SUPERSEDED, RestoreStateError, validate_restored_database

# Use the existing inhibit flag so an older bridge image also refuses to transmit.
# A superseded installation from a normal restore must never be resumed here.
RESTART_FOR_TRANSFER = object()
ASSETS = {'/': ('transfer.html', 'text/html'), '/setup.css': ('setup.css', 'text/css'),
          '/transfer.js': ('transfer.js', 'text/javascript')}


def paused(store):
    record = store.get(SUPERSEDED)
    if not isinstance(record, dict) or record.get('kind') != 'replacement_transfer_v1':
        return None
    if (set(record) != {'kind', 'state_id', 'sequence', 'created_at', 'revision', 'mqtt', 'exported'}
            or record['state_id'] != store.get('state_id') or record['sequence'] != store.get('sequence')
            or type(record['exported']) is not bool or not isinstance(record['revision'], str)
            or len(record['revision']) != 32):
        fail('backup_transfer_invalid', 'The paused installation needs review. Preserve this data volume.')
    return record


def mqtt_identity(settings):
    mqtt = settings['mqtt']
    return digest([settings['node'], mqtt['enabled'], mqtt['broker']])


async def pause(manager, data, busy):
    """Called inside the HTTP foreground reservation. Never send or retry a command."""
    if not (isinstance(data, dict) and set(data) == {'revision', 'confirm_pause'}
            and data['confirm_pause'] is True and data['revision'] == manager.transfer_revision
            and callable(manager.restart)):
        fail('backup_transfer_confirmation', 'Review this Pi and confirm the pause before transferring.')
    r = manager.runtime
    if (busy() or manager.lock.locked() or r.mqtt_settings._change.locked()
            or manager.schedule.running or r.store.journals(pending=True)):
        fail('backup_transfer_busy', 'Finish any active changes and review pending operations before transferring.')
    async with manager.lock, r.mqtt_settings._change, r.operation:
        if getattr(r, 'maintenance', False) or r.store.journals(pending=True):
            fail('backup_transfer_busy', 'A bridge operation is still active.')
        r.store.require_tx_ready()
        settings = portable_settings(r, manager.config)
        # Check the current state before disabling control. This is a disposable
        # preview. The final file always comes from the stopped installation.
        snapshot = snapshot_db(r.store.db)
        inspect_database(snapshot, settings['mesh_passphrase'])
        started = now()
        validate_restored_database(snapshot, backup_digest=hashlib.sha256(snapshot).hexdigest(),
                                   created_at=started)
        manager.clear()
        record = dict(kind='replacement_transfer_v1', state_id=r.store.get('state_id'),
                      sequence=r.store.get('sequence'), created_at=started,
                      revision=secrets.token_hex(16), mqtt=mqtt_identity(settings), exported=False)
        # No yield between admission, committing the fence and requesting shutdown.
        r.store.set(SUPERSEDED, record)
        r.maintenance = True
        r.transfer_pending = True
        manager.restart(RESTART_FOR_TRANSFER)
    return dict(accepted=True, transfer_pending=True)


def portable_copy(store, record):
    """Remove the local fence from a private snapshot only. Keep the original fenced."""
    if paused(store) != record or store.journals(pending=True):
        fail('backup_transfer_changed', 'The paused installation changed. Preserve this Pi and review it.')
    db = sqlite3.connect(':memory:')
    try:
        store.db.backup(db)
        with db:
            db.execute('DELETE FROM metadata WHERE key=?', (SUPERSEDED,))
        return snapshot_db(db)
    finally:
        db.close()


def verified_file(database, settings, password, plain, created):
    archive = encode_backup(database, settings, password, unencrypted=plain, created_at=created)
    decoded = decode_backup(archive, password)
    validate_restored_database(decoded['database'], backup_digest=hashlib.sha256(archive).hexdigest(),
                               created_at=decoded['created_at'])
    return dict(filename='halo-transfer-' + created.replace(':', '-') + '.halobackup',
                archive=base64.b64encode(archive).decode('ascii'), summary=decoded['summary'])


class PausedBridge:
    """HTTP-only lifetime. Store retains its exclusive lock. No Runtime or radio."""
    def __init__(self, store, config):
        self.store, self.config = store, config
        self.lock = asyncio.Lock()
        self.resume = asyncio.Event()
        self.trusted = trusted_lan_backup_access(default=config.get('trusted_lan_backups') is True)
        self.owner_required = config.get('trusted_lan_no_auth') and not self.trusted

    def status(self):
        record = paused(self.store)
        if not record or self.resume.is_set():
            fail('backup_transfer_stopped', 'Reload this page to check this bridge.')
        return dict(paused=True, created_at=record['created_at'], revision=record['revision'],
                    exported=record['exported'], trusted_lan_backups=self.trusted,
                    owner_password_required=bool(self.owner_required))

    async def act(self, action, data):
        if self.lock.locked():
            fail('backup_transfer_busy', 'Another transfer request is in progress.')
        async with self.lock:
            current = self.status()
            if not isinstance(data, dict) or data.get('revision') != current['revision']:
                fail('backup_transfer_changed', 'This screen is out of date. Reload it before continuing.')
            if action == 'resume':
                if (set(data) != {'revision', 'confirm_unused', 'confirm_discarded'}
                        or data['confirm_unused'] is not True or data['confirm_discarded'] is not True):
                    fail('backup_transfer_confirmation', 'Confirm that no replacement was started and all transfer copies were discarded.')
                # Keep the fence until this HTTP server has fully shut down.
                self.resume.set()
                return dict(accepted=True)
            plain = self.trusted and set(data) == {'revision', 'unencrypted'} and data['unencrypted'] is True
            if action != 'export' or (not plain and set(data) != {'revision', 'password'}):
                fail('invalid_request', 'Choose a backup password or an allowed unencrypted copy.', 400)
            from .mqtt_settings import MqttSettings
            fd = os.open(self.config['state_directory'], os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                mqtt, _ = MqttSettings.load_document(fd, self.config.get('mqtt'))
            finally:
                os.close(fd)
            settings = export_settings(self.config, self.config.get('capabilities', {}), mqtt)
            record = paused(self.store)
            if not record or mqtt_identity(settings) != record['mqtt']:
                fail('backup_transfer_changed', 'Broker settings changed while paused. Check this installation.')
            settings['api_token'] = secrets.token_urlsafe(32)
            database = portable_copy(self.store, record)
            result = await asyncio.to_thread(verified_file, database, settings, data.get('password'),
                                             plain, record['created_at'])
            # Invalidate stale cancel forms, including on an interrupted download.
            revision = secrets.token_hex(16)
            self.store.set(SUPERSEDED, dict(record, revision=revision, exported=True))
            return dict(result, revision=revision)


def frozen_app(bridge):
    from .server import access_error, _trusted_lan_host
    from .browser_auth import authorized, backup_owner_refused
    from .service import private_text
    config = bridge.config
    no_auth = config.get('trusted_lan_no_auth', False)
    login = config.get('browser_login', False)
    token = private_text(config['api_token_file'])
    allowed = _trusted_lan_host(str(config['http_host']) + ':' + str(config.get('http_port', 8088))) if no_auth or login else None

    @web.middleware
    async def guard(request, handler):
        refusal = access_error(request, token, no_auth, login, allowed, False)
        if refusal is not None:
            return refusal
        if request.method == 'POST':
            if request.content_type != 'application/json':
                return web.json_response({'error':'json_required'}, status=415)
            if bridge.owner_required and not authorized(request.headers.get('Authorization', ''), token):
                return backup_owner_refused()
        try:
            response = await handler(request)
        except (BackupManagerError, InstallationBackupError, RestoreStateError) as exc:
            response = web.json_response({'error': exc.code, 'message': str(exc)}, status=getattr(exc, 'status', 400))
        except (ValueError, TypeError, RecursionError):
            response = web.json_response({'error':'invalid_request'}, status=400)
        response.headers.update({'Cache-Control': 'no-store', 'X-Frame-Options':'DENY',
                                 'X-Content-Type-Options':'nosniff',
                                 'Content-Security-Policy':"default-src 'self'; frame-ancestors 'none'; form-action 'none'"})
        return response

    async def asset(request):
        filename, mime = ASSETS[request.path]
        return web.Response(body=(Path(__file__).parent / 'web' / filename).read_bytes(), content_type=mime)

    async def status(request):
        return web.json_response(bridge.status())

    async def action(request):
        return web.json_response(await bridge.act(request.match_info['action'], await request.json()))

    app = web.Application(middlewares=[guard], client_max_size=8192)
    for path in ASSETS:
        app.router.add_get(path, asset)
    app.router.add_get('/api/transfer/status', status)
    app.router.add_post('/api/transfer/{action:export|resume}', action)
    return app


async def serve_paused(store, config):
    bridge = PausedBridge(store, config)
    runner = web.AppRunner(frozen_app(bridge), access_log=None)
    try:
        await runner.setup()
        await web.TCPSite(runner, config.get('http_host', '127.0.0.1'), config.get('http_port', 8088)).start()
        await bridge.resume.wait()
    finally:
        await runner.cleanup()
    # Shutdown, errors, and process restarts at all other points leave the fence in place.
    if not paused(store):
        fail('backup_transfer_changed', 'Paused bridge record missing.')
    with store.transaction():
        store.db.execute('DELETE FROM metadata WHERE key=?', (SUPERSEDED,))
