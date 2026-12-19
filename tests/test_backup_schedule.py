"""Synthetic schedule/retention tests. No live broker, BLE or remote mount."""
import asyncio
import base64
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from avionmesh_pi import backup_manager as b, backup_schedule as schedule, server
from avionmesh_pi.browser_auth import basic_header
from avionmesh_pi.installation_backup import decode_backup, InstallationBackupError
from test_backup_manager import HOST, PASSWORD, PORT, SyntheticInstallation


class ScheduledBackups(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.fixture = SyntheticInstallation(self.root / 'data')
        self.now = datetime(2026, 1, 4, 1, 20, tzinfo=timezone.utc)
        self.manager = b.BackupManager(self.fixture.runtime, self.fixture.config)
        self.manager.trusted_lan_backups = True
        self.fixture.runtime.backup_manager = self.manager
        self.schedule = self.manager.schedule
        self.schedule.clock = lambda: self.now
        self.schedule.mirror = self.root / 'share'

    async def asyncTearDown(self):
        self.manager.clear()
        await self.fixture.close()
        self.tmp.cleanup()

    def settings(self, **changes):
        values = dict(enabled=True, time='02:30', keep=2, day=-1, mirror=False, password=None,
                      revision=self.schedule.status()['revision'])
        return dict(values, **changes)

    async def save_now(self):
        return await self.schedule.run({'revision': self.schedule.status()['revision']})

    async def test_daily_restart_catch_up_and_rotation_preserves_unowned_files(self):
        state = await self.schedule.configure(self.settings())
        self.assertEqual(state['next_run'], '2026-01-04T02:30:00Z')
        self.assertIsNone(await self.schedule.run())
        self.now += timedelta(days=3)
        result = await self.schedule.run()
        self.assertEqual(result['next_run'], '2026-01-07T02:30:00Z')
        self.assertEqual(len(result['files']), 1)
        reboot = schedule.BackupSchedule(self.manager, clock=self.schedule.clock)
        self.assertIsNone(await reboot.run())
        self.assertEqual(reboot.status(), result)
        first = result['files'][0]['id']
        saved = await reboot.download({'id': first})
        self.assertEqual(decode_backup(base64.b64decode(saved['archive']), None)['summary']['devices'], 2)
        manual = self.schedule.folder / 'my-manual.halobackup'
        manual.write_bytes(b'my unrelated copy')
        for _ in range(2):
            result = await self.save_now()
            self.assertIsNone(result['error'])
        self.assertEqual(len(result['files']), 2)
        self.assertEqual(len(list(self.schedule.folder.iterdir())), 3)
        self.assertEqual(manual.read_bytes(), b'my unrelated copy')
        for uid in (first, '../bridge.sqlite3', None):
            with self.assertRaises(b.BackupManagerError):
                await self.schedule.download({'id': uid})
        self.assertFalse(self.fixture.transport.frames)

    async def test_saved_schedule_and_files_survive_in_place_restore_and_restart(self):
        earlier = self.fixture.backup()
        saved = await self.schedule.configure(self.settings(password=PASSWORD))
        with self.assertRaises(b.BackupManagerError):
            await self.schedule.configure(self.settings(revision='new', enabled=False))
        completed = await self.save_now()
        await self.fixture.settings.close()
        self.fixture.store.close()
        original = self.fixture.config
        installed = b.finish_restore(original, earlier)
        for config in (installed, b.resolve_config(original)):
            restored = b.BackupManager(self.fixture.runtime, config).schedule
            self.assertEqual(restored.status(), completed)
            self.assertEqual(restored.status()['revision'], saved['revision'])
            result = await restored.download({'id': completed['files'][0]['id']})
            self.assertTrue(decode_backup(base64.b64decode(result['archive']), PASSWORD)['summary']['encrypted'])

    async def test_busy_race_and_shutdown_before_snapshot_do_not_advance_deadline(self):
        original = await self.schedule.configure(self.settings())
        self.now += timedelta(days=1)
        with patch.object(self.manager, 'capture', side_effect=b.BackupManagerError('backup_busy','Busy')):
            await self.schedule.run()
            self.assertEqual(self.schedule.status(), original)
        with patch.object(self.manager, 'capture', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.schedule.run()
        reboot = schedule.BackupSchedule(self.manager, clock=self.schedule.clock)
        self.assertEqual(reboot.status(), original)
        self.assertEqual(len((await reboot.run())['files']), 1)
        self.assertFalse(self.manager.lock.locked())
        self.assertIsNone(await reboot.run())

    async def test_weekly_encrypted_mount_and_rotation(self):
        self.schedule.mirror.mkdir()
        (self.schedule.mirror / schedule.MARKER).write_text('HALO Local\n')
        options = self.settings(password=PASSWORD, day=0, keep=1, mirror=True)
        state = await self.schedule.configure(options)
        self.assertEqual(state['next_run'], '2026-01-05T02:30:00Z')
        self.assertEqual(self.schedule.path.stat().st_mode & 0o777, 0o600)
        self.now += timedelta(hours=26)
        result = await self.schedule.run()
        self.assertEqual(result['next_run'], '2026-01-12T02:30:00Z')
        self.assertTrue(result['files'][0]['copied'])
        self.assertNotIn(PASSWORD, json.dumps(result))
        self.assertNotIn('password', result)
        await self.schedule.configure(self.settings(password='', day=0, keep=1, mirror=True))
        result = await self.save_now()
        selected = result['files'][0]
        self.assertTrue(selected['encrypted'] and selected['copied'])
        saved = await self.schedule.download({'id': selected['id']})
        files = list(self.schedule.mirror.glob('*.halobackup'))
        self.assertEqual(len(files), 1)
        blob = files[0].read_bytes()
        self.assertEqual(blob, base64.b64decode(saved['archive']))
        decoded = decode_backup(blob, PASSWORD)
        self.assertNotIn(PASSWORD.encode(), decoded['database'])
        self.assertNotIn(PASSWORD, json.dumps(decoded['settings']))
        self.assertTrue((await self.manager.preview(dict(archive=saved['archive'], password=PASSWORD)))['can_restore'])
        disabled = await self.schedule.configure(self.settings(enabled=False))
        self.assertFalse(disabled['enabled'])
        self.assertNotIn(PASSWORD, self.schedule.path.read_text())
        self.assertTrue(files[0].exists())

    async def test_failed_network_copy_keeps_local_archive_and_prior_remote_copy(self):
        self.schedule.mirror.mkdir()
        marker = self.schedule.mirror / schedule.MARKER
        marker.write_text('HALO Local')
        await self.schedule.configure(self.settings(password=PASSWORD, keep=1, mirror=True))
        self.assertIsNone((await self.save_now())['error'])
        original = next(self.schedule.mirror.glob('*.halobackup'))
        marker.unlink()
        result = await self.save_now()
        self.assertEqual(result['error'], schedule.REMOTE_FAILURE)
        self.assertFalse(result['files'][0]['copied'])
        self.assertTrue(original.exists())
        self.assertTrue((await self.schedule.download({'id': result['files'][0]['id']}))['archive'])
        self.assertNotIn(PASSWORD, json.dumps(result))
        self.assertEqual(schedule.BackupSchedule(self.manager).status()['error'], result['error'])

    async def test_changed_remote_copy_stops_rotation_without_forgetting_new_archive(self):
        self.schedule.mirror.mkdir()
        (self.schedule.mirror / schedule.MARKER).write_text('HALO Local')
        await self.schedule.configure(self.settings(password=PASSWORD, keep=1, mirror=True))
        self.assertIsNone((await self.save_now())['error'])
        changed = next(self.schedule.mirror.glob('*.halobackup'))
        changed.write_bytes(b'replaced by someone else')
        with self.assertLogs(schedule.__name__):
            state = await self.save_now()
        self.assertEqual(state['error'], schedule.RETENTION_FAILURE)
        self.assertEqual(changed.read_bytes(), b'replaced by someone else')
        self.assertTrue(state['files'][0]['copied'])
        self.assertEqual(len(schedule.BackupSchedule(self.manager).state['copies']), 2)
        changed.unlink()
        self.assertIsNone((await self.save_now())['error'])
        self.assertEqual(len(list(self.schedule.mirror.glob('*.halobackup'))), 1)

    async def test_busy_and_maintenance_defer_without_any_capture_or_lock(self):
        await self.schedule.configure(self.settings())
        self.now += timedelta(days=1)
        self.fixture.runtime.maintenance = True
        self.assertIsNone(await self.schedule.run())
        with self.assertRaises(b.BackupManagerError):
            await self.save_now()
        self.fixture.runtime.maintenance = False
        async with self.manager.lock:
            self.assertIsNone(await self.schedule.run())
            with self.assertRaises(b.BackupManagerError):
                await self.save_now()
        async with self.fixture.runtime.operation:
            self.assertIsNone(await self.schedule.run())
        self.assertIsNone(self.schedule.status()['last_attempt'])
        self.assertEqual(len((await self.schedule.run())['files']), 1)
        self.assertFalse(self.fixture.transport.frames)

    async def test_failures_do_not_retire_last_known_copy_or_leak_exception(self):
        await self.schedule.configure(self.settings(keep=1))
        first = await self.save_now()
        with patch.object(schedule, '_save', side_effect=OSError(PASSWORD)):
            with self.assertLogs(schedule.__name__) as logs:
                result = await self.save_now()
        self.assertEqual(result['error'], schedule.LOCAL_FAILURE)
        self.assertNotIn(PASSWORD, str(logs.output))
        self.assertEqual(result['files'], first['files'])
        item = next(self.schedule.folder.iterdir())
        item.unlink()
        protected = self.root / 'sensitive'
        protected.write_bytes(b'private')
        item.symlink_to(protected)
        with self.assertRaises(b.BackupManagerError):
            await self.schedule.download({'id': first['files'][0]['id']})
        result = await self.save_now()
        self.assertEqual(result['error'], schedule.RETENTION_FAILURE)
        self.assertTrue(item.is_symlink())
        self.assertEqual(protected.read_bytes(), b'private')

    async def test_invalid_or_stale_config_and_untrusted_password_policy(self):
        for invalid in (dict(keep=0), dict(keep=True), dict(day=7), dict(day=False),
                        dict(time='4:05'), dict(time='26:00'), dict(password='too short'),
                        dict(enabled=1), dict(mirror=True), dict(path='/tmp'), dict(revision='other')):
            with self.assertRaises((b.BackupManagerError, InstallationBackupError)):
                await self.schedule.configure(self.settings(**invalid))
        self.assertFalse(self.schedule.path.exists())
        await self.schedule.configure(self.settings())
        result = await self.save_now()
        self.manager.trusted_lan_backups = False
        with self.assertRaises(b.BackupManagerError):
            await self.schedule.configure(self.settings())
        with self.assertRaises(b.BackupManagerError):
            await self.schedule.download({'id': result['files'][0]['id']})
        self.assertEqual((await self.save_now())['error'], schedule.POLICY_FAILURE)
        self.schedule.path.chmod(0o644)
        reloaded = schedule.BackupSchedule(self.manager)
        self.assertTrue(reloaded.status()['unavailable'])
        self.assertIsNone(await reloaded.run())

    async def test_schedule_and_download_use_existing_owner_and_origin_checks(self):
        self.manager.trusted_lan_backups = False
        host = HOST + ':' + str(PORT)
        app = server.create_app(self.fixture.runtime, None, trusted_lan_no_auth=True, allowed_host=host)
        async with TestClient(TestServer(app)) as client:
            headers = {'Host':host, 'Origin':'http://' + host}
            options = self.settings(password=PASSWORD)
            for route in ('schedule', 'run', 'download'):
                response = await client.post('/api/backup/' + route, headers=headers, json={})
                self.assertEqual(response.status, 403)
            headers['Authorization'] = basic_header('halo', self.fixture.token)
            response = await client.post('/api/backup/schedule', headers=dict(headers, Origin='https://invalid.test'), json=options)
            self.assertEqual(response.status, 403)
            response = await client.post('/api/backup/schedule', headers=headers, json=options)
            self.assertEqual(response.status, 200)
            state = await response.json()
            self.assertNotIn(PASSWORD, json.dumps(state))
            response = await client.post('/api/backup/run', headers=headers, json={'revision':state['revision']})
            state = await response.json()
            self.assertTrue(state['files'][0]['encrypted'])
            status = await (await client.get('/api/backup/status', headers=headers)).json()
            self.assertEqual(status['schedule'], state)
            for problem in (schedule.REMOTE_FAILURE, None):
                self.schedule.issue = problem
                public = await (await client.get('/api/status', headers=headers)).json()
                self.assertIs(public['backup_schedule_problem'], bool(problem))
                self.assertNotIn(PASSWORD, json.dumps(public))
                self.assertNotIn(state['files'][0]['id'], json.dumps(public))
            response = await client.post('/api/backup/download', headers=headers, json={'id':state['files'][0]['id']})
            result = await response.json()
            self.assertEqual(decode_backup(base64.b64decode(result['archive']), PASSWORD)['summary']['devices'], 2)


    async def before_update(self, target='0.5.0.dev999'):
        self.fixture.runtime.maintenance = True
        try:
            await self.schedule.updates.save(self.manager, target)
        finally:
            self.fixture.runtime.maintenance = False

    async def test_update_backup_retained_with_schedule_disabled_and_download_policy(self):
        await self.before_update()
        public = self.manager.status()
        self.assertIsNone(public['last_backup'])
        self.assertFalse(public['schedule']['enabled'])
        self.assertTrue(public['backup_reminder'])
        self.assertEqual(public['schedule']['files'], [])
        updates = self.schedule.updates
        record = updates.files[0]
        self.assertNotIn(record['password'], json.dumps(public))
        self.assertNotIn('synthetic-mqtt-secret', json.dumps(public))
        self.assertEqual(updates.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(updates.folder.stat().st_mode & 0o777, 0o700)
        local = updates.folder / schedule._filename(record)
        self.assertEqual(local.stat().st_mode & 0o777, 0o600)
        self.assertTrue(decode_backup(local.read_bytes(), record['password'])['summary']['encrypted'])
        self.assertFalse(self.schedule.path.exists())
        reboot = schedule.BackupSchedule(self.manager)
        self.assertEqual(reboot.status(), self.schedule.status())
        saved = reboot.status()['pre_update']['files'][0]
        self.assertEqual(saved['target'], '0.5.0.dev999')
        plain = dict(update_id=saved['id'], unencrypted=True)
        exported = await reboot.download(plain)
        check = decode_backup(base64.b64decode(exported['archive']), None)
        self.assertEqual(check['summary']['devices'], 2)
        self.assertEqual(check['created_at'], saved['created_at'])
        self.assertEqual(check['version'], saved['version'])
        self.assertNotEqual(check['settings']['api_token'], self.fixture.token)
        self.manager.trusted_lan_backups = False
        with self.assertRaises(b.BackupManagerError) as blocked:
            await reboot.download(plain)
        self.assertEqual(blocked.exception.status, 403)
        for data in (dict(update_id='../escape', password=PASSWORD),
                     dict(update_id=saved['id'], password=None), dict(update_id=saved['id'])):
            with self.assertRaises((b.BackupManagerError, InstallationBackupError)):
                await reboot.download(data)
        locked = await reboot.download(dict(update_id=saved['id'], password=PASSWORD))
        decoded = decode_backup(base64.b64decode(locked['archive']), PASSWORD)
        self.assertEqual(check['database'], decoded['database'])
        self.assertTrue(decoded['summary']['encrypted'])
        self.assertFalse(self.fixture.transport.frames)

    async def test_pre_update_rotation_is_independent_and_bounded(self):
        await self.schedule.configure(self.settings(keep=1))
        await self.save_now()
        original = self.schedule.path.read_bytes()
        for version in range(200, 204):
            await self.before_update('0.5.0.dev' + str(version))
        updates = self.schedule.updates
        self.assertEqual(len(list(updates.folder.glob('*.halobackup'))), 3)
        self.assertEqual([r['target'] for r in updates.files], ['0.5.0.dev203','0.5.0.dev202','0.5.0.dev201'])
        self.assertEqual(self.schedule.path.read_bytes(), original)
        self.assertEqual(len(list(self.schedule.folder.glob('*.halobackup'))), 1)
        oldest = updates.files[-1]
        path = updates.folder / schedule._filename(oldest)
        path.write_bytes(b'externally changed file')
        with self.assertRaises(ValueError):
            await self.before_update()
        self.assertEqual(path.read_bytes(), b'externally changed file')
        with self.assertRaises(b.BackupManagerError):
            await self.schedule.download(dict(update_id=oldest['id'], unencrypted=True))
        with self.assertRaises(ValueError):
            await self.before_update()
        self.assertEqual(len(list(updates.folder.glob('*.halobackup'))), updates.KEEP + 1)
        self.assertTrue(updates.status()['error'])

    async def test_pre_update_failure_preserves_previous_checkpoint_and_fails_closed(self):
        updates = self.schedule.updates
        with self.assertRaises(b.BackupManagerError):
            await updates.save(self.manager, '0.5.0.dev200')
        async with self.manager.lock:
            with self.assertRaises(b.BackupManagerError):
                await self.before_update()
        await self.before_update()
        previous = updates.files.copy()
        for failure in ('_save', '_verified', 'replace_json'):
            with patch.object(schedule, failure, side_effect=OSError(PASSWORD)):
                with self.assertRaises(OSError):
                    await self.before_update()
            self.assertFalse(self.manager.lock.locked())
            self.assertNotIn(PASSWORD, json.dumps(self.manager.status()))
            self.assertEqual(previous, schedule.BackupSchedule(self.manager).updates.files)
            self.assertEqual(len(list(updates.folder.glob('*.halobackup'))), 1)
        updates.path.chmod(0o644)
        self.assertTrue(schedule.BackupSchedule(self.manager).updates.status()['error'])
        with self.assertRaises(ValueError):
            await self.before_update()

    async def test_reminder_counts_manual_and_scheduled_copies_only(self):
        self.assertTrue(self.schedule.reminder())
        for age, expected in ((0, False), (29, False), (30, True), (32, True), (-1, True)):
            self.fixture.store.set('installation_last_backup',
                {'created_at':schedule._stamp(self.now - timedelta(days=age))})
            self.assertEqual(bool(self.schedule.reminder()), expected)
        self.fixture.store.set('installation_last_backup', {'created_at':'malformed'})
        self.assertTrue(self.schedule.reminder())
        self.schedule.state['files'] = [{'created_at':schedule._stamp(self.now)}]
        self.assertIsNone(self.schedule.reminder())
        self.now += timedelta(days=30)
        self.assertIn('30 days', self.schedule.reminder())

    async def test_update_copy_download_checks_owner_and_origin(self):
        self.manager.trusted_lan_backups = False
        await self.before_update()
        host = HOST + ':' + str(PORT)
        app = server.create_app(self.fixture.runtime, None, trusted_lan_no_auth=True, allowed_host=host)
        async with TestClient(TestServer(app)) as client:
            headers = {'Host':host, 'Origin':'http://' + host}
            status = await (await client.get('/api/backup/status', headers=headers)).json()
            saved = status['schedule']['pre_update']['files'][0]
            self.assertNotIn(self.schedule.updates.files[0]['password'], json.dumps(status))
            data = dict(update_id=saved['id'], password=PASSWORD)
            url = '/api/backup/download'
            self.assertEqual((await client.post(url, headers=headers, json=data)).status, 403)
            headers['Authorization'] = basic_header('halo', self.fixture.token)
            self.assertEqual((await client.post(url, headers=dict(headers, Origin='https://bad.invalid'),
                                                json=data)).status, 403)
            result = await (await client.post(url, headers=headers, json=data)).json()
            decoded = decode_backup(base64.b64decode(result['archive']), PASSWORD)
            self.assertNotEqual(decoded['settings']['api_token'], self.fixture.token)
            self.assertEqual(decoded['summary']['devices'], 2)
            self.assertFalse(self.fixture.transport.frames)
