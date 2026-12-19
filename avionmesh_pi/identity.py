"""ESP device_identity.h evidence mapping; a catalog hint is not verified identity."""
from .protocol import ping_command, ping_match


def advertised_identity(identity):
    raw = bytes.fromhex(identity)
    if len(raw) != 16:
        raise ValueError('Expected full UUID')
    vendor, product = raw[6], int.from_bytes(raw[8:10],'big')
    model = {4:93,5:90,6:97,7:91,8:94,10:134,13:137,18:162,19:167}.get(product) if vendor==20 else None
    if (vendor, product) == (26, 4):
        model = 127
    return {'vendor':vendor,'product':product,'candidate_model':model,
            'source':'advertised_uuid','model_verified':False}


def paired_identity(payload, halo_context=False):
    if len(payload) not in (7,10) or payload[:2] != b'\x06\xff':
        raise ValueError('Invalid paired identity reply')
    result = {'source':'paired_ping','model_verified':False,'candidate_model':None}
    if len(payload)==7:
        result['signature'] = payload[3:].hex()
        if halo_context and payload[3:6]==b'\x01\x0a\x07' and payload[6] in (0,3):
            result['candidate_model'] = 91
    else:
        if payload[2:4]==b'\0\0' and payload[5:]==b'\x01\0\0\0\0':
            raise ValueError('Ping request echo is not identity')
        result.update(vendor=int.from_bytes(payload[7:9],'big'),product=payload[9],firmware=list(payload[3:6]))
        if (result['vendor'],result['product'])==(26,4):
            result['candidate_model'] = 127
    return result


def ping_token(store):
    with store.transaction():
        token = store.get('identity_token',1)+1  # Legacy claims used token1.
        if token>255:
            raise RuntimeError('Identity token space exhausted; no wrap')
        store.set('identity_token',token)
    return token


async def examine(runtime, target):
    r = runtime
    if type(target) is not int or target not in r.core.devices:
        raise ValueError('Unknown device')
    if r.operation.locked() or not r.mesh_ready or r.store.journals(pending=True):
        raise RuntimeError('Mesh busy or reconciliation pending')
    async with r.operation:
        token = ping_token(r.store)
        packet = await r.exchange(ping_command(target,token),lambda p:ping_match(p,target,token),timeout=5)
        # Context comes from a retained claim UUID, not the selected product label.
        claims = [j for j in r.store.journals() if j['kind']=='claim' and j['target']==target and j['status']=='verified']
        halo = any(advertised_identity(j['detail']['uuid'])['vendor']==20 for j in claims)
        result = paired_identity(packet.payload,halo)
        result.update(device_id=target,sequence=packet.sequence)
        r.store.set('identity/'+str(target),result)
        return result


def wired_reset_profile(identity, selected_product):
    """Narrow retained UUID catalog consistency, not manufacturer verification."""
    try:
        hint = advertised_identity(identity)
    except (TypeError, ValueError):
        return False
    return type(selected_product) is int and (
        selected_product == 127 and (hint['vendor'], hint['product']) == (26, 4)
        or selected_product == 91 and (hint['vendor'], hint['product']) == (20, 7))


def bootstrap_reset_profile(detail):
    """Retained first-RL4 bootstrap identity only; not a generic light reset policy."""
    if ((detail.get('direct_bootstrap') is not True and detail.get('fresh_mesh_first_claim') is not True) or type(detail.get('product_id')) is not int
            or detail['product_id'] != 93 or not isinstance(detail.get('bootstrap_address'), str)):
        return False
    try:
        identity = bytes.fromhex(detail['uuid'])
        address = bytes.fromhex(detail['bootstrap_address'].replace(':', ''))
        return (len(identity) == 16 and len(address) == 6 and identity[:6] == address[::-1]
                and advertised_identity(detail['uuid']).get('candidate_model') == 93)
    except (ValueError, TypeError, KeyError):
        return False


def pre_key_claim_profile(journal):
    """Only the initial first-RL4 request could have been submitted; no key transfer."""
    d = journal.get('detail', {})
    return (journal.get('kind') == 'claim' and journal.get('status') == 'uncertain'
            and bootstrap_reset_profile(d)
            and d.get('inventory_complete') is True
            and d.get('association_complete') is False
            and d.get('association_phase') == 'association'
            and type(d.get('submissions_attempted')) is int and d['submissions_attempted'] == 1
            and type(d.get('submissions_accepted')) is int and d['submissions_accepted'] == 1)


