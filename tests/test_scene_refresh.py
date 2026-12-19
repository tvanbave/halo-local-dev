"""Idle scene proof recovery with an authenticated, synthetic transport."""
import asyncio
import tempfile
import unittest
from unittest.mock import patch

from avionmesh_pi.bridge import load_devices
from avionmesh_pi.protocol import decrypt_mcp
from avionmesh_pi.runtime import Runtime
from avionmesh_pi.scene_engine import KEY as SCENES, PROOFS
from support import synthetic_store
import test_observation_refresh as observation
from test_observation_refresh import KEY, Mesh


class SceneMesh(Mesh):
    def __init__(self, owner):
        super().__init__(owner)
        self.values = {(40001, 1): bytes.fromhex('020fa000'), (40001, 33): bytes.fromhex('80000000')}
        self.sent = asyncio.Event()

    async def send(self, frame):
        p = decrypt_mcp(frame, KEY)
        if p.payload[1] != 34:
            return await super().send(frame)
        self.frames.append((self.owner.now, p))
        self.sent.set()
        if p.mcp_address not in self.silent:
            selector = p.payload[5]
            value = self.values.get((p.mcp_address, selector), b'\xff'*4)
            self.reply(p.mcp_address, bytes([1, 34, p.payload[4], selector]) + value)
        if self.on_send:
            self.on_send(p)


