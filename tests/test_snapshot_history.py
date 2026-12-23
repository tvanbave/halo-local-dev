"""Synthetic snapshots must see fresh evidence without reloading it per device."""
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_http as http
from avionmesh_pi.controller_workflow import controller_workflows
from avionmesh_pi.keypad_ownership import PARTIAL_SETUP_SCHEMA, owned_targets, reservation
from avionmesh_pi.onboarding import table_from_rows
from avionmesh_pi.runtime import Runtime
from avionmesh_pi.scene_engine import SceneEngine
from support import synthetic_store
from test_scene_engine import Radio
from test_service import FakeTransport, KEY


def table(*targets):
    rows = [bytes([1, 48, 0, slot]) + (targets[slot - 1].to_bytes(2, 'big') + b'\x08\xff'
            if slot <= len(targets) else b'\xff\xff\0\0') for slot in range(1, 5)]
    return table_from_rows(rows)


class LampOnlyTests(unittest.TestCase):
    def test_no_controller_metadata_or_receipts_needed(self):
        devices = [dict(device_id=40001 + i, product_id=93) for i in range(16)]
        store = SimpleNamespace(inventory=lambda: {'devices': devices})
        self.assertEqual(controller_workflows(SimpleNamespace(store=store)), [])


@unittest.skipIf(http.create_app is None, 'HTTP dependencies run in the isolated image')
class SnapshotHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = synthetic_store(temp.name, KEY)
        self.addCleanup(self.store.close)
        devices = [dict(device_id=40001 + i, product_id=93 if i < 12 else 134,
                        name=f'Lamp {i}', exposed=True) for i in range(16)]
        devices.extend(dict(device_id=40101 + i, product_id=model, name=f'Controller {i}', exposed=True)
                       for i, model in enumerate((81, 91, 91, 91, 91, 126, 127, 127)))
        groups = [reservation(40106, 1, 301), reservation(40107, 1, 302),
                  reservation(40108, 1, 303), reservation(40108, 2, 304)]
        self.store.import_inventory(dict(devices=devices, groups=groups))
        self.now = 1000
        self.runtime = Runtime(self.store, KEY, FakeTransport(), clock=lambda: self.now)
        self.runtime.mesh_ready = self.runtime.mqtt_enabled = self.runtime.mqtt_ready = True
        self.runtime.capabilities.update(wired_editor=True, battery_editor=True, inventory_complete=True)
        self.runtime.session()
        self.router = self.runtime.core.controllers
        token = 'synthetic-snapshot-test-token-0123456789'
        self.headers = {'Authorization': 'Bearer ' + token}
        self.client = http.TestClient(http.TestServer(http.create_app(self.runtime, token)))
        self.addAsyncCleanup(self.client.close)
        await self.client.start_server()

    def verified(self, kind, target, detail):
        identifier = self.store.begin(kind, target, detail)
        self.store.transition(identifier, 'prepared', 'attempted')
        self.store.transition(identifier, 'attempted', 'verified')
        return identifier

    def keypad(self, owner, group, *, partial=False):
        model = self.runtime.core.devices[owner].product_id
        groups = [group, group + 1] if partial else [group]
        actual = table(group)
        detail = dict(product_id=model, before=table(), desired=table(*groups),
                      planned=list(range(1, len(groups) + 1)),
                      reservations=[reservation(owner, i, g) for i, g in enumerate(groups, 1)])
        if partial:
            detail.update(attempted=[1, 2], verified=[1], stages=['1/primary', '1/secondary', '2/primary'],
                          partial_resolution=dict(schema=PARTIAL_SETUP_SCHEMA, table=actual,
                              readback_rounds=2, assignment_read_back=True, write_retried=False,
                              applied_slots=[1], unchanged_attempted_slots=[2], unattempted_slots=[]))
            identifier = self.store.begin('keypad_setup', owner, detail)
            self.store.transition(identifier, 'prepared', 'cancelled')
        else:
            identifier = self.verified('keypad_setup', owner, detail)
        self.store.save_binding(owner, actual)
        self.router.bindings[owner] = actual
        if model == 126:
            self.router.battery_cache.remember(owner, actual)
            del self.router.bindings[owner]
            self.store.invalidate_bindings()
        return identifier

    async def snapshot(self):
        queries = []
        self.store.db.set_trace_callback(queries.append)
        try:
            response = await self.client.get('/api/snapshot', headers=self.headers)
            self.assertEqual(response.status, 200)
            body = await response.json()
        finally:
            self.store.db.set_trace_callback(None)
        # Pending-only queries are deliberately separate from completed history.
        history = [q for q in queries if 'detail FROM journals' in q and 'status IN' not in q]
        self.assertEqual(sum('kind=' not in q for q in history), 1, history)
        self.assertEqual(len(history), 1, history)  # includes legacy scene lookup
        self.assertLessEqual(sum('FROM bindings' in q for q in queries), 1)
        self.assertEqual(self.runtime.transport.frames, [])
        self.assertEqual(len(body['controllers']), 8)
        return body

    async def test_mixed_inventory_and_growing_scene_history_keep_identical_snapshots(self):
        radio = Radio(self.store)
        radio.core.devices = self.runtime.core.devices
        engine = SceneEngine(radio)
        engine.gap = engine.pair_gap = 0
        members = [dict(target=40001 + i, brightness=90, kelvin=4000) for i in range(16)]
        scene = (await engine.create('Evening', members, True))['scene']
        edit = await engine.edit(scene['id'], 'Evening', [dict(m, brightness=100, kelvin=3000) for m in members])
        self.assertTrue(edit['verified'])
        baseline = await self.snapshot()
        self.assertEqual(baseline['scene_workflow']['scenes'][0]['id'], scene['id'])
        row = self.store.db.execute('SELECT kind,target,status,detail FROM journals ORDER BY rowid DESC LIMIT 1').fetchone()
        self.store.db.executemany('INSERT INTO journals VALUES (?,?,?,?,?)',
                                  [(f'synthetic-scene-{i}', *row) for i in range(73)])
        for _ in range(3):
            self.assertEqual(await self.snapshot(), baseline)

    async def test_empty_history_is_reused_and_new_publication_receipt_is_visible(self):
        self.assertEqual((await self.snapshot())['status']['publication_pending'], 0)
        self.verified('external_reset', 40200, dict(publication_pending=True))
        self.assertEqual((await self.snapshot())['status']['publication_pending'], 1)
        self.assertEqual(self.runtime.status()['publication_pending'], 1)

    async def test_standalone_view_reads_once_and_event_routing_rechecks_evidence(self):
        self.keypad(40106, 301)
        self.keypad(40107, 302)
        with patch.object(self.store, 'journals', wraps=self.store.journals) as reads:
            cards = controller_workflows(self.runtime)
            reads.assert_called_once_with()
        self.assertEqual(cards[5]['assignment_evidence'], 'cached_table')
        self.assertTrue(cards[6]['slots'][0]['ha_owned'])
        self.store.observe_target(301, 40200)
        self.assertIsNone(self.router.battery_cache.mapping(40106))
        self.assertEqual(controller_workflows(self.runtime)[5]['cached_mapping']['status'], 'revoked')

    async def test_partial_setup_global_pending_and_retirement_change_on_next_request(self):
        setup = self.keypad(40107, 302)
        self.keypad(40108, 303, partial=True)
        wired, partial = (await self.snapshot())['controllers'][-2:]
        self.assertEqual(wired['keypad_ha_setup']['transaction'], setup)
        self.assertIsNone(partial['keypad_ha_setup'])
        for card in (wired, partial):
            owned = {row['target'] for row in card['slots'] if row['ha_owned']}
            self.assertEqual(owned, set(owned_targets(self.store, card['device_id'])))
            self.assertTrue(card['slots'][0]['ha_ready'])
        change = self.store.begin('keypad_edit', 40107, dict(slot=1, managed={'old': reservation(40107, 1, 302)}))
        body = await self.snapshot()
        self.assertEqual(body['status']['pending_transactions'], 1)
        wired, partial = body['controllers'][-2:]
        self.assertEqual(wired['recovery'][0]['transaction'], change)
        self.assertEqual(partial['recovery'], [])
        self.assertEqual(partial['actions']['read_assignments']['reason'], 'resolve_pending_operations')
        self.assertFalse(partial['slots'][0]['ha_ready'])
        self.store.transition(change, 'prepared', 'attempted')
        self.store.transition(change, 'attempted', 'verified')
        self.assertFalse(owned_targets(self.store, 40107))
        wired, partial = (await self.snapshot())['controllers'][-2:]
        self.assertFalse(wired['slots'][0]['ha_owned'])
        self.assertTrue(partial['slots'][0]['ha_ready'])
        self.store.set('retired_addresses', [40108])
        partial = (await self.snapshot())['controllers'][-1]
        self.assertFalse(partial['slots'][0]['ha_owned'])

    async def test_stale_table_and_competing_source_still_block_ownership(self):
        self.keypad(40107, 302)
        self.keypad(40108, 303, partial=True)
        self.store.save_binding(40200, table(302))
        self.store.invalidate_bindings()
        self.store.observe_target(303, 40201)
        for card in (await self.snapshot())['controllers'][-2:]:
            self.assertFalse(card['slots'][0]['ha_owned'])
            self.assertFalse(card['slots'][0]['editable'])

    async def test_cached_battery_keeps_peer_checks_and_native_observations_expire(self):
        identity = dict(product_id=126, uuid='0123456789abcdef' * 2)
        self.verified('claim', 40106, identity)
        self.keypad(40106, 301)
        self.runtime.native_observations[40102] = ({'target': 40001}, self.now)
        cards = (await self.snapshot())['controllers']
        self.assertEqual(cards[1]['observed_target']['target'], 40001)
        self.assertEqual(cards[5]['cached_mapping'], self.router.battery_cache.status(40106))
        self.assertEqual(cards[5]['assignment_evidence'], 'cached_table')
        self.assertFalse(cards[5]['assignment_read_back'])
        self.now += 15001
        self.verified('claim', 40200, identity)
        cards = (await self.snapshot())['controllers']
        self.assertIsNone(cards[1]['observed_target'])
        self.assertEqual(cards[5]['cached_mapping']['status'], 'revoked')
        self.assertEqual(cards[5]['assignment_evidence'], 'unknown')
        self.assertIsNone(self.router.battery_cache.mapping(40106))
