"""Offline transfer exercises. There is no Bluetooth adapter or external broker."""
import asyncio
import base64
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from avionmesh_pi import backup_manager as b, service, quickstart as q, server, transfer as t
from avionmesh_pi.browser_auth import basic_header
from avionmesh_pi.installation_backup import decode_backup, InstallationBackupError
from avionmesh_pi.protocol import derive_mcp_key
from avionmesh_pi.storage import Store
from test_backup_manager import SyntheticInstallation, HOST, PORT, PASSWORD
from test_backup_http import confirmations


class TransferTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name).resolve()
        self.addCleanup(self.temp.cleanup)
        self.old = SyntheticInstallation(self.root/'original')
        self.addAsyncCleanup(self.old.close)
        self.old.settings._persist(self.old.settings._value)
        self.config = self.old.config
        self.restarts = []
        self.manager = b.BackupManager(self.old.runtime, self.config, self.restarts.append)
        self.old.runtime.backup_manager = self.manager
        self.addCleanup(self.manager.clear)
        self.start = dict(revision=self.manager.transfer_revision, confirm_pause=True)
        self.headers = {'Host': HOST + ':' + str(PORT)}
        self.client = await self.open(server.create_app(self.old.runtime, None, trusted_lan_no_auth=True,
                                                       allowed_host=self.headers['Host']))

    async def open(self, app):
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def pause(self):
        result = await self.client.post('/api/backup/transfer', headers=self.headers, json=self.start)
        self.assertEqual(result.status, 202, await result.text())
        self.assertEqual(self.restarts, [t.RESTART_FOR_TRANSFER])
        self.assertTrue(self.old.runtime.maintenance)
        self.assertFalse(self.old.transport.frames)
        self.assertTrue(t.paused(self.old.store))
        with self.assertRaises(RuntimeError):
            self.old.store.allocate_sequence()

    async def reopen(self):
        await self.client.close()
        await self.old.settings.close()
        self.old.store.close()
        self.old.store = Store(self.config['state_directory'], self.old.key)
        self.assertTrue(t.paused(self.old.store))
        self.bridge = t.PausedBridge(self.old.store, self.config)
        self.frozen = await self.open(t.frozen_app(self.bridge))

    async def test_pause_reboot_download_restore_and_restart(self):
        inventory = self.old.store.inventory()
        sequence = self.old.store.allocate_sequence()
        await self.pause()
        for route in ('/api/control','/api/backup/transfer','/api/settings/update/install'):
            response = await self.client.post(route, headers=self.headers, json={})
            self.assertEqual(response.status, 409)
        await self.reopen()
        for route in ('/', '/setup.css', '/transfer.js'):
            resp = await self.frozen.get(route, headers=self.headers)
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.headers['Cache-Control'], 'no-store')
        for route in ('/api/control', '/api/backup/restore', '/api/settings/update/install'):
            response = await self.frozen.post(route, headers=self.headers, json={})
            self.assertEqual(response.status, 404)
        paused = await (await self.frozen.get('/api/transfer/status', headers=self.headers)).json()
        self.assertTrue(paused['paused'])
        req = dict(revision=paused['revision'], password=PASSWORD)
        response = await self.frozen.post('/api/transfer/export', json=req, headers=self.headers)
        self.assertEqual(response.status, 200, await response.text())
        result = await response.json()
        self.assertNotIn(self.old.token, json.dumps(result))
        final = decode_backup(base64.b64decode(result['archive']), PASSWORD)
        self.assertNotEqual(self.old.token, final['settings']['api_token'])
        self.assertEqual(final['settings']['mqtt']['broker']['host'], 'broker.invalid')
        self.assertTrue(self.bridge.status()['exported'])
        with self.assertRaises(RuntimeError):
            self.old.store.allocate_sequence()
        # A cancellation from a different browser that predates the download is stale.
        stale = dict(revision=paused['revision'], confirm_unused=True, confirm_discarded=True)
        response = await self.frozen.post('/api/transfer/resume', headers=self.headers, json=stale)
        self.assertEqual(response.status, 409)
        self.assertFalse(self.bridge.resume.is_set())
        await self.frozen.close()
        await self.reopen()
        self.assertTrue(self.bridge.status()['exported'])
        with self.assertRaises(RuntimeError):
            self.old.store.require_tx_ready()
        await self.frozen.close()
        self.old.store.close()
        destination = self.root/'new'
        address = '192.168.50.21'
        with q.installation_lock(destination), redirect_stdout(io.StringIO()):
            token = q.password(destination)
            async def install(plan):
                await asyncio.to_thread(q.restore_installation, destination, address, PORT, 'hci1', token, plan)
            setup = b.BackupManager(install=install)
            preview = await setup.preview(dict(archive=result['archive'], password=PASSWORD))
            self.assertTrue(preview['can_restore'])
            await setup.restore(confirmations(preview))
        for _ in range(2):
            with q.installation_lock(destination):
                cfg = q.existing_config(destination, address, PORT, 'hci1')
                key = derive_mcp_key(service.private_text(cfg['mesh_passphrase_file']))
                self.assertEqual(key, self.old.key)
                replacement = Store(cfg['state_directory'], key)
                try:
                    self.assertEqual(replacement.inventory(), inventory)
                    self.assertEqual(replacement.get('device_rooms')['40001'], 'Synthetic room')
                    self.assertEqual(replacement.get('native_scenes_v1')[0]['name'], 'Synthetic scene')
                    self.assertIsNone(t.paused(replacement))
                    self.assertGreater(replacement.allocate_sequence(), sequence)
                    sequence = replacement.get('sequence')
                finally:
                    replacement.close()

    async def test_pause_fails_closed_on_bad_confirmation_busy_or_pending(self):
        for bad in (dict(self.start, confirm_pause=1), {}, dict(self.start, revision='old')):
            res = await self.client.post('/api/backup/transfer', headers=self.headers, json=bad)
            self.assertEqual(res.status, 409)
        async with self.manager.lock:
            res = await self.client.post('/api/backup/transfer', headers=self.headers, json=self.start)
            self.assertEqual(res.status, 409)
        self.old.store.begin('claim', 40001, {})
        res = await self.client.post('/api/backup/transfer', headers=self.headers, json=self.start)
        self.assertEqual(res.status, 409)
        self.assertFalse(self.restarts)
        self.assertIsNone(t.paused(self.old.store))
        self.old.store.require_tx_ready()

    async def test_bad_scene_blocks_pause_and_an_invalid_final_copy_stays_fenced(self):
        rows = self.old.store.get('native_scenes_v1')
        rows[0]['members'][0]['brightness'] = 999
        self.old.store.set('native_scenes_v1', rows)
        bad = b.snapshot_db(self.old.store.db)
        response = await self.client.post('/api/backup/transfer', headers=self.headers, json=self.start)
        self.assertEqual((await response.json())['error'], 'invalid_scenes')
        self.assertFalse(self.restarts)
        self.assertIsNone(t.paused(self.old.store))
        rows[0]['members'][0]['brightness'] = 128
        self.old.store.set('native_scenes_v1', rows)
        await self.pause()
        await self.reopen()
        before = self.bridge.status()
        req = dict(revision=before['revision'], unencrypted=True)
        with patch.object(t, 'portable_copy', return_value=bad):
            response = await self.frozen.post('/api/transfer/export', headers=self.headers, json=req)
        self.assertEqual((await response.json())['error'], 'invalid_scenes')
        self.assertEqual(self.bridge.status(), before)
        self.assertFalse(before['exported'])
        self.assertTrue(t.paused(self.old.store))
        self.assertFalse(self.old.transport.frames)

    async def test_owner_origin_guard_and_unencrypted_choice(self):
        self.config['trusted_lan_backups'] = False
        self.manager.trusted_lan_backups = False
        res = await self.client.post('/api/backup/transfer', headers=self.headers, json=self.start)
        self.assertEqual(res.status, 403)
        self.headers['Authorization'] = basic_header('halo', self.old.token)
        await self.pause()
        await self.reopen()
        req = dict(revision=self.bridge.status()['revision'], password=PASSWORD)
        for headers in ({'Host':self.headers['Host']}, dict(self.headers, Host='foreign.invalid'),
                        dict(self.headers, Origin='http://foreign.invalid')):
            result = await self.frozen.post('/api/transfer/export', headers=headers, json=req)
            self.assertEqual(result.status, 403)
        result = await self.frozen.post('/api/transfer/export', headers=self.headers,
                                        json=dict(revision=req['revision'], unencrypted=True))
        self.assertEqual(result.status, 400)
        self.assertFalse(self.bridge.status()['exported'])
        reply = await self.frozen.post('/api/transfer/export', headers=self.headers, json=req)
        self.assertEqual(reply.status, 200, await reply.text())

    async def test_failed_download_remains_fenced_then_new_copy(self):
        await self.pause()
        await self.reopen()
        req = dict(revision=self.bridge.status()['revision'], password='short')
        with self.assertRaises(InstallationBackupError):
            await self.bridge.act('export', req)
        self.assertFalse(self.bridge.status()['exported'])
        req = dict(revision=req['revision'], unencrypted=True)
        res = await self.bridge.act('export', req)
        self.assertFalse(res['summary']['encrypted'])
        self.assertEqual(res['revision'], self.bridge.status()['revision'])
        self.assertTrue(t.paused(self.old.store))
        with self.assertRaises(b.BackupManagerError):
            await self.bridge.act('resume', dict(revision=res['revision'],confirm_unused=True,confirm_discarded=1))

    async def test_frozen_service_reboot_cancel_only_after_http_cleanup(self):
        await self.pause()
        await self.client.close()
        await self.old.settings.close()
        self.old.store.close()
        events = []
        class StopTest(Exception): pass
        class Runner:
            def __init__(self, app, **kwargs): pass
            async def setup(self): pass
            async def cleanup(self): events.append('offline_http_closed')
        class Site:
            def __init__(self, *args): pass
            async def start(inner):
                bridge = observed[0]
                self.assertTrue(t.paused(bridge.store))
                await bridge.act('resume',dict(revision=bridge.status()['revision'],
                    confirm_unused=True, confirm_discarded=True))
                self.assertTrue(t.paused(bridge.store))
        class Transport:
            def __init__(inner, *args, **kwargs):
                events.append('transport_initialized')
                raise StopTest()
        observed = []
        real = t.frozen_app
        def watch(bridge):
            observed.append(bridge)
            return real(bridge)
        with patch('aiohttp.web.AppRunner', Runner), patch('aiohttp.web.TCPSite', Site), \
                patch('avionmesh_pi.bootstrap.AutoBlueZTransport', Transport), patch.object(t, 'frozen_app', watch):
            with self.assertRaises(StopTest):
                await service.serve(self.config)
        self.assertEqual(events, ['offline_http_closed','transport_initialized'])
        self.old.store = Store(self.config['state_directory'], self.old.key)
        self.old.store.require_tx_ready()
        self.assertIsNone(t.paused(self.old.store))

    async def test_discard_only_own_preview(self):
        blob = await self.manager.create(dict(password=PASSWORD))
        review = await self.manager.preview(dict(password=PASSWORD, archive=blob['archive']))
        data = {k:review[k] for k in ('revision','preview_id')}
        resp = await self.client.post('/api/backup/discard', headers=self.headers, json=dict(data, revision='stale'))
        self.assertEqual(resp.status, 409)
        self.assertIsNotNone(self.manager.review)
        for _ in range(2):
            resp = await self.client.post('/api/backup/discard', headers=self.headers, json=data)
            self.assertEqual(resp.status, 200)
        self.assertIsNone(self.manager.review)

    async def test_unrelated_superseded_installation_does_not_offer_transfer(self):
        self.old.store.set(t.SUPERSEDED, {'format':1, 'generation':'a'*32})
        self.assertIsNone(t.paused(self.old.store))
        with self.assertRaises(RuntimeError):
            self.old.store.require_tx_ready()