class SceneRefreshTests(unittest.IsolatedAsyncioTestCase):
    run_worker = observation.ObservationRefreshTests.run_worker

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = synthetic_store(self.temp.name, KEY)
        self.store.import_inventory({'devices': [
            dict(device_id=40001, product_id=134, name='Member', exposed=False),
            dict(device_id=40002, product_id=93, name='Nonmember', exposed=True),
            dict(device_id=40003, product_id=127, name='Keypad', exposed=False)], 'groups': []})
        self.now = 10
        self.mesh = SceneMesh(self)
        r = self.runtime = Runtime(self.store, KEY, self.mesh, clock=lambda: self.now)
        self.engine, self.refresh = r.scene_engine, r.scene_refresher
        self.engine.gap = 0
        self.engine.read_timeout = .01
        self.row = dict(id='a'*32, reference=1, name='Reading', exposed=True, owner=self.engine._owner(),
                        members=[dict(target=40001, brightness=128, kelvin=4000)])
        self.store.set(SCENES, [self.row])
        self.messages = []
        r.sink = self.messages.append
        r.capabilities.update(native_scenes=True, inventory_complete=True)
        r.mesh_ready = r.mqtt_ready = True
        r.session()

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()
        self.assertTrue(all(packet.payload[0] == 1 for _, packet in self.mesh.frames),
                        'A background refresh must only send Get commands')

    def ready(self):
        return self.engine.status()['scenes'][0]['activation_ready']

    def availability(self):
        return [m['payload'] for m in self.messages
                if '/scene/' in m['topic'] and m['topic'].endswith('/availability')]

    async def test_worker_restores_missing_proof_and_mqtt_only_after_full_read(self):
        self.assertEqual(self.availability()[-1], 'offline')
        self.assertEqual(self.engine.status()['scenes'][0]['verification_reason'], 'proof_missing')

        def stop(tick):
            if tick == 1:
                self.assertEqual(self.refresh.progress['checked'], 1)
                self.assertFalse(self.ready())
                self.assertEqual(self.availability()[-1], 'offline')
            return tick == 2

        await self.run_worker(stop, gap=0)
        self.assertEqual(self.refresh.progress['state'], 'verified')
        self.assertEqual(self.availability()[-1], 'online')
        self.assertTrue(self.ready())
        self.assertEqual(self.store.get(PROOFS)[self.row['id']], self.engine._stamp(self.row))
        self.assertEqual([(p.mcp_address, p.payload[5]) for _, p in self.mesh.frames if p.payload[1] == 34],
                         [(address, selector) for address in (40001, 40002) for selector in (1, 33, 1, 33)])
        self.mesh.frames.clear()
        self.runtime.session()
        await self.refresh.tick()
        self.assertEqual(self.mesh.frames, [])

    async def test_stale_inventory_proof_rechecks_new_light_with_mqtt_offline(self):
        self.engine._grant(self.row)
        inventory = self.store.inventory()
        inventory['devices'].append(dict(device_id=40004, product_id=134, name='Extra', exposed=False))
        self.store.set('inventory', inventory)
        self.runtime.core.devices = {d.device_id: d for d in load_devices(inventory['devices'])}
        self.runtime.mqtt_ready = False
        self.assertEqual(self.engine.status()['scenes'][0]['verification_reason'], 'inventory_or_preset_changed')
        for _ in range(3):
            await self.refresh.tick()
        self.assertEqual(len(self.mesh.frames), 12)
        self.assertTrue(self.ready())
        self.assertNotIn('online', self.availability())

    async def test_large_inventory_keeps_progress_across_long_light_sweeps(self):
        inventory = self.store.inventory()
        inventory['devices'].extend(dict(device_id=t, product_id=93, name=f'Lamp {t}', exposed=False)
                                    for t in range(40004, 40066))
        self.store.set('inventory', inventory)
        self.runtime.core.devices = {d.device_id: d for d in load_devices(inventory['devices'])}
        self.engine.gap = .15
        await self.run_worker(lambda _tick: self.refresh.progress['state'] == 'verified',
                              cadence=30, gap=.5, tick=1)
        self.assertGreater(self.runtime.observation_refresh_progress['passes'], 1)
        commands = [p for _, p in self.mesh.frames if p.payload[1] == 34]
        self.assertEqual(len(commands), 64 * 4)
        self.assertTrue(self.ready())

    async def test_changed_preset_stays_blocked_when_old_inventory_returns(self):
        self.engine._grant(self.row)
        original = self.store.inventory()
        expanded = self.store.inventory()
        expanded['devices'].append(dict(device_id=40004, product_id=134, name='Extra', exposed=False))
        self.store.set('inventory', expanded)
        self.runtime.core.devices = {d.device_id: d for d in load_devices(expanded['devices'])}
        self.mesh.values[40001, 1] = bytes.fromhex('020bb800')
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['reason'], 'preset_mismatch')
        self.store.set('inventory', original)
        self.runtime.core.devices.pop(40004)
        self.assertNotIn(self.row['id'], self.store.get(PROOFS))
        self.assertFalse(self.ready())

    async def test_expired_partial_read_starts_over_on_next_attempt(self):
        await self.refresh.tick()
        self.now += 121_000
        await self.refresh.tick()
        self.assertFalse(self.ready())
        self.assertEqual(len(self.mesh.frames), 4)
        self.now += 60_000
        await self.refresh.tick()
        await self.refresh.tick()
        self.assertTrue(self.ready())
        self.assertEqual([p.mcp_address for _, p in self.mesh.frames], [40001]*8 + [40002]*4)

    async def test_failed_durable_grant_does_not_publish_or_allow_recall(self):
        await self.refresh.tick()
        original = self.store.set

        def failing_set(key, value):
            if key == PROOFS:
                raise OSError('Synthetic persistence failure')
            return original(key, value)

        with patch.object(self.store, 'set', failing_set):
            await self.refresh.tick()
        self.assertFalse(self.ready())
        self.assertNotIn('online', self.availability())
        self.assertEqual(self.refresh.progress['state'], 'backoff')

    async def test_owner_verification_supersedes_partial_worker(self):
        await self.refresh.tick()
        await self.engine.verify(self.row['id'])
        self.mesh.frames.clear()
        await self.refresh.tick()
        await self.refresh.tick()
        self.assertEqual(self.mesh.frames, [])
        self.assertTrue(self.ready())
        self.assertEqual(self.availability()[-1], 'online')
        self.assertEqual(self.refresh.progress['state'], 'idle')

    async def test_foreground_interrupts_reply_wait_without_counting_a_failure(self):
        self.engine.read_timeout = 30
        self.mesh.silent.add(40001)
        worker = asyncio.create_task(self.refresh.tick())
        try:
            await asyncio.wait_for(self.mesh.sent.wait(), 1)
            async with self.runtime.foreground_request(timeout=.5):
                self.assertFalse(self.runtime.operation.locked())
                self.assertFalse(self.ready())
            await worker
            self.assertFalse(self.runtime.waiters)
            self.assertEqual(self.refresh.progress['state'], 'waiting_foreground')
            self.mesh.silent.clear()
            await self.refresh.tick()
            await self.refresh.tick()
            self.assertTrue(self.ready())
            self.assertEqual(self.refresh.progress['attempts'], 1)
        finally:
            if not worker.done():
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)

    async def test_no_input_when_disabled_incomplete_preview_or_owner_changed(self):
        r = self.runtime
        r.capabilities['native_scenes'] = False
        await self.refresh.tick()
        r.capabilities.update(native_scenes=True, inventory_complete=False)
        await self.refresh.tick()
        r.capabilities['inventory_complete'] = True
        for field in ('preview_only', 'maintenance'):
            with patch.object(r, field, True, create=True):
                await self.refresh.tick()
        self.store.set(SCENES, [dict(self.row, owner='foreign')])
        await self.refresh.tick()
        self.assertFalse(self.mesh.frames)
        self.assertFalse(self.ready())

    async def test_unchecked_set_aside_pending_and_inconsistent_inventory_are_skipped(self):
        self.engine._note_unchecked(self.row['id'], [40002])
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['reason'], 'unchecked_lights')
        self.engine._note_unchecked(self.row['id'], [40004])
        self.now += 31_000
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['reason'], 'unchecked_lights')
        self.engine._note_unchecked(self.row['id'], [])
        self.engine._reserve_aside(1, self.row['id'], 'example', 'set_aside')
        self.now += 31_000
        await self.refresh.tick()
        self.engine._clear_aside(self.row['id'])
        self.now += 31_000
        missing = self.runtime.core.devices.pop(40002)
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['reason'], 'incomplete_inventory')
        self.runtime.core.devices[40002] = missing
        self.store.begin('example', 40002, {})
        self.now += 31_000
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['state'], 'waiting_operation')
        self.assertEqual(self.mesh.frames, [])

    async def test_reserved_target_on_nonmember_never_enables_recall(self):
        self.mesh.values[40002, 33] = bytes.fromhex('80000000')
        await self.refresh.tick()
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['state'], 'needs_review')
        self.assertEqual(self.refresh.progress['reason'], 'preset_mismatch')
        self.now += 1_000_000
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['target'], 40002)
        self.assertEqual(len(self.mesh.frames), 8)
        self.assertFalse(self.ready())
        self.assertNotIn('online', self.availability())

    async def test_silence_backs_off_then_requires_review_and_does_not_starve_other_scenes(self):
        second = dict(self.row, id='b'*32, reference=2, exposed=False)
        self.store.set(SCENES, [self.row, second])
        self.mesh.values.update({(40001, 2): self.mesh.values[40001, 1], (40001, 34): self.mesh.values[40001, 33]})
        self.mesh.silent.add(40001)
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['state'], 'backoff')
        self.mesh.silent.clear()
        await self.refresh.tick()
        await self.refresh.tick()
        self.assertTrue(self.engine._leased(second))
        self.assertFalse(self.ready())
        self.mesh.silent.add(40001)
        for delay in (60_000, 300_000):
            self.now += delay
            await self.refresh.tick()
        self.assertEqual(self.refresh.progress['state'], 'needs_review')
        self.now += 1_000_000
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['target'], 40001)
        self.assertEqual(len(self.mesh.frames), 11)
        self.assertFalse(self.ready())

    async def test_partial_results_do_not_cross_sessions_or_external_changes(self):
        await self.refresh.tick()
        self.runtime.session()
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['checked'], 1)
        self.mesh.reply(40001, bytes.fromhex('022200009901020bb800'))
        await self.refresh.tick()
        self.assertFalse(self.ready())
        self.assertEqual(len(self.mesh.frames), 8)
        self.assertNotIn('online', self.availability())

    async def test_pending_after_first_light_discards_partial_progress(self):
        await self.refresh.tick()
        self.store.begin('example', 40002, {})
        await self.refresh.tick()
        self.assertEqual(self.refresh.progress['state'], 'waiting_operation')
        self.assertIsNone(self.refresh.active)
        self.assertEqual(len(self.mesh.frames), 4)
        self.assertFalse(self.ready())

    async def test_mutation_after_final_response_prevents_grant(self):
        def inject(_packet):
            if len(self.mesh.frames) == 8:
                self.mesh.reply(40001, bytes.fromhex('022200009901020bb800'))

        self.mesh.on_send = inject
        await self.refresh.tick()
        await self.refresh.tick()
        self.assertFalse(self.ready())
        self.assertNotIn('online', self.availability())
