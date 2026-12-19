"""Reviewed dimmer mode changes, with permanent private-target ownership.

Use authenticated native commands or this local dimmer's verified assignment.
No stored assignment read, clear, setter retry, or automatic rollback is implied.
"""
import asyncio
import copy
import hashlib
import json
import math

from .association import uuid_hash
from .bridge import LIGHTS
from .cloud_provenance import device_source
from .errors import OperationNotStarted
from .identity import claim_identity_consistent
from .keypad_ownership import stored_tables
from .lifecycle import reload_inventory, publication_failed
from .protocol import Packet, decode_controller, integer

SCHEMA = 'dimmer-control-v1'
KINDS = ('accessory_setup', 'accessory_native_setup', 'anyplace_setup', 'dimmer_edit')


def _binding_snapshot(store):
    # SQLite addresses are integers; retained JSON object keys are strings.
    return {str(target): table for target, table in stored_tables(store).items()}


def _history_snapshot(store, target, *, exclude=None):
    # Fingerprint retained receipts rather than embedding previous snapshots.
    # Each new journal stays linear in history instead of recursively copying it.
    return [{'id': j['id'], 'kind': j['kind'], 'status': j['status'],
             'detail_sha256': hashlib.sha256(json.dumps(j['detail'], sort_keys=True,
                 separators=(',', ':')).encode()).hexdigest()}
            for j in store.journals() if j['target'] == target and j['kind'] in KINDS and j['id'] != exclude]


def retained_dimmer_claim(target, product_id, journals, *, retired_claims=(), retired_addresses=()):
    integer(target, 32896, 65407, 'controller')
    if product_id not in (81, 91) or target == 32898 or target in retired_addresses:
        raise ValueError('Expected retained supported dimmer identity')
    claims = [j for j in journals if j['kind'] == 'claim' and j['target'] == target
              and j['status'] == 'verified' and j['id'] not in retired_claims]
    if len(claims) != 1:
        raise ValueError('One verified retained dimmer claim required')
    claim = claims[0]
    d = claim.get('detail', {})
    identity = d.get('uuid')
    try:
        raw = bytes.fromhex(identity) if isinstance(identity, str) and len(identity) == 32 else b''
    except ValueError:
        raw = b''
    if (d.get('product_id') != product_id or d.get('association_complete') is not True
            or len(raw) != 16 or not any(raw) or d.get('uuid_hash') != uuid_hash(raw)):
        raise ValueError('Complete exact dimmer association identity required')
    if any(j['kind'] == 'claim' and j['id'] != claim['id'] and j['id'] not in retired_claims
           and (j.get('detail', {}).get('uuid') == identity
                or j.get('detail', {}).get('uuid_hash') == d['uuid_hash']) for j in journals):
        raise ValueError('Dimmer identity has another retained claim')
    return claim


def imported_dimmer_source(store, target, product, journals):
    """Only an actual reviewed import may authorize an in-place assignment."""
    if (product != 91 or str(target) not in store.get('cloud_device_sources', {})
            or any(j['kind'] == 'claim' and j['target'] == target for j in journals)):
        return None
    try:
        source = device_source(store, target)
    except ValueError:
        return None
    if (source.get('authority_type') == 'reviewed_cloud_inventory' and source.get('product_id') == product
            and source.get('location_id') and target not in store.get('retired_addresses', [])):
        return source
    return None


def dimmer_identity(target, product, journals, retired_claims, retired_addresses, cloud_source):
    if cloud_source is not None:
        integer(target, 32896, 65407, 'controller')
        if (product != 91 or target in retired_addresses or cloud_source.get('device_id') != target
                or cloud_source.get('product_id') != product
                or any(j['kind'] == 'claim' and j['target'] == target for j in journals)):
            raise ValueError('Imported dimmer identity changed')
        return {'cloud_source': cloud_source}
    claim = retained_dimmer_claim(target, product, journals, retired_claims=retired_claims,
                                 retired_addresses=retired_addresses)
    return {'claim': claim['id'], 'claim_receipt': claim}


def light_destination(address, devices, core_devices, retired_addresses=()):
    """One light's own address as a direct Accessory dimmer destination (experimental).

    The dimmer's setter takes any 16-bit destination and a light answers its own
    address, so no group is needed. Only a known, unretired light in inventory qualifies.
    The returned record keeps the ``group_id`` key so receipts stay one shape.
    """
    integer(address, 32896, 65407, 'light')
    rows = [d for d in devices if d.get('device_id') == address]
    device = core_devices.get(address)
    if (len(rows) != 1 or rows[0].get('product_id') not in LIGHTS or not device
            or device.product_id != rows[0]['product_id'] or address in retired_addresses):
        raise ValueError('Expected a known light')
    return {'group_id': address, 'kind': 'light', 'members': [address], 'protected': False}


def is_light_destination(destination):
    """True for the exact record ``light_destination`` builds; never for a group."""
    address = destination.get('group_id') if isinstance(destination, dict) else None
    return (type(address) is int and 32896 <= address <= 65407
            and destination == {'group_id': address, 'kind': 'light', 'members': [address], 'protected': False})


def setter_flag(destination):
    """The byte after the destination in the dimmer setter.

    1 is the captured group setting; 0 sets one device. With 0 the dimmer sends the
    documented direct form (light in the MCP destination, 0 in the group field) and the
    light obeys (hardware, 2026-12-09). dev101 sent 1 with a light's address: the dimmer
    put the light in the group field and the light ignored it.
    """
    return 0 if is_light_destination(destination) else 1


def _matches_identity(detail, identity):
    return {k: detail[k] for k in ('claim', 'claim_receipt', 'cloud_source') if k in detail} == identity