def _light_claim_receipt(journal, allowed, product=93, advertised=None, identity_ok=None):
    """Shared integrity checks for a retained supported light claim; ``allowed`` maps phase -> counts.

    Dispatch durably records state/count before each send, so a phase/count pair
    names exactly which association requests could have been submitted. Missing or
    legacy counters and partial transport acceptance are rejected.
    """
    if not isinstance(journal, dict) or not isinstance(journal.get('detail'), dict):
        return False
    d = journal['detail']
    target = journal.get('target')
    identity = d.get('uuid')
    attempted = d.get('submissions_attempted')
    if (journal.get('kind') != 'claim' or journal.get('status') != 'uncertain'
            or type(target) is not int or not 32896 <= target <= 65407 or target == 32898
            or type(d.get('product_id')) is not int or d['product_id'] != product
            or d.get('inventory_complete') is not True or d.get('association_complete') is not False
            or d.get('setup_requested') is not False
            or not isinstance(d.get('association_phase'), str) or d['association_phase'] not in allowed
            or type(attempted) is not int or attempted not in allowed[d['association_phase']]
            or type(d.get('submissions_accepted')) is not int
            or d['submissions_accepted'] != attempted
            or not isinstance(d.get('name'), str) or not 1 <= len(d['name']) <= 128
            or not isinstance(identity, str) or len(identity) != 32):
        return False
    try:
        from .association import uuid_hash
        raw = bytes.fromhex(identity)
        return (len(raw) == 16 and any(raw) and raw.hex() == identity
                and (identity_ok(identity, product) if identity_ok is not None
                     else advertised_identity(identity).get('candidate_model') == product if advertised is None
                     else (advertised_identity(identity)['vendor'], advertised_identity(identity)['product']) == advertised)
                and type(d.get('uuid_hash')) is int and d['uuid_hash'] == uuid_hash(raw))
    except ValueError:
        return False


def rl4_public_key_claim_profile(journal):
    """A coherent RL4 receipt whose only possible writes precede address/key transfer.

    The association request is submission 1; public-key chunks are 2..7. This
    intentionally excludes every later phase. It is not physical identity, reset
    or successful-pairing evidence.
    """
    return _light_claim_receipt(journal, {'public_key': range(2, 8)})


def rl4_pre_network_key_claim_profile(journal):
    """A coherent RL4 receipt that went past the public key but never sent the network key.

    Submission 8 is the confirmation, 9 the random value and 10 the encrypted
    DeviceID (the proposed address). The network key is only ever submissions 11
    and 12, so a light in this state cannot hold this mesh's key. It may hold the
    proposed address, which recovery therefore retires permanently. Every other
    phase or count, including any network-key submission, is excluded.
    """
    return _light_claim_receipt(journal, {'confirm': (8,), 'random': (9,), 'device_id': (10,)})


def a19_public_key_claim_profile(journal):
    """A19 only: public-key submissions 2..7, never address or network-key TX.

    This is a dispatch receipt profile, not physical reset proof. Recovery also
    requires isolated ownership, verified prior retirement and a fresh exact UUID.
    """
    return _light_claim_receipt(journal, {'public_key': range(2, 8)}, product=134)


# Anyplace dimmers advertise vendor 26, product 2 (both owner-installation claims of #32915
# and #32932, 2026-11-29). The catalog maps no model to that pair, so the profile below
# requires the exact pair and the claim's own product 81 instead of a catalog hint.
ANYPLACE_ADVERTISED = (26, 2)


def anyplace_public_key_claim_profile(journal):
    """Anyplace (81) only: public-key submissions 2..7, never address or network-key TX.

    Association numbering is the bridge's own and is the same for every model: the
    request is submission 1, public-key chunks 2..7, the address 10 and the network key
    11 and 12. Like the light profiles, this is a dispatch receipt profile, not physical
    reset proof; recovery also requires isolated ownership, a verified exact-UUID removal
    of any earlier pairing and a fresh exact unpaired UUID.
    """
    return _light_claim_receipt(journal, {'public_key': range(2, 8)}, product=81,
                                advertised=ANYPLACE_ADVERTISED)


def anyplace_pre_network_key_claim_profile(journal):
    """Anyplace (81) only: stopped at confirm (8), random (9) or DeviceID (10), never the network key.

    Same receipt rules as the RL4 pre-network-key profile, with the exact Anyplace advertised
    pair. The dimmer may hold the proposed address, so recovery retires it permanently; without
    submissions 11 and 12 it cannot hold this mesh's key.
    """
    return _light_claim_receipt(journal, {'confirm': (8,), 'random': (9,), 'device_id': (10,)}, product=81,
                                advertised=ANYPLACE_ADVERTISED)


def a19_pre_address_claim_profile(journal):
    """Recognize a first-request timeout or an existing public-key-only receipt."""
    if a19_public_key_claim_profile(journal):
        return True
    return _light_claim_receipt(journal, {'association': (1,)}, product=134) and _first_request_timeout(journal)


