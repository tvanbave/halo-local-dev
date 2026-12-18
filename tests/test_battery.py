import asyncio
import tempfile
import unittest
from avionmesh_pi.keypad import KeypadService
from avionmesh_pi.onboarding import KeypadOnboarding
from avionmesh_pi.protocol import encrypt_mcp
from avionmesh_pi.runtime import Runtime
from support import synthetic_store as Store
from test_editor import EditorTransport
from test_service import KEY

class BatteryTests(unittest.IsolatedAsyncioTestCase):
    async def test_synthetic_wakes_and_cooldowns_guard_every_table_round(self):
        await self._setup(3)

    async def test_four_unused_buttons_need_fourteen_wakes(self):
        await self._setup(4)

    async def test_external_slot_change_before_write_stops_setup(self):
        await self._setup(4, change_slot=True)

    async def _setup(self, unused, *, change_slot=False):
        with tempfile.TemporaryDirectory() as directory:
            store=Store(directory,KEY)
            try:
                store.import_inventory({'devices':[{'device_id':40001,'product_id':126,'name':'Synthetic battery keypad','exposed':False}],'groups':[]})
                now=[10];wake_times=[]
                transport=EditorTransport()
                if unused == 4:
                    transport.rows[0] = bytes.fromhex('01300001ffff0000')
                runtime=Runtime(store,KEY,transport,clock=lambda:now[0])
                transport.runtime=runtime
                runtime.mesh_ready=runtime.mqtt_ready=True
                runtime.capabilities={'battery_onboarding':True,'inventory_complete':True}
                runtime.session()
                async def simulated_sleep(seconds):
                    now[0]+=round(seconds*1000)+1
                    if keypad.progress.get(40001) == 'settling':
                        return
                    def wake():
                        wake_times.append(now[0])
                        if change_slot and len(wake_times) == 3:
                            transport.rows[0] = bytes.fromhex('01300001012308ff')
                        runtime.observe(encrypt_mcp(b'\0\x80\x73\x0b\x1c'+bytes(5),KEY,transport.sequence,40001),now[0])
                        transport.sequence+=1
                    asyncio.get_running_loop().call_soon(wake)
                keypad=KeypadService(runtime,sleeper=simulated_sleep)
                if change_slot:
                    with self.assertRaisesRegex(ValueError, 'Selected slot changed'):
                        await KeypadOnboarding(runtime,keypad).setup(40001)
                    self.assertEqual(transport.writes, [])
                    return
                result=await KeypadOnboarding(runtime,keypad).setup(40001)
                self.assertTrue(result['ready'])
                self.assertEqual(len(transport.writes),2*unused)
                self.assertEqual(len(wake_times),2+3*unused)
                self.assertTrue(all(b-a>=20000 for a,b in zip(wake_times,wake_times[1:])))
            finally:store.close()
