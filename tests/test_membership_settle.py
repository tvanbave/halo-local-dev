"""A light still storing a group change: bounded read-only settling, never a setter resend."""
import asyncio
import unittest
from unittest.mock import patch

from avionmesh_pi.lifecycle import reload_inventory
from avionmesh_pi.protocol import decrypt_mcp
import test_membership_verified as verified

_real_sleep = asyncio.sleep


class SettlingTransport(verified.GroupTransport):
    """Applies a setter only after `lag` further COUNT queries, like a slow store."""
    def __init__(self):
        super().__init__()
        self.lag = 0
        self.flap = False
        self.deferred = None
        self.incomplete_rounds = 0

    async def send(self, frame):
        p = decrypt_mcp(frame, verified.KEY)
        payload = p.payload
        if payload[1] == 3 and payload[0] in (2, 5) and self.lag:
            group = int.from_bytes(payload[5:7], 'big')
            self.frames.append(frame)
            self.mutations.append((p.mcp_address, group, payload[0] == 2))
            self.deferred = [p.mcp_address, group, payload[0] == 2, self.group_counts + self.lag]
            if self.setter_reply:
                self.reply(p.mcp_address, bytes([payload[0], 3, 0, 0]))
            return
        if payload[1] == 3 and payload[0] == 4 and self.deferred:
            target, group, add, due = self.deferred
            table = self.tables[target]
            if self.group_counts >= due:
                self.deferred = None
                if add and group not in table:
                    table[table.index(0)] = group
                if not add and group in table:
                    table[table.index(group)] = 0
            elif self.flap:
                self.deferred[3] += 1
        if payload[1] == 3 and payload[0] == 1 and self.incomplete_rounds:
            # COUNT already includes the new group but its slot still reads empty.
            self.incomplete_rounds -= 1
            raw = bytes([1, 3, 0, payload[5], 0, 0])
            self.frames.append(frame)
            self.reply(p.mcp_address, raw)
            return
        return await super().send(frame)


