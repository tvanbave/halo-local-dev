"""dev104: Accessory dimmer changes finish on the dimmer's acknowledgement, as the HALO app does.

Synthetic radios only. The dimmer replies ``00 1b <token> 01`` to an accepted setter (captured
from the HALO app as ``001b5001``; heard by this bridge as ``001b0101``). A tap still works as
a fallback, and a bridge-recorded destination stands in for the review tap.
"""
import json
import unittest

import test_accessory_native
import test_dimmer_control
from avionmesh_pi.controller_workflow import accessory_native_status
from avionmesh_pi.dimmer_control import FRESH_OBSERVATION_REQUIRED, setter_ack
from avionmesh_pi.protocol import decrypt_mcp
from test_service import KEY


def acknowledging(transport, *, status=1, token_offset=0):
    """After each setter, the synthetic dimmer replies with its acknowledgement."""
    original = transport.send
    async def send(frame):
        await original(frame)
        p = decrypt_mcp(frame, KEY).payload
        if p[:2] == b'\0\x1b':
            transport.emit(bytes([0, 0x1b, (p[4] + token_offset) & 0xff, status]))
    transport.send = send


class AcknowledgedChangeTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_dimmer_control.DimmerControlTests.asyncSetUp(self)
        self.transport.native = False  # nobody taps the dimmer

    asyncTearDown = test_dimmer_control.DimmerControlTests.asyncTearDown
    anyplace = test_dimmer_control.DimmerControlTests.anyplace
    options = test_dimmer_control.DimmerControlTests.options
    status = test_dimmer_control.DimmerControlTests.status
    submit = test_dimmer_control.DimmerControlTests.submit
    transition = test_dimmer_control.DimmerControlTests.transition

    def setters(self):
        return [f for f in self.transport.frames if decrypt_mcp(f, KEY).payload[:2] == b'\0\x1b']

    async def change(self, group):
        result = await self.transition('native', group, accept=False)
        receipt = self.store.journals()[-1]
        self.assertEqual(receipt['status'], 'verified')
        return result, receipt

    async def test_change_finishes_on_the_acknowledgement_without_a_tap(self):
        acknowledging(self.transport)
        result, receipt = await self.change(261)
        self.assertTrue(result['acknowledged'])
        self.assertFalse(result['desired_behavior_observed'])
        self.assertFalse(result['accepted_observed_behavior'])
        self.assertFalse(result['acceptance_required'])
        self.assertNotIn('observed', receipt['detail'])
        self.assertEqual(receipt['detail']['acknowledged']['payload'], setter_ack(receipt['detail']['token']).hex())
        self.assertEqual((self.status()['state'], self.status()['group']), ('configured', 261))
        self.assertEqual(len(self.setters()), 1)

    async def test_a_tap_still_finishes_when_no_acknowledgement_arrives(self):
        self.transport.native = True
        result, receipt = await self.change(261)
        self.assertFalse(result['acknowledged'])
        self.assertTrue(result['desired_behavior_observed'])
        self.assertIn('observed', receipt['detail'])

    async def test_other_tokens_or_status_never_finish_a_change(self):
        for options in ({'token_offset': 1}, {'status': 0}):
            with self.subTest(**options):
                await self.asyncTearDown()
                await self.asyncSetUp()
                acknowledging(self.transport, **options)
                with self.assertRaises(Exception):
                    await self.transition('native', 261, accept=False)
                self.assertEqual(self.store.journals()[-1]['status'], 'uncertain')
                self.assertEqual(self.status()['state'], 'needs_review')
                self.assertEqual(len(self.setters()), 1)

    async def test_anyplace_changes_still_need_their_tap(self):
        self.anyplace()
        acknowledging(self.transport)
        with self.assertRaises(Exception):
            await self.transition('native', 261, accept=False)
        self.assertEqual(self.store.journals()[-1]['status'], 'uncertain')

    async def test_altered_acknowledgement_is_not_configured(self):
        acknowledging(self.transport)
        _, receipt = await self.change(261)
        receipt['detail']['acknowledged']['payload'] = '001b' + format(receipt['detail']['token'], '02x') + '00'
        self.store.db.execute('UPDATE journals SET detail=? WHERE id=?', (json.dumps(receipt['detail']), receipt['id']))
        self.assertEqual(self.status()['state'], 'needs_review')

    async def test_next_review_uses_the_bridge_record_without_a_tap(self):
        acknowledging(self.transport)
        await self.change(261)
        self.now += 60000  # the setup tap is long stale and older than the record
        preview = self.editor.preview_configuration(40001, 'native', 260)
        self.assertTrue(preview['recorded'])
        self.assertEqual(preview['source_group'], 261)
        self.now += 5000
        result = await self.submit(preview)
        self.assertTrue(result['acknowledged'])
        self.assertEqual((self.status()['state'], self.status()['group']), ('configured', 260))
        self.assertEqual(len(self.setters()), 2)

    async def test_review_needs_a_tap_when_heard_sending_elsewhere_after_the_record(self):
        acknowledging(self.transport)
        await self.change(261)
        self.transport.command(260)  # newer than the record and somewhere else
        self.now += 60000
        with self.assertRaisesRegex(ValueError, FRESH_OBSERVATION_REQUIRED):
            self.editor.preview_configuration(40001, 'native', 260)
        self.assertEqual(len(self.setters()), 1)

    async def test_recorded_review_is_refused_if_the_dimmer_sends_elsewhere_before_confirm(self):
        acknowledging(self.transport)
        await self.change(261)
        self.now += 60000
        preview = self.editor.preview_configuration(40001, 'native', 260)
        self.transport.command(260)
        self.now += 20000  # stale as a fresh baseline, but newer than the record
        with self.assertRaisesRegex(Exception, 'No requested operation was started'):
            await self.submit(preview)
        self.assertEqual(len(self.setters()), 1)

    async def test_recorded_review_expires(self):
        acknowledging(self.transport)
        await self.change(261)
        self.now += 60000
        preview = self.editor.preview_configuration(40001, 'native', 260)
        self.now += 61000
        with self.assertRaisesRegex(Exception, 'No requested operation was started'):
            await self.submit(preview)
        self.assertEqual(len(self.setters()), 1)


class AcknowledgedSetupTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        await test_accessory_native.NativeAccessoryTests.asyncSetUp(self)
        self.transport.native = False  # nobody taps the dimmer

    asyncTearDown = test_accessory_native.NativeAccessoryTests.asyncTearDown

    def native_status(self):
        return accessory_native_status(40001, self.store.journals(), self.store.inventory()['groups'], [], None)

    async def test_direct_setup_finishes_on_the_acknowledgement(self):
        acknowledging(self.transport)
        result = await self.setup.setup_native(40001, 260)
        self.assertTrue(result['ready'])
        self.assertTrue(result['acknowledged'])
        self.assertFalse(result['native_behavior_observed'])
        receipt = self.store.journals()[-1]
        self.assertEqual(receipt['status'], 'verified')
        self.assertNotIn('observed', receipt['detail'])
        self.assertEqual(receipt['detail']['acknowledged']['payload'], setter_ack(receipt['detail']['token']).hex())
        status = self.native_status()
        self.assertEqual((status['state'], status['target'], status['transaction']), ('configured', 260, receipt['id']))

    async def test_status_zero_reply_is_not_an_acknowledgement(self):
        # The synthetic radio's own reply carries status 0; with no tap, setup cannot finish.
        with self.assertRaises(Exception):
            await self.setup.setup_native(40001, 260, timeout=0.2)
        self.assertNotEqual(self.store.journals()[-1]['status'], 'verified')

    async def test_altered_setup_acknowledgement_is_not_configured(self):
        acknowledging(self.transport)
        await self.setup.setup_native(40001, 260)
        receipt = self.store.journals()[-1]
        receipt['detail']['acknowledged']['payload'] = setter_ack((receipt['detail']['token'] + 1) & 0xff).hex()
        self.store.db.execute('UPDATE journals SET detail=? WHERE id=?', (json.dumps(receipt['detail']), receipt['id']))
        self.assertEqual(self.native_status()['state'], 'needs_review')


if __name__ == '__main__':
    unittest.main()
