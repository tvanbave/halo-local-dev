"""Host-local scheduling for full archives. No schedule or password enters SQLite.

Only a dedicated Compose mount can receive a second, encrypted copy. The
browser cannot supply a filesystem path. Rotation uses the private catalogue,
never a directory listing or file age.
"""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat

from .backup_manager import BackupManagerError, fail, fsync_dir, replace_json, verified_archive, write_private
from .installation_backup import InstallationBackupError, MAX_ARCHIVE_BYTES, _password, _version, decode_backup
from .restore_state import RestoreStateError

MIRROR = Path('/halo-backups')
MARKER = '.halo-local-backups'
MAX_KEEP = 30
LOCAL_FAILURE = 'Backup failed. Check free space and permissions on this Pi, then run the schedule again.'
REMOTE_FAILURE = ('Saved on this Pi only. Check the mounted backup folder, marker and permissions. '
                  'Run the schedule again to create a new copy.')
POLICY_FAILURE = 'Passwordless backups are disabled. Save this schedule with a backup password.'
RETENTION_FAILURE = 'A saved file changed or could not be removed. Check the backup folder before rotating copies.'
CHECK_FAILURE = 'Backup failed the restore check. Try a manual backup for details. Earlier copies were kept.'
CHECK_FAILURES = {
    'invalid_scenes': 'Backup failed the restore check. Review the saved scene definitions. Earlier copies were kept.',
    'invalid_backup_settings': 'Backup failed the restore check. Review the saved bridge and MQTT settings.',
    'sequence_exhausted': 'The radio counter is exhausted. A backup cannot reset it. Preserve this installation.',
    'backup_too_large': 'The saved database exceeds the 8 MiB backup limit. Earlier copies were kept.',
    'restore_too_large': 'The rebuilt database exceeds the 8 MiB restore limit. Earlier copies were kept.',
    'backup_version_unsupported': 'This bridge cannot restore the backup version. Earlier copies were kept.',
}
_CHECK_MESSAGES = (CHECK_FAILURE, *CHECK_FAILURES.values())
_FIELDS = {'enabled', 'day', 'time', 'keep', 'mirror', 'password'}
_LOG = logging.getLogger(__name__)


def backup_check_failure(error):
    """Only fixed messages may enter the schedule, status or update job."""
    if isinstance(error, (InstallationBackupError, RestoreStateError)):
        return CHECK_FAILURES.get(error.code, CHECK_FAILURE)
    if isinstance(error, BackupManagerError):
        return CHECK_FAILURES.get(error.code)
    return None


def _utc():
    return datetime.now(timezone.utc).replace(microsecond=0)


def _stamp(date):
    return date.isoformat().replace('+00:00', 'Z')


def next_run(current, schedule):
    """Use a fixed UTC wall time, with Monday=0 and -1 for every day."""
    hour, minute = map(int, schedule['time'].split(':'))
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    if schedule['day'] >= 0:
        target += timedelta(days=(schedule['day'] - target.weekday()) % 7)
    return int(target.timestamp())