FRESH_OBSERVATION_REQUIRED = 'Fresh current native target observation required'
# A dimmer this bridge paired from factory state and never configured has no destination, so a
# tap sends nothing. Its review uses baseline target 0 (never a real group) for this many ms.
UNASSIGNED_REVIEW_MS = 60000
UNASSIGNED_TARGET = 0
# Longest a review request waits for the owner's tap. A tap stays usable for 15 seconds.
REVIEW_TAP_WAIT_MS = 20000
# Plain explanations of review refusals, shown on the page. Unlisted reasons are shown as is.
REVIEW_REFUSALS = {
    FRESH_OBSERVATION_REQUIRED: 'The bridge did not hear the dimmer. Tap On once and release it, '
        'then review again.',
    'Managed dimmer configuration disabled or inventory incomplete':
        'Dimmer editing is turned off, or the bridge\'s device list is not complete.',
    'Imported dimmer conversion requires Home Assistant mode and connected MQTT':
        'This imported dimmer can only switch to Home Assistant control, and MQTT must be connected.',
    'Dimmer inventory identity changed': 'This dimmer\'s record changed. Close this form and open it again.',
    'Protected source is not safely owned by this dimmer':
        'The dimmer sends to a protected target that the bridge cannot confirm belongs to it, '
        'so the bridge will not change it.',
    'Expected known native lighting group': 'That lighting group no longer exists. Choose another group.',
    'Expected ordinary nonempty lighting group': 'Choose an ordinary lighting group that has lights in it.',
    'Native group contains an unknown or non-light member':
        'That group contains a device that is not a known light. Check the group\'s members.',
    'Duplicate group member': 'That group lists a light twice. Check the group\'s members.',
    'Private target capacity exhausted': 'No free Home Assistant target is left on this bridge.',
    'Dimmer already uses this destination': 'The dimmer already controls that. There is nothing to change.',
    'Expected a known light': 'That light is no longer in the device list. Choose another light or a group.',
    'Direct light control is only available for Accessory dimmers':
        'Only an Accessory dimmer can control a single light directly. Choose a group.',
}


def review_refusal(error, *, waited_ms=0):
    """The page's explanation for a refused review; never changes what was refused."""
    reason = str(error)
    if reason == FRESH_OBSERVATION_REQUIRED and waited_ms:
        seconds = max(1, round(waited_ms / 1000))
        return (f'No tap was heard within {seconds} second{"s" if seconds != 1 else ""}. '
                'Choose Review change, then tap On on the dimmer once and release it.')
    return REVIEW_REFUSALS.get(reason, f'The bridge refused this review: {reason}.')


def _forward(sequence, previous):
    return (type(sequence) is int and 0 <= sequence <= 0xffffff and
            (previous is None or type(previous) is int and 0 <= previous <= 0xffffff
             and 0 < ((sequence-previous) & 0xffffff) < 0x800000))


def matches_native_destination(packet, event, destination):
    """A direct tap must address the light itself, with zero in the group field."""
    if not event or 'brightness' not in event or event.get('target') != destination:
        return False
    if 32896 <= destination <= 65407:
        return packet.mcp_address == destination and packet.payload[2:4] == b'\0\0'
    return True


def _observed(detail, target, product_id, group):
    evidence = detail.get('observed', {})
    sequence = evidence.get('sequence')
    try:
        payload = bytes.fromhex(evidence.get('payload', ''))
    except (ValueError, TypeError):
        return False
    if not _forward(sequence, None) or type(group) is not int:
        return False
    # Legacy group receipts may omit the MCP address. Never infer a light's
    # address from the requested assignment when evaluating the recorded tap.
    destination = evidence.get('destination', 0x8000)
    if type(destination) is not int:
        return False
    packet = Packet(sequence, target, destination, 0x73, payload)
    return matches_native_destination(packet, decode_controller(packet, product_id), group)


def setter_ack(token):
    """The dimmer's reply to an accepted setter: ``00 1b <token> 01``.

    Captured from the HALO app (``001b5001`` for token 0x50); the app finishes on it. It
    proves the dimmer took this exact request, not which lights respond.
    """
    return bytes([0, 0x1b, token, 1])


def _acknowledged(detail):
    """True when a change finished on the dimmer's matching acknowledgement (dev104)."""
    ack, token = detail.get('acknowledged'), detail.get('token')
    return (isinstance(ack, dict) and 'observed' not in detail and type(token) is int and 0 <= token <= 255
            and ack.get('payload') == setter_ack(token).hex() and _forward(ack.get('sequence'), None))


def _evidence(detail):
    """The tap or acknowledgement that finished a change; empty when there is none."""
    evidence = detail.get('observed') or detail.get('acknowledged') or {}
    return evidence if isinstance(evidence, dict) else {}


def confirmed_dimmer_assignment(detail, target, product_id, group):
    if is_light_destination(detail.get('reservation')) and detail.get('setter_flag') != 0:
        return False
    return _observed(detail, target, product_id, group) or (product_id == 91 and _acknowledged(detail))


def _managed_sequence_valid(detail):
    """The first local Accessory assignment has no earlier packet to compare against."""
    sequence = _evidence(detail).get('sequence')
    floor = detail.get('wake', detail.get('before', {})).get('sequence')
    if type(floor) is int:
        return _forward(sequence, floor)
    # Match the exact unassigned review created by _plan. Imported dimmers,
    # Anyplace wake reviews and previously programmed devices require a floor.
    baseline = detail.get('baseline', {})
    prior = detail.get('prior')
    return (detail.get('product_id') == 91 and 'claim' in detail and 'cloud_source' not in detail
            and 'wake' not in detail and not detail.get('recorded_baseline')
            and detail.get('before') == {'target': UNASSIGNED_TARGET, 'sequence': None, 'target_generation': 0}
            and baseline.get('target') == UNASSIGNED_TARGET and baseline.get('target_generation') == 0
            and type(baseline.get('observed_ms')) is int and detail.get('source_group') is None
            and isinstance(prior, list) and all(j.get('status') == 'cancelled' for j in prior)
            and _forward(sequence, None))


def _referenced_groups(journal):
    d = journal.get('detail', {})
    groups = [d.get('reservation')] + d.get('reservations', [])
    managed = d.get('managed', {})
    if isinstance(managed, dict):
        groups += [managed.get('old'), managed.get('new')]
    return [g['group_id'] for g in groups if isinstance(g, dict) and type(g.get('group_id')) is int]


def _forgotten_ordinary(address, journals):
    """True when every retained record of ``address`` is an ordinary (unprotected) group.

    Such a group was a direct lighting destination and has since been deleted. A protected
    private target is never forgotten this way, so a missing one still refuses review.
    """
    found = []
    for journal in journals:
        d = journal.get('detail', {})
        managed = d.get('managed', {}) if isinstance(d.get('managed'), dict) else {}
        for group in [d.get('reservation'), d.get('source_group'), managed.get('old'), managed.get('new')] + list(d.get('reservations', [])):
            if isinstance(group, dict) and group.get('group_id') == address:
                found.append(group)
    return bool(found) and all(group.get('protected') is False for group in found)


def _private_safe(group, owner, journals, groups, sources=None, bindings=None):
    destination = group.get('group_id')
    return (type(destination) is int and 256 <= destination <= 24575
        and group.get('protected') is True and group.get('members') == []
        and group.get('exposed') is False
        and [g for g in groups if g.get('group_id') == destination] == [group]
        and all(source == owner for source in (sources or {}).get(str(destination), []))
        and not any(row.get('target') == destination
                    for table in (bindings or {}).values() for row in table.get('slots', []))
        and not any(j['target'] != owner and destination in _referenced_groups(j) for j in journals))


