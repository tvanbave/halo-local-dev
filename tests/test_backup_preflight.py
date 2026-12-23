"""Exercise portable backup admission against disposable installations only."""
import asyncio
import base64
import copy
from datetime import timedelta
import hashlib
import json
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest
from unittest.mock import AsyncMock, patch

from avionmesh_pi import backup_manager as b, backup_schedule as s, installation_backup as archive
from avionmesh_pi import quickstart as q
from avionmesh_pi.restore_state import RestoreStateError, SCENES
from avionmesh_pi.storage import Store
from test_backup_http import confirmations
from test_backup_manager import HOST, PASSWORD, PORT, SyntheticInstallation
from test_service import INVENTORY


class PortableBackupChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.source = SyntheticInstallation(self.root / 'source')
        self.addAsyncCleanup(self.source.close)
        self.store = self.source.store
        self.manager = b.BackupManager(self.source.runtime, self.source.config)
        self.addCleanup(self.manager.clear)
        self.schedule = self.manager.schedule
        self.schedule.mirror = self.root / 'share'
        self.now = s._utc() + timedelta(days=1)
        self.schedule.clock = lambda: self.now
        self.target = b.BackupManager(install=AsyncMock())
        self.addCleanup(self.target.clear)

    def damage_scene(self):
        rows = self.store.get(SCENES)
        rows[0]['members'][0]['brightness'] = 999
        self.store.set(SCENES, rows)

    async def check_file(self, result, password=None):
        data = {'archive': result['archive']}
        if password:
            data['password'] = password
        preview = await self.target.preview(data)
        self.assertEqual(preview['mode'], 'replacement')
        self.assertTrue(preview['can_restore'], preview['blockers'])
        return preview

    async def test_manual_rejects_invalid_scene_without_advancing_history(self):
        self.damage_scene()
        before = b.snapshot_db(self.store.db)
        for request in ({'unencrypted': True}, {'password': PASSWORD}):
            with self.assertRaises(RestoreStateError) as caught:
                await self.manager.create(request)
            self.assertEqual(caught.exception.code, 'invalid_scenes')
            self.assertNotIn('Synthetic scene', str(caught.exception))
            self.assertIsNone(self.manager.status()['last_backup'])
            self.assertTrue(self.schedule.reminder())
            self.assertEqual(b.snapshot_db(self.store.db), before)
        self.assertFalse(self.source.transport.frames)

    async def test_checks_exact_archive_version_database_digest_and_creation_time(self):
        good = b.snapshot_db(self.store.db)
        settings = b.portable_settings(self.source.runtime, self.source.config)
        stamp = '2026-01-01T00:00:00Z'
        newer = archive.encode_backup(good, settings, None, unencrypted=True, version='0.5.0.dev999999')
        with patch.object(b, 'encode_backup', return_value=newer), self.assertRaises(b.BackupManagerError) as error:
            await self.manager.create({'unencrypted': True})
        self.assertEqual(error.exception.code, 'backup_version_unsupported')
        original = self.store.get(SCENES)
        self.damage_scene()
        bad = b.snapshot_db(self.store.db)
        self.store.set(SCENES, original)
        blob = archive.encode_backup(bad, settings, None, unencrypted=True, created_at=stamp)
        with patch.object(b, 'encode_backup', return_value=blob), \
                patch.object(b, 'validate_restored_database', wraps=b.validate_restored_database) as check:
            with self.assertRaises(RestoreStateError):
                await self.manager.create({'unencrypted': True})
            check.assert_called_once_with(bad, backup_digest=hashlib.sha256(blob).hexdigest(), created_at=stamp)
        self.assertIsNone(self.manager.status()['last_backup'])

    async def test_rebuilt_size_limit_matches_replacement_preview(self):
        # A compact JSON array grows during reserialization. Use a small limit
        # so this test works independently of SQLite's page size.
        self.store.db.execute('INSERT INTO metadata VALUES (?,?)', ('compact', '[' + '0,' * 80000 + '0]'))
        raw = b.snapshot_db(self.store.db)
        settings = b.portable_settings(self.source.runtime, self.source.config)
        with patch.object(archive, 'MAX_DATABASE_BYTES', len(raw)):
            blob = archive.encode_backup(raw, settings, None, unencrypted=True)
            preview = await self.target.preview({'archive': base64.b64encode(blob).decode()})
            self.assertFalse(preview['can_restore'])
            self.assertIn('8 MiB', preview['blockers'][0])
            with self.assertRaises(RestoreStateError) as refusal:
                await self.manager.create({'unencrypted': True})
            self.assertEqual(refusal.exception.code, 'restore_too_large')
        self.assertIsNone(self.manager.status()['last_backup'])

    async def test_controller_startup_records_must_survive_reopening(self):
        self.store.db.execute('INSERT INTO bindings VALUES (?,?,0)', (40001, '{"slots":[{}]}'))
        with self.assertRaisesRegex(RestoreStateError, 'controller bindings'):
            await self.manager.create({'unencrypted': True})
        self.store.save_binding(40001, {'slots': [{'target': 65535}, {'target': 291}]})
        self.store.set('local_modes', [{}])
        with self.assertRaisesRegex(RestoreStateError, 'controller modes'):
            await self.manager.create({'unencrypted': True})
        self.assertIsNone(self.manager.status()['last_backup'])
        self.store.set('local_modes', [40001])
        await self.check_file(await self.manager.create({'unencrypted': True}))

    async def test_failed_checks_preserve_old_reminder_and_transmitter_history(self):
        stale = dict(created_at=s._stamp(self.now - timedelta(days=45)), version=b.__version__)
        self.store.set('installation_last_backup', stale)
        before = b.snapshot_db(self.store.db)
        settings = b.portable_settings(self.source.runtime, self.source.config)
        for key, value, code in (('sequence', 0xffffff, 'sequence_exhausted'),
                                 ('known_targets', [1], 'invalid_reservations'),
                                 ('tx_restore_admission_v1', {}, 'invalid_restore_history'),
                                 ('tx_retirement', {}, 'retired_transmitter'),
                                 ('installation_superseded_v1', {}, 'superseded_installation'),
                                 ('tx_admission', None, 'invalid_admission')):
            with self.subTest(key=key):
                path = self.root / (key + '.sqlite3')
                path.write_bytes(before)
                db = sqlite3.connect(path)
                try:
                    with db:
                        db.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)', (key, json.dumps(value)))
                finally:
                    db.close()
                with patch.object(self.manager, 'capture', return_value=(path.read_bytes(), settings)), \
                        self.assertRaises(RestoreStateError) as caught:
                    await self.manager.create({'unencrypted': True})
                self.assertEqual(caught.exception.code, code)
                self.assertEqual(b.snapshot_db(self.store.db), before)
                self.assertEqual(self.manager.status()['last_backup'], stale)
                self.assertIn('45 days', self.schedule.reminder())

    async def test_cloud_import_and_interrupted_operation_survive_a_replacement(self):
        imported = dict(location={'id': 'synthetic-location', 'name': 'Synthetic home'},
                        passphrase='synthetic-cloud-passphrase', inventory=copy.deepcopy(INVENTORY))
        source = SyntheticInstallation(self.root / 'import', imported=imported)
        self.addAsyncCleanup(source.close)
        manager = b.BackupManager(source.runtime, source.config)
        self.addCleanup(manager.clear)
        receipt = source.store.begin('group_membership', 40002, {'group': 291})
        source.store.transition(receipt, 'prepared', 'attempted')
        admission = source.store.get('tx_admission')
        self.assertEqual(admission['document']['mode'], 'esp_compatible_import')
        destination = self.root / 'replacement'
        with q.installation_lock(destination):
            token = q.password(destination)
            async def install(plan):
                await asyncio.to_thread(q.restore_installation, destination, HOST, PORT, 'hci0', token, plan)
            self.target.install = install
            result = await manager.create({'password': PASSWORD})
            preview = await self.check_file(result, PASSWORD)
            self.assertEqual(preview['summary']['pending_operations'], 1)
            self.assertEqual(source.store.journals()[0]['status'], 'attempted')
            self.assertIsNone(source.store.get('tx_restore_admission_v1'))
            await self.target.restore(confirmations(preview))
            config = q.existing_config(destination, HOST, PORT, 'hci0')
            restored = Store(config['state_directory'], source.key)
            try:
                self.assertEqual(restored.get('tx_admission'), admission)
                self.assertEqual(restored.get('cloud_device_sources'), source.store.get('cloud_device_sources'))
                self.assertEqual(restored.inventory(), source.store.inventory())
                self.assertEqual(restored.get('sequence'), source.store.get('sequence'))
                self.assertEqual(restored.journals(), [dict(source.store.journals()[0], status='uncertain')])
            finally:
                restored.close()
        self.assertFalse(source.transport.frames)

    async def configure(self, password=None):
        await self.schedule.configure(dict(enabled=True, time='02:30', keep=1, day=-1,
            mirror=bool(password), password=password, revision=self.schedule.status()['revision']))

    async def run_due(self):
        self.now += timedelta(days=1)
        return await self.schedule.run()

    async def test_bad_scheduled_copies_never_displace_valid_local_or_mirror_files(self):
        self.schedule.mirror.mkdir()
        (self.schedule.mirror / s.MARKER).write_text('HALO Local')
        original = self.store.get(SCENES)
        for password in (None, PASSWORD):
            await self.configure(password)
            self.store.set(SCENES, original)
            good = await self.run_due()
            self.assertIsNone(good['error'])
            previous = self.schedule.state['copies']
            self.damage_scene()
            self.now += timedelta(days=31)
            with self.assertLogs(s.__name__) as logs:
                for _ in range(2):
                    failed = await self.run_due()
                    self.assertIn('scene', failed['error'])
                    self.assertEqual(failed['files'], good['files'])
                    self.assertEqual(self.schedule.state['copies'], previous)
                    self.assertTrue(self.schedule.reminder())
                    self.assertIsNone(await self.schedule.run())
                    self.assertEqual(s.BackupSchedule(self.manager).status(), failed)
                    self.assertEqual(json.loads(self.schedule.path.read_text())['error'], s.LOCAL_FAILURE)
                    self.assertEqual(self.schedule.check_detail.stat().st_mode & 0o777, 0o600)
            for secret in (PASSWORD, 'Synthetic scene', 'synthetic-mqtt-secret'):
                self.assertNotIn(secret, json.dumps([failed, logs.output]))
                self.assertNotIn(secret, self.schedule.check_detail.read_text())
            self.assertEqual(len(list(self.schedule.folder.iterdir())), 1)
            result = await self.schedule.download({'id': good['files'][0]['id']})
            await self.check_file(result, password)
            if password:
                self.assertEqual(s._verified(self.schedule.mirror, previous[0], True), base64.b64decode(result['archive']))
        self.assertFalse(self.source.transport.frames)

    async def test_stale_or_untrusted_check_explanation_cannot_hide_or_relabel_the_catalogue(self):
        await self.configure()
        good = await self.run_due()
        self.damage_scene()
        with self.assertLogs(s.__name__):
            await self.run_due()
        path = self.schedule.check_detail
        valid = json.loads(path.read_text())
        for data in ('{', 'null', json.dumps(dict(valid, message=PASSWORD)), 'x' * 1025):
            path.write_text(data)
            reboot = s.BackupSchedule(self.manager).status()
            self.assertFalse(reboot['unavailable'])
            self.assertEqual(reboot['error'], s.LOCAL_FAILURE)
            self.assertEqual(reboot['files'], good['files'])
        path.write_text(json.dumps(valid))
        self.assertIn('scene', s.BackupSchedule(self.manager).status()['error'])
        # A later storage failure can occur in the very same second.
        self.schedule._persist(error=s.LOCAL_FAILURE)
        self.assertEqual(s.BackupSchedule(self.manager).status()['error'], s.LOCAL_FAILURE)

    async def test_check_detail_write_failure_preserves_the_schedule_and_last_download(self):
        await self.configure()
        good = await self.run_due()
        self.damage_scene()
        original = s.replace_json
        def fail_detail(path, data):
            if path == self.schedule.check_detail:
                raise OSError(PASSWORD)
            original(path, data)
        with patch.object(s, 'replace_json', side_effect=fail_detail), self.assertLogs(s.__name__) as logs:
            failed = await self.run_due()
        self.assertIn('scene', failed['error'])
        self.assertNotIn(PASSWORD, str(logs.output))
        self.assertFalse(self.schedule.check_detail.exists())
        reopened = s.BackupSchedule(self.manager)
        self.assertEqual(reopened.status()['error'], s.LOCAL_FAILURE)
        self.assertEqual(reopened.status()['files'], good['files'])
        await self.check_file(await reopened.download({'id': good['files'][0]['id']}))

    async def test_interrupted_rotation_waits_for_valid_snapshot(self):
        with patch.object(s, 'MAX_KEEP', 1):
            await self.configure()
            await self.run_due()
            with patch.object(s, '_rotate', side_effect=OSError), self.assertLogs(s.__name__):
                interrupted = await self.run_due()
            self.assertEqual(len(interrupted['files']), 2)
            self.damage_scene()
            with self.assertLogs(s.__name__):
                failed = await self.run_due()
            self.assertEqual(failed['files'], interrupted['files'])
            self.assertEqual(len(list(self.schedule.folder.iterdir())), 2)

    async def test_pre_update_failure_does_not_rotate_or_replace_catalogue(self):
        updates = self.schedule.updates
        self.source.runtime.maintenance = True
        await updates.save(self.manager, '0.5.0.dev200')
        previous = updates.path.read_bytes()
        self.damage_scene()
        for _ in range(updates.KEEP):
            with self.assertRaises(RestoreStateError):
                await updates.save(self.manager, '0.5.0.dev201')
            self.assertIn('scene', updates.status()['error'])
            self.assertEqual(updates.path.read_bytes(), previous)
            self.assertEqual(len(list(updates.folder.iterdir())), 1)
            self.assertFalse(self.manager.lock.locked())
        self.source.runtime.maintenance = False
        reboot = s.BackupSchedule(self.manager).updates
        for password in (None, PASSWORD):
            await self.check_file(await asyncio.to_thread(reboot.export, reboot.files[0], password), password)
        self.assertTrue(self.schedule.reminder())

    async def test_cancelled_check_does_not_hold_radio_or_publish_an_archive(self):
        await self.configure()
        before = self.schedule.status()
        entered, release = asyncio.Event(), threading.Event()
        loop = asyncio.get_running_loop()
        def wait_for_cancel(*args, **kwargs):
            loop.call_soon_threadsafe(entered.set)
            if not release.wait(5):
                raise RuntimeError('Synthetic timeout')
        with patch.object(b, 'validate_restored_database', side_effect=wait_for_cancel):
            task = asyncio.create_task(self.run_due())
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertTrue(self.manager.lock.locked())
                self.assertFalse(self.source.runtime.operation.locked())
                self.assertFalse(self.source.settings._change.locked())
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
        self.assertFalse(self.manager.lock.locked())
        self.assertEqual(self.schedule.status(), before)
        self.assertFalse(self.schedule.folder.exists())
        self.assertTrue(self.schedule.reminder())
