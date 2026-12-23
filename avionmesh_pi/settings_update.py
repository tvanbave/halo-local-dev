"""Owner-triggered release checks and restart admission for the host helper."""
import asyncio
import json
import time

from . import __version__
from . import release_update as release


class UpdateRequestError(Exception):
    def __init__(self, message, status=409):
        self.status = status
        super().__init__(message)


async def open_helper():
    return await asyncio.wait_for(asyncio.open_unix_connection(release.SOCKET, limit=2048), 4)


async def write(writer, value):
    writer.write((json.dumps(value) + '\n').encode())
    await writer.drain()


async def response(reader, timeout):
    line = await asyncio.wait_for(reader.readline(), timeout)
    if not line:
        raise ConnectionError('Update helper disconnected')
    return json.loads(line)


class BridgeUpdates:
    def __init__(self, runtime, busy):
        self.runtime = runtime
        self.busy = busy
        self.latest = None
        self.checked = 0
        self.task = None
        self.check_lock = asyncio.Lock()
        self.restarting = False
        self.backup_target = None
        self.backup_error = None

    def backup_blocked(self):
        manager = getattr(self.runtime, 'backup_manager', None)
        return (manager is None or manager.lock.locked() or manager.review is not None
                or getattr(self.runtime, 'maintenance', False))

    async def status(self):
        try:
            reader, writer = await open_helper()
            try:
                await write(writer, {'action': 'status'})
                job = await response(reader, 5)
            finally:
                writer.close()
                await writer.wait_closed()
        except (OSError, ValueError, asyncio.TimeoutError):
            job = {'phase': 'unavailable'}
        if self.backup_target and job.get('target') == self.backup_target:
            if self.backup_error and job.get('phase') == 'failed':
                job = dict(job, message=self.backup_error)
            elif self.restarting and job.get('phase') == 'preparing':
                job = dict(job, message='Saving and verifying a full backup on this Pi before restart.')
        latest = self.latest
        return dict(installed=__version__, latest=latest, job=job,
                    available=bool(latest and release.version_key(latest) > release.version_key(__version__)))

    async def check(self):
        async with self.check_lock:
            if self.latest is None or time.monotonic() - self.checked > 30:
                self.latest = None
                try:
                    self.latest = await asyncio.to_thread(release.latest_release)
                except (OSError, ValueError, release.UpdateError, KeyError, TypeError) as exc:
                    raise UpdateRequestError('Could not check GitHub for a bridge release. Try again when the Pi has internet access.', 502) from exc
                self.checked = time.monotonic()
        return await self.status()

    async def install(self, data):
        if (not isinstance(data, dict) or set(data) != {'version', 'confirm_restart'}
                or data['confirm_restart'] is not True):
            raise UpdateRequestError('Confirm the version and bridge restart first.', 400)
        if (not self.latest or data['version'] != self.latest or time.monotonic() - self.checked > 900
                or release.version_key(self.latest) <= release.version_key(__version__)):
            raise UpdateRequestError('Check for updates again before installing.')
        if self.task and not self.task.done() or self.busy():
            raise UpdateRequestError('Finish the current bridge operation before updating.')
        if not getattr(self.runtime, 'backup_manager', None):
            raise UpdateRequestError('This installation cannot save a full backup before updating.')
        if self.backup_blocked():
            raise UpdateRequestError('Finish the current backup or discard the restore review before updating. '
                                     'Reviews expire after 10 minutes.')
        target = self.latest
        writer = None
        try:
            reader, writer = await open_helper()
            await write(writer, {'action': 'install', 'current': __version__, 'target': target})
            job = await response(reader, 6)
            if job.get('phase') != 'preparing':
                raise UpdateRequestError(job.get('message', 'The Pi refused the update.'))
            self.backup_error = None
            self.backup_target = target
            self.task = asyncio.create_task(self._handoff(reader, writer, target))
            writer = None  # the task owns this connection through restart
        except (OSError, asyncio.TimeoutError, ValueError) as exc:
            raise UpdateRequestError('Pi updater unavailable. Check its status before trying again.', 503) from exc
        finally:
            if writer:
                writer.close()
        return dict(installed=__version__, latest=target, available=True, job=job)

    async def _handoff(self, reader, writer, target):
        try:
            if (await response(reader, 1800)).get('phase') != 'ready':
                return
            # Nothing can enter a new handler between the idle check and maintenance flag.
            async with self.runtime.foreground_request():
                if self.busy(own_request=True) or self.backup_blocked():
                    await write(writer, {'action': 'cancel'})
                    return
                self.restarting = self.runtime.maintenance = True
                # The image is ready. All new writes and backup changes are now
                # fenced through the final snapshot, verification and restart.
                manager = self.runtime.backup_manager
                try:
                    await manager.schedule.updates.save(manager, target)
                except Exception as exc:
                    from .backup_schedule import backup_check_failure
                    reason = backup_check_failure(exc) or ('Could not verify a full backup. '
                        'Check free space and Backup & restore before trying again.')
                    self.backup_error = 'Update stopped before restart. ' + reason
                    await write(writer, {'action': 'cancel'})
                    return
                await write(writer, {'action': 'restart'})
            # The socket closes when the bounded systemd job exits, also on failure.
            await reader.read()
        except (OSError, RuntimeError, ValueError, asyncio.TimeoutError):
            pass  # the host owns the final status even if this process restarts
        finally:
            if self.restarting:
                self.restarting = self.runtime.maintenance = False
            writer.close()

    async def close(self):
        if self.task:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
