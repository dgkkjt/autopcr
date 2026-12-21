"""Counterattack-only orchestration; never calls the shared JJC recommender."""

import asyncio
import hashlib
import json
import logging
import math
import os
import sqlite3
import time
import uuid
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event

import aiohttp

from ..constants import CACHE_DIR, DATA_DIR
from ..model.custom import ArenaQueryComment, ArenaQueryType, ArenaQueryUnit
from .arena_support import valid_team
from .arena import simulation_score
from .arena_training import (TrainingError, ActualArenaQueryResult,
                             actual_player, assert_formal_units, validate_template)

log = logging.getLogger(__name__)
VALIDATION_VERSION = 6
BATTLE_TTL = 7 * 86400
TEMPLATE_TTL = 300
REPEAT_COUNT = 10


class RecommendationError(Exception):
    """Sanitized stage-specific failure suitable for a user log."""


def configured_seconds(name, default):
    try:
        value = float(os.getenv(name, str(default)))
        if not math.isfinite(value) or value <= 0:
            raise ValueError()
        return value
    except ValueError:
        raise RecommendationError(f"配置：{name} 必须为正数") from None


@dataclass
class RequestState:
    deadline: float
    stop: Event

    def check(self):
        if self.stop.is_set() or time.monotonic() >= self.deadline:
            raise RecommendationError("超时：mzq阶段预算已耗尽")


@dataclass(frozen=True)
class Recommendation:
    attack: tuple
    defend: tuple
    samples: tuple
    completed_at: float

    @property
    def wins(self):
        return sum(status == 0 for status, _, _ in self.samples)

    @property
    def mean_win_seconds(self):
        durations = [frames / 60 for status, frames, _ in self.samples if status == 0]
        return sum(durations) / len(durations) if durations else float("inf")

    @property
    def rank(self):
        return -self.wins / REPEAT_COUNT, self.mean_win_seconds

    def result(self, snapshot, cached=False, units=None):
        losses = sum(status == 1 for status, _, _ in self.samples)
        timeouts = sum(status == 2 for status, _, _ in self.samples)
        stamp = datetime.fromtimestamp(self.completed_at).strftime("%Y-%m-%d %H:%M:%S")
        units = units if units is not None else snapshot.units
        result = ActualArenaQueryResult(
            atk=[ArenaQueryUnit(id=uid, equip=False, star=units[uid]['rarity']) for uid in self.attack],
            up=self.wins, down=REPEAT_COUNT - self.wins, query_type=ArenaQueryType.MZQ,
            comment=[ArenaQueryComment(id="mzq", date="", avatar=0, msg=(
                f"角色满练；Rank、深域及精通按账号；保留自动五星；敌方满练；EX沿用模拟器配置；胜率{self.wins / REPEAT_COUNT:.0%}；"
                f"{self.wins}胜({self.mean_win_seconds:.1f}s) {losses}负 {timeouts}超时；"
                f"{'缓存' if cached else '模拟'}时间：{stamp}"
            ))],
        )
        result._target = self.defend
        result._score = simulation_score(self.wins / REPEAT_COUNT, self.mean_win_seconds)
        result._training_snapshot = snapshot
        return result


def validate_response(item, attack, defend, completed_at=None):
    """Validate raw JSON before coercion, qualification or persistence."""
    if not isinstance(item, dict) or item.get("Success") is not True:
        raise RecommendationError("模拟响应：候选未成功完成")
    fields = [item.get(name) for name in ("ResultList", "BattleFramesList", "CurrentSeedList")]
    if any(not isinstance(values, list) or len(values) != REPEAT_COUNT for values in fields):
        raise RecommendationError("模拟协议：重复结果、帧数和种子必须各有10项")
    statuses, frames, seeds = fields
    if any(type(x) is not int or x not in (0, 1, 2) for x in statuses):
        raise RecommendationError("模拟协议：存在未知或非法胜负状态")
    if any(type(x) is not int or not 0 <= x <= 90 * 60 for x in frames):
        raise RecommendationError("模拟协议：帧数超出60fps、90秒契约")
    if any(type(x) is not int for x in seeds):
        raise RecommendationError("模拟协议：种子必须为整数")
    for name, expected in (("PlayerList", attack), ("EnemyList", defend)):
        if item.get(name):
            try:
                echoed = [unit["unitId"] for unit in item[name]]
            except (TypeError, KeyError):
                raise RecommendationError("模拟协议：返回队伍格式错误") from None
            if sorted(echoed) != sorted(expected):
                raise RecommendationError("模拟协议：返回队伍与请求不符")
    return Recommendation(tuple(attack), tuple(defend), tuple(zip(*fields)),
                          time.time() if completed_at is None else completed_at)


