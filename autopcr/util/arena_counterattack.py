"""Joint PCRDFans + local candidate search, scoped to one counterattack request."""
import asyncio
import time
from copy import copy
from itertools import zip_longest
from threading import Event

import aiohttp

from ..model.custom import ArenaQueryType
from ..model.error import AbortError
from .arena import current_query
from .arena_mzq import Simulation
from .arena_mzq_service import (REPEAT_COUNT, RecommendationError, RequestState,
                                configured_seconds, get_service)
from .arena_support import select_teams, valid_slots, valid_team
from .arena_training import TrainingError, build_snapshot

BATCH = 8
FIRST_ROUND = 38


def reason(error):
    return str(error) if isinstance(error, (TrainingError, RecommendationError)) else type(error).__name__


class JointSearch:
    def __init__(self, sim, source, slots, requested, pcr_deadline):
        self.sim = sim
        self.source = source
        self.slots = slots
        self.requested = requested
        self.pcr_deadline = pcr_deadline
        self.targets = sim.targets
        self.warnings = sim.warnings
        self.jobs = {d: {} for d in self.targets}
        self.attempted = {d: set() for d in self.targets}
        self.supplemented = set()
        self.failed = set()
        self.completed = set()
        self.history = []
        self.frequent = []
        self.tasks = []
        self.changed = asyncio.Event()
        self.winning_plans = []

    def start(self, coro):
        task = asyncio.create_task(coro)
        self.tasks.append(task)
        task.add_done_callback(lambda _: self.changed.set())
        return task

    async def collect(self, target):
        try:
            await asyncio.wait_for(self.source.collect(self.sim.available, target, self.jobs[target],
                                   self.warnings, published=self.changed),
                                   self.pcr_deadline - time.monotonic())
        except asyncio.TimeoutError:
            self.warnings.add('PCRDFans 查询超时，保留已取得的作业')
        except Exception as exc:
            self.warnings.add('作业查询失败，继续使用其他候选（' + reason(exc) + '）')

    async def load_history(self):
        try:
            self.history = await self.sim.service._db_work(self.sim.state, self.sim.service._frequent,
                                                           self.sim.available)
        except Exception:
            self.warnings.add('高胜率历史阵容读取失败')

    async def load_frequent(self):
        try:
            budget = min(4, self.sim.state.deadline - time.monotonic())
            self.frequent = await asyncio.wait_for(self.source.frequent(), budget)
        except Exception:
            self.warnings.add('PCRDFans 高频阵容读取失败')

    def candidates(self, target, fallback):
        records = self.sim.recent(target)
        cached = self.sim.cached[target]
        jobs = self.jobs[target]
        result = []
        for ids, record in records.items():
            if record.wins != REPEAT_COUNT:
                continue
            entry = record.result(self.sim.snapshot, ids in cached, self.sim.units)
            if ids in jobs:
                job = jobs[ids]
                entry.deff = job.deff
                entry._notes = (f'PCRDFans {job.up}赞/{job.down}踩',)
            result.append(entry)
        if not fallback:
            return result
        for ids, job in jobs.items():
            record = records.get(ids)
            if record and record.wins in (0, REPEAT_COUNT):
                continue
            if job.query_type == ArenaQueryType.APPROXIMATION and (target in self.failed or not record):
                continue
            if record:
                timeouts = sum(status == 2 for status, _, _ in record.samples)
                label = '模拟缓存' if ids in cached else '模拟'
                stats = f'{label} {record.wins}胜 {REPEAT_COUNT-record.wins-timeouts}负 {timeouts}超时'
            else:
                stats = '模拟不可用或未完成' if target in self.failed else '未模拟'
            entry = copy(job)
            entry._notes = (stats + '，按作业评分回退，存在失败风险',)
            result.append(entry)
        return result

    async def select(self, fallback=False):
        groups = [self.candidates(d, fallback) for d in self.targets]
        if not any(groups) or (not fallback and not all(groups)):
            return []
        if len(self.targets) == 1:
            return select_teams(groups, self.targets, self.slots, self.sim.available)
        fill = [(team, '近期高胜率历史阵容') for team in self.history]
        fill.extend((team, '近期 PCRDFans 高频阵容') for team in self.frequent)
        blocked = {}
        if fill:
            slots = self.slots if valid_slots(self.slots, len(self.targets)) else range(1, 4)
            blocked = {slot: {ids for ids, r in self.sim.recent(d).items() if not r.wins}
                       for slot, d in zip(slots, self.targets)}
        stop = Event()
        try:
            return await asyncio.to_thread(select_teams, groups, self.targets, self.slots,
                                           self.sim.available, fill, allow_partial=fallback,
                                           stop=stop, blocked=blocked)
        finally:
            stop.set()

    async def enough_winners(self):
        plans = await self.select()
        if len(plans) < self.requested:
            return False
        self.winning_plans = plans
        return True

    def next_batch(self, target, pool, *, supplement=False):
        tried = self.attempted[target]
        seen = set(self.sim.records[target]).union(tried)
        if supplement:
            # One extra batch only, once both targeted sources have finished.
            self.supplemented.add(target)
            ranked, limit = self.history, BATCH
        else:
            jobs = sorted(self.jobs[target], key=lambda ids: -self.jobs[target][ids]._score)
            if len(tried) < FIRST_ROUND:
                ranked = (team for pair in zip_longest(jobs, pool) for team in pair if team)
                limit = min(BATCH, FIRST_ROUND - len(tried))
            else:
                # Reserve one batch for PCRDFans results that arrived after model inference.
                ranked = jobs
                limit = FIRST_ROUND + BATCH - len(tried)
                if limit <= 0:
                    return []
        result = []
        for team in ranked:
            ids = tuple(sorted(team))
            if ids in seen or not valid_team(ids, self.sim.available):
                continue
            seen.add(ids)
            result.append(ids)
            if len(result) >= limit:
                break
        return result

    async def simulate(self, session, target, teams):
        try:
            await self.sim.batch(session, target, teams)
        except Exception as exc:
            self.failed.add(target)
            self.warnings.add('模拟未完成（' + reason(exc) + '），该队仅允许精确作业回退')

    async def run(self):
        sim = self.sim
        public = {}
        models = {}
        active = {}
        filler_task = None

        def start_public():
            nonlocal filler_task
            if len(self.targets) > 1 and filler_task is None:
                filler_task = self.start(self.load_frequent())
            for d in self.targets:
                if d not in public:
                    public[d] = self.start(self.collect(d))

        async with aiohttp.ClientSession() as session:
            try:
                if len(self.targets) == 2:
                    filler_task = self.start(self.load_frequent())
                try:
                    await sim.prepare(session, start_public)
                except Exception as exc:
                    self.failed.update(self.targets)
                    self.warnings.add('模拟器不可用（' + reason(exc) + '），仅允许精确作业回退')
                if await self.enough_winners():
                    return
                history = self.start(self.load_history()) if len(self.targets) > 1 else None
                if len(self.targets) == 2 and all(self.candidates(d, False) for d in self.targets):
                    await history
                    if await self.enough_winners():
                        return
                    await filler_task
                    if await self.enough_winners():
                        return
                start_public()
                # Cached winners only need alternatives when the other slots have
                # candidates too, or the first search failed to cover every slot.
                missing = [d for d in self.targets if not self.candidates(d, False)]
                order = missing + [d for d in self.targets if d not in missing]
                for d in order:
                    if d not in self.failed:
                        models[d] = self.start(sim.propose(d))
                while True:
                    self.changed.clear()
                    if await self.enough_winners():
                        return
                    unresolved = {d for d in missing if not any(
                        r.wins == REPEAT_COUNT for r in sim.recent(d).values())}
                    busy = False
                    for d, model in models.items():
                        if d in self.failed:
                            continue
                        if d in active and not active[d].done():
                            busy = True
                            continue
                        if d not in unresolved and any(t in active and not active[t].done() for t in unresolved):
                            continue
                        pool = model.result() if model.done() else ()
                        ready = model.done() and public[d].done()
                        teams = self.next_batch(d, pool)
                        if not teams and ready and d not in self.supplemented:
                            if history is None:
                                history = self.start(self.load_history())
                            if history.done():
                                teams = self.next_batch(d, pool, supplement=True)
                        if teams:
                            self.completed.discard(d)
                            self.attempted[d].update(teams)
                            active[d] = self.start(self.simulate(session, d, teams))
                            busy = True
                        elif ready and d in self.supplemented:
                            self.completed.add(d)
                    if not busy and all(t.done() for t in self.tasks):
                        return
                    await self.changed.wait()
            finally:
                for task in self.tasks:
                    task.cancel()
                await asyncio.gather(*self.tasks, return_exceptions=True)

    async def finish(self, task):
        if self.sim.contexts:
            self.sim.check_current()
        for i, d in enumerate(self.targets):
            rejected = [ids for ids, r in self.sim.recent(d).items() if not r.wins and ids in self.jobs[d]]
            if rejected:
                slot = self.slots[i] if i < len(self.slots) else i + 1
                task._log(f'防守第{slot}队：已排除 {len(rejected)} 支模拟 0胜/10局的作业')
        for warning in sorted(self.warnings):
            task._log(warning)
        plans = self.winning_plans or await self.select() or await self.select(fallback=True)
        if not plans:
            for i, d in enumerate(self.targets):
                results = self.candidates(d, False)
                records = self.sim.recent(d)
                for ids, job in self.jobs[d].items():
                    record = records.get(ids)
                    if record and record.wins == REPEAT_COUNT:
                        continue
                    entry = copy(job)
                    if record:
                        entry._notes = (f'模拟 {record.wins}胜/{REPEAT_COUNT}局，仅供参考',)
                    results.append(entry)
                for ids, record in records.items():
                    if ids not in self.jobs[d] and 8 <= record.wins < REPEAT_COUNT:
                        results.append(record.result(self.sim.snapshot, ids in self.sim.cached[d], self.sim.units))
                if results:
                    label = f'防守第{self.slots[i]}队' if i < len(self.slots) else f'防守候选 {i+1}'
                    task._log(label + '（仅供参考）\n' + self.source.str_result(results[:8]))
            raise AbortError("本次搜索未找到可提交的完整方案，未自动编队")
        for plan in plans:
            for entry in plan:
                entry._training_snapshot = self.sim.snapshot
                entry._profile = self.sim.profile
        if self.requested <= len(plans):
            selected = plans[self.requested - 1]
            if any(t.query_type in (ArenaQueryType.NORMAL, ArenaQueryType.APPROXIMATION) for t in selected):
                task._warn('所选方案含未全胜或未经模拟的作业，按 PCRDFans 评分回退，存在失败风险')
            if any(t.query_type == ArenaQueryType.PLACEHOLDER for t in selected):
                task._warn('所选方案含凑解，凑解未针对对应防守验证')
        return plans if len(self.targets) > 1 else [p[0] for p in plans]


