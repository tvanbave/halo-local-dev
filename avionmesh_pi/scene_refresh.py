"""Background readback for saved presets. Never programs or recalls a scene."""
from dataclasses import dataclass
from typing import Optional

from .bridge import CONTROLLERS, LIGHTS
from .runtime import _BackgroundReadInterrupted
from .scene_engine import SceneLightSilent, ScenePresetMismatch


@dataclass
class _Survey:
    row: dict
    targets: list
    expected: dict
    identity: str
    stamp: str
    mutation_epoch: int
    proof_revision: int
    expires: int
    checked: int = 0


@dataclass
class _Retry:
    attempts: int
    due: Optional[int]
    reason: str
    target: Optional[int]


class SceneRefresh:
    """One light per idle observation tick, under the existing foreground gate.

    New inventory or a restore can invalidate a persistent activation proof.
    Keep activation offline until two reads agree on *every* bank, including
    empty banks on nonmembers, in a single mesh session.
    """
    delays = (60_000, 300_000)

    def __init__(self, runtime):
        self.r = runtime
        self.generation = None
        self.active = None
        self.retry = {}
        self.next_check = 0
        self.progress = {}
        self._pause('idle')

    def _pause(self, state, reason=None):
        self.active = None
        self.progress.update(state=state, scene_id=None, attempts=0, checked=0, total=0, reason=reason, target=None)

    def _blocked(self):
        r = self.r
        if (getattr(r, 'preview_only', False) or getattr(r, 'maintenance', False)
                or not r.capabilities.get('native_scenes', True)):
            return 'disabled'
        if r.capabilities.get('inventory_complete') is not True:
            return 'incomplete_inventory'
        if not r.mesh_ready or not r.transport.ready:
            return 'waiting_mesh'
        if r.store.journals(pending=True):
            return 'waiting_operation'
        if (r._foreground_requests or r._group_refresh or r._feedback_checks
                or r.clock() < r._group_refresh_due or r.diagnostics.active()):
            return 'waiting_foreground'
        return None

    def _select(self, engine, now):
        status = engine.status()
        if status['operations']:
            return self._pause('waiting_operation')
        stale = [s for s in status['scenes'] if not s['activation_ready']]
        unchecked = engine._unchecked()
        eligible = [s for s in stale if s['status'] == 'verified' and not unchecked.get(s['id'])]
        self.retry = {s['id']: self.retry[s['id']] for s in eligible if s['id'] in self.retry}
        for s in eligible:
            sid = s['id']
            previous = self.retry.get(sid)
            if previous and (previous.due is None or now < previous.due):
                continue
            context = engine._proof_context()
            if (context['devices'] != context['runtime_devices']
                    or any(model not in CONTROLLERS and model not in LIGHTS
                           for _, model in context['devices'])):
                self.next_check = now + 30_000
                return self._pause('needs_review', 'incomplete_inventory')
            targets = engine._targets()
            self.active = _Survey(s, targets, engine._expected(s, targets), engine._identity(),
                                  engine._stamp(s, context), engine.mutation_epoch,
                                  engine.proof_revision, now + max(120_000, len(targets) * 10_000))
            self.progress.update(state='checking', scene_id=sid, attempts=previous.attempts + 1 if previous else 1,
                                 checked=0, target=None,
                                 total=len(targets), reason=s['verification_reason'])
            return
        self.next_check = now + 30_000
        if self.retry:
            sid, retry = min(self.retry.items(), key=lambda item: item[1].due or float('inf'))
            self._pause('needs_review' if retry.due is None else 'backoff', retry.reason)
            self.progress.update(scene_id=sid, attempts=retry.attempts, target=retry.target)
            if retry.due is not None:
                self.next_check = min(self.next_check, retry.due)
        elif stale:
            reason = 'unchecked_lights' if unchecked.get(stale[0]['id']) else stale[0]['verification_reason']
            self._pause('needs_review', reason)
            self.progress.update(scene_id=stale[0]['id'])
        else:
            self._pause('idle')

    async def tick(self):
        r, engine = self.r, self.r.scene_engine
        if self.generation != r.generation:
            self.generation = r.generation
            self._pause('idle')
            self.retry.clear()
            self.next_check = 0
        now = r.clock()
        if now < self.next_check or r.operation.locked():
            return
        try:
            blocked = self._blocked()
            if blocked == 'waiting_foreground':
                self.progress['state'] = blocked
                return
            if blocked:
                return self._pause(blocked)
            if not self.active:
                self._select(engine, now)
            if not self.active:
                return
            async with r._background_read() as admitted:
                if admitted:
                    await self._advance(engine, self.active)
        except _BackgroundReadInterrupted:
            self.progress['state'] = 'waiting_foreground'
        except SceneLightSilent:
            self._stop('light_silent', retry=True)
        except ScenePresetMismatch:
            self._stop('preset_mismatch')
        except Exception:
            # Never let a bad record or transport error stop light observation.
            if self.active:
                self._stop('verification_interrupted', retry=True)
            else:
                self._pause('needs_review', 'invalid_scene_data')
                self.next_check = now + 60_000

    def _stop(self, reason, *, retry=False):
        attempts = self.progress['attempts']
        due = None
        if retry and attempts <= len(self.delays):
            due = self.r.clock() + self.delays[attempts - 1]
        self.retry[self.progress['scene_id']] = _Retry(attempts, due, reason, self.progress['target'])
        self.progress.update(state='backoff' if due is not None else 'needs_review', reason=reason)
        self.active = None

    async def _advance(self, engine, survey):
        sid = survey.row['id']
        target = survey.targets[survey.checked]

        def guard():
            blocked = self._blocked()
            if blocked == 'waiting_foreground':
                raise _BackgroundReadInterrupted()
            if (blocked or self.generation != self.r.generation or self.r.clock() >= survey.expires
                    or engine.mutation_epoch != survey.mutation_epoch
                    or engine.proof_revision != survey.proof_revision):
                raise RuntimeError('Scene survey interrupted')

        async with engine._admit() as (generation, identity):
            guard()
            if (identity != survey.identity or engine._stamp(engine._require(sid)) != survey.stamp
                    or engine._unchecked().get(sid) or any(e['scene_id'] == sid for e in engine._aside())):
                raise RuntimeError('Scene or inventory changed')
            # Retire a stale proof before checking. A later inventory change
            # back to an older set of lights cannot erase a failed readback.
            if sid in engine.leases:
                engine._revoke(sid)
                survey.proof_revision = engine.proof_revision
                engine._changed()
            self.progress.update(state='checking', target=target)
            values = await engine._read(target, survey.row['reference'], generation, identity,
                                        background_guard=guard)
            guard()
            engine._fence(generation, identity)
            if values != survey.expected[str(target)]:
                raise ScenePresetMismatch('Saved preset differs')
            survey.checked += 1
            self.progress.update(checked=survey.checked)
            if survey.checked == len(survey.targets):
                engine._available()
                row = engine._require(sid)
                if (engine._stamp(row) != survey.stamp or engine._unchecked().get(sid)
                        or any(e['scene_id'] == sid for e in engine._aside())):
                    raise RuntimeError('Scene needs manual review')
                engine._grant(row)
                self.progress.update(state='verified', reason=None, target=None)
                self.active = None
                self.retry.pop(sid, None)
                engine._changed()
