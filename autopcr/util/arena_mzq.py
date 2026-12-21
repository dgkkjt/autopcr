"""A single request's simulation environment and validated results."""
import asyncio
import hashlib
import json
import sqlite3
import time
import uuid
from contextlib import AsyncExitStack

from .arena_mzq_service import BATTLE_TTL, TEMPLATE_TTL, VALIDATION_VERSION, RecommendationError
from .arena_training import TrainingError, actual_player, digest, training_profile


class Simulation:
    def __init__(self, service, state, snapshot, database, available, targets, warnings):
        self.service = service
        self.state = state
        self.snapshot = snapshot
        self.units = snapshot.units if snapshot else {}
        self.database = database
        self.profile = training_profile(database)
        self.available = available.intersection(self.units) if snapshot else available
        self.targets = targets
        self.warnings = warnings
        self.records = {d: {} for d in targets}
        self.cached = {d: set() for d in targets}
        self.model = None
        self.contexts = {}
        self.metadata = {}
        self.templates = {}
        self._training = {}
        self.missing_templates = {}

    async def prepare(self, session, on_cold):
        if not self.snapshot:
            raise TrainingError('账号练度不完整')
        from ..jjc_server.simulation_config import build_battle_request

        service = self.service
        self.endpoint = str(service.endpoint_provider())
        if not self.endpoint:
            raise RecommendationError("模拟连接：未配置模拟器地址")
        self.identity = service.identity_provider(self.endpoint)
        try:
            self.model = await service._cpu_work(self.state, service._bundle)
        except Exception:
            self.warnings.add('模型不可用，继续使用作业和历史候选')
        params = service._battle_request([], [], self.snapshot, {})
        # Account progression affects battle results, not maximum unit templates.
        template_params = build_battle_request([], [], 1)
        self.environment = digest([self.endpoint, self.identity, self.profile, self.model, template_params])
        if service._last_environment != self.environment:
            service._unknown_contexts.clear()
            service._last_environment = self.environment
        self.generation = service._unknown_contexts.setdefault(self.environment, uuid.uuid4().hex)
        self.template_key = digest([self.environment, self.generation])
        enemies = set().union(*self.targets)
        required = enemies.union(self.available)
        now = time.monotonic()
        ready = {uid for (key, uid), (stamp, _) in service._templates.items()
                 if key == self.template_key and now - stamp < TEMPLATE_TTL}
        # A newly owned unit should not force HTTP or model work on an otherwise warm hit.
        # Fetch any missing templates later if they are actually selected for simulation.
        if enemies <= ready and len(self.available.intersection(ready)) >= 5:
            required.intersection_update(ready)
        else:
            on_cold()
        await self._ensure_templates(session, required, self.targets[0])
        common = dict(region=2, model=self.model, endpoint_digest=digest(self.endpoint),
                      parameters=params, validation=VALIDATION_VERSION, profile=self.profile,
                      engine_data=self.identity,
                      process=None if self.identity else service._process_id,
                      session=None if self.identity else self.generation)
        self.check_current()
        for target in self.targets:
            self.metadata[target] = dict(common, defense=digest([self.templates[uid] for uid in target]))
            raw = json.dumps(self.metadata[target], sort_keys=True).encode()
            self.contexts[target] = hashlib.sha256(raw).hexdigest()
            await self.read(target)

    async def complete_cache(self, session):
        """Recheck only the affected defenses after one combined template request."""
        required = set().union(*self.missing_templates.values(), *self.targets)
        await self._ensure_templates(session, required, self.targets[0])
        self.check_current()
        pending, self.missing_templates = self.missing_templates, {}
        for target in pending:
            await self.read(target)

    def _check_template(self, t):
        uid = t['unitId']
        if uid in self.templates and self.templates[uid] != t:
            self.invalidate()
            raise TrainingError('模拟期间满练模板已变化，请重新查询')
        db = self.database
        slots = db.equip_max_rank_equip_slot
        if (t['level'] < db.team_max_level or t['rank'] < db.equip_max_rank
                or (t['rank'] == db.equip_max_rank and
                    any(enabled and level < 0 for enabled, level in zip(slots, t['equipLevel'])))
                or 0 < t['uniqueEqLv'] < db.unique_equipment_max_level.get(1, 0)
                or 0 < t['uniqueEq2Lv'] < db.unique_equipment_max_level.get(2, 0)):
            raise TrainingError('模拟器满练模板落后于本地练度上限，不能沿用旧战绩')

    async def _ensure_templates(self, session, required, target):
        if required.issubset(self.templates):
            return
        fresh = await self.service._warm_templates(session, self.endpoint, self.state,
                                                   self.template_key, required, target, self._check_template)
        # A concurrent request may have refreshed a previously used template.
        for uid in self.templates.keys() & fresh.keys():
            if self.templates[uid] != fresh[uid]:
                self.invalidate()
                raise TrainingError('模拟期间满练模板已变化，请重新查询')
        self.templates.update(fresh)

    def training_key(self, attack):
        # Hash exactly what _battle_request sends after applying account overrides.
        # Global progression is already in the shared battle parameters.
        if attack not in self._training:
            self._training[attack] = digest([
                actual_player(self.snapshot, uid, self.templates[uid], self.units) for uid in attack
            ])
        return self._training[attack]

    def check_current(self):
        if (self.profile != training_profile(self.database)
                or self.service._unknown_contexts.get(self.environment) != self.generation
                or self.endpoint != str(self.service.endpoint_provider())
                or self.identity != self.service.identity_provider(self.endpoint)):
            raise TrainingError('模拟期间版本或环境已变化，请重新查询')

    def invalidate(self):
        contexts = self.service._unknown_contexts
        if contexts.get(self.environment) == self.generation:
            contexts.pop(self.environment)

    async def read(self, target, teams=None):
        try:
            rows, missing = await self.service._db_work(
                self.state, self.service._read, self.contexts[target], target, self.available,
                frozenset(self.templates), BATTLE_TTL, self.training_key, teams)
            if missing:
                self.missing_templates[target] = missing
        except (OSError, sqlite3.Error):
            self.warnings.add('本地模拟缓存读取失败，尝试重新模拟')
            return
        for row in rows:
            if row.attack not in self.records[target]:
                self.cached[target].add(row.attack)
                self.records[target][row.attack] = row

    async def propose(self, target):
        svc = self.service
        try:
            history = await svc._db_work(self.state, svc._history, target, self.available)
        except Exception:
            self.warnings.add('历史候选读取失败')
            history = [], []
        try:
            prior = await svc._db_work(self.state, svc._simulation_candidates, target, self.available,
                                       frozenset(self.records[target]))
        except Exception:
            self.warnings.add('历史模拟候选读取失败')
            prior = []
        candidates = history[0]
        if self.model:
            try:
                candidates = await svc._cpu_work(self.state, svc._candidates, self.state, self.model,
                                                 target, self.available, history)
            except Exception:
                self.warnings.add("模型推理失败，继续使用作业和历史候选")
        return list(dict.fromkeys(tuple(sorted(team)) for team in [*prior, *candidates]))[:64]

    async def batch(self, session, target, teams):
        svc = self.service
        context = self.contexts[target]
        await self._ensure_templates(session, set(target).union(*teams), target)
        # Lock overlapping matchups in a stable order. Different builds can run concurrently.
        async with AsyncExitStack() as locks:
            for team in sorted(set(teams)):
                key = context, target, team, self.training_key(team)
                await locks.enter_async_context(svc._build_locks.setdefault(key, asyncio.Lock()))
            self.state.check()
            self.check_current()
            await self.read(target, teams)
            candidates = [t for t in teams if t not in self.records[target]]
            if not candidates:
                return
            records, errors = await svc._simulate(session, self.endpoint, self.state, candidates,
                                                  target, self.snapshot, self.templates)
            self.check_current()
            if records:
                try:
                    await svc._db_work(self.state, svc._write, self.state, context, self.metadata[target],
                                       records, self.training_key)
                except (OSError, sqlite3.Error):
                    self.warnings.add('模拟战绩缓存写入失败，本次仍可用')
                finally:
                    # Publishing earlier lets another PJJC slot trigger early exit and
                    # cancel this write. A deadline still retains verified results.
                    self.records[target].update((r.attack, r) for r in records)
            if errors:
                raise RecommendationError('；'.join(dict.fromkeys(errors))[:180])

    def recent(self, target):
        now = time.time()
        return {team: r for team, r in self.records[target].items()
                if 0 <= now - r.completed_at <= BATTLE_TTL}
