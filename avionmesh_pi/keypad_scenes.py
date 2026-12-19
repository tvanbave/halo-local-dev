"""Local keypad routes. A scene is recalled by this bridge, never by a guessed setter."""
import asyncio

from .controllers import binding_status
from .keypad_ownership import owned_targets


ROUTES = 'keypad_scene_routes_v1'


def routes(store, owner):
    return store.get(ROUTES, {}).get(str(owner), {})


def slot_scene(store, owner, slot, target):
    route = routes(store, owner).get(str(slot))
    return route['scene_id'] if route and route['target'] == target else None


def check_scene(runtime, scene_id):
    # The ID survives edits but never follows a deleted preset's reused reference.
    status = runtime.scene_engine.status()
    if (not isinstance(scene_id, str) or not scene_id or status['enabled'] is not True
            or not any(row['id'] == scene_id and row['activation_ready']
                       and not row['unchecked'] for row in status['scenes'])):
        raise ValueError('Choose a fully verified scene on this bridge')


def save_route(store, owner, slot, managed):
    """Caller commits this alongside the verified table, including during recovery."""
    records = store.get(ROUTES, {})
    rows = records.get(str(owner), {})
    if managed and managed['mode'] == 'scene':
        rows[str(slot)] = {'target': managed['new']['group_id'], 'scene_id': managed['scene_id']}
        records[str(owner)] = rows
    elif rows.pop(str(slot), None) is None:
        return
    elif not rows:
        records.pop(str(owner))
    store.set(ROUTES, records)


class KeypadScenes:
    """Consume only private targets assigned to Scene via bridge. Never queue a retry."""
    def __init__(self, runtime):
        self.runtime = runtime
        self.sequences = {}
        self.tasks = set()
        self.last = {}

    def observe(self, packet, event, when, duplicate):
        owner, target = event['source'], event.get('target')
        r = self.runtime
        # An old HA automation must not run in parallel, even when a route is
        # temporarily unavailable (for example, while waiting for a fresh read).
        rows = routes(r.store, owner)
        matches = [slot for slot, row in rows.items() if row['target'] == target]
        if not matches:
            # An interrupted first scene save may have reached the keypad.
            # Hold back its new private target until read-only recovery finishes.
            for journal in r.store.journals(pending=True):
                managed = journal['detail'].get('managed') or {}
                if (journal['kind'] == 'keypad_edit' and journal['target'] == owner
                        and managed.get('mode') == 'scene'
                        and (managed.get('new') or {}).get('group_id') == target):
                    return True
            return False
        slot = event.get('button')
        previous = self.sequences.get(owner)
        if (duplicate or previous is not None
                and not 0 < ((packet.sequence - previous) & 0xffffff) < 0x800000):
            return True
        self.sequences[owner] = packet.sequence
        if (matches != [str(slot)] or packet.mcp_address != 0 or not event.get('activation')
                or event.get('event_type') != 'on' or event.get('brightness') != 255):
            return True
        scene = rows[str(slot)]['scene_id']
        if (r.controller_actions_busy or getattr(r, 'maintenance', False)
                or getattr(r, 'preview_only', False) or r.store.journals(pending=True)):
            self.last[owner, slot] = 'busy'
            return True
        task = asyncio.get_running_loop().create_task(
            self._recall(owner, target, slot, scene, r.generation, packet.sequence, when))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return True

    async def _recall(self, owner, target, slot, scene, generation, sequence, when):
        r = self.runtime

        def admit():
            table = r.core.controllers.mapping_for_events(owner)
            state, row = binding_status(table, slot)
            if (r.generation != generation or self.sequences.get(owner) != sequence
                    or not 0 <= r.clock() - when <= 1000 or getattr(r, 'maintenance', False)
                    or getattr(r, 'preview_only', False)
                    or state not in ('ready', 'cached') or row['target'] != target or row['level'] != 255
                    or slot_scene(r.store, owner, slot, target) != scene
                    or owned_targets(r.store, owner).get(target, {}).get('slot') != slot):
                raise ValueError('Keypad route is no longer current')
            check_scene(r, scene)

        try:
            async with r.foreground_request(timeout=1):
                if r.operation.locked():
                    self.last[owner, slot] = 'busy'
                    return
                admit()
                await r.scene_engine.activate(scene, admission=admit, source='keypad', received_ms=when)
            self.last[owner, slot] = 'sent'
        except Exception:
            # The dispatch boundary may have been crossed. Do not retry or
            # fall back to MQTT, even if the send returned an error.
            self.last[owner, slot] = 'unconfirmed'
            r.core.counts['keypad_scene_unconfirmed'] += 1
