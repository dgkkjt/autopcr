"""Account-independent PCRDFans queries, storage and display for counterattack."""
import asyncio
import json
import logging
import math
import time
import weakref
from collections import OrderedDict
from itertools import combinations
from random import choices, random

from ..model.custom import ArenaQueryType, ArenaQueryUnit, ArenaRegion, ArenaQueryResponse
from . import aiorequests, pcrdapi
from .arena_store import ArenaStore, Job, valid_ids
from .arena_support import valid_team
from .arena_training import ActualArenaQueryResult

log = logging.getLogger(__name__)
REGIONS = {1: (2, 4, 3), 2: (1, 3, 4), 3: (1, 2, 4), 4: (1, 3, 2)}


def job_score(up, down, source='exact', age_days=0):
    """huannai_arena/model.py cal_socre and score. Draw the jitter once per row."""
    total = up + down
    base = up / (total + .0001) * 2 - 1 + math.log(total + .01, 100) + random() / 1000
    if source == 'old':
        base *= math.exp(-.01 * (age_days - 5))
    weight, offset = {'near': (.75, 32), 'frequent': (.5, 1)}.get(source, (1, 16))
    return base * weight / 3 * 100 + offset


def simulation_score(rate, seconds, source='exact'):
    weight, offset = {'near': (.7, 4), 'frequent': (.6, 2)}.get(source, (1, 6))
    return (rate * 100 + max(0, 10 - seconds / 1000)) * weight / 110 * 100 + offset


def job_result(job, target):
    result = None
    if job.payload:
        try:
            detail = ActualArenaQueryResult.model_validate(json.loads(job.payload))
            if (tuple(sorted(u.id for u in detail.atk)) == job.attack
                    and tuple(sorted(u.id for u in detail.deff)) == job.defense):
                result = detail
        except (ValueError, TypeError, AttributeError):
            pass
    if result is None:
        def team(ids):
            return [ArenaQueryUnit(id=uid, star=0, equip=False) for uid in ids]
        result = ActualArenaQueryResult(atk=team(job.attack), deff=team(job.defense))
    result.up, result.down = job.up, job.down
    near = job.defense != target
    result._target = target
    result.query_type = ArenaQueryType.APPROXIMATION if near else ArenaQueryType.NORMAL
    result._score = job_score(job.up, job.down, 'near' if near else 'exact')
    return result