class MembershipSettleTests(unittest.IsolatedAsyncioTestCase):
    product_id = 93

    async def asyncSetUp(self):
        await verified.VerifiedMembershipTests.asyncSetUp(self)
        data = self.store.inventory()
        for device in data['devices']:
            if device['device_id'] in (40002, 40003):
                device['product_id'] = self.product_id
        self.store.import_inventory(data)
        reload_inventory(self.runtime)
        self.transport = SettlingTransport()
        self.transport.receiver = self.runtime.observe
        self.runtime.transport = self.transport
        self.sleep_patch = patch('avionmesh_pi.membership.asyncio.sleep', self._no_sleep)
        self.sleep_patch.start()
        self.addCleanup(self.sleep_patch.stop)

    async def _no_sleep(self, seconds):
        await _real_sleep(0)

    asyncTearDown = verified.VerifiedMembershipTests.asyncTearDown
    group = verified.VerifiedMembershipTests.group

    async def test_postwrite_reads_continue_until_two_rounds_agree(self):
        # Baseline takes counts 1-2; the light stores the change between the
        # first and second postwrite rounds, as on 2026-11-25.
        self.transport.lag = 1
        result = await self.member.change(40003, 291, True)
        self.assertTrue(result['membership_verified'])
        self.assertTrue(result['desired_matched'])
        self.assertEqual(self.transport.mutations, [(40003, 291, True)])
        self.assertEqual(self.group()['members'], [40002, 40003])
        receipt = self.store.journals()[0]
        self.assertEqual(receipt['status'], 'verified')
        self.assertEqual(receipt['detail']['postwrite_read_rounds'], 3)
        self.assertEqual(receipt['detail']['setter_reply']['code'], 0)
        self.assertIsInstance(receipt['detail']['setter_reply']['elapsed_ms'], int)
        self.assertEqual(self.store.journals(pending=True), [])

    async def test_removal_settles_the_same_way(self):
        self.transport.lag = 1
        result = await self.member.change(40002, 291, False)
        self.assertTrue(result['desired_matched'])
        self.assertEqual(self.transport.mutations, [(40002, 291, False)])
        self.assertEqual(self.group()['members'], [])

    async def test_table_that_never_settles_stays_uncertain_without_resending(self):
        self.transport.lag = 1
        self.transport.flap = True
        tables = []
        original = self.transport.reply

        def alternate(target, payload, **kwargs):
            if payload[:3] == bytes([4, 3, 0]) and self.transport.mutations:
                tables.append(payload[3])
                payload = bytes([4, 3, 0, len(tables) % 2, payload[4]])
            return original(target, payload, **kwargs)
        self.transport.reply = alternate
        with self.assertRaisesRegex(RuntimeError, 'did not settle'):
            await self.member.change(40003, 291, True)
        self.assertEqual(self.transport.mutations, [(40003, 291, True)])
        receipt = self.store.journals(pending=True)[0]
        self.assertEqual(receipt['status'], 'uncertain')
        self.assertEqual(receipt['detail']['verification_failure'], {
            'phase': 'postwrite_readback', 'reason': 'runtime_error',
            'session_changed': False, 'mesh_ready': True, 'read_rounds': 4})

    async def test_count_ahead_of_slots_is_read_again(self):
        self.transport.tables[40003] = [0, 0, 0, 0]
        self.transport.lag = 0

        def stage(count):
            if count == 3:
                # The postwrite COUNT reports the new group before its slot does.
                self.transport.incomplete_rounds = 4
        self.transport.on_count = stage
        result = await self.member.change(40003, 291, True)
        self.assertTrue(result['desired_matched'])
        self.assertEqual(self.transport.mutations, [(40003, 291, True)])
        self.assertEqual(self.store.journals()[0]['detail']['postwrite_read_rounds'], 3)

    async def test_persistently_incomplete_table_stays_uncertain(self):
        def stage(count):
            if count >= 3:
                self.transport.incomplete_rounds = 99
        self.transport.on_count = stage
        with self.assertRaisesRegex(ValueError, 'Incomplete group table'):
            await self.member.change(40003, 291, True)
        self.assertEqual(self.transport.mutations, [(40003, 291, True)])
        receipt = self.store.journals(pending=True)[0]
        self.assertEqual(receipt['detail']['verification_failure']['read_rounds'], 4)

    async def test_missing_setter_reply_is_not_a_failure(self):
        self.transport.setter_reply = False
        with patch('avionmesh_pi.membership._SETTER_REPLY_SECONDS', 0.01):
            result = await self.member.change(40003, 291, True)
        self.assertTrue(result['desired_matched'])
        self.assertEqual(self.transport.mutations, [(40003, 291, True)])
        self.assertEqual(self.store.journals()[0]['detail']['setter_reply'], {'code': None, 'elapsed_ms': None})

    async def test_setter_transport_failure_still_leaves_receipt_uncertain(self):
        self.transport.fail_after_write = True
        with self.assertRaises(RuntimeError):
            await self.member.change(40003, 291, True)
        self.assertEqual(self.transport.mutations, [(40003, 291, True)])
        receipt = self.store.journals(pending=True)[0]
        self.assertEqual(receipt['detail']['verification_failure']['phase'], 'membership_submission')

    async def test_unrelated_reply_does_not_count_as_setter_reply(self):
        self.transport.setter_reply = False
        original = self.transport.send

        async def with_noise(frame):
            p = decrypt_mcp(frame, verified.KEY)
            await original(frame)
            if p.payload[1] == 3 and p.payload[0] == 2:
                # A COUNT-shaped reply from the target is not the setter's reply.
                self.transport.reply(40003, bytes([4, 3, 0, 0, 4]))
        self.transport.send = with_noise
        with patch('avionmesh_pi.membership._SETTER_REPLY_SECONDS', 0.01):
            result = await self.member.change(40003, 291, True)
        self.assertTrue(result['desired_matched'])
        self.assertIsNone(self.store.journals()[0]['detail']['setter_reply']['code'])

    async def test_batch_continues_after_a_slow_light(self):
        self.transport.lag = 1
        result = await self.member.change_many([40003], 293, True)
        self.assertTrue(result['complete'])
        self.transport.lag = 1
        result = await self.member.change_many([40002, 40003], 291, True)
        self.assertTrue(result['complete'])
        self.assertEqual(result['remaining'], [])


class A19MembershipSettleTests(MembershipSettleTests):
    product_id = 134


if __name__ == '__main__':
    unittest.main()