def _first_request_timeout(journal):
    """Only the association request went out, and the device's reply timed out in the same session."""
    detail = journal['detail']
    timing = detail.get('association_timing')
    observed = detail.get('failure_observation')
    if not isinstance(timing, dict) or not isinstance(observed, dict):
        return False
    steps = timing.get('steps')
    if not isinstance(steps, list) or len(steps) != 1 or not isinstance(steps[0], dict):
        return False
    step = steps[0]
    return (detail.get('failure_code') == 'association_response_timeout'
            and step.get('state') == observed.get('state') == 'association'
            and type(step.get('chunk')) is int and step['chunk'] == 0
            and type(observed.get('expected_chunk')) is int and observed['expected_chunk'] == 0
            and type(step.get('write_finished_ms')) is int and step['write_finished_ms'] >= 0
            and observed.get('same_session') is True and observed.get('transport_ready') is True
            and observed.get('queue_overflow') is False)


# Every model the bridge pairs. Battery models are found only while awake.
# These HALO loads support ordinary pairing on an existing mesh only. Never
# offer them as manual identification guesses for an unknown advertisement.
CATALOG_LOADS = (90, 94, 97, 167)
PAIRABLE_MODELS = (93, 134, 127, 126, 91, 81) + CATALOG_LOADS
BATTERY_MODELS = (81, 126)
_NO_KEY_PHASES = {'public_key': range(2, 8), 'confirm': (8,), 'random': (9,), 'device_id': (10,)}


def claim_identity_consistent(identity, product):
    """The retained UUID does not contradict the claimed model.

    Where the advertisement maps to a model it must be this one. Anyplace (81) needs its
    exact advertised pair. A model with no known advertised mapping (126) needs an
    advertisement that maps to nothing else. A catalog hint is never verified identity.
    """
    try:
        hint = advertised_identity(identity)
    except (TypeError, ValueError):
        return False
    if type(product) is not int or product not in PAIRABLE_MODELS:
        return False
    if product == 81:
        return (hint['vendor'], hint['product']) == ANYPLACE_ADVERTISED
    if product == 126:
        return hint['candidate_model'] is None and (hint['vendor'], hint['product']) != ANYPLACE_ADVERTISED
    return hint['candidate_model'] == product


def completed_catalog_claim(detail):
    """Match a local load to its complete association before relying on its identity."""
    from .association import uuid_hash
    identity, product = detail.get('uuid'), detail.get('product_id')
    return (product in CATALOG_LOADS and isinstance(identity, str) and len(identity) == 32
            and claim_identity_consistent(identity, product)
            and type(detail.get('uuid_hash')) is int and detail['uuid_hash'] == uuid_hash(bytes.fromhex(identity))
            and detail.get('association_complete') is True and detail.get('inventory_complete') is True
            and detail.get('setup_requested') is False
            and type(detail.get('submissions_attempted')) is int and detail['submissions_attempted'] == 12
            and type(detail.get('submissions_accepted')) is int and detail['submissions_accepted'] == 12)


def no_key_claim_profile(journal):
    """Any pairable model stopped before the network key could have been sent.

    Accepted: submissions 2..10 (public key, confirmation, random value, DeviceID) with every
    submission accepted, or submission 1 alone when the device's first reply timed out in the
    same session. The network key is only ever submissions 11 and 12, so the device cannot
    hold this mesh's key. From confirmation on it may hold the proposed address, which
    recovery retires permanently. This is the same rule the RL4, A19 and Anyplace profiles
    apply, for every model; it is a dispatch receipt profile, not reset proof.
    """
    detail = journal.get('detail') if isinstance(journal, dict) else None
    product = detail.get('product_id') if isinstance(detail, dict) else None
    if type(product) is not int or product not in PAIRABLE_MODELS:
        return False
    if _light_claim_receipt(journal, _NO_KEY_PHASES, product=product, identity_ok=claim_identity_consistent):
        return True
    return (_light_claim_receipt(journal, {'association': (1,)}, product=product, identity_ok=claim_identity_consistent)
            and _first_request_timeout(journal))


def owner_reset_claim_profile(journal):
    """Any other uncertain pairing of a pairable model, once the owner has reset the device.

    Used where the network key may have been sent (submissions 11 or 12, a completed exchange
    whose proof is missing) or the receipt cannot prove what was sent (a partly accepted
    send). Only the owner's physical reset plus a fresh sighting of this exact UUID unpaired
    can clear it; the address is retired for good and pairing is never retried.
    """
    if not isinstance(journal, dict) or not isinstance(journal.get('detail'), dict):
        return False
    d, target = journal['detail'], journal.get('target')
    identity = d.get('uuid')
    if (journal.get('kind') != 'claim' or journal.get('status') != 'uncertain'
            or type(target) is not int or not 32896 <= target <= 65407 or target == 32898
            or d.get('inventory_complete') is not True
            or not isinstance(identity, str) or len(identity) != 32
            or not claim_identity_consistent(identity, d.get('product_id'))):
        return False
    try:
        from .association import uuid_hash
        raw = bytes.fromhex(identity)
    except ValueError:
        return False
    return (len(raw) == 16 and any(raw) and raw.hex() == identity
            and type(d.get('uuid_hash')) is int and d['uuid_hash'] == uuid_hash(raw))
