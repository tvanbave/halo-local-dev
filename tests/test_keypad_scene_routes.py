"""Exercise the real scene and keypad engines with disposable state and a fake radio."""
import asyncio

from avionmesh_pi.controller_workflow import controller_workflows
from avionmesh_pi.keypad_scenes import routes
from avionmesh_pi.protocol import decrypt_mcp, encrypt_mcp, plan_light_command
from avionmesh_pi.scene_engine import KEY as SCENES
from avionmesh_pi.scene_protocol import candidate_recall
from test_keypad_lost_reply import KeypadCase, KEY


def install_scene(runtime, scene_id='cozy', ref=1):
    row = {'id': scene_id, 'reference': ref, 'name': 'Evening', 'owner': runtime.scene_engine._owner(),
           'members': [{'target': 40002, 'brightness': 128, 'kelvin': 4000}], 'exposed': False}
    runtime.store.set(SCENES, runtime.store.get(SCENES, []) + [row])
    runtime.scene_engine._grant(row)


SCENE = {'slot': 1, 'mode': 'scene', 'scene_id': 'cozy'}


class KeypadSceneTests(KeypadCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        r = self.runtime
        r.capabilities = {'wired_editor': True, 'inventory_complete': True, 'native_scenes': True}
        install_scene(r)
        self.events, self.recalls = [], []
        r.sink = self.events.append
        original = self.transport.send

        async def fake_send(frame):
            packet = decrypt_mcp(frame, KEY)
            if packet.payload[1] == 34:
                self.recalls.append(packet.payload)
                return
            await original(frame)
        self.transport.send = fake_send

    async def save(self, *changes):
        table = self.runtime.core.controllers.bindings[40001]
        return await self.editor.apply_many(40001, list(changes), table['revision'], allowed_models=(127,))

    def view(self):
        return next(v for v in controller_workflows(self.runtime) if v['device_id'] == 40001)['slots'][0]

    def press(self, sequence, group=24575, level=255):
        frame = encrypt_mcp(plan_light_command(group, brightness=level), KEY, sequence, 40001)
        self.events.clear()
        self.runtime.observe(frame, 10)

    async def drain(self):
        await asyncio.gather(*self.runtime.keypad_scenes.tasks)

    async def test_one_recall_for_verified_button_without_duplicate_ha_or_follow_on_controls(self):
        await self.save(SCENE, {'slot': 2, 'mode': 'ha'})
        self.assertEqual(self.view()['assignment_mode'], 'scene')
        self.assertEqual(self.view()['scene_id'], 'cozy')
        self.assertFalse(self.view()['ha_ready'])
        discovery = {m['topic']: m['payload'] for m in self.runtime.discovery()}
        topic = self.runtime.core.prefix + '/controller/40001/input/'
        self.assertEqual(discovery[topic + 'button_1/availability'], 'offline')
        self.assertEqual(discovery[topic + 'button_1/mapping']['mapping_status'], 'scene_via_bridge')
        self.assertEqual(discovery[topic + 'button_2/availability'], 'online')
        for seq, level in [(2000, 255), (2000, 255), (1999, 255), (2001, 130), (2002, 0)]:
            self.press(seq, level=level)
            await self.drain()
            self.assertFalse(any('event_type' in m['payload'] for m in self.events if isinstance(m['payload'], dict)))
        self.assertEqual(self.recalls, [candidate_recall(1)[3:]])
        self.assertEqual(self.view()['scene_result'], 'sent')
        self.press(2003, group=24574)
        self.assertTrue(any('/input/button_2' in m['topic'] for m in self.events))
        self.runtime.mqtt_connection(False)
        self.press(2004)
        await self.drain()
        self.assertEqual(len(self.recalls), 2)

    async def test_existing_ha_and_scene_switch_is_atomic_local_and_requires_previous_choice(self):
        await self.save({'slot': 1, 'mode': 'ha'})
        written = self.verbs()
        await self.save(SCENE)
        install_scene(self.runtime, 'second', 2)
        for change in ({'slot': 1, 'mode': 'ha'}, dict(SCENE, scene_id='second')):
            with self.assertRaisesRegex(ValueError, 'saved button scene changed'):
                await self.save(change)
        await self.save(dict(SCENE, scene_id='second', previous_scene='cozy'))
        self.press(2000)
        await self.drain()
        self.assertEqual(self.recalls, [candidate_recall(2)[3:]])
        await self.save({'slot': 1, 'mode': 'ha', 'previous_scene': 'second'})
        self.assertEqual(self.verbs(), written)
        self.assertEqual(self.view()['assignment_mode'], 'ha')
        self.press(2001)
        await self.drain()
        self.assertTrue(any('/input/button_1' in m['topic'] for m in self.events))
        self.assertEqual(len(self.recalls), 1)

    async def test_unavailable_destinations_cannot_be_selected(self):
        for change in (dict(SCENE, scene_id='gone'), dict(SCENE, group=291),
                       dict(SCENE, brightness=1), dict(SCENE, mode='ha')):
            with self.assertRaises(ValueError):
                await self.save(change)
        self.runtime.scene_engine._revoke('cozy')
        with self.assertRaises(ValueError):
            await self.save(SCENE)
        self.assertEqual(self.verbs(), [])
        self.assertEqual(self.store.journals(), [])

    async def test_stale_session_busy_and_competing_targets_fail_closed(self):
        await self.save(SCENE)
        async with self.runtime.operation:
            self.press(2000)
        self.press(2001)
        self.reconnect()
        await self.drain()
        self.press(2002)
        await self.drain()
        self.assertEqual(self.recalls, [])
        await self.editor.read(40001)
        self.press(2003)
        await self.drain()
        self.assertEqual(len(self.recalls), 1)
        self.store.observe_target(24575, 40003)
        self.press(2004)
        await self.drain()
        self.assertEqual(len(self.recalls), 1)
        self.assertFalse(self.view()['editable'])

    async def test_restart_keeps_scene_choice_but_requires_fresh_wired_table(self):
        from avionmesh_pi.runtime import Runtime
        from avionmesh_pi.keypad import KeypadService

        await self.save(SCENE)
        written = self.verbs()
        capabilities = self.runtime.capabilities
        self.runtime = Runtime(self.store, KEY, self.transport, clock=lambda: 10)
        self.runtime.capabilities = capabilities
        self.transport.runtime = self.runtime
        self.runtime.mesh_ready = True
        self.runtime.sink = self.events.append
        self.editor = KeypadService(self.runtime)
        self.runtime.session()
        self.press(2100)
        await self.drain()
        self.assertEqual(self.recalls, [])
        await self.editor.read(40001)
        self.assertEqual(self.view()['assignment_mode'], 'scene')
        self.press(2101)
        await self.drain()
        self.assertEqual(self.recalls, [candidate_recall(1)[3:]])
        self.assertEqual(self.verbs(), written)

    async def test_preview_and_lost_verification_at_dispatch_are_silent(self):
        await self.save(SCENE)
        self.runtime.preview_only = True
        self.press(2000)
        await self.drain()
        self.runtime.preview_only = False
        send = self.runtime.send
        async def invalidate(command, **kwargs):
            self.runtime.scene_engine._revoke('cozy')
            return await send(command, **kwargs)
        self.runtime.send = invalidate
        self.press(2001)
        await self.drain()
        self.assertEqual(self.recalls, [])
        self.assertEqual(self.view()['scene_result'], 'unconfirmed')

    async def test_reference_reuse_never_redirects_and_unassign_clears(self):
        await self.save(SCENE)
        self.store.set(SCENES, [])
        install_scene(self.runtime, 'different')
        self.press(2000)
        await self.drain()
        self.assertEqual(self.recalls, [])
        self.assertEqual(self.view()['scene_result'], 'unconfirmed')
        await self.save({'slot': 1, 'mode': 'unassigned', 'previous_scene': 'cozy'})
        self.assertEqual(routes(self.store, 40001), {})

    async def test_no_route_before_uncertain_setter_recovered_by_readback_only(self):
        self.transport.fail_after_secondary = True
        with self.assertRaises(RuntimeError):
            await self.save(SCENE)
        self.assertEqual(routes(self.store, 40001), {})
        self.reconnect()
        self.press(2000)
        await self.drain()
        self.assertFalse(any('event_type' in m['payload'] for m in self.events if isinstance(m['payload'], dict)))
        journal = self.store.journals()[0]
        self.assertTrue((await self.editor.reconcile(journal['id']))['verified'])
        self.assertEqual(self.verbs(), [5, 2, 2])
        self.assertEqual(self.view()['assignment_mode'], 'scene')
        self.press(2001)
        await self.drain()
        self.assertEqual(len(self.recalls), 1)
