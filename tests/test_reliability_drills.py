"""Deterministic network failures and abrupt process exits, synthetic devices only."""
import asyncio
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from avionmesh_pi.protocol import decrypt_mcp
from avionmesh_pi.runtime import Runtime
from avionmesh_pi.storage import Store
import test_relay_recovery as recovery
from test_relay_health import LIVING
from test_service import KEY, FakeTransport


class OutageTests(recovery.HoldCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.mqtt = recovery.MqttService(self.runtime, {'host':'unused.invalid'})
        self.mqtt.outbox.connection(True)
        self.runtime.sink = lambda m: (self.output.append(m), self.mqtt.outbox.put(m))
        self.prefix = self.runtime.core.prefix

    send = recovery.HeldCommandTests.send
    run_commands = recovery.HeldCommandTests.run_commands

    async def test_one_week_of_alternating_broker_and_mesh_loss(self):
        # A virtual clock exercises expiry and connection boundaries, not wall time.
        for hour in range(168):
            self.send(291, b'{"state":"ON"}')
            if hour % 3 != 1:
                self.drop_link()
                self.send(recovery.LAMP, b'{"brightness":200}')
            if hour % 3 != 0:
                self.mqtt._connection(False)
            self.clock.advance(3600000)
            self.runtime.emit([])
            if hour % 3 != 1:
                self.assertFalse(self.runtime.availability_hold_active())
                self.restore_link()
            if hour % 3 != 0:
                self.mqtt._connection(True)
            self.assertFalse(self.mqtt.held)
            self.assertFalse(self.mqtt.commands)
        await self.run_commands()
        self.assertFalse(self.transport.frames)
        self.send(291, b'{"state":"OFF"}')
        await self.run_commands()
        writes = [p for p in (decrypt_mcp(f, KEY) for f in self.transport.frames) if p.payload[0] == 0]
        self.assertEqual(len(writes), 1)
        self.assertEqual(writes[0].payload[5], 0)


class InterruptedRelayTests(recovery.ProbeLoopTests):
    async def test_loss_between_first_and_second_setters_never_replays_unknown_outcome(self):
        # Let a write reach the old relay. Before its send returns the connection
        # disappears and only the second relay is reachable. No read or write retries.
        started, resume = asyncio.Event(), asyncio.Event()
        frames = []
        async def send(frame):
            frames.append(decrypt_mcp(frame, KEY))
            if len(frames) == 1:
                started.set()
                await resume.wait()
        self.transport.send = send
        task = asyncio.create_task(self.runtime.control(291, {'brightness':128,'color_temp':4000},
                                                        confirm=False, local=True))
        try:
            await asyncio.wait_for(started.wait(), 2)
            self.transport.addresses = [LIVING]
            self.transport.ready = False
            self.assertEqual(await asyncio.wait_for(self.transport.connects.get(), 3), LIVING)
            await self.until(lambda: self.runtime.mesh_ready)
            resume.set()
            with self.assertRaisesRegex(RuntimeError, 'Session changed'):
                await task
            self.assertEqual(len(frames), 1)
            self.assertFalse(self.runtime.command_timings.latest_levels())
            await self.runtime.control(291, {'state':'OFF'}, confirm=False, local=True)
            # The successful Off is followed by a read-only brightness query.
            self.assertEqual([p.payload[0] for p in frames], [0, 0, 1])
            self.assertEqual(frames[1].payload[5], 0)
            self.assertGreater(frames[1].sequence, frames[0].sequence)
        finally:
            resume.set()
            await asyncio.gather(task, return_exceptions=True)


# These workers open only a newly allocated synthetic state directory. Exit at
# dispatch without running any exception handler, finalizer or disconnect hook.
WORKER = r"""
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
from support import synthetic_store
from test_association import ClaimTransport, IDENTITY, KEY
from test_scene_engine import Radio
from avionmesh_pi.commissioning import Commissioning
from avionmesh_pi.runtime import Runtime
from avionmesh_pi.scene_engine import SceneEngine

async def run():
    store = synthetic_store(sys.argv[2], KEY)
    if sys.argv[3]=='pair':
        radio = ClaimTransport()
        runtime = Runtime(store, KEY, radio, clock=lambda:10)
        runtime.mesh_ready = True
        radio.runtime = runtime
        c = Commissioning(runtime)
        await c.discover(seconds=0)
        send = radio.send
        async def cut(frame):
            await send(frame)
            os._exit(73)
        radio.send = cut
        await c.claim(IDENTITY.hex(), 'Synthetic', 134, inventory_complete=True)
    else:
        store.import_inventory(dict(devices=[dict(device_id=t,product_id=p,name=str(t),exposed=True)
                                              for t,p in [(40001,134),(40002,93)]],groups=[]))
        radio = Radio(store)
        send = radio.send
        async def cut(frame, **kwargs):
            await send(frame, **kwargs)
            os._exit(73)
        radio.send = cut
        await SceneEngine(radio).create('Synthetic', [dict(target=40001,brightness=95,kelvin=3000)])
    raise AssertionError('expected dispatch')
asyncio.run(run())
"""


class ProgrammingLossTests(unittest.TestCase):
    def verify_crash(self, kind):
        # Same Store recovery that runs on bridge startup.
        import test_association
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(__file__).resolve().parent
            result = subprocess.run([sys.executable, '-B', '-c', WORKER, str(root), tmp, kind],
                                    capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 73, result.stderr)
            for _ in range(2):
                store = Store(tmp, test_association.KEY)
                try:
                    radio = FakeTransport()
                    runtime = Runtime(store, test_association.KEY, radio)
                    runtime.session()
                    runtime.discovery()
                    journal, = store.journals(pending=True)
                    self.assertEqual(journal['status'], 'uncertain')
                    if kind == 'pair':
                        self.assertFalse(store.inventory()['devices'])
                        self.assertEqual(journal['detail']['submissions_attempted'], 1)
                    else:
                        commands = journal['detail']['steps'][0]['attempts'][0]['commands']
                        self.assertEqual([c['status'] for c in commands], ['attempted','not_started'])
                        self.assertFalse(runtime.scene_engine.status()['scenes'][0]['activation_ready'])
                    self.assertFalse(radio.frames)
                finally:
                    store.close()

    def test_process_dies_during_pairing(self):
        self.verify_crash('pair')

    def test_process_dies_between_scene_colour_and_brightness(self):
        self.verify_crash('scene')