def owned_dimmer_targets(target, product_id, journals, groups, *, retired_claims=(),
                         retired_addresses=(), target_sources=None, bindings=None, cloud_source=None):
    """All safely retained private targets, including those left by a native switch."""
    try:
        identity = dimmer_identity(target, product_id, journals, retired_claims, retired_addresses, cloud_source)
    except ValueError:
        return {}
    result = {}
    for rank, journal in enumerate(journals):
        if journal['target'] != target or journal['status'] != 'verified':
            continue
        d = journal.get('detail', {})
        initial = ((journal['kind'] == 'accessory_setup' and product_id == 91)
                   or (journal['kind'] == 'anyplace_setup' and product_id == 81
                       and d.get('product_id') == 81))
        initial = (initial and 'claim' in identity and 'cloud_source' not in d and d.get('claim') == identity['claim']
                   and d.get('assignment_attempted') is True
                   and ('claim_receipt' not in d or d['claim_receipt'] == identity['claim_receipt'])
                   and _forward(d.get('observed', {}).get('sequence'),
                       d.get('wake' if product_id == 81 else 'baseline', {}).get('sequence')))
        if initial and type(d.get('wake' if product_id == 81 else 'baseline', {}).get('sequence')) is not int:
            initial = False
        managed = (journal['kind'] == 'dimmer_edit' and d.get('control_schema') == SCHEMA
                   and d.get('mode') == 'ha' and d.get('product_id') == product_id
                   and _matches_identity(d, identity) and d.get('assignment_attempted') is True
                   and d.get('assignment_read_back') is False and not d.get('dispatch_not_started')
                   and _managed_sequence_valid(d))
        reservation = d.get('reservation', {})
        group = reservation.get('group_id')
        if (not (initial or managed)
                or not confirmed_dimmer_assignment(d, target, product_id, group)
                or not _private_safe(reservation, target, journals, groups, target_sources, bindings)):
            continue
        result[group] = {'reservation': copy.deepcopy(reservation), 'transaction': journal['id'], 'rank': rank}
        if 'claim' in identity:
            result[group]['claim'] = identity['claim']
    return result


def _missing_direct_address(detail, kind, target):
    """An old, complete direct-light tap whose original MCP address was never saved."""
    seen = detail.get('observed')
    if (not isinstance(seen, dict) or 'destination' in seen or 'acknowledged' in detail
            or 'previous_observation' in detail or detail.get('mode') != 'native'
            or detail.get('product_id') != 91 or type(detail.get('setter_flag')) is not int
            or detail['setter_flag'] != 0 or not is_light_destination(detail.get('reservation'))
            or not (kind == 'accessory_native_setup' or kind == 'dimmer_edit'
                    and detail.get('control_schema') == SCHEMA and detail.get('target') == target)
            or detail.get('dispatch_not_started') or not _forward(seen.get('sequence'), None)):
        return False
    try:
        payload = bytes.fromhex(seen.get('payload', ''))
    except (TypeError, ValueError):
        return False
    # Decode with no device address. A nonzero target here is the old, incorrect
    # group form, not a direct command. Never reconstruct the missing address.
    event = decode_controller(Packet(seen['sequence'], target, 0, 0x73, payload), 91)
    return bool(event and 'brightness' in event and event.get('target') == 0)


def dimmer_control_status(target, product_id, journals, groups, *, retired_claims=(),
                          retired_addresses=(), target_sources=None, bindings=None, cloud_source=None,
                          lights=None):
    """Latest accepted destination; reports neither physical tests nor readback.

    ``lights`` holds the current unretired light addresses; without it a direct
    light destination is never presented as configured. ``reason`` explains
    needs_review: ``pending`` (a change waits for its test tap), ``destination_removed``
    (the accepted group or light no longer exists), ``missing_direct_address``
    (an older direct tap needs fresh evidence) or ``unverified``.
    """
    result = {'state': 'not_configured', 'configured': False, 'mode': None, 'group': None,
              'transaction': None, 'assignment_read_back': False}
    history = [j for j in journals if j['target'] == target and j['kind'] in KINDS
               and j['status'] != 'cancelled']
    if not history:
        return result
    result.update(state='needs_review', reason='pending')
    latest = history[-1]
    if latest['status'] != 'verified':
        return result
    result['reason'] = 'unverified'
    try:
        identity = dimmer_identity(target, product_id, journals, retired_claims, retired_addresses, cloud_source)
    except ValueError:
        return result
    d, kind = latest.get('detail', {}), latest['kind']
    if 'cloud_source' in identity and (kind != 'dimmer_edit' or d.get('control_schema') != SCHEMA or d.get('mode') != 'ha'):
        return result
    reservation = d.get('reservation', {})
    group = reservation.get('group_id')
    direct = is_light_destination(reservation)
    if type(group) is not int or not (256 <= group <= 24575 or direct and product_id == 91):
        return result
    missing_address = direct and _missing_direct_address(d, kind, target)
    if not missing_address and not confirmed_dimmer_assignment(d, target, product_id, group):
        return result
    if kind == 'dimmer_edit' and d.get('control_schema') == SCHEMA:
        mode = d.get('mode')
        if (mode not in ('ha', 'native') or d.get('product_id') != product_id
                or not _matches_identity(d, identity)
                or d.get('assignment_attempted') is not True or d.get('assignment_read_back') is not False
                or d.get('dispatch_not_started')
                or not _managed_sequence_valid(d)):
            return result
    elif kind in ('accessory_setup', 'anyplace_setup'):
        mode = 'ha'
    elif kind in ('accessory_native_setup', 'dimmer_edit'):
        mode = 'native'
        if (d.get('product_id') != product_id
                or type(d.get('baseline' if kind == 'accessory_native_setup' else 'before', {}).get('sequence')) is not int
                or not _forward(_evidence(d).get('sequence'),
                    d.get('baseline' if kind == 'accessory_native_setup' else 'before', {}).get('sequence'))):
            return result
        if kind == 'accessory_native_setup' and (product_id != 91 or not _matches_identity(d, identity) or d.get('mode') != 'native'
                or d.get('assignment_attempted') is not True or d.get('assignment_read_back') is not False):
            return result
    else:
        return result
    if mode == 'ha':
        owned = owned_dimmer_targets(target, product_id, journals, groups,
            retired_claims=retired_claims, retired_addresses=retired_addresses,
            target_sources=target_sources, bindings=bindings, cloud_source=cloud_source)
        if group not in owned:
            return result
    elif direct:
        if group not in (lights or ()):
            result.update(reason='destination_removed', group=group, mode=mode, direct_light=True)
            return result
        if missing_address:
            result.update(reason='missing_direct_address', group=group, mode=mode, direct_light=True)
            return result
    else:
        matches = [g for g in groups if g.get('group_id') == group]
        if reservation.get('protected') is not False or len(matches) > 1 or matches and matches[0].get('protected') is not False:
            return result
        if not matches:
            result.update(reason='destination_removed', group=group, mode=mode)
            return result
    result.update(state='configured', configured=True, mode=mode, group=group, transaction=latest['id'])
    if product_id == 81:
        # Only an exact locally paired Anyplace and a tap verified after its
        # own wake can stand in for a pre-review tap on a later connection.
        uuid = identity.get('claim_receipt', {}).get('detail', {}).get('uuid')
        wake = d.get('wake', {}).get('sequence')
        if (isinstance(uuid, str) and claim_identity_consistent(uuid, 81)
                and _forward(wake, None) and _forward(_evidence(d).get('sequence'), wake)):
            result['review_from_record'] = True
    if direct:
        result['direct_light'] = True
    result.pop('reason', None)
    return result


