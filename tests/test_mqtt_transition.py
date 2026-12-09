"""dev97: a Home Assistant transition is accepted and ignored instead of dropping the command.

Home Assistant's JSON light schema advertises transitions on every HALO light, and light groups
pass them on (`transition: 0` from an automation made the bridge reject every command).
HALO commands have no known fade time, so the light changes at once. Synthetic; no radio.
"""
import json
import unittest

from avionmesh_pi.mqtt import strip_transition
import test_mqtt_reliability as reliability


class TransitionCommands(reliability.MqttReliabilityTests):
    """Reuses the MQTT reliability fixture; only the tests below run here."""

    def raw(self, target, text):
        self.mqtt.ingest(f'{self.runtime.core.prefix}/light/{target}/set', text.encode(), False)

    async def test_transition_zero_is_accepted_and_ignored(self):
        self.send_values(40001, state='ON', brightness=120, transition=0)
        self.assertEqual(self.mqtt.commands[40001].values, {'state': 'ON', 'brightness': 120})
        self.assertEqual(self.mqtt.counts['transition_ignored'], 1)
        self.assertEqual(self.mqtt.counts['invalid_command'], 0)

    async def test_fractional_transition_with_colour_and_off(self):
        self.send_values(40001, color_temp=4000, transition=2.5)
        self.assertEqual(self.mqtt.commands[40001].values, {'color_temp': 4000})
        self.send_values(40001, state='OFF', transition=1)
        self.assertEqual(self.mqtt.commands[40001].values, {'state': 'OFF'})
        self.assertEqual(self.mqtt.counts['transition_ignored'], 2)
        self.assertEqual(self.mqtt.counts['invalid_command'], 0)

    async def test_command_with_transition_is_sent_once_at_its_level(self):
        await self.blocked_background()
        self.send_values(40001, state='ON', brightness=120, transition=0)
        self.task(self.mqtt.command_loop())
        self.finish_background()
        await self.until(lambda: self.mqtt.counts['commands_sent'] == 1)
        levels = [p.payload[5] for p in self.setters() if p.payload[1] == 10]
        self.assertEqual(levels, [120])

    async def test_malformed_transitions_still_reject_the_command(self):
        for text in ('{"state": "ON", "transition": -1}', '{"state": "ON", "transition": "fast"}',
                     '{"state": "ON", "transition": true}', '{"state": "ON", "transition": null}',
                     '{"state": "ON", "transition": 1e9}', '{"state": "ON", "transition": NaN}',
                     '{"state": "ON", "transition": Infinity}', '{"transition": 0}'):
            self.raw(40001, text)
        self.assertNotIn(40001, self.mqtt.commands)
        self.assertEqual(self.mqtt.counts['invalid_command'], 8)
        self.assertEqual(self.mqtt.counts['transition_ignored'], 0)

    async def test_other_unknown_fields_still_reject_the_command(self):
        self.send_values(40001, state='ON', flash='short')
        self.send_values(40001, state='ON', effect='colorloop', transition=0)
        self.assertNotIn(40001, self.mqtt.commands)
        self.assertEqual(self.mqtt.counts['invalid_command'], 2)
        self.assertEqual(self.mqtt.counts['transition_ignored'], 0)

    async def test_unsupported_feature_with_transition_still_rejected(self):
        from avionmesh_pi.lifecycle import reload_inventory
        inventory = self.store.inventory()
        inventory['devices'][0]['product_id'] = 167  # on/off switch: no brightness
        self.store.import_inventory(inventory)
        reload_inventory(self.runtime)
        self.send_values(40001, brightness=200, transition=0)
        self.assertNotIn(40001, self.mqtt.commands)
        self.send_values(40001, state='ON', transition=0)
        self.assertEqual(self.mqtt.commands[40001].values, {'state': 'ON'})
        self.assertEqual((self.mqtt.counts['invalid_command'], self.mqtt.counts['transition_ignored']), (1, 1))

    # Inherited tests run in their own module.
    for _name in [n for n in dir(reliability.MqttReliabilityTests) if n.startswith('test_')]:
        locals()[_name] = None
    del _name


class StripTransition(unittest.TestCase):
    def test_strip(self):
        values = {'state': 'ON', 'transition': 0}
        self.assertTrue(strip_transition(values))
        self.assertEqual(values, {'state': 'ON'})
        self.assertFalse(strip_transition({'state': 'ON'}))
        self.assertFalse(strip_transition(['transition']))
        self.assertTrue(strip_transition({'transition': 3600}))
        for bad in (3600.5, -0.1, '0', False, None, float('nan'), float('inf')):
            with self.assertRaises(ValueError):
                strip_transition({'transition': bad})

    def test_json_round_trip(self):
        values = json.loads('{"brightness": 50, "transition": 0.4}')
        strip_transition(values)
        self.assertEqual(values, {'brightness': 50})


if __name__ == '__main__':
    unittest.main()
