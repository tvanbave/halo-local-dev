"""dev95: setups that sent nothing close themselves, and saved changes refresh publication on their own.

Synthetic only; no live controller or radio access.
"""
import asyncio
import json
import unittest
from unittest.mock import patch

from avionmesh_pi.accessory import never_sent
from avionmesh_pi.commissioning import Commissioning
from avionmesh_pi.controller_workflow import accessory_ha_status, accessory_native_status
from avionmesh_pi.errors import OperationNotStarted
from avionmesh_pi.lifecycle import publication_failed
from avionmesh_pi.management import recovery_advice
from avionmesh_pi.protocol import decrypt_mcp
import test_accessory
import test_accessory_native
import test_anyplace_public_key_retirement as anyplace
import test_onboarding
from test_service import KEY

# Base classes are reached through their modules so their own tests are not collected twice here.


async def no_answer(*args, **kwargs):
    raise asyncio.TimeoutError()


class AccessoryNotAnswering(test_accessory.AccessoryTests):
    """Reuses the Accessory fixture; only the tests below run here."""

    async def test_unanswered_ping_closes_the_setup_and_allows_another(self):
        with patch.object(self.runtime, 'exchange', no_answer):
            with self.assertRaises(OperationNotStarted) as raised:
                await self.setup.setup(40001)
        self.assertEqual(raised.exception.code, 'controller_not_answering')
        closed = self.store.journals()[-1]
        self.assertEqual(closed['status'], 'cancelled')
        self.assertTrue(closed['detail']['dispatch_not_started'])
        self.assertFalse(closed['detail']['assignment_attempted'])
        self.assertTrue(never_sent(closed))
        self.assertEqual(self.store.journals(pending=True), [])
        self.assertEqual(recovery_advice(closed)['actions'], [])
        self.assertTrue(self.runtime.mesh_ready)
        # The card no longer reports a setup to review, and setup can run again.
        status = accessory_ha_status(40001, self.store.journals(), self.store.inventory()['groups'], [], None)
        self.assertEqual(status['state'], 'not_configured')
        result = await self.setup.setup(40001)
        self.assertTrue(result['native_behavior_observed'])
        self.assertEqual(self.store.journals()[-1]['status'], 'verified')
        status = accessory_ha_status(40001, self.store.journals(), self.store.inventory()['groups'], [], None)
        self.assertEqual(status['state'], 'configured')
        setters = [f for f in self.transport.frames if decrypt_mcp(f, KEY).payload[:2] == b'\0\x1b']
        self.assertEqual(len(setters), 1)

    async def test_attempted_assignment_still_waits_for_a_tap(self):
        self.transport.native = False
        with self.assertRaises(asyncio.TimeoutError):
            await self.setup.setup(40001, timeout=.01)
        waiting = self.store.journals()[-1]
        self.assertEqual(waiting['status'], 'uncertain')
        self.assertFalse(never_sent(waiting))
        self.assertIn('reconcile', recovery_advice(waiting)['actions'])
        status = accessory_ha_status(40001, self.store.journals(), self.store.inventory()['groups'], [], None)
        self.assertEqual((status['state'], status['transaction']), ('needs_review', waiting['id']))
        with self.assertRaises(RuntimeError):  # The waiting setup blocks a new one.
            await self.setup.setup(40001)

    async def test_refresh_failure_after_acceptance_keeps_setup_verified(self):
        with patch('avionmesh_pi.accessory.reload_inventory', side_effect=RuntimeError('publication')):
            result = await self.setup.setup(40001)
        self.assertTrue(result['publication_refresh_pending'])
        self.assertEqual(self.store.journals()[-1]['status'], 'verified')
        self.assertTrue(self.runtime.publication_refresh_due)

    # Inherited tests run in their own module.
    for _name in [n for n in dir(test_accessory.AccessoryTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


class NativeNotAnswering(test_accessory_native.NativeAccessoryTests):
    async def test_unanswered_ping_closes_native_setup_and_allows_another(self):
        with patch.object(self.runtime, 'exchange', no_answer):
            with self.assertRaises(OperationNotStarted):
                await self.setup.setup_native(40001, 260)
        closed = self.store.journals()[-1]
        self.assertEqual((closed['kind'], closed['status']), ('accessory_native_setup', 'cancelled'))
        self.assertTrue(never_sent(closed))
        self.assertEqual(self.setters(), [])
        status = accessory_native_status(40001, self.store.journals(), self.store.inventory()['groups'], [], None)
        self.assertEqual(status['state'], 'not_configured')
        result = await self.setup.setup_native(40001, 260)
        self.assertEqual(result['group'], 260)
        self.assertEqual(len(self.setters()), 1)

    for _name in [n for n in dir(test_accessory_native.NativeAccessoryTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


class KeypadNotAnswering(test_onboarding.OnboardingTests):
    async def test_keypad_asleep_before_any_write_closes_the_setup(self):
        with patch.object(self.setup.keypad, 'prepare_write', no_answer):
            with self.assertRaises(OperationNotStarted) as raised:
                await self.setup.setup(40001)
        self.assertEqual(raised.exception.code, 'controller_not_answering')
        closed = self.store.journals()[-1]
        self.assertEqual(closed['status'], 'cancelled')
        self.assertEqual((closed['detail']['attempted'], closed['detail']['stages']), ([], []))
        self.assertTrue(closed['detail']['cancelled_before_dispatch'])
        self.assertEqual(self.store.journals(pending=True), [])
        self.assertEqual(self.transport.writes, [])
        # A new setup is not blocked by the closed one.
        self.transport.ready = self.runtime.mesh_ready = True
        self.runtime.session()
        result = await self.setup.setup(40001)
        self.assertTrue(result['setup_complete'])

    async def test_refresh_failure_after_keypad_setup_keeps_it_verified(self):
        with patch('avionmesh_pi.onboarding.reload_inventory', side_effect=RuntimeError('publication')):
            result = await self.setup.setup(40001)
        self.assertTrue(result['publication_refresh_pending'])
        self.assertEqual(self.store.journals()[-1]['status'], 'verified')
        self.assertTrue(self.runtime.publication_refresh_due)

    for _name in [n for n in dir(test_onboarding.OnboardingTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


class PublicationRetry(test_accessory.AccessoryTests):
    async def test_nothing_due_does_nothing(self):
        self.assertIsNone(await self.runtime.refresh_publication())

    async def test_due_refresh_runs_once_and_clears(self):
        publication_failed(self.runtime)
        with patch('avionmesh_pi.lifecycle.reload_inventory') as reload:
            self.assertTrue(await self.runtime.refresh_publication())
        reload.assert_called_once_with(self.runtime)
        self.assertFalse(self.runtime.publication_refresh_due)
        self.assertEqual(self.runtime.status()['publication_refresh']['retries'], 1)
        self.assertEqual(self.transport.frames, [])

    async def test_failed_refresh_stays_due(self):
        publication_failed(self.runtime)
        with patch('avionmesh_pi.lifecycle.reload_inventory', side_effect=RuntimeError('still failing')):
            self.assertFalse(await self.runtime.refresh_publication())
        self.assertTrue(self.runtime.publication_refresh_due)
        self.assertEqual(self.runtime.status()['publication_refresh']['last_error'], 'RuntimeError')

    async def test_busy_bridge_waits(self):
        publication_failed(self.runtime)
        async with self.runtime.operation:
            self.assertIsNone(await self.runtime.refresh_publication())
        self.assertTrue(self.runtime.publication_refresh_due)

    async def test_marked_offline_while_connected_reconnects_first(self):
        publication_failed(self.runtime)
        self.runtime.mesh_ready = False
        self.assertIsNone(await self.runtime.refresh_publication())
        self.assertFalse(self.transport.ready)
        self.assertTrue(self.runtime.publication_refresh_due)

    async def test_removal_cleanup_flag_is_cleared(self):
        identifier = self.store.begin('remove', 40001, {})
        self.store.db.execute("UPDATE journals SET status='verified', detail=? WHERE id=?",
                              (json.dumps({'publication_pending': True}), identifier))
        self.assertEqual(self.runtime.status()['publication_pending'], 1)
        with patch('avionmesh_pi.lifecycle.reload_inventory'):
            self.assertTrue(await self.runtime.refresh_publication())
        self.assertEqual(self.runtime.status()['publication_pending'], 0)
        receipt = next(j for j in self.store.journals() if j['id'] == identifier)
        self.assertEqual(recovery_advice(receipt)['actions'], [])

    async def test_loop_retries_in_the_background(self):
        publication_failed(self.runtime)
        with patch('avionmesh_pi.lifecycle.reload_inventory'):
            task = asyncio.create_task(self.runtime.publication_loop(interval=0))
            for _ in range(20):
                await asyncio.sleep(0)
                if not self.runtime.publication_refresh_due:
                    break
            task.cancel()
        self.assertFalse(self.runtime.publication_refresh_due)

    for _name in [n for n in dir(test_accessory.AccessoryTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


class BatteryKeypadPairingWaitsForWake(anyplace.AnyplaceRetirementTests):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.transport.ads = [anyplace.KEYPAD_126]
        self.transport.peers = {anyplace.uuid_hash(bytes.fromhex(anyplace.KEYPAD_126)): anyplace.Peer()}

    async def test_battery_keypad_pairing_waits_for_a_wake_then_pings(self):
        woken = []

        async def awake(_self, journal, generation, product):
            woken.append((journal['detail']['product_id'], product))
        await self.claims.discover()
        with patch.object(Commissioning, '_prove_sleeping_claim', awake), \
                patch.object(Commissioning, '_sleeping_claim_admission', return_value=None):
            result = await asyncio.wait_for(
                self.claims.claim(anyplace.KEYPAD_126, 'Battery keypad', 126, inventory_complete=True), 10)
        self.assertEqual(woken, [(126, 126)])
        self.assertTrue(result['associated'])
        claim = [j for j in self.store.journals() if j['kind'] == 'claim'][-1]
        self.assertEqual(claim['status'], 'verified')
        self.assertEqual(self.claims.progress[result['device_id']]['phase'], 'verified')

    for _name in [n for n in dir(anyplace.AnyplaceRetirementTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


if __name__ == '__main__':
    unittest.main()