def _validate(schedule):
    if (type(schedule['enabled']) is not bool or type(schedule['mirror']) is not bool
            or type(schedule['keep']) is not int or not 1 <= schedule['keep'] <= MAX_KEEP
            or type(schedule['day']) is not int or not -1 <= schedule['day'] <= 6
            or not isinstance(schedule['time'], str)
            or not re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', schedule['time'], re.ASCII)):
        fail('backup_schedule_invalid', 'Choose a day, time and 1–30 copies to keep.', 400)
    if schedule['password'] is not None:
        _password(schedule['password'])
    if schedule['mirror'] and not schedule['password']:
        fail('backup_schedule_password', 'Use a backup password for network copies.', 400)


def _filename(record):
    uid = record['id']
    when = record['created_at']
    if (not re.fullmatch('[0-9a-f]{32}', uid) or
            not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z', when)):
        raise ValueError('Invalid backup reference')
    return 'halo-local-' + when.replace(':', '-') + '-' + uid + '.halobackup'


def _read(path, limit, private=False):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > limit or
                private and (info.st_mode & 0o077 or info.st_uid != os.geteuid())):
            raise ValueError('Unsafe backup file')
        result = stream.read(limit + 1)
        if len(result) > limit:
            raise ValueError('Oversized backup file')
        return result


def _check_folder(folder, remote):
    if remote:
        # Missing mounts must never silently become successful local copies.
        if folder.is_symlink() or _read(folder / MARKER, 64).strip() != b'HALO Local':
            raise ValueError('Unmarked backup destination')
    else:
        folder.mkdir(mode=0o700, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_mode & 0o077 or info.st_uid != os.geteuid():
            raise ValueError('Unsafe backup folder')


def _verified(folder, record, remote=False):
    data = _read(folder / _filename(record), MAX_ARCHIVE_BYTES, private=not remote)
    if hashlib.sha256(data).hexdigest() != record['sha256']:
        raise ValueError('Changed backup')
    return data


def _save(folder, record, archive, remote=False):
    _check_folder(folder, remote)
    path = folder / _filename(record)
    temporary = folder / ('.writing-' + secrets.token_hex(16))
    try:
        write_private(temporary, archive)
        if _read(temporary, MAX_ARCHIVE_BYTES, private=not remote) != archive:
            raise OSError('Backup copy failed verification')
        if path.exists() or path.is_symlink():
            raise FileExistsError('Backup already exists')
        os.replace(temporary, path)
        fsync_dir(folder)
    finally:
        temporary.unlink(missing_ok=True)


def _rotate(folder, records, keep, remote=False):
    if len(records) <= keep:
        return
    _check_folder(folder, remote)
    for row in records[keep:]:
        # Do not remove untracked, altered or substituted files, even if their
        # names look like those of archives created here.
        try:
            _verified(folder, row, remote)
        except FileNotFoundError:
            continue
        (folder / _filename(row)).unlink()
    fsync_dir(folder)


class UpdateCopies:
    """Independent of the schedule. The private passwords never enter API responses."""
    KEEP = 3
    UNAVAILABLE = 'Check the private pre-update backup folder and catalogue on the Pi.'

    def __init__(self, root):
        self.folder = root / 'pre-update-backups'
        self.path = root / 'pre-update-backups.json'
        self.files = []
        self.error = None
        try:
            self.files = self._catalogue()
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            self.error = self.UNAVAILABLE

    def _catalogue(self):
        if not self.path.is_symlink() and not self.path.exists():
            return []
        rows = json.loads(_read(self.path, 16384, private=True))
        if type(rows) is not list or len(rows) > self.KEEP + 1:
            raise ValueError('Invalid pre-update copy list')
        for row in rows:
            if set(row) != {'id', 'created_at', 'version', 'target', 'password', 'sha256'}:
                raise ValueError('Invalid pre-update record')
            _filename(row)
            _version(row['version'])
            _version(row['target'])
            _password(row['password'])
            if not re.fullmatch('[0-9a-f]{64}', row['sha256']):
                raise ValueError('Invalid pre-update checksum')
        if len({row['id'] for row in rows}) != len(rows):
            raise ValueError('Duplicate pre-update backup')
        return rows

    def status(self):
        return dict(keep=self.KEEP, error=self.error,
                    files=[{k:r[k] for k in ('id', 'created_at', 'version', 'target')} for r in self.files])

    def _commit(self, rows):
        replace_json(self.path, rows)
        if self._catalogue() != rows:
            raise ValueError('Pre-update catalogue verification failed')
        self.files = rows

    def _trim(self):
        if len(self.files) > self.KEEP:
            _rotate(self.folder, self.files, self.KEEP)
            self._commit(self.files[:self.KEEP])

    def _save(self, record, archive):
        if self._catalogue() != self.files:
            raise ValueError('Pre-update catalogue changed')
        # Finish any interrupted rotation before growing the catalogue again.
        self._trim()
        _save(self.folder, record, archive)
        try:
            _verified(self.folder, record)
            self._commit([record, *self.files])
        except (ValueError, OSError):
            # A failed catalogue write would leave a copy without its password.
            # Only remove this exact newly written archive when the catalogue
            # demonstrably did not advance. Never touch an altered file.
            path = self.folder / _filename(record)
            if self._catalogue() == self.files and _read(path, MAX_ARCHIVE_BYTES, private=True) == archive:
                path.unlink()
                fsync_dir(self.folder)
            raise
        self._trim()

    async def save(self, manager, target):
        if not getattr(manager.runtime, 'maintenance', False) or manager.lock.locked() or manager.review is not None:
            fail('backup_busy', 'Finish the current backup or restore before updating.')
        async with manager.lock:
            try:
                password = secrets.token_urlsafe(32)
                archive, decoded = await manager.full_archive(password, False, during_update=True)
                record = dict(id=secrets.token_hex(16), created_at=decoded['created_at'],
                              version=decoded['version'], target=_version(target), password=password,
                              sha256=hashlib.sha256(archive).hexdigest())
                await asyncio.to_thread(self._save, record, archive)
                self.error = None
            except Exception as exc:
                self.error = backup_check_failure(exc) or 'Could not verify a pre-update copy. Check storage and permissions before updating.'
                raise

    def export(self, record, password):
        _check_folder(self.folder, False)
        decoded = decode_backup(_verified(self.folder, record), record['password'])
        # Never export an old bridge login, even if the owner's access mode changed.
        settings = dict(decoded['settings'], api_token=secrets.token_urlsafe(32))
        archive, _ = verified_archive(decoded['database'], settings, password, unencrypted=password is None,
                                      version=decoded['version'], created_at=decoded['created_at'])
        return dict(filename=_filename(record), archive=base64.b64encode(archive).decode('ascii'))

    async def download(self, manager, data):
        plain = (set(data) == {'update_id', 'unencrypted'} and data['unencrypted'] is True
                 and manager.trusted_lan_backups)
        if not plain:
            if set(data) != {'update_id', 'password'}:
                fail('backup_file_protected', 'Use a password for this download.', 403)
            _password(data['password'])
        record = next((r for r in self.files if r['id'] == data['update_id']), None)
        if not record:
            fail('backup_file_missing', 'Refresh backup status to see current copies.', 404)
        async with manager.lock:
            try:
                return await asyncio.to_thread(self.export, record, data.get('password'))
            except (OSError, ValueError):
                fail('backup_file_invalid', 'Could not verify this saved copy. Choose another one.')


class BackupSchedule:
    def __init__(self, manager, clock=_utc):
        self.manager = manager
        self.clock = clock
        config = manager.config
        root = Path(config.get('_installation_root', config['state_directory']))
        self.path = root / 'backup-schedule.json'
        self.check_detail = root / 'backup-schedule-check.json'
        self.folder = root / 'scheduled-backups'
        self.updates = UpdateCopies(root)
        self.mirror = MIRROR
        self.running = False
        self._copy = None
        self.issue = None
        self.write_error = None
        self.state = dict(enabled=False, day=-1, time='03:00', keep=7, mirror=False,
                          password=None, next_run=None, last_attempt=None, error=None,
                          files=[], copies=[], revision='new')
        try:
            if self.path.is_symlink() or self.path.exists():
                from .service import regular_text
                saved = json.loads(regular_text(self.path, private=True, limit=65536))
                _validate(saved)
                if (set(saved) != set(self.state) or not re.fullmatch('[a-f0-9]{32}', saved['revision'])
                        or saved['enabled'] != (saved['next_run'] is not None)
                        or saved['enabled'] and (type(saved['next_run']) is not int or not 0 < saved['next_run'] < 253402300800)
                        or saved['last_attempt'] is not None and not re.fullmatch(r'[0-9:T-]{19}Z', saved['last_attempt'])
                        or saved['error'] not in (None, LOCAL_FAILURE, REMOTE_FAILURE, POLICY_FAILURE, RETENTION_FAILURE)):
                    raise ValueError('Invalid schedule')
                for records in (saved['files'], saved['copies']):
                    if not isinstance(records, list) or len(records) > MAX_KEEP + 1:
                        raise ValueError('Invalid catalogue')
                    for row in records:
                        _filename(row)
                        if type(row['encrypted']) is not bool or not re.fullmatch('[a-f0-9]{64}', row['sha256']):
                            raise ValueError('Invalid backup record')
                if saved['error'] == LOCAL_FAILURE:
                    saved['error'] = self._check_message(saved)
                self.state = saved
        except (OSError, ValueError, KeyError, TypeError, RecursionError):
            self.issue = 'Check the backup schedule file and its private permissions on the Pi.'

    def reminder(self):
        # A local safety copy before an update cannot protect against SD card loss.
        # Count regular exports and schedules separately from that retention policy.
        try:
            manual = self.manager.runtime.store.get('installation_last_backup')
        except (ValueError, RecursionError, sqlite3.Error):
            return 'Backup history is unavailable. Check Backup & restore.'
        copies = [manual, *self.state['files']]
        latest = None
        now = self.clock()
        for row in copies:
            if isinstance(row, dict) and isinstance(row.get('created_at'), str):
                try:
                    timestamp = datetime.fromisoformat(row['created_at'].replace('Z', '+00:00'))
                    if timestamp.tzinfo and timestamp <= now and (latest is None or timestamp > latest):
                        latest = timestamp
                except (ValueError, OverflowError):
                    continue
        if latest is None:
            return 'No recent manual or scheduled backup. Save a full copy off this Pi.'
        days = (now - latest).days
        if days >= 30:
            return f'The last manual or scheduled backup was {days} days ago. Save a fresh copy off this Pi.'
        return None

    def status(self):
        state = self.state
        copied = {row['id'] for row in state['copies']}
        upcoming = state['next_run']
        return dict(enabled=state['enabled'], day=state['day'], time=state['time'], keep=state['keep'],
                    pre_update=self.updates.status(),
                    mirror=state['mirror'], encrypted=state['password'] is not None, running=self.running,
                    next_run=_stamp(datetime.fromtimestamp(upcoming, timezone.utc)) if upcoming else None,
                    revision=state['revision'], last_attempt=state['last_attempt'],
                    error=self.issue or self.write_error or state['error'], unavailable=bool(self.issue),
                    files=[dict(id=row['id'], created_at=row['created_at'], encrypted=row['encrypted'],
                                copied=row['id'] in copied) for row in state['files']])

    def _check_record(self, state, message):
        # replace_json creates a new file for every attempt. Ignore stale
        # details even when two manual runs share a timestamp and revision.
        info = self.path.stat()
        return dict(revision=state['revision'], attempted=state['last_attempt'],
                    inode=info.st_ino, modified_ns=info.st_mtime_ns, message=message)

    def _check_message(self, state):
        try:
            record = json.loads(_read(self.check_detail, 1024, private=True))
            message = record.get('message') if isinstance(record, dict) else None
            if message in _CHECK_MESSAGES and record == self._check_record(state, message):
                return message
        except (OSError, ValueError, RecursionError):
            pass
        return LOCAL_FAILURE

    def _persist(self, **changes):
        candidate = dict(self.state, **changes)
        # dev108 rejects the entire catalogue on an unfamiliar error string.
        # Keep that format readable. Only the optional explanation is separate.
        detailed = candidate['error'] in _CHECK_MESSAGES
        try:
            replace_json(self.path, dict(candidate, error=LOCAL_FAILURE) if detailed else candidate)
        except OSError:
            self.write_error = 'Could not save the schedule. Check this Pi’s storage.'
            fail('backup_schedule_write', self.write_error, 503)
        if detailed:
            try:
                replace_json(self.check_detail, self._check_record(candidate, candidate['error']))
            except OSError:
                _LOG.warning('scheduled_backup_detail_unavailable')
        self.write_error = None
        self.state = candidate

    def _ready(self):
        if self.issue:
            fail('backup_schedule_unavailable', self.issue)
        if getattr(self.manager.runtime, 'maintenance', False) or self.manager.lock.locked():
            fail('backup_busy', 'Wait for the current backup, restore or update to finish.')

    async def configure(self, data):
        self._ready()
        if not isinstance(data, dict) or set(data) != _FIELDS | {'revision'}:
            fail('backup_schedule_invalid', 'Review the schedule settings.', 400)
        if data['revision'] != self.state['revision']:
            fail('backup_schedule_changed', 'The schedule changed. Refresh backup status and try again.')
        options = {name: data[name] for name in _FIELDS}
        if options['password'] == '' and self.state['password']:
            options['password'] = self.state['password']
        _validate(options)
        if not options['enabled']:
            options.update(password=None, mirror=False)
        elif options['password'] is None and not self.manager.trusted_lan_backups:
            fail('backup_schedule_password', POLICY_FAILURE, 400)
        when = next_run(self.clock(), options) if options['enabled'] else None
        self._persist(**options, revision=secrets.token_hex(16), next_run=when, error=None)
        return self.status()

    async def download(self, data):
        if isinstance(data, dict) and 'update_id' in data:
            if self.manager.lock.locked() or getattr(self.manager.runtime, 'maintenance', False):
                fail('backup_busy', 'Wait for the current backup, restore or update to finish.')
            return await self.updates.download(self.manager, data)
        self._ready()
        if not isinstance(data, dict) or set(data) != {'id'}:
            fail('backup_file_missing', 'Select a saved backup.', 400)
        record = next((r for r in self.state['files'] if r['id'] == data['id']), None)
        if not record:
            fail('backup_file_missing', 'Refresh backup status to see current copies.', 404)
        if not record['encrypted'] and not self.manager.trusted_lan_backups:
            fail('backup_file_protected', 'This bridge no longer allows passwordless downloads.', 403)
        async with self.manager.lock:
            try:
                _check_folder(self.folder, False)
                archive = await asyncio.to_thread(_verified, self.folder, record)
            except (OSError, ValueError):
                fail('backup_file_invalid', 'This saved copy is missing or damaged. Choose another one.')
        return dict(filename=_filename(record), archive=base64.b64encode(archive).decode('ascii'))

    async def _network_io(self, work, *args):
        # A slow share never holds the radio, MQTT configuration or SQLite.
        # Limit outstanding network work to one worker, including after timeout.
        if self._copy is not None and not self._copy.done():
            raise OSError('Network storage still busy')
        self._copy = asyncio.create_task(asyncio.to_thread(work, self.mirror, *args, True))
        self._copy.add_done_callback(lambda t: None if t.cancelled() else t.exception())
        await asyncio.wait_for(asyncio.shield(self._copy), timeout=25)

    async def _remote(self, record, archive):
        # A previous save can have completed before rotation failed. Retain
        # its catalogue so a damaged old copy cannot cause unbounded growth.
        previous = self.state['copies']
        keep = self.state['keep']
        if len(previous) > MAX_KEEP:
            await self._network_io(_rotate, previous, MAX_KEEP)
            previous = previous[:MAX_KEEP]
            self._persist(copies=previous)
        await self._network_io(_save, record, archive)
        copies = [record, *previous]
        self._persist(copies=copies, error=RETENTION_FAILURE)
        if len(copies) > keep:
            await self._network_io(_rotate, copies, keep)
        self._persist(copies=copies[:keep], error=None)

    async def run(self, data=None):
        timed = data is None
        if timed and (self.issue or self.manager.lock.locked() or getattr(self.manager.runtime, 'maintenance', False)
                      or self.manager.runtime._foreground_requests or self.manager.runtime.operation.locked()):
            return
        self._ready()
        state = self.state
        if not timed and (not isinstance(data, dict) or data != {'revision': state['revision']}):
            fail('backup_schedule_changed', 'Refresh backup status before running the schedule.')
        current = self.clock()
        if timed and (not state['enabled'] or current.timestamp() < state['next_run']):
            return
        if not state['enabled']:
            fail('backup_schedule_disabled', 'Save a schedule before running it.')
        async with self.manager.lock:
            self.running = True
            try:
                await self._run(current, state, timed)
            finally:
                self.running = False
        return self.status()

    async def _run(self, current, state, timed):
        attempt = _stamp(current)
        due = next_run(current, state)
        if state['password'] is None and not self.manager.trusted_lan_backups:
            self._persist(last_attempt=attempt, next_run=due, error=POLICY_FAILURE)
            return
        error = LOCAL_FAILURE
        try:
            keep = state['keep']
            # Even a deferred trim from an interrupted run must wait until this
            # snapshot has passed the full replacement restore check.
            archive, decoded = await self.manager.full_archive(state['password'], state['password'] is None)
            if len(state['files']) > MAX_KEEP:
                error = RETENTION_FAILURE
                await asyncio.to_thread(_rotate, self.folder, state['files'], MAX_KEEP)
                self._persist(files=state['files'][:MAX_KEEP])
                error = LOCAL_FAILURE
            record = dict(id=secrets.token_hex(16), created_at=decoded['created_at'],
                          encrypted=state['password'] is not None, sha256=hashlib.sha256(archive).hexdigest())
            await asyncio.to_thread(_save, self.folder, record, archive)
            files = [record, *self.state['files']]
            # Checkpoint the new, verified file before retiring even one older copy.
            self._persist(files=files, next_run=due, last_attempt=attempt, error=RETENTION_FAILURE)
            error = RETENTION_FAILURE
            await asyncio.to_thread(_rotate, self.folder, files, keep)
            error = REMOTE_FAILURE if state['mirror'] else None
            self._persist(files=files[:keep], error=error)
            if state['mirror']:
                await self._remote(record, archive)
        except BackupManagerError as exc:
            if exc.code in ('backup_busy', 'restore_in_progress'):
                # Nothing captured. Keep the due time so the next idle tick can
                # try again, including after a restart during a capture.
                if timed:
                    return
                raise
            if exc.code == 'backup_schedule_write':
                raise
            self._persist(last_attempt=attempt, next_run=due, error=backup_check_failure(exc) or error)
        except Exception as exc:
            _LOG.warning('scheduled_backup_incomplete')
            if error == REMOTE_FAILURE and self.state['error'] == RETENTION_FAILURE:
                error = RETENTION_FAILURE
            self._persist(last_attempt=attempt, next_run=due, error=backup_check_failure(exc) or error)

    async def worker(self):
        while True:
            try:
                await self.run()
            except Exception:
                # A storage fault must not take the lighting service offline.
                _LOG.warning('scheduled_backup_unavailable')
            await asyncio.sleep(30)