def confirm_legacy_direct_tap(runtime, packet, event, when):
    """Keep the original tap and attach a new, authenticated one. No radio I/O.

    Called synchronously after the runtime's freshness, duplicate and sequence
    checks. Never change an operation's status or edit an unfinished operation.
    """
    store, target, light = runtime.store, packet.crypto_source, packet.mcp_address
    if (runtime.controller_actions_busy or getattr(runtime, 'maintenance', False)
            or getattr(runtime, 'preview_only', False) or not runtime.capabilities.get('inventory_complete')
            or not matches_native_destination(packet, event, light)
            or runtime.native_sequences.get(target) != packet.sequence or store.db.in_transaction):
        return
    # Avoid loading the entire setup history on every subsequent brightness step.
    row = store.db.execute(
        "SELECT id,kind,status,detail FROM journals WHERE target=? AND kind IN (?,?,?,?) "
        "AND status!='cancelled' ORDER BY rowid DESC LIMIT 1", (target, *KINDS)).fetchone()
    if not row or row[2] != 'verified':
        return
    identifier, kind, _, raw = row
    detail = json.loads(raw)
    if (not _missing_direct_address(detail, kind, target)
            or detail['reservation']['group_id'] != light
            or not _forward(packet.sequence, detail['observed']['sequence'])):
        return
    inventory, journals = store.inventory(), store.journals()
    retired = store.get('retired_addresses', [])
    if (any(j['status'] in ('prepared', 'attempted', 'uncertain') for j in journals)
            or str(target) in store.get('cloud_device_sources', {})
            or [d['product_id'] for d in inventory['devices'] if d['device_id'] == target] != [91]
            or light in retired or light not in runtime.core.devices
            or runtime.core.devices[light].product_id not in LIGHTS):
        return
    members = 'members' if kind == 'accessory_native_setup' else 'destination_members'
    if (detail.get(members) != [{'device_id': light, 'product_id': runtime.core.devices[light].product_id}]
            or [d['product_id'] for d in inventory['devices'] if d['device_id'] == light]
            != [runtime.core.devices[light].product_id]):
        return
    def status():
        return dimmer_control_status(target, 91, journals, inventory['groups'], lights={light},
            retired_addresses=retired, retired_claims=store.get('retired_claims', []))

    if status().get('reason') != 'missing_direct_address':
        return
    detail['previous_observation'] = detail['observed']
    detail['observed'] = {'destination': light, 'payload': packet.payload.hex(),
                          'sequence': packet.sequence, 'received_ms': when}
    next(j for j in journals if j['id'] == identifier)['detail'] = detail
    # Apply the very same rules used on a cold start before saving anything.
    if status().get('transaction') != identifier:
        return
    store.db.execute("UPDATE journals SET detail=? WHERE id=? AND target=? AND kind=? "
                     "AND status='verified' AND detail=?",
                     (json.dumps(detail), identifier, target, kind, raw))


