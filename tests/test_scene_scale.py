"""Synthetic max-size save, cold restart, broadcast, edit and removal."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from avionmesh_pi.scene_engine import SceneEngine, EMPTY
from avionmesh_pi.storage import Store
from avionmesh_pi.timing import CommandTimings
import test_scene_engine as fixture


class FullSceneTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixture.SceneEngineTests.setUp
    tearDown = fixture.SceneEngineTests.tearDown

    async def test_one_proof_context_per_status_read_and_live_recheck(self):
        for name in ('Morning', 'Evening'):
            self.assertTrue((await self.engine.create(name, self.members))['verified'])
        with patch.object(self.engine, '_proof_context', wraps=self.engine._proof_context) as context:
            rows = self.engine.status()['scenes']
            self.assertEqual(len(rows), 2)
            self.assertTrue(all(row['activation_ready'] for row in rows))
            context.assert_called_once_with()
        self.r.core.devices[40001].product_id = 93
        self.assertFalse(any(row['activation_ready'] for row in self.engine.status()['scenes']))
        self.r.frames.clear()
        with self.assertRaises(RuntimeError):
            await self.engine.activate(rows[0]['id'])
        self.assertFalse(self.r.frames)

    async def test_recall_skips_unrelated_completed_history_but_checks_pending_writes(self):
        sid = (await self.engine.create('Small', self.members))['scene']['id']
        self.store.db.executemany('INSERT INTO journals VALUES (?,?,?,?,?)',
            [('history-' + str(n), 'membership', 40001, 'verified', '{}') for n in range(300)])
        with patch.object(self.store, 'journals', wraps=self.store.journals) as reads:
            await self.engine.activate(sid)
            self.assertTrue(reads.called)
            for args, kwargs in reads.call_args_list:
                self.assertTrue(kwargs.get('pending') or kwargs.get('kind') == 'scene', (args, kwargs))
        self.r.frames.clear()
        self.store.db.execute("UPDATE journals SET status='uncertain' WHERE id='history-100'")
        with self.assertRaisesRegex(RuntimeError, 'unfinished operation'):
            await self.engine.activate(sid)
        self.assertFalse(self.r.frames)

    async def test_maximum_mixed_scene_is_one_command_with_separate_report_evidence(self):
        devices = [dict(device_id=40001+i, product_id=(93,134)[i % 2],
                        name=f'Lamp {i}', exposed=True) for i in range(33)]
        self.store.import_inventory(dict(devices=devices, groups=[]))
        self.r.core.devices = {d['device_id']: SimpleNamespace(**d) for d in devices}
        members = [dict(target=40001+i, brightness=30+5*i, kelvin=(2700,4000,5000)[i % 3])
                   for i in range(32)]
        with self.assertRaises(ValueError):
            await self.engine.create('Too many', members + [dict(members[0], target=40033)])
        self.assertEqual(self.r.frames, [])
        row = (await self.engine.create('Whole room', members, True))['scene']
        ref, sid = row['reference'], row['id']
        self.assertNotIn((40033,ref), self.r.tables)
        self.store.close()
        self.store = Store(self.tmp.name, bytes(range(16)))
        self.r.store = self.store
        self.r.generation += 1
        self.engine = SceneEngine(self.r)
        self.engine.gap = self.engine.pair_gap = 0
        now = 100
        t = self.r.command_timings = CommandTimings(lambda: now, 'synthetic')
        self.r.frames.clear()
        with patch.object(self.engine, '_survey', side_effect=AssertionError('recall performed a survey')):
            result = await self.engine.activate(sid, source='mqtt', received_ms=96)
        self.assertEqual(len(self.r.frames), 1)
        self.assertFalse(result['physical_state_confirmed'])
        self.assertEqual(t.latest_levels(), {})
        self.assertEqual(t.summary()['recent'][0]['queue_ms'], 4)
        for i, m in enumerate(reversed(members)):
            now = 120 + 10*i
            t.observe(m['target'], {'brightness':m['brightness'], 'color_temp':m['kelvin']}, now)
        summary = t.summary()['recent'][0]
        self.assertEqual((summary['source'], summary['scene_id'], summary['members_matched'],
                          summary['report_spread_ms']), ('mqtt', sid, 32, 310))
        self.assertEqual(t.publication_tokens({'topic':f'synthetic/light/{ref}/state',
                                              'payload':{'brightness':30}}), ())
        self.assertTrue((await self.engine.edit(sid, 'Edited', members[1:]))['verified'])
        self.assertEqual(self.r.tables[40001, ref], EMPTY)
        self.assertTrue((await self.engine.remove(sid))['verified'])
        self.assertTrue(all(v == EMPTY for v in self.r.tables.values()))

    async def test_failed_and_interrupted_scene_commands_are_not_counted_as_success(self):
        sid = (await self.engine.create('Small', self.members))['scene']['id']
        t = self.r.command_timings = CommandTimings(lambda: 100, 'synthetic')
        def refused():
            raise RuntimeError('superseded')
        with self.assertRaisesRegex(RuntimeError, 'superseded'):
            await self.engine.activate(sid, admission=refused)
        self.assertEqual(t.summary()['recent'][0]['status'], 'not_dispatched')
        self.r.fail_before_write = True
        with self.assertRaises(RuntimeError):
            await self.engine.activate(sid)
        self.assertEqual(t.summary()['recent'][0]['status'], 'dispatch_uncertain')
        self.r.fail_before_write = False
        await self.engine.activate(sid, source='keypad')
        t.observe(40001, {'brightness':80, 'color_temp':3000}, 110)
        t.observe(40002, {'brightness':150, 'color_temp':3000}, 120)
        self.assertEqual(t.summary()['recent'][0]['members_matched'], 1)
        t.boundary()
        t.observe(40001, {'color_temp':4000}, 130)
        self.assertEqual(t.summary()['recent'][0]['status'], 'session_changed')
        self.assertIsNone(t.summary()['recent'][0]['all_reports_ms'])

    def test_group_comparisons_require_matching_members_level_and_session(self):
        now = 100
        t = CommandTimings(lambda: now, 'synthetic')
        def group(source, level, member, gap):
            nonlocal now
            now += 100
            ident = t.start(300, [40001,member], {'brightness':level}, source=source)
            t.dispatch(ident)
            t.sent(ident)
            t.observe(40001, {'brightness':level}, now+1)
            t.observe(member, {'brightness':level}, now+1+gap)
        group('native', 255, 40002, 15)
        group('ui', 0, 40002, 40)
        group('mqtt', 255, 40003, 46)
        self.assertFalse(t.summary()['group_comparisons'])
        group('ui', 255, 40002, 28)
        self.assertEqual(t.summary()['group_comparisons'],
                         [dict(target=300,members=2,brightness=255,wall_ms=15,bridge_ms=28)])
        t.boundary()
        self.assertFalse(t.summary()['group_comparisons'])
