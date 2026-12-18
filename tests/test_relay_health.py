"""A relay that accepts writes but forwards nothing back is replaced. Synthetic only."""
import asyncio
import tempfile
import unittest
from unittest.mock import patch

import test_bootstrap_automatic as auto
from avionmesh_pi import relay_health
from avionmesh_pi.relay_health import RelayHealth, SILENT_AFTER_MS, SILENT_MIN_SENDS, SKIP_FIRST_SECONDS, SKIP_MAX_SECONDS
from avionmesh_pi.relay_settings import relay_status
from avionmesh_pi.runtime import Runtime
from support import synthetic_store
from test_service import KEY

TALL = '02:00:00:00:00:6F'
LIVING = '02:00:00:00:00:66'
BASEMENT = '02:00:00:00:00:12'


class Clock:
    def __init__(self):
        self.ms, self.wall = 1_000, 1_800_000_000.0

    def __call__(self):
        return self.ms

    def advance(self, ms):
        self.ms += ms
        self.wall += ms / 1000


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = synthetic_store(self.temp.name, KEY)
        self.clock = Clock()
        self.health = RelayHealth(self.store, self.clock, wall=lambda: self.clock.wall)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()


class RelayHealthTests(StoreCase):
    def test_bounded_connection_history_and_live_uptime(self):
        h = self.health
        h.stop(failed=True)
        self.assertEqual(h.status()['history'], [])
        self.assertIsNone(h.status()['connected_ms'])
        for _ in range(13):
            h.start(TALL)
            h.heard()
            self.clock.advance(1000)
            h.stop()
        h.start(LIVING)
        self.clock.advance(2100)
        h.mark_silent()
        h.stop()
        h.start(BASEMENT)
        self.clock.advance(800)
        s = h.status()
        self.assertEqual((s['uptime_ms'], s['connected_ms']), (15900, 800))
        self.assertEqual((s['connections'], s['failures'], s['silent_switches']), (15, 1, 1))
        self.assertEqual(len(s['history']), 12)
        self.assertEqual(s['history'][0], dict(address=LIVING, ended_at=int(self.clock.wall - .8),
            duration_ms=2100, reason='silent', frames=0, writes=0))
        self.assertEqual(s['history'][1]['frames'], 1)
        s['history'][1]['frames'] = 20
        self.assertEqual(h.status()['history'][1]['frames'], 1)
        self.assertEqual(RelayHealth(self.store, self.clock).status()['history'], [])

    def test_silent_needs_enough_unanswered_writes_and_time(self):
        self.health.start(TALL)
        for _ in range(SILENT_MIN_SENDS - 1):
            self.health.sent()
        self.clock.advance(SILENT_AFTER_MS * 5)
        self.assertFalse(self.health.silent(), 'too few writes is not evidence')
        self.health.sent()
        self.assertTrue(self.health.silent(), 'the wait counts from the first unanswered write')
        self.health.start(TALL)
        for _ in range(SILENT_MIN_SENDS):
            self.health.sent()
        self.clock.advance(SILENT_AFTER_MS - 1)
        self.assertFalse(self.health.silent())
        self.clock.advance(1)
        self.assertTrue(self.health.silent())

    def test_any_frame_resets_and_idle_bridge_is_never_silent(self):
        self.health.start(TALL)
        self.clock.advance(SILENT_AFTER_MS * 10)
        self.assertFalse(self.health.silent(), 'nothing sent, nothing expected back')
        for _ in range(10):
            self.health.sent()
        self.clock.advance(SILENT_AFTER_MS - 1)
        self.health.heard()
        self.clock.advance(SILENT_AFTER_MS)
        self.assertFalse(self.health.silent())

    def test_not_watching_without_a_connection(self):
        for _ in range(10):
            self.health.sent()
        self.clock.advance(SILENT_AFTER_MS * 2)
        self.assertFalse(self.health.silent())
        self.health.start(TALL)
        self.health.stop()
        self.health.sent()
        self.assertFalse(self.health.silent())

    def test_skip_grows_with_repeats_expires_and_persists(self):
        self.health.start(TALL)
        for count in range(1, 9):
            for _ in range(SILENT_MIN_SENDS):
                self.health.sent()
            self.clock.advance(SILENT_AFTER_MS)
            switch = self.health.mark_silent()
            expected = min(SKIP_FIRST_SECONDS * 2 ** (count - 1), SKIP_MAX_SECONDS)
            self.assertEqual(switch['skipped_until'] - switch['at'], expected)
            self.assertEqual(switch['from'], TALL)
            self.assertEqual(switch['unanswered_writes'], SILENT_MIN_SENDS)
            self.assertEqual(switch['silent_seconds'], SILENT_AFTER_MS // 1000)
            self.health.start(TALL)
        reopened = RelayHealth(self.store, self.clock, wall=lambda: self.clock.wall)
        self.assertIn(TALL, reopened.skipped(), 'a restart must not pick the silent light first again')
        self.clock.advance(SKIP_MAX_SECONDS * 1000)
        self.assertEqual(reopened.skipped(), {})

    def test_light_that_passes_traffic_again_is_forgiven(self):
        self.health.start(TALL)
        for _ in range(SILENT_MIN_SENDS):
            self.health.sent()
        self.clock.advance(SILENT_AFTER_MS)
        self.health.mark_silent()
        self.health.start(LIVING)
        self.health.heard()
        self.assertIn(TALL, self.health.skipped(), 'another light working says nothing about this one')
        self.health.start(TALL)
        self.health.heard()
        self.assertEqual(self.health.skipped(), {})
        self.assertEqual(self.store.get(relay_health.STORE_KEY), {})

    def test_damaged_record_and_store_failures_never_raise(self):
        self.store.set(relay_health.STORE_KEY, {TALL: 'garbage', LIVING: {'until': 'soon'}})
        self.assertEqual(self.health.skipped(), {})
        self.store.set(relay_health.STORE_KEY, ['not', 'a', 'dict'])
        self.assertEqual(self.health.skipped(), {})
        self.health.start(TALL)
        for _ in range(SILENT_MIN_SENDS):
            self.health.sent()
        self.clock.advance(SILENT_AFTER_MS)
        with patch.object(self.store, 'set', side_effect=RuntimeError('synthetic store failure')):
            self.assertEqual(self.health.mark_silent()['from'], TALL)
            self.health.heard()

    def test_records_are_bounded(self):
        for index in range(relay_health.MAX_RECORDS + 8):
            self.health.start('02:00:00:00:01:%02X' % index)
            for _ in range(SILENT_MIN_SENDS):
                self.health.sent()
            self.clock.advance(SILENT_AFTER_MS)
            self.health.mark_silent()
        self.assertEqual(len(self.store.get(relay_health.STORE_KEY)), relay_health.MAX_RECORDS)


class SkippedRankingTests(unittest.IsolatedAsyncioTestCase):
    asyncSetUp = auto.AutomaticTransportTests.asyncSetUp
    asyncTearDown = auto.AutomaticTransportTests.asyncTearDown

    def advertise(self, rows):
        self.scanner.discover.return_value = {i: auto.advertisement(a, rssi) for i, (a, rssi) in enumerate(rows)}

    async def test_strongest_silent_light_is_tried_last(self):
        self.advertise([(TALL, -66), (LIVING, -67), (BASEMENT, -77)])
        self.transport.scan_policy = lambda: ({TALL, LIVING, BASEMENT}, None, set())
        self.transport.relay_skipped = lambda: {TALL: 1}
        await self.transport.connect()
        self.assertEqual(self.transport.selected_address, LIVING)

    async def test_silent_preferred_light_falls_back_like_a_missing_one(self):
        self.advertise([(TALL, -66), (LIVING, -67)])
        self.transport.scan_policy = lambda: ({TALL, LIVING}, LIVING, set())
        self.transport.relay_skipped = lambda: {LIVING: 1}
        await self.transport.connect()
        self.assertEqual(self.transport.selected_address, TALL)
        self.assertEqual(self.transport.attempted_preference, LIVING)

    async def test_skipped_light_is_still_used_when_nothing_else_answers(self):
        self.advertise([(TALL, -66)])
        self.transport.scan_policy = lambda: ({TALL}, None, set())
        self.transport.relay_skipped = lambda: {TALL: 1}
        await self.transport.connect()
        self.assertEqual(self.transport.selected_address, TALL)

    async def test_broken_health_records_never_block_connecting(self):
        self.advertise([(TALL, -66), (LIVING, -67)])
        def broken():
            raise RuntimeError('synthetic store failure')
        self.transport.scan_policy = lambda: ({TALL, LIVING}, None, set())
        self.transport.relay_skipped = broken
        await self.transport.connect()
        self.assertEqual(self.transport.selected_address, TALL)


class LoopTransport:
    """Accepts every write; forwards frames only when the test puts them in the queue."""
    dropped = 0

    def __init__(self, addresses):
        self.addresses = list(addresses)
        self.address = None
        self.ready = False
        self.queue = asyncio.Queue()
        self.connects = asyncio.Queue()
        self.disconnects = 0
        self.relay_skipped = None

    async def connect(self):
        skipped = set(self.relay_skipped()) if self.relay_skipped else set()
        self.address = sorted(self.addresses, key=lambda a: (a in skipped, self.addresses.index(a)))[0]
        self.ready = True
        self.connects.put_nowait(self.address)

    async def disconnect(self):
        self.ready = False
        self.disconnects += 1

    async def send(self, frame):
        pass


class SilentRelayLoopTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.store = synthetic_store(self.temp.name, KEY)
        self.clock = Clock()
        self.transport = LoopTransport([TALL, LIVING])
        self.runtime = Runtime(self.store, KEY, self.transport, clock=self.clock)
        self.runtime.relay_health.wall = lambda: self.clock.wall
        real_sleep = asyncio.sleep
        async def skip_backoff(delay):
            await real_sleep(0)
        self.patch = patch('avionmesh_pi.runtime.asyncio.sleep', side_effect=skip_backoff)
        self.patch.start()
        self.task = asyncio.create_task(self.runtime.bluetooth_loop())
        self.assertEqual(await asyncio.wait_for(self.transport.connects.get(), 2), TALL)

    async def asyncTearDown(self):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        self.patch.stop()
        self.store.close()
        self.temp.cleanup()

    def unanswered(self, count=SILENT_MIN_SENDS):
        for _ in range(count):
            self.runtime.relay_health.sent()

    async def test_silent_relay_is_replaced_and_skipped(self):
        self.assertTrue(self.runtime.mesh_ready)
        self.unanswered()
        self.clock.advance(SILENT_AFTER_MS)
        self.assertEqual(await asyncio.wait_for(self.transport.connects.get(), 3), LIVING)
        self.assertEqual(self.transport.disconnects, 1)
        self.assertIn(TALL, self.runtime.relay_health.skipped())
        status = self.runtime.status()['relay_health']
        self.assertEqual(status['last_switch']['from'], TALL)
        self.assertEqual(status['watching'], LIVING)
        self.assertEqual(self.runtime.core.counts['relay_silent_switches'], 1)
        self.assertIsNone(self.runtime.last_error)

    async def test_replies_keep_the_relay(self):
        self.unanswered()
        self.clock.advance(SILENT_AFTER_MS - 1)
        self.transport.queue.put_nowait((b'\x00' * 14, self.clock()))
        await asyncio.sleep(0.05)
        self.clock.advance(SILENT_AFTER_MS)
        await asyncio.sleep(0.7)
        self.assertEqual(self.transport.disconnects, 0)
        self.assertEqual(self.transport.address, TALL)

    async def test_running_operation_is_never_cut_off(self):
        self.unanswered()
        self.clock.advance(SILENT_AFTER_MS)
        async with self.runtime.operation:
            await asyncio.sleep(0.7)
            self.assertEqual(self.transport.disconnects, 0)
        self.assertEqual(await asyncio.wait_for(self.transport.connects.get(), 3), LIVING)

    async def test_fixed_relay_is_left_alone(self):
        del self.transport.relay_skipped
        self.unanswered()
        self.clock.advance(SILENT_AFTER_MS)
        await asyncio.sleep(0.7)
        self.assertEqual(self.transport.disconnects, 0)


class RelayStatusTests(StoreCase):
    def test_settings_show_skipped_lights_and_the_switch(self):
        transport = auto.AutoBlueZTransport(scanner=object(), client_factory=object())
        runtime = Runtime(self.store, KEY, transport, clock=self.clock)
        runtime.relay_health.wall = lambda: self.clock.wall
        self.assertIs(transport.relay_skipped.__self__, runtime.relay_health)
        transport.observations = {TALL: (-66, 1), LIVING: (-67, 1)}
        runtime.relay_health.start(TALL)
        self.unanswered(runtime)
        status = relay_status(runtime)
        self.assertIsNone(status['last_switch'])
        self.assertEqual({row['address']: row['skipped_until'] for row in status['candidates']}, {TALL: None, LIVING: None})
        self.clock.advance(SILENT_AFTER_MS)
        switch = runtime.relay_health.mark_silent()
        status = relay_status(runtime)
        self.assertEqual(status['last_switch'], switch)
        self.assertEqual({row['address']: row['skipped_until'] for row in status['candidates']},
                         {TALL: switch['skipped_until'], LIVING: None})

    def unanswered(self, runtime):
        for _ in range(SILENT_MIN_SENDS):
            runtime.relay_health.sent()


if __name__ == '__main__':
    unittest.main()
