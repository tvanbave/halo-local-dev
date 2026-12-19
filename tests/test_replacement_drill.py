"""Offline acceptance rehearsal using a scheduled archive and two empty installations."""
import asyncio
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from avionmesh_pi import backup_manager as b, quickstart as q
from avionmesh_pi.mqtt_settings import MqttSettings
from avionmesh_pi.protocol import decrypt_mcp, derive_mcp_key, encrypt_mcp
from avionmesh_pi.runtime import Runtime
from avionmesh_pi.service import private_text
from avionmesh_pi.storage import Store
from test_backup_manager import SyntheticInstallation, PASSWORD, PORT
import test_scene_end_to_end as scenes


class Peer(scenes.EncryptedScenePeer):
    """Keep light-side presets independent of either bridge's data folder."""
    async def send(self, frame):
        p = decrypt_mcp(frame, scenes.KEY)
        if p.payload[1] == 34:
            return await super().send(frame)
        if p.payload[1] == 10:
            self.packets.append(p)
            if p.payload[0] == 1:
                self.reply(p.mcp_address, bytes.fromhex('010a00ff'))
        else:
            raise AssertionError('Unexpected radio work during replacement')


def discovery_ids(runtime):
    return sorted((m['topic'],m['payload']['unique_id']) for m in runtime.discovery()
                  if m['topic'].endswith('/config') and isinstance(m['payload'],dict)
                  and 'unique_id' in m['payload'])


class ReplacementAcceptanceTests(unittest.IsolatedAsyncioTestCase):
    async def test_scheduled_archive_on_clean_host_then_another_restart(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            old = SyntheticInstallation(root/'first')
            origin = b.BackupManager(old.runtime, old.config)
            try:
                mesh_key = old.key
                known_devices = old.store.inventory()
                rooms = old.store.get('device_rooms')
                original = discovery_ids(old.runtime)
                self.assertTrue(original)
                scene = old.runtime.scene_engine._require('s'*32)
                old.runtime.scene_engine._grant(scene)
                preset = old.runtime.scene_engine._values(scene['members'][0])
                old.store.allocate_sequence()
                schedule = origin.schedule
                current = datetime(2026, 2, 4, 12, tzinfo=timezone.utc)
                schedule.clock = lambda: current
                await schedule.configure(dict(enabled=True, time='12:10', keep=3, day=-1,
                    mirror=False, password=PASSWORD, revision=schedule.status()['revision']))
                current += timedelta(minutes=11)
                completed = await schedule.run()
                self.assertIsNone(completed['error'])
                copy = await schedule.download(dict(id=completed['files'][0]['id']))
                floor = old.store.get('sequence')
                self.assertFalse(old.transport.frames)
            finally:
                origin.clear()
                await old.close()

            peer = Peer()
            peer.rows[40002,1] = bytes.fromhex(preset['colour'])
            peer.rows[40002,33] = bytes.fromhex(preset['brightness'])
            destination = root/'second'
            address = '192.168.50.21'
            with q.installation_lock(destination), redirect_stdout(io.StringIO()):
                token = q.password(destination)
                async def install(plan):
                    await asyncio.to_thread(q.restore_installation, destination, address, PORT,
                                            'hci1', token, plan)
                manager = b.BackupManager(install=install)
                try:
                    preview = await manager.preview(dict(archive=copy['archive'], password=PASSWORD))
                    self.assertEqual(preview['mode'], 'replacement')
                    self.assertTrue(preview['can_restore'])
                    await manager.restore(dict(preview_id=preview['preview_id'], revision=preview['revision'],
                        confirm_old_bridge_stopped=True, confirm_replace=True, confirm_backup_history=True))
                finally:
                    manager.clear()

            with patch.object(scenes, 'KEY', mesh_key):
                for reboot in range(2):
                    with q.installation_lock(destination):
                        cfg = q.existing_config(destination, address, PORT, 'hci1')
                        key = derive_mcp_key(private_text(cfg['mesh_passphrase_file']))
                        self.assertEqual(key, mesh_key)
                        store = Store(cfg['state_directory'], key)
                        runtime = Runtime(store, key, peer, node=cfg['node'], clock=lambda:10)
                        settings = MqttSettings(runtime, cfg['state_directory'])
                        try:
                            runtime.mqtt_settings = settings
                            self.assertEqual(settings._value['broker']['host'], 'broker.invalid')
                            self.assertFalse(b.BackupManager(runtime, cfg).schedule.status()['enabled'])
                            runtime.capabilities.update(native_scenes=True, inventory_complete=True)
                            runtime.mesh_ready = runtime.mqtt_ready = True
                            peer.receiver = runtime.observe
                            runtime.session()
                            self.assertEqual(store.inventory(), known_devices)
                            self.assertEqual(store.get('device_rooms'), rooms)
                            self.assertEqual(discovery_ids(runtime), original)
                            self.assertEqual(store.get('sequence'), floor)
                            peer.packets.clear()
                            engine = runtime.scene_engine
                            engine.gap = 0
                            if not reboot:
                                with self.assertRaisesRegex(RuntimeError, 'verification'):
                                    await engine.activate(scene['id'])
                                self.assertFalse(peer.packets)
                                await engine.verify(scene['id'])
                                self.assertTrue(peer.packets)
                                self.assertTrue(all(p.payload[0] == 1 for p in peer.packets))
                            before = len(peer.packets)
                            await engine.activate(scene['id'])
                            self.assertEqual(len(peer.packets), before+1)
                            self.assertEqual(peer.packets[-1].payload[:2], bytes([0,34]))
                            await runtime.control(291, {'state':'ON'}, local=True, confirm=False)
                            self.assertEqual(peer.packets[-2].payload[:2], bytes([0,10]))
                            self.assertEqual(peer.packets[-2].payload[2:4], bytes.fromhex('0123'))
                            output = []
                            runtime.sink = output.append
                            raw = bytes.fromhex('008073000a012300ff00000000')
                            runtime.observe(encrypt_mcp(raw, key, 100+reboot, 40001), 10)
                            self.assertTrue(any(isinstance(m['payload'],dict) and
                                m['payload'].get('source') == 40001 for m in output))
                            self.assertTrue(all(p.sequence > floor for p in peer.packets))
                            floor = store.get('sequence')
                        finally:
                            await settings.close()
                            store.close()