class ArenaQuery:
    def __init__(self, store=None):
        self.store = store or ArenaStore()
        self.querylock = asyncio.Lock()
        self.pending = {}
        self.waiters = {}
        self.reads = {}
        self.retry_after = OrderedDict()

    _endpoint = 'https://api.pcrdfans.com/x/v1/search'
    _headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36 Edg/126.0.0.0",
        "Referer": "https://pcrdfans.com/",
        "Origin": "https://pcrdfans.com",
        "Accept": "*/*",
        "Content-Type": "application/json; charset=utf-8",
        "Authorization": "",
        "Host": "api.pcrdfans.com",
    }

    @staticmethod
    def _getNonce():
        return ''.join(choices("0123456789abcdefghijklmnopqrstuvwxyz", k=16))

    @staticmethod
    def _getTs():
        return int(time.time())

    @staticmethod
    def _get_query_payload(units, region):
        return {
            "def": units,
            "language": 0,
            "nonce": ArenaQuery._getNonce(),
            "page": 1,
            "region": region,
            "sort": 1,
            "ts": ArenaQuery._getTs()
        }

    @staticmethod
    def _dumps(x):
        return json.dumps(x, ensure_ascii=False).replace(' ', '')

    async def do_query(self, units, region):
        async with self.querylock:
            key = tuple(units), int(region)
            if self.waiters.get(key) == 0:
                return None
            await asyncio.sleep(1)
            if self.waiters.get(key) == 0:
                return None
            data = self._get_query_payload(units, region)
            data['_sign'] = pcrdapi.sign(self._dumps(data), data['nonce'])
            resp = await aiorequests.post(self._endpoint, headers=self._headers,
                                          data=self._dumps(data).encode('utf8'), timeout=5)
            resp.raise_for_status()
            response = ArenaQueryResponse.model_validate(await resp.json())
            if response.code:
                raise ValueError(f'PCRDFans 返回错误码 {response.code}')
            return response.data

    def _defer(self, defense, region, seconds, *, saved=False, warning=''):
        # This is a request cooldown, independent of the five-day public row TTL.
        key = defense, region
        self.retry_after[key] = time.monotonic() + seconds, saved, warning
        self.retry_after.move_to_end(key)
        if len(self.retry_after) > 1024:
            self.retry_after.popitem(last=False)

    async def _refresh(self, defense, region, warnings, *, has_rows=False):
        until, saved, warning = self.retry_after.get((defense, region), (0, False, ''))
        if time.monotonic() < until and (not saved or has_rows):
            if warning:
                warnings.add(warning)
            return []
        return await self.query(defense, region, warnings)

    async def _online(self, defense, region):
        try:
            data = await self.do_query(list(defense), region)
        except Exception as exc:
            log.warning('PCRDFans 联网查询失败 (%s)', type(exc).__name__)
            warning = 'PCRDFans 联网查询失败（' + type(exc).__name__ + '）'
            self._defer(defense, region, 30, warning=warning)
            return [], warning
        now = int(time.time())
        jobs = {}
        if not data or not data.result:
            # A queued request skipped after its last waiter left was never sent.
            if data is not None or self.waiters.get((defense, region)) != 0:
                self._defer(defense, region, 15 * 60)
            return [], ''
        partial = data.page.hasMore or data.page.page != 1
        for item in data.result:
            atk = tuple(sorted(u.id for u in item.atk))
            actual = tuple(sorted(u.id for u in item.deff))
            if not (valid_ids(atk) and valid_ids(actual)
                    and set(defense).issubset(actual) and min(item.up, item.down) >= 0):
                partial = True
                continue
            jobs.setdefault((actual, atk), Job(atk, actual, item.up, item.down, now,
                                                item.model_dump_json(by_alias=True), region))
        values = list(jobs.values())
        if not jobs:
            return [], 'PCRDFans 返回的攻防阵容不完整'
        # Read just the first page. Partial pages and four-unit queries cannot replace a group.
        merge = len(defense) == 4 or partial
        try:
            await self.store.save(values, region, merge=merge)
        except Exception as exc:
            log.warning('PCRDFans 缓存写入失败 (%s)', type(exc).__name__)
            return values, 'PCRDFans 写入缓存失败，已保留在线作业'
        if len(defense) == 5:
            self._defer(defense, region, 3600 if partial else 6 * 3600, saved=True)
        return values, ''

    async def query(self, defense, region, warnings):
        # Only share raw public rows. Never share account filtering or recommendation state.
        key = tuple(sorted(defense)), int(region)
        if key not in self.pending or self.pending[key].done():
            task = asyncio.create_task(self._online(*key))
            self.pending[key] = task
            self.waiters[key] = 0

            def done(future):
                if self.pending.get(key) is future:
                    self.pending.pop(key, None)
                    self.waiters.pop(key, None)
                if not future.cancelled():
                    future.exception()

            task.add_done_callback(done)
        current = self.pending[key]
        self.waiters[key] += 1
        try:
            values, warning = await asyncio.shield(current)
            if warning:
                warnings.add(warning)
            return values
        finally:
            if self.pending.get(key) is current:
                self.waiters[key] -= 1

    async def _shared_read(self, key, fetch):
        task = self.reads.get(key)
        if task is None or task.done():
            task = self.reads[key] = asyncio.create_task(fetch())

            def done(future):
                if self.reads.get(key) is future:
                    self.reads.pop(key, None)
                if not future.cancelled():
                    future.exception()

            task.add_done_callback(done)
        return await asyncio.shield(task)

    async def frequent(self, limit=100):
        return await self._shared_read(('frequent', limit), lambda: self.store.frequent(limit))

    async def _read(self, target, region, warnings, **opts):
        try:
            key = target, int(region), tuple(opts.items())
            return await self._shared_read(key, lambda: self.store.read(target, region, **opts))
        except Exception as exc:
            log.warning('PCRDFans 缓存读取失败 (%s)', type(exc).__name__)
            warnings.add('PCRDFans 缓存不可用，尝试在线查询')
            return None

    async def collect(self, available, defense, output, warnings, region=ArenaRegion.CN, *, published=None):
        """Publish usable results incrementally so a timeout retains partial work."""
        target = tuple(sorted(defense))
        if len(target) not in (4, 5) or len(set(target)) != len(target):
            warnings.add("PCRDFans 需要 4 或 5 名不同的防守角色")
            return
        region = int(region)
        by_attack = {}

        def accept(jobs):
            changed = set()
            for job in jobs:
                if not valid_team(job.attack, available):
                    continue
                variants = by_attack.setdefault(job.attack, {})
                # An online update replaces this exact pair even when its votes fell.
                variants[job.defense] = job_result(job, target)
                changed.add(job.attack)
            for attack in changed:
                variants = by_attack[attack]
                output[attack] = variants.get(target) or max(variants.values(), key=lambda r: r._score)
            if changed and published is not None:
                published.set()

        db_available = True
        if len(target) == 5:
            jobs = await self._read(target, region, warnings, fresh=True)
            db_available = jobs is not None
            accept(jobs or [])
            online = []
            if not jobs:
                online = await self._refresh(target, region, warnings)
                accept(online)
            if not output and db_available:
                others = tuple(r for r in REGIONS[region] if r != 1)
                previous = await self._read(target, region, warnings, other_regions=others)
                db_available = previous is not None
                for tier in (region, *others):
                    regions = (0, 1, region) if tier == region else (tier,)
                    accept(j for j in previous or [] if j.region in regions)
                    if output:
                        break
            # Recent individual rows may have come from an incomplete four-unit
            # search. Refresh once if even historical rows have no usable attack.
            if jobs and not output:
                accept(await self._refresh(target, region, warnings, has_rows=True))
            if output:
                return
            if jobs or online:
                warnings.add('精确作业不符合账号持有或 Rank 条件，尝试近似解')

        if db_available:
            accept(await self._read(target, region, warnings, approximate=True) or [])
        for four in combinations(target, 4):
            if any(target in variants for variants in by_attack.values()):
                break
            subset = set(four)
            count = sum(any(subset.issubset(actual) for actual in variants) for variants in by_attack.values())
            if count < 10:
                accept(await self._refresh(four, region, warnings))
        if not output:
            warnings.add('PCRDFans 未取得账号可用作业')

    async def get_attack(self, available_unit, defen, region=ArenaRegion.CN):
        results = {}
        await self.collect(available_unit, defen, results, set(), region)
        return sorted(results.values(), key=lambda t: t._score, reverse=True)

    @staticmethod
    def str_result(result):
        from ..db.database import db
        lines = []
        for index, team in enumerate(result, 1):
            slot = getattr(team, '_slot', None)
            title = f"进攻第{slot}队" if slot else f"{index}."
            ids = " ".join(db.get_unit_name(u.id) for u in team.atk)
            if team.query_type == ArenaQueryType.MZQ:
                label = f"MZQ 模拟 {team.up}胜/{team.down}未胜"
            elif team.query_type == ArenaQueryType.PLACEHOLDER:
                label = "凑解，未针对当前防守验证"
            else:
                label = f"PCRDFans {team.up}赞/{team.down}踩"
                if team.updated:
                    label += ' ' + team.updated
            lines.append(f"{title}【{ids}】 {label}")
            if team.deff and getattr(team, '_target', ()):
                actual = {u.id for u in team.deff}
                target = set(team._target)
                if actual != target:
                    def names(units):
                        return ' '.join(db.get_unit_name(uid) for uid in sorted(units)) or '未知'
                    source = ('来源近似作业，已针对当前防守模拟全胜'
                              if team.query_type == ArenaQueryType.MZQ else '近似解')
                    lines.append(f"  | {source}，原防守【{names(actual - target)}】→ 当前【{names(target - actual)}】")
            lines.extend('  | ' + note for note in getattr(team, '_notes', ()))
            lines.extend("  | " + f"{c.date} {c.msg.strip()}".strip()
                         for c in (team.comment or [])[:3] if c.msg.strip())
        return '\n'.join(lines)


_queries = weakref.WeakKeyDictionary()


def current_query():
    loop = asyncio.get_running_loop()
    if loop not in _queries:
        _queries[loop] = ArenaQuery()
    return _queries[loop]