class ManagedDimmerConfiguration:
    def __init__(self, editor):
        self.editor, self.runtime = editor, editor.runtime
        self._unassigned_reviews = {}
        self._recorded_reviews = {}
        self.progress = {}

    def _never_configured(self, target, identity):
        """True only for a dimmer this bridge paired itself and has never seen or set a destination for.

        Pairing proved the device was unpaired (factory state). No setup or edit was ever sent
        to it (only attempts closed before anything was sent), the bridge has never heard it
        command any target, and no target lists it as a source. Imported dimmers never qualify.
        """
        r = self.runtime
        if 'cloud_source' in identity or r.native_observations.get(target) is not None:
            return False
        if r.native_sequences.get(target) is not None:
            return False
        for j in r.store.journals():
            if j['target'] == target and j['kind'] in KINDS and not (
                    j['status'] == 'cancelled' and j['detail'].get('dispatch_not_started') is True):
                return False
        return not any(target in owners for owners in r.store.get('target_sources', {}).values())

    def _unassigned_stamp(self, target, identity):
        """One review window per dimmer; review and confirm see the same baseline inside it."""
        r = self.runtime
        if not self._never_configured(target, identity):
            self._unassigned_reviews.pop(target, None)
            return None
        now, stamp = r.clock(), self._unassigned_reviews.get(target)
        if stamp is None or not 0 <= now - stamp <= UNASSIGNED_REVIEW_MS:
            stamp = self._unassigned_reviews[target] = now
        return stamp

    def _recorded_baseline(self, target, product, identity, latest, *, exclude=None):
        """The current destination from this bridge's own accepted record, so review needs no tap.

        Only local dimmers with verified evidence, never imported ones,
        and never when the dimmer was heard sending somewhere else after that record. One window
        per dimmer keeps review and confirm on the same baseline. Returns (before, stamp) or None.
        """
        r = self.runtime
        if product not in (81, 91) or 'cloud_source' in identity:
            self._recorded_reviews.pop(target, None)
            return None
        inventory = r.store.inventory()
        journals = [j for j in r.store.journals() if j['id'] != exclude]
        retired = r.store.get('retired_addresses', [])
        lights = {d['device_id'] for d in inventory['devices'] if d['product_id'] in LIGHTS and d['device_id'] not in retired}
        status = dimmer_control_status(target, product, journals, inventory['groups'],
            retired_claims=r.store.get('retired_claims', []), retired_addresses=retired,
            target_sources=r.store.get('target_sources', {}), bindings=stored_tables(r.store), lights=lights)
        group = status['group'] if status['state'] == 'configured' or status.get('reason') == 'destination_removed' else None
        record = next((j for j in reversed(journals) if j['target'] == target and j['kind'] in KINDS
                       and j['status'] != 'cancelled'), None)
        if record is not None and record['status'] != 'verified':
            record = None
        recorded = _evidence(record['detail']).get('sequence') if record else None
        if product == 81 and (not status.get('review_from_record')
                or latest is not None and latest[0].get('target') != group
                or r.native_sequences.get(target) != (latest[0].get('sequence') if latest else None)):
            self._recorded_reviews.pop(target, None)
            return None
        if type(group) is not int or not _forward(recorded, None):
            self._recorded_reviews.pop(target, None)
            return None
        sequence, generation = recorded, 0
        if latest is not None and _forward(latest[0].get('sequence'), recorded):
            # Heard since the record: it must still be sending to the recorded destination.
            if latest[0].get('target') != group:
                self._recorded_reviews.pop(target, None)
                return None
            sequence, generation = latest[0]['sequence'], latest[0].get('target_generation', 0)
        before = {'target': group, 'sequence': sequence, 'target_generation': generation}
        now, stamp = r.clock(), self._recorded_reviews.get(target)
        if stamp is None or not 0 <= now - stamp[0] <= UNASSIGNED_REVIEW_MS or stamp[1] != before:
            stamp = self._recorded_reviews[target] = (now, copy.deepcopy(before))
        return before, stamp[0]

    def _identity(self, target, product):
        r = self.runtime
        journals = r.store.journals()
        return dimmer_identity(target, product, journals, r.store.get('retired_claims', []),
            r.store.get('retired_addresses', []), imported_dimmer_source(r.store, target, product, journals))

    def _owned(self, target, product, identity):
        r = self.runtime
        return owned_dimmer_targets(target, product, r.store.journals(), r.store.inventory()['groups'],
            retired_claims=r.store.get('retired_claims', []),
            retired_addresses=r.store.get('retired_addresses', []),
            target_sources=r.store.get('target_sources', {}), bindings=stored_tables(r.store),
            cloud_source=identity.get('cloud_source'))

    def _members(self, destination):
        r = self.runtime
        if destination.get('protected') is not False or not destination.get('members'):
            raise ValueError('Expected ordinary nonempty lighting group')
        members = []
        devices = r.store.inventory()['devices']
        for target in destination['members']:
            rows = [d for d in devices if d['device_id'] == target]
            device = r.core.devices.get(target)
            if (len(rows) != 1 or rows[0]['product_id'] not in LIGHTS or not device
                    or device.product_id != rows[0]['product_id']
                    or target in r.store.get('retired_addresses', [])):
                raise ValueError('Native group contains an unknown or non-light member')
            members.append({'device_id': target, 'product_id': device.product_id})
        if len({m['device_id'] for m in members}) != len(members):
            raise ValueError('Duplicate group member')
        return members

    def _source_group(self, address, imported):
        r = self.runtime
        if 256 <= address <= 24575:
            groups = [g for g in r.store.inventory()['groups'] if g['group_id'] == address]
            if len(groups) == 1:
                return groups[0]
            if not groups and imported and address != 24566 and not any(
                    address in _referenced_groups(j) for j in r.store.journals()):
                return None  # HALO may omit this native target from its group list.
            if not groups and address != 24566 and _forgotten_ordinary(address, r.store.journals()):
                return None  # An ordinary group set here and since deleted: it owns nothing.
        elif address not in r.store.get('retired_addresses', []):
            # A light's own address: imported HALO dimmers, or a direct light set here.
            device = r.core.devices.get(address)
            if device and device.product_id in LIGHTS:
                return None
        raise ValueError('Observed source must be a supported native target')

    def _plan(self, target, mode, group):
        r = self.runtime
        integer(target, 32896, 65407, 'controller')
        if mode not in ('ha', 'native') or mode == 'ha' and group is not None:
            raise ValueError('Expected native group or automatic owned HA destination')
        if mode == 'native':
            integer(group, 256, 65407, 'group')
            if 24575 < group < 32896:
                raise ValueError('Expected native group or automatic owned HA destination')
        device = r.core.devices.get(target)
        product = device.product_id if device else None
        flag = 'anyplace_editor' if product == 81 else 'dimmer_editor'
        if product not in (81, 91) or r.capabilities.get(flag) is not True or r.capabilities.get('inventory_complete') is not True:
            raise ValueError('Managed dimmer configuration disabled or inventory incomplete')
        if r.operation.locked() or not r.mesh_ready or not r.transport.ready or r.store.journals(pending=True):
            raise RuntimeError('Mesh busy, offline or reconciliation pending')
        identity = self._identity(target, product)
        imported = 'cloud_source' in identity
        if imported and (mode != 'ha' or not (r.mqtt_enabled and r.mqtt_ready)):
            raise ValueError('Imported dimmer conversion requires Home Assistant mode and connected MQTT')
        inventory = r.store.inventory()
        devices = [d for d in inventory['devices'] if d['device_id'] == target]
        if len(devices) != 1 or devices[0]['product_id'] != product:
            raise ValueError('Dimmer inventory identity changed')
        baseline = r.native_observations.get(target)
        unassigned = None if baseline else self._unassigned_stamp(target, identity)
        recorded = False
        if unassigned is not None:
            baseline = ({'target': UNASSIGNED_TARGET, 'sequence': None, 'target_generation': 0}, unassigned)
        elif (not baseline or not 0 <= r.clock()-baseline[1] <= 15000
                or type(baseline[0].get('target')) is not int
                or (imported and r.native_sequences.get(target) != baseline[0].get('sequence'))
                or not _forward(baseline[0].get('sequence'), None)
                or type(baseline[0].get('target_generation')) is not int):
            known = self._recorded_baseline(target, product, identity, baseline)
            if known is None:
                raise ValueError(FRESH_OBSERVATION_REQUIRED)
            baseline, recorded = known, True
        source = None if unassigned is not None else self._source_group(baseline[0]['target'], imported)
        owned = self._owned(target, product, identity)
        if source is not None and source.get('protected') is not False and source['group_id'] not in owned:
            raise ValueError('Protected source is not safely owned by this dimmer')
        newly_reserved, members = False, []
        if mode == 'native' and group >= 32896:
            if product != 91:
                raise ValueError('Direct light control is only available for Accessory dimmers')
            destination = light_destination(group, inventory['devices'], r.core.devices,
                                            r.store.get('retired_addresses', []))
            members = self._members(destination)
        elif mode == 'native':
            destinations = [g for g in inventory['groups'] if g['group_id'] == group]
            if len(destinations) != 1:
                raise ValueError('Expected known native lighting group')
            destination = destinations[0]
            members = self._members(destination)
        elif owned:
            destination = max(owned.values(), key=lambda item: item['rank'])['reservation']
        else:
            used = (set(r.store.get('known_targets', [])) | {g['group_id'] for g in inventory['groups']}
                    | {int(t) for t in r.store.get('target_sources', {})} | {24566})
            used.update(row['target'] for table in stored_tables(r.store).values() for row in table['slots'])
            group = next((i for i in range(24575, 255, -1) if i not in used), None)
            if group is None or len(inventory['groups']) >= 128:
                raise ValueError('Private target capacity exhausted')
            destination = {'group_id': group, 'name': f'HA dimmer target: {target}',
                           'members': [], 'exposed': False, 'protected': True}
            newly_reserved = True
        if destination['group_id'] == baseline[0]['target']:
            raise ValueError('Dimmer already uses this destination')
        plan = {'target': target, 'product_id': product, 'mode': mode, **identity,
                'source_group': copy.deepcopy(source), 'reservation': copy.deepcopy(destination),
                'destination_members': members, 'new_reservation': newly_reserved,
                'baseline': {'target': baseline[0]['target'], 'observed_ms': baseline[1],
                             'target_generation': baseline[0]['target_generation']},
                'before': copy.deepcopy(baseline[0]), 'generation': r.generation,
                'prior': _history_snapshot(r.store, target),
                'bindings': _binding_snapshot(r.store)}
        if recorded:
            plan['recorded_baseline'] = True
        revision = hashlib.sha256(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return plan, revision

    def preview(self, target, mode, group=None):
        plan, revision = self._plan(target, mode, group)
        return {'target': target, 'mode': mode, 'group': plan['reservation']['group_id'],
                'direct_light': is_light_destination(plan['reservation']),
                'source_group': plan['baseline']['target'],
                'source_mode': 'ha' if plan['source_group'] and plan['source_group']['protected'] else 'native',
                'baseline': plan['baseline'], 'revision': revision,
                'valid_for_ms': (UNASSIGNED_REVIEW_MS if plan['baseline']['target'] == UNASSIGNED_TARGET
                                 or plan.get('recorded_baseline') else 15000)
                                - (self.runtime.clock()-plan['baseline']['observed_ms']),
                'unassigned': plan['baseline']['target'] == UNASSIGNED_TARGET,
                'recorded': plan.get('recorded_baseline') is True,
                'reuses_ha_target': mode == 'ha' and not plan['new_reservation'],
                'assignment_read_back': False}

    def _authority(self, identifier, detail, *, statuses=('prepared', 'attempted', 'uncertain')):
        r = self.runtime
        current = self.editor.receipt(identifier)
        target, product = current['target'], detail['product_id']
        identity = self._identity(target, product)
        if (current['kind'] != 'dimmer_edit' or current['status'] not in statuses
                or current['detail'] != detail or detail.get('control_schema') != SCHEMA
                or not _matches_identity(detail, identity) or ('cloud_source' in identity and detail['mode'] != 'ha')
                or any(j['id'] != identifier for j in r.store.journals(pending=True))):
            raise ValueError('Dimmer configuration receipt or claim changed')
        rows = [d for d in r.store.inventory()['devices'] if d['device_id'] == target]
        device = r.core.devices.get(target)
        if len(rows) != 1 or rows[0]['product_id'] != product or not device or device.product_id != product:
            raise ValueError('Dimmer inventory identity changed')
        prior = _history_snapshot(r.store, target, exclude=identifier)
        if prior != detail['prior'] or _binding_snapshot(r.store) != detail['bindings']:
            raise ValueError('Dimmer history or retained keypad references changed')
        groups = r.store.inventory()['groups']
        if detail['baseline']['target'] == UNASSIGNED_TARGET:
            if detail['source_group'] is not None:
                raise ValueError('Reviewed source changed')
        elif self._source_group(detail['baseline']['target'], 'cloud_source' in identity) != detail['source_group']:
            raise ValueError('Reviewed source changed')
        for name in ('source_group', 'reservation'):
            group = detail[name]
            if group is None and name == 'source_group':
                continue
            if is_light_destination(group):
                if (detail['product_id'] != 91 or light_destination(group['group_id'], r.store.inventory()['devices'],
                        r.core.devices, r.store.get('retired_addresses', [])) != group):
                    raise ValueError('Reviewed dimmer destination changed')
                continue
            if [g for g in groups if g['group_id'] == group['group_id']] != [group]:
                raise ValueError('Reviewed dimmer destination changed')
            if group['protected'] and not _private_safe(group, target, r.store.journals(), groups,
                    r.store.get('target_sources', {}), stored_tables(r.store)):
                raise ValueError('Private target ownership changed')
        owned = self._owned(target, product, identity)
        if detail['source_group'] and detail['source_group']['protected'] and detail['source_group']['group_id'] not in owned:
            raise ValueError('Protected source is no longer owned')
        if detail['mode'] == 'ha':
            if not detail['new_reservation'] and detail['reservation']['group_id'] not in owned:
                raise ValueError('Reused HA target is no longer owned')
        elif self._members(detail['reservation']) != detail['destination_members']:
            raise ValueError('Native destination membership changed')
        return current

    @staticmethod
    def _timeout(timeout):
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or not 0 < timeout <= 120:
            raise ValueError('Expected timeout in (0, 120] seconds')

    async def _observe(self, target, product, group, floor, generation, deadline, *, command=None, admission=None,
                       token=None):
        r = self.runtime
        future = asyncio.get_running_loop().create_future()
        since = r.clock()
        admitted_at = since if command is None else None
        contradicted = False
        def observer(packet, when):
            nonlocal contradicted
            if (admitted_at is None or generation != r.generation or packet.crypto_source != target
                    or not admitted_at <= when <= r.clock() or r.clock() >= deadline
                    or not _forward(packet.sequence, floor)):
                return
            if token is not None and packet.opcode == 0x73 and packet.payload == setter_ack(token):
                # The dimmer took this exact request, as the HALO app accepts (dev104).
                if not future.done():
                    future.set_result({'acknowledged': True, 'sequence': packet.sequence,
                        'payload': packet.payload.hex(), 'received_ms': when, 'destination': packet.mcp_address})
                return
            event = decode_controller(packet, product)
            if not event or 'brightness' not in event:
                return
            if not matches_native_destination(packet, event, group):
                contradicted = True
                if not future.done():
                    future.set_exception(RuntimeError('Conflicting native destination observed'))
            elif not future.done():
                future.set_result({'sequence': packet.sequence, 'payload': packet.payload.hex(), 'received_ms': when,
                                   'destination': packet.mcp_address})
        def admitted():
            nonlocal admitted_at
            admission()
            admitted_at = r.clock()
        waiter = (lambda packet: False, future, since)
        r.packet_observers.append(observer)
        r.waiters.append(waiter)
        try:
            if command is not None:
                await r.send(command, generation=generation, admission=admitted)
            remaining = (deadline-r.clock())/1000
            if remaining <= 0:
                raise asyncio.TimeoutError('Dimmer observation deadline expired')
            observed = await asyncio.wait_for(future, remaining)
            if generation != r.generation or not r.mesh_ready or not r.transport.ready:
                raise RuntimeError('Dimmer observation crossed a session boundary')
            if r.clock() >= deadline:
                raise asyncio.TimeoutError('Dimmer observation deadline expired')
            if contradicted:
                raise RuntimeError('Conflicting native destination observed')
            return observed
        finally:
            r.waiters.remove(waiter)
            r.packet_observers.remove(observer)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()

    async def configure(self, target, mode, group=None, *, expected_baseline, expected_revision, timeout=120):
        self._timeout(timeout)
        r = self.runtime
        try:
            plan, revision = self._plan(target, mode, group)
            if (not isinstance(expected_revision, str) or expected_revision != revision
                    or not isinstance(expected_baseline, dict) or expected_baseline != plan['baseline']):
                raise ValueError('Dimmer review changed or expired; review again')
        except (ValueError, RuntimeError) as error:
            code = ('mesh_offline' if not r.mesh_ready or not r.transport.ready else
                    'mesh_busy' if r.operation.locked() else
                    'pending_operation' if r.store.journals(pending=True) else 'inventory_changed')
            raise OperationNotStarted(code) from error
        async with r.operation:
            with r.store.transaction():
                token = r.store.get('dimmer_token', 0)+1
                if type(token) is not int or token > 255:
                    raise ValueError('Dimmer token capacity exhausted')
                r.store.set('dimmer_token', token)
            detail = copy.deepcopy(plan)
            detail.update(control_schema=SCHEMA, token=token,
                          assignment_read_back=False, assignment_attempted=False)
            if setter_flag(plan['reservation']) != 1:
                detail['setter_flag'] = setter_flag(plan['reservation'])
            data = copy.deepcopy(r.store.inventory())
            if plan['new_reservation']:
                data['groups'].append(copy.deepcopy(plan['reservation']))
            identifier = r.store.begin('dimmer_edit', target, detail, inventory=data,
                                       reserved_targets=[plan['reservation']['group_id']])
            generation, deadline = r.generation, r.clock()+timeout*1000
            dispatched = False
            try:
                r.emit(r.discovery())
                wake_at, floor = None, plan['before']['sequence']
                if plan['product_id'] == 81:
                    baseline = (plan['before'], plan['baseline']['observed_ms'])
                    window = UNASSIGNED_REVIEW_MS if (plan.get('recorded_baseline') or
                        plan['baseline']['target'] == UNASSIGNED_TARGET) else 15000
                    remaining = (window - (r.clock() - baseline[1])) / 1000
                    self.progress[target] = 'waiting_for_wake'
                    wake_at = await self.editor.wait_wake(target, baseline, generation, min(timeout, remaining))
                    floor = self.editor.wake_sequences[target][1]
                    detail['wake'] = {'sequence': floor, 'received_ms': wake_at}
                    self.editor.save(identifier, detail, 'prepared')

                def validate():
                    if (generation != r.generation or not r.mesh_ready or not r.transport.ready
                            or r.clock() >= deadline):
                        raise RuntimeError('Dimmer configuration session changed or expired')
                    self._authority(identifier, detail)
                    flag = 'anyplace_editor' if plan['product_id'] == 81 else 'dimmer_editor'
                    if r.capabilities.get(flag) is not True or r.capabilities.get('inventory_complete') is not True:
                        raise ValueError('Dimmer configuration capability changed')
                    if 'cloud_source' in detail and not (r.mqtt_enabled and r.mqtt_ready):
                        raise ValueError('MQTT disconnected before assignment')
                    latest = r.native_observations.get(target)
                    if plan['baseline']['target'] == UNASSIGNED_TARGET:
                        # Still no destination: nothing heard from it, inside the review window.
                        if (latest is not None or r.native_sequences.get(target) is not None
                                or not 0 <= r.clock()-plan['baseline']['observed_ms'] <= UNASSIGNED_REVIEW_MS):
                            raise ValueError('Reviewed native target changed or expired')
                    elif plan.get('recorded_baseline'):
                        # The bridge's own record, unchanged: nothing heard sending elsewhere since review.
                        known = self._recorded_baseline(target, plan['product_id'], self._identity(target, plan['product_id']),
                                                        latest, exclude=identifier)
                        if (known is None or known[1] != plan['baseline']['observed_ms']
                                or known[0] != plan['before']
                                or not 0 <= r.clock()-plan['baseline']['observed_ms'] <= UNASSIGNED_REVIEW_MS):
                            raise ValueError('Reviewed native target changed or expired')
                    elif (not latest or ('cloud_source' in detail and latest[0]['sequence'] != r.native_sequences.get(target))
                            or latest[0]['target'] != plan['baseline']['target']
                            or latest[0].get('target_generation') != plan['baseline']['target_generation']
                            or not 0 <= r.clock()-plan['baseline']['observed_ms'] <= 15000):
                        raise ValueError('Reviewed native target changed or expired')
                    if plan['product_id'] == 81 and (not 0 <= r.clock()-wake_at <= 250
                            or _forward(r.native_sequences.get(target), floor)):
                        raise ValueError('Wake dispatch window changed or expired')

                validate()
                detail['assignment_attempted'] = True
                self.editor.save(identifier, detail, 'attempted')
                def admit():
                    nonlocal dispatched
                    validate()
                    dispatched = True
                    if plan['product_id'] == 81:
                        self.progress[target] = 'observing'
                command = (target.to_bytes(2, 'little') + b'\x73\0\x1b\0\0' + bytes([token])
                           + plan['reservation']['group_id'].to_bytes(2, 'big')
                           + bytes([setter_flag(plan['reservation'])]) + b'\0\0')
                observed = await self._observe(target, plan['product_id'], plan['reservation']['group_id'],
                    floor, generation, deadline, command=command, admission=admit,
                    token=token if plan['product_id'] == 91 else None)
                self._authority(identifier, detail)
                acknowledged = observed.pop('acknowledged', False) is True
                detail['acknowledged' if acknowledged else 'observed'] = observed
                self.editor.save(identifier, detail, 'uncertain')
                # The dimmer acknowledged this exact request, or the owner's tap went to the new
                # destination: either is the confirmation.
                finished = self._complete(identifier, detail)
                return {'transaction': identifier, 'mode': mode, 'group': plan['reservation']['group_id'],
                        'desired_behavior_observed': not acknowledged, 'acknowledged': acknowledged,
                        'acceptance_required': False,
                        'accepted_observed_behavior': not acknowledged, 'assignment_read_back': False, **finished}
            except BaseException as error:
                operation_result = {'transaction': identifier, 'mode': mode,
                                    'group': plan['reservation']['group_id']}
                error.operation_result = operation_result
                try:
                    try:
                        if not dispatched:
                            detail['dispatch_not_started'] = True
                        self.editor.save(identifier, detail, 'uncertain' if dispatched else 'cancelled')
                    finally:
                        if dispatched:
                            try:
                                await r.transport.disconnect()
                            finally:
                                r.mesh_ready = False
                                r.session()
                except BaseException as cleanup_error:
                    cleanup_error.operation_result = operation_result
                    raise
                if not dispatched and isinstance(error, Exception):
                    code = 'anyplace_wake_timeout' if isinstance(error, asyncio.TimeoutError) and wake_at is None and plan['product_id'] == 81 else 'inventory_changed'
                    raise OperationNotStarted(code) from error
                raise

    async def reconcile(self, identifier, *, timeout=120):
        self._timeout(timeout)
        r = self.runtime
        j = self.editor.receipt(identifier)
        detail = copy.deepcopy(j['detail'])
        if (j['kind'] != 'dimmer_edit' or j['status'] != 'uncertain'
                or detail.get('control_schema') != SCHEMA or detail.get('assignment_attempted') is not True
                or detail.get('dispatch_not_started')):
            raise ValueError('Expected attempted managed dimmer configuration')
        if r.operation.locked() or not r.mesh_ready or not r.transport.ready:
            raise RuntimeError('Mesh busy or offline')
        self._authority(identifier, detail, statuses=('uncertain',))
        self.editor.observed.pop(identifier, None)
        async with r.operation:
            target, generation, deadline = j['target'], r.generation, r.clock()+timeout*1000
            floor = detail.get('observed', detail.get('wake', detail['before']))['sequence']
            latest = r.native_sequences.get(target)
            if _forward(latest, floor):
                floor = latest
            if detail['product_id'] == 81:
                baseline = ({'sequence': floor}, r.clock())
                self.progress[target] = 'waiting_for_wake'
                await self.editor.wait_wake(target, baseline, generation, min(timeout, 60))
                self.progress[target] = 'observing'
                floor = self.editor.wake_sequences[target][1]
            observed = await self._observe(target, detail['product_id'], detail['reservation']['group_id'],
                                           floor, generation, deadline)
            self._authority(identifier, detail, statuses=('uncertain',))
            detail['observed'] = observed
            self.editor.save(identifier, detail, 'uncertain')
            finished = self._complete(identifier, detail)
            return {'transaction': identifier, 'mode': detail['mode'], 'group': detail['reservation']['group_id'],
                    'desired_behavior_observed': True, 'acceptance_required': False,
                    'accepted_observed_behavior': True, 'assignment_read_back': False, 'write_retried': False,
                    **finished}

    def accept(self, identifier):
        r = self.runtime
        journal = self.editor.receipt(identifier)
        detail = journal['detail']
        if (journal['kind'] == 'dimmer_edit' and journal['status'] == 'verified'
                and detail.get('control_schema') == SCHEMA and detail.get('observed')
                and _observed(detail, journal['target'], detail['product_id'], detail['reservation']['group_id'])):
            # Already finished when the bridge saw the test tap; accepting again changes nothing.
            return {'transaction': identifier, 'accepted_observed_behavior': True, 'already_accepted': True,
                    'mode': detail['mode'], 'group': detail['reservation']['group_id'], 'assignment_read_back': False}
        if (r.operation.locked() or not r.mesh_ready or not r.transport.ready
                or identifier not in self.editor.observed
                or not 0 <= r.clock()-self.editor.observed[identifier] <= 15000):
            raise ValueError('Fresh current-process behavior observation required')
        self._authority(identifier, detail, statuses=('uncertain',))
        target, group = journal['target'], detail['reservation']['group_id']
        latest = r.native_observations.get(target)
        evidence = detail.get('observed', {})
        if (not latest or not 0 <= r.clock()-latest[1] <= 15000
                or latest[0]['target'] != group or latest[0]['sequence'] != evidence.get('sequence')
                or latest[0]['payload'] != evidence.get('payload')
                or r.native_sequences.get(target) != evidence.get('sequence')
                or detail.get('dispatch_not_started')):
            raise ValueError('Latest native behavior no longer matches the retained observation')
        result = {'transaction': identifier, 'accepted_observed_behavior': True,
                  'mode': detail['mode'], 'group': group, 'assignment_read_back': False}
        result.update(self._complete(identifier, detail))
        return result

    def _complete(self, identifier, detail):
        """Record the observed destination as the dimmer's control setting.

        Called when the bridge has just observed the owner's own tap command the new
        destination (configure or check), or by the explicit accept kept for older receipts.
        """
        r = self.runtime
        journal = self.editor.receipt(identifier)
        target = journal['target']
        if (not _managed_sequence_valid(detail) or not confirmed_dimmer_assignment(
                detail, target, detail['product_id'], detail['reservation']['group_id'])):
            raise ValueError('Dimmer confirmation does not match the reviewed destination')
        with r.store.transaction():
            inventory = copy.deepcopy(r.store.inventory())
            if detail['mode'] == 'ha':
                for device in inventory['devices']:
                    if device['device_id'] == target:
                        device['exposed'] = True
            r.store.set('inventory', inventory)
            r.store.set('local_modes', [i for i in r.store.get('local_modes', []) if i != target])
            self.editor.save(identifier, detail, 'verified')
        self.editor.observed.pop(identifier, None)
        try:
            reload_inventory(r)
        except Exception:
            publication_failed(r)
            return {'publication_refresh_pending': True}
        return {}