class CounterattackService:
    def __init__(self, cache_path=None, model_dir=None, history_path=None,
                 endpoint_provider=None, identity_provider=None):
        self.cache_path = Path(cache_path or Path(CACHE_DIR) / "arena_mzq" / "recommendations-v3.sqlite3")
        self.model_dir = Path(model_dir or Path(DATA_DIR) / "jjc")
        self.history_path = Path(history_path or Path(CACHE_DIR) / "jjc_server" / "jjc_record.sqlite3")
        self.endpoint_provider = endpoint_provider or self._endpoint
        # A verified identity must identify BOTH engine and data. No URL heuristic.
        self.identity_provider = identity_provider or (lambda endpoint: None)
        self._cpu = ThreadPoolExecutor(max_workers=1, thread_name_prefix="arena-mzq-model")
        self._db = ThreadPoolExecutor(max_workers=1, thread_name_prefix="arena-mzq-db")
        self._cpu_gate = asyncio.Lock()
        self._db_gate = asyncio.Lock()
        self._http_gate = asyncio.Semaphore(3)
        self._build_locks = weakref.WeakValueDictionary()
        self._unknown_contexts = {}
        self._last_environment = None
        self._templates = {}
        self._template_lock = asyncio.Lock()
        self._process_id = uuid.uuid4().hex
        self._model = None
        self._model_digest = None
        self._verified_bundle = None

    @staticmethod
    def _endpoint():
        url = os.getenv('AUTOPCR_JJC_SIMULATOR_URL', '').strip().rstrip('/')
        if url:
            return url if url.endswith('/simulate') else url + '/simulate'
        from ..mzq.mzq import instance
        return instance.simulate_url

    async def close(self):
        await asyncio.to_thread(self._cpu.shutdown, wait=True, cancel_futures=True)
        await asyncio.to_thread(self._db.shutdown, wait=True, cancel_futures=True)

    async def _work(self, executor, gate, state, function, *args, drain=False):
        await gate.acquire()
        owns_gate = True
        try:
            state.check()

            def run():
                state.check()
                return function(*args)

            future = asyncio.get_running_loop().run_in_executor(executor, run)
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                state.stop.set()
                if drain:
                    while not future.done():
                        try:
                            await asyncio.shield(future)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if future.done() and not future.cancelled():
                        future.exception()
                else:
                    owns_gate = False

                    def finished(done):
                        if not done.cancelled():
                            done.exception()
                        gate.release()

                    future.add_done_callback(finished)
                raise
        finally:
            if owns_gate:
                gate.release()

    async def _cpu_work(self, state, function, *args):
        return await self._work(self._cpu, self._cpu_gate, state, function, *args)

    async def _db_work(self, state, function, *args):
        return await self._work(self._db, self._db_gate, state, function, *args, drain=True)

    def _bundle(self):
        from ..jjc_server.onnx_model_manager import BUNDLE_FORMAT

        manifest_bytes = (self.model_dir / "manifest.json").read_bytes()
        manifest = json.loads(manifest_bytes)
        required = {"generator.onnx", "critic.onnx", "vocabulary.json"}
        if manifest.get("format") == BUNDLE_FORMAT:
            required.add("embeddings.npz")
        elif manifest.get("format") != "autopcr_jjc_onnx_v1":
            raise RecommendationError("模型校验：不支持的模型包格式")
        if set(manifest["files"]) != required:
            raise RecommendationError("模型校验：模型包文件不匹配")
        # Re-read the small manifest on every lookup. Re-hash model files only
        # when the manifest, file identity, size or modification time changes.
        def signature():
            stats = [(self.model_dir / name).stat() for name in sorted(required)]
            return manifest_bytes, tuple((s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns) for s in stats)

        stamp = signature()
        if self._verified_bundle and self._verified_bundle[0] == stamp:
            return self._verified_bundle[1]
        hashes = {}
        for name, expected in manifest["files"].items():
            actual = hashlib.sha256((self.model_dir / name).read_bytes()).hexdigest()
            if actual != expected:
                raise RecommendationError(f"模型校验：{name} SHA256不匹配")
            hashes[name] = actual
        if signature() != stamp:
            raise RecommendationError("模型校验期间文件已变化")
        digest = hashlib.sha256(manifest_bytes + json.dumps(hashes, sort_keys=True).encode()).hexdigest()
        self._verified_bundle = stamp, digest
        return digest

    def _load_model(self, digest):
        from ..jjc_server.onnx_model_manager import JJCModelManager
        if self._model is None or digest != self._model_digest:
            model = JJCModelManager(self.model_dir / "generator.onnx", self.model_dir / "critic.onnx")
            model.load()
            if self._bundle() != digest:
                raise RecommendationError("模型加载期间版本已变化")
            self._model, self._model_digest = model, digest

    def _connect(self):
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.cache_path), timeout=1)
        conn.execute("PRAGMA busy_timeout=1000")
        # A given attack may have several effective builds, even on the same account.
        # The roster-wide v4 digest cannot be converted to a team digest.
        conn.execute("""CREATE TABLE IF NOT EXISTS simulations_v5 (
            context TEXT NOT NULL, defend TEXT NOT NULL, attack TEXT NOT NULL,
            training TEXT NOT NULL,
            completed_at REAL NOT NULL, payload TEXT NOT NULL, metadata TEXT NOT NULL,
            PRIMARY KEY(context, defend, attack, training))""")
        return conn

    def _read(self, context, defend, available, template_ids, ttl, training_key, teams=None):
        now = time.time()
        records, missing = [], set()
        query = """SELECT payload,completed_at,attack,metadata,training FROM simulations_v5
                   WHERE context=? AND defend=? AND completed_at BETWEEN ? AND ?"""
        args = [context, json.dumps(defend), now - ttl, now]
        if teams is not None:
            if not teams:
                return [], missing
            query += " AND attack IN (" + ",".join("?" for _ in teams) + ")"
            args.extend(json.dumps(team) for team in teams)
        with closing(self._connect()) as conn:
            rows = conn.execute(query + " ORDER BY rowid", args).fetchall()
        for payload, timestamp, attack_key, metadata, training in rows:
            try:
                attack = tuple(json.loads(attack_key))
                if not valid_team(attack, available):
                    continue
                # An owned team omitted from a different account's warmup may still
                # have a reusable record. Never count it before checking training.
                if not template_ids.issuperset(attack):
                    missing.update(attack)
                    continue
                if training_key(attack) != training:
                    continue
                data = json.loads(payload)
                if (tuple(data["attack"]) != attack or tuple(data["defend"]) != tuple(defend)
                        or hashlib.sha256(json.dumps(json.loads(metadata), sort_keys=True).encode()).hexdigest() != context
                        or any(not isinstance(sample, list) or len(sample) != 3 for sample in data['samples'])):
                    continue
                item = dict(Success=True, ResultList=[v[0] for v in data["samples"]],
                            BattleFramesList=[v[1] for v in data["samples"]],
                            CurrentSeedList=[v[2] for v in data["samples"]])
                record = validate_response(item, attack, defend, timestamp)
                records.append(record)
            except (ValueError, TypeError, KeyError, IndexError, RecommendationError):
                log.warning("忽略损坏的回刺缓存记录")
        return sorted(records, key=lambda record: record.rank), missing - template_ids

    def _write(self, state, context, metadata, records, training_key):
        with closing(self._connect()) as conn:
            try:
                state.check()
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("DELETE FROM simulations_v5 WHERE completed_at < ?", (time.time() - BATTLE_TTL,))
                for record in records:
                    state.check()
                    payload = dict(attack=record.attack, defend=record.defend, samples=record.samples)
                    conn.execute("""INSERT INTO simulations_v5 VALUES (?,?,?,?,?,?,?)
                        ON CONFLICT(context,defend,attack,training) DO UPDATE SET
                        completed_at=excluded.completed_at,payload=excluded.payload,metadata=excluded.metadata
                        WHERE simulations_v5.completed_at <= excluded.completed_at""", (
                        context, json.dumps(record.defend), json.dumps(record.attack), training_key(record.attack),
                        record.completed_at, json.dumps(payload), json.dumps(metadata, sort_keys=True),
                    ))
                state.check()
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def _simulation_candidates(self, defend, available, known):
        """Recall team IDs only. A different build or enemy must be simulated again."""
        now = time.time()
        target = set(defend)
        exact = json.dumps(defend)
        ranked = {}
        with closing(self._connect()) as conn:
            deadline = time.monotonic() + 1
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            if not conn.execute("SELECT 1 FROM simulations_v5 LIMIT 1").fetchone():
                return []
            conn.execute("""CREATE INDEX IF NOT EXISTS ix_simulations_v5_defend
                            ON simulations_v5(defend, completed_at)""")
            # Scan the compact defense index, never decode every battle payload.
            defenses = []
            for key, in conn.execute("SELECT DISTINCT defend FROM simulations_v5"):
                try:
                    team = json.loads(key)
                    if valid_team(team, set(team)) and len(target.intersection(team)) >= 4:
                        defenses.append(key)
                except (ValueError, TypeError):
                    continue
            for start in range(0, len(defenses), 500):
                keys = defenses[start:start + 500]
                placeholders = ','.join('?' for _ in keys)
                rows = conn.execute(f"""SELECT defend,attack,payload,completed_at FROM simulations_v5
                    WHERE defend IN ({placeholders}) AND completed_at BETWEEN ? AND ?""",
                                    (*keys, now - BATTLE_TTL, now))
                for key, attack, payload, stamp in rows:
                    try:
                        ids = tuple(json.loads(attack))
                        if ids in known or not valid_team(ids, available):
                            continue
                        samples = json.loads(payload)['samples']
                        wins = sum(status == 0 for status, _, _ in samples)
                        if len(samples) != REPEAT_COUNT or wins < (8 if key == exact else 5):
                            continue
                        rank = (key == exact, wins, stamp)
                        if ids not in ranked or rank > ranked[ids]:
                            ranked[ids] = rank
                    except (KeyError, TypeError, ValueError):
                        continue
        return sorted(ranked, key=ranked.get, reverse=True)[:10]

    @staticmethod
    def _owned_filter(available):
        # Keep the IN list below SQLite's variable limit, accepting numeric IDs only.
        ids = ",".join(str(uid) for uid in sorted(available) if type(uid) is int) or "NULL"
        return " AND ".join(f"a.unit_{i} IN ({ids})" for i in range(1, 6))

    def _history(self, defend, available):
        if not self.history_path.is_file():
            return [], []
        conn = sqlite3.connect(self.history_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)
        try:
            conn.execute("PRAGMA query_only=ON")
            deadline = time.monotonic() + 1
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            result_tables = [name for name in ("jjc_results", "jjc_results_buffer_b", "jjc_results_buffer_c") if name in tables]
            if "jjc_teams" not in tables or not result_tables:
                return [], []
            team_columns = ",".join(f"a.unit_{i}" for i in range(1, 6))
            owned = self._owned_filter(available)
            union = " UNION ALL ".join(f"SELECT * FROM {name}" for name in result_tables)
            def take_valid(cursor):
                result = []
                for row in cursor:
                    attack = tuple(row[:5])
                    if valid_team(attack, available):
                        result.append(attack)
                        if len(result) == 10:
                            break
                return result

            defend_match = " AND ".join(f"d.unit_{i}=?" for i in range(1, 6))
            exact = take_valid(conn.execute(f"""SELECT {team_columns},
                SUM(r.win_0_15+r.win_15_30+r.win_30_60+r.win_60_90) AS wins,
                SUM(r.win_0_15+r.win_15_30+r.win_30_60+r.win_60_90+r.losses+r.timeouts) AS runs
                FROM ({union}) r JOIN jjc_teams a ON a.team_id=r.attack_team_id
                JOIN jjc_teams d ON d.team_id=r.defend_team_id
                WHERE {owned} AND {defend_match} GROUP BY r.attack_team_id HAVING wins>0
                ORDER BY CAST(wins AS REAL)/runs DESC,wins DESC,runs DESC,r.attack_team_id""", defend))
            hot = take_valid(conn.execute(f"""SELECT {team_columns},
                SUM(r.win_0_15+r.win_15_30+r.win_30_60+r.win_60_90+r.losses+r.timeouts) AS runs
                FROM ({union}) r JOIN jjc_teams a ON a.team_id=r.attack_team_id
                WHERE {owned} AND r.last_battle_ts>=? GROUP BY r.attack_team_id
                ORDER BY runs DESC,r.attack_team_id""", (time.time() - 7 * 86400,)))
            return exact, hot
        except sqlite3.Error:
            log.warning("历史候选：只读读取失败，继续使用模型")
            return [], []
        finally:
            conn.close()

    def _candidates(self, state, digest, defend, available, history):
        state.check()
        self._load_model(digest)
        if not self._model.supports_team(defend):
            raise RecommendationError("角色支持：模型不支持该防守")
        roster = sorted(uid for uid in available if self._model.supports_team((uid,)))
        if len(roster) < 5:
            raise RecommendationError("角色不足：账号与模型词表交集不足5人")
        exact, hot = history
        generated = self._model.recall(defend, "fast_attack", roster=roster,
                                       candidate_count=256, generation_batch_size=64)
        state.check()
        exact = [team for team in exact if valid_team(team, available)][:10]
        other = list(dict.fromkeys(tuple(sorted(team)) for team in [*hot, *generated]
                                  if valid_team(team, available) and self._model.supports_team(team)))
        other = [team for team in other if team not in exact]
        if other:
            _, scores = self._model.rank(other, defend, "fast_attack")
            other = [other[index] for index in sorted(range(len(other)), key=lambda i: -float(scores[i]))][:54]
        state.check()
        return list(dict.fromkeys([*exact, *other]))[:64]

    async def _post(self, session, endpoint, state, body):
        async with self._http_gate:
            state.check()
            try:
                timeout = aiohttp.ClientTimeout(total=max(.001, state.deadline - time.monotonic()))
                async with session.post(endpoint, json=body, timeout=timeout) as response:
                    response.raise_for_status()
                    data = await response.json(content_type=None)
            except asyncio.CancelledError:
                raise
            except Exception:
                raise RecommendationError("模拟连接：HTTP、超时或响应解析失败") from None
        state.check()
        if not isinstance(data, list) or len(data) != len(body):
            raise RecommendationError("模拟协议：顶层响应数量与请求不一致")
        return data

    async def _warm_templates(self, session, endpoint, state, context, required, defend, check_template):
        """Only completed, validated templates are shared; each caller owns its HTTP work."""
        from ..jjc_server.simulation_config import build_battle_request
        async with self._template_lock:
            state.check()
            now = time.monotonic()
            if all((context, uid) in self._templates and now - self._templates[context, uid][0] < TEMPLATE_TTL
                   for uid in required):
                return {uid: self._templates[context, uid][1] for uid in required}
            self._templates = {key: value for key, value in self._templates.items()
                               if key[0] == context and now - value[0] < TEMPLATE_TTL}
            missing = [uid for uid in sorted(required) if (context, uid) not in self._templates]
            requests = []
            for start in range(0, len(missing), 5):
                team = missing[start:start + 5]
                team += [uid for uid in sorted(required) if uid not in team][:5 - len(team)]
                request = build_battle_request(team, defend, 1)
                # RepeatCount>1 is cloned through Json.NET, which supplies these
                # constructor defaults. Warmup uses one run: initialize explicitly
                # so its auto-EX result has the same structure as normal repeats.
                for unit in request['PlayerList'] + request['EnemyList']:
                    unit['exEquipSubs'] = {str(slot): [0] * 8 for slot in range(3)}
                requests.append(request)
            started = time.monotonic()
            obtained = {}
            for start in range(0, len(requests), 64):
                batch = requests[start:start + 64]
                data = await self._post(session, endpoint, state, batch)
                for request, item in zip(batch, data):
                    if not isinstance(item, dict) or item.get('Success') is not True:
                        raise TrainingError('满练预热：候选未成功完成')
                    for field in ('PlayerList', 'EnemyList'):
                        rows = item.get(field)
                        expected = {row['unitId'] for row in request[field]}
                        if (not isinstance(rows, list) or len(rows) != 5
                                or any(not isinstance(row, dict) for row in rows)
                                or {row.get('unitId') for row in rows} != expected):
                            raise TrainingError('满练预热：返回角色ID或数量不一致')
                        for row in rows:
                            template = validate_template(row)
                            uid = template['unitId']
                            if uid in obtained and obtained[uid] != template:
                                raise TrainingError('满练预热：同一角色返回不一致的模板')
                            obtained[uid] = template
            state.check()
            # Publish only after every template passes both protocol and local
            # training checks. A rejected batch leaves other accounts' entries intact.
            for template in obtained.values():
                check_template(template)
            stamp = time.monotonic()
            self._templates.update({(context, uid): (stamp, template) for uid, template in obtained.items()})
            log.info('回刺满练模板预热：%d项，%d个HTTP批次，%.3f秒', len(requests),
                     (len(requests) + 63) // 64, time.monotonic() - started)
            # Published templates are read-only. _battle_request copies only the
            # ten participating units before applying any account overrides.
            return {uid: self._templates[(context, uid)][1] for uid in required}

    @staticmethod
    def _battle_request(attack, defend, snapshot, templates, units=None):
        from ..jjc_server.simulation_config import build_battle_request
        request = build_battle_request(attack, defend, REPEAT_COUNT)
        request['ToMaxUnitAttr'] = False
        request['PlayerList'] = [actual_player(snapshot, uid, templates[uid], units) for uid in attack]
        request['EnemyList'] = [json.loads(json.dumps(templates[uid])) for uid in defend]
        for field, value in snapshot.progression.items():
            request['Enemy' + field] = request[field]
            request[field] = value
        return request

    async def _simulate(self, session, endpoint, state, candidates, defend, snapshot, templates):
        def build():
            units = snapshot.units
            return [self._battle_request(attack, defend, snapshot, templates, units) for attack in candidates]
        body = await self._cpu_work(state, build)
        data = await self._post(session, endpoint, state, body)
        records, errors = [], []
        for attack, request, item in zip(candidates, body, data):
            try:
                record = validate_response(item, attack, defend)
                assert_formal_units(item, request['PlayerList'], request['EnemyList'])
                records.append(record)
            except (RecommendationError, TrainingError) as error:
                errors.append(str(error))
        return records, errors

    def _frequent(self, available):
        """Historical high-win teams are filler proposals, never verified wins."""
        if not self.history_path.is_file():
            return []
        with closing(sqlite3.connect(self.history_path.resolve().as_uri() + "?mode=ro",
                                     uri=True, timeout=1)) as conn:
            deadline = time.monotonic() + 1
            conn.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            sources = [name for name in ("jjc_results", "jjc_results_buffer_b", "jjc_results_buffer_c")
                       if name in tables]
            if not sources or 'jjc_teams' not in tables:
                return []
            union = ' UNION ALL '.join(f'SELECT * FROM {name}' for name in sources)
            owned = self._owned_filter(available)
            query = f"""SELECT a.unit_1,a.unit_2,a.unit_3,a.unit_4,a.unit_5,
                SUM(r.win_0_15+r.win_15_30+r.win_30_60+r.win_60_90) AS victories,
                SUM(r.win_0_15+r.win_15_30+r.win_30_60+r.win_60_90+r.losses+r.timeouts) AS runs
                FROM ({union}) r JOIN jjc_teams a ON a.team_id=r.attack_team_id
                WHERE {owned} AND r.last_battle_ts>=? GROUP BY r.attack_team_id
                HAVING runs>=3 AND victories>=0.8*runs
                ORDER BY CAST(victories AS REAL)/runs DESC, COUNT(*) DESC, r.attack_team_id LIMIT 500"""
            return [tuple(sorted(row[:5])) for row in conn.execute(query, (time.time()-30*86400,))
                    if valid_team(row[:5], available)][:100]


_services = weakref.WeakKeyDictionary()


def get_service():
    loop = asyncio.get_running_loop()
    if loop not in _services:
        _services[loop] = CounterattackService()
    return _services[loop]