async def query_counterattack(task, available, defend, multi=False, account_data=None):
    from ..db.database import db

    if multi and len(defend) not in (2, 3):
        raise AbortError("pjjc回刺需要两支或三支已知防守队伍")
    targets = [tuple(sorted(d)) for d in (defend if multi else [defend])]
    if any(not valid_team(d, set(d)) for d in targets):
        raise AbortError("防守输入：需要完整的5人不同角色队伍")
    key = "opponent_pjjc_attack_team_id" if multi else "opponent_jjc_attack_team_id"
    requested = int(task.get_config(key))
    available = frozenset(available)
    start = time.monotonic()
    try:
        pcr_deadline = start + configured_seconds("AUTOPCR_ARENA_PCRDFANS_TIMEOUT", 30)
        state = RequestState(start + configured_seconds("AUTOPCR_ARENA_MZQ_TIMEOUT", 120), Event())
        try:
            snapshot = build_snapshot(account_data, available, db)
        except TrainingError as error:
            snapshot = None
            task._warn(f'{error}，本次仅展示作业，不自动编队')
        if snapshot and snapshot.errors:
            task._log(f'已跳过 {len(snapshot.errors)} 名练度不完整的角色：' + '；'.join(snapshot.errors[:3]))
        sim = Simulation(get_service(), state, snapshot, db, available, targets, set())
        search = JointSearch(sim, current_query(), getattr(defend, 'slots', ()), requested, pcr_deadline)
        task._log('联合推荐：优先 MZQ 10/10 全胜，精确与近似作业均参与模拟')
        try:
            await asyncio.wait_for(search.run(), state.deadline - time.monotonic())
        except asyncio.TimeoutError:
            search.failed.update(set(targets) - search.completed)
            search.warnings.add('模拟阶段超时，保留已完成战绩，未完成的防守队仅允许精确作业回退')
        finally:
            state.stop.set()
        return await search.finish(task)
    except (RecommendationError, TrainingError) as error:
        raise AbortError(str(error)) from None
