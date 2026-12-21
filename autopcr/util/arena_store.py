"""PCRDFans storage compatible with huannai_arena. No account data belongs here."""
import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import (Column, Index, Integer, MetaData, String, Table, Text, URL,
                        and_, delete, func, insert, inspect, select, text)
from sqlalchemy.exc import InterfaceError, OperationalError, TimeoutError as PoolTimeout
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from ..constants import CACHE_DIR

log = logging.getLogger(__name__)
DAY = 86400
schema = MetaData()
groups = Table("huannai_arena_pcrfans_cache", schema,
               Column("id", Integer, primary_key=True), Column("enemies", String, nullable=False),
               Column("region", Integer, nullable=False))
rows = Table("huannai_arena_pcrfans_cache_data", schema,
             Column("id", Integer, primary_key=True), Column("attackers", String, primary_key=True),
             Column("timestamp", Integer, nullable=False), Column("up", Integer, nullable=False),
             Column("down", Integer, nullable=False))
units = Table("huannai_arena_pcrfans_detail", schema,
              Column("id", Integer, primary_key=True), Column("unit", Integer, primary_key=True))
Index("ix_autopcr_enemies_region", groups.c.enemies, groups.c.region)
Index("ix_autopcr_unit", units.c.unit)
extra = Table("autopcr_pcrdfans_extra", schema,
              Column("id", Integer, primary_key=True), Column("attackers", String, primary_key=True),
              Column("enemies", String, nullable=False), Column("timestamp", Integer, nullable=False),
              Column("up", Integer, nullable=False), Column("down", Integer, nullable=False),
              Column("payload", Text, nullable=False))


def team_key(ids):
    return ''.join(str(uid) for uid in sorted(ids))


def valid_ids(ids):
    return (isinstance(ids, (tuple, list)) and len(ids) == 5
            and all(type(uid) is int and 100000 <= uid <= 999999 for uid in ids)
            and len(set(ids)) == 5)


def decode(key):
    if len(key) != 30 or not key.isascii() or not key.isdigit():
        return ()
    ids = tuple(int(key[i:i + 6]) for i in range(0, 30, 6))
    return ids if valid_ids(ids) and team_key(ids) == key else ()


@dataclass(frozen=True)
class Job:
    attack: tuple
    defense: tuple
    up: int
    down: int
    timestamp: int
    payload: str = ''
    region: int = 0


class ArenaStore:
    def __init__(self, path=None, url=None):
        self.path = Path(path or Path(CACHE_DIR) / 'arena' / 'pcrdfans.sqlite3')
        self.url = (url if url is not None else os.getenv('AUTOPCR_ARENA_PGSQL_URL', '')).strip()
        self.engine = None
        self.details = True
        self._init_lock = asyncio.Lock()
        self._retry_at = 0

    @staticmethod
    def _check_shared(conn):
        inspector = inspect(conn)
        for table in (groups, rows, units):
            conn.execute(select(table).limit(0))
            pk = inspector.get_pk_constraint(table.name)['constrained_columns']
            if set(pk) != set(table.primary_key.columns.keys()):
                raise ValueError('PCRDFans 共享表主键与插件不匹配')
            indexes = inspector.get_indexes(table.name)
            log.debug("PCRDFans %s 主键 %s，其他索引 %d", table.name, pk, len(indexes))
            permissions = ['INSERT'] if table is groups else ['INSERT', 'DELETE']
            for permission in permissions:
                if not conn.scalar(text('SELECT has_table_privilege(:name, :permission)'),
                                   dict(name=table.name, permission=permission)):
                    log.warning("PCRDFans %s 缺少 %s 权限", table.name, permission)
        # PostgreSQL accepts UPDATE on any one column for SELECT ... FOR UPDATE.
        if not conn.scalar(text("SELECT has_any_column_privilege(:name, 'UPDATE')"), dict(name=groups.name)):
            log.warning("PCRDFans %s 缺少行锁所需的 UPDATE 权限", groups.name)
        key = next(c for c in inspector.get_columns(groups.name) if c['name'] == 'id')
        if not (key.get('identity') or key.get('default')):
            log.warning("PCRDFans 共享表未设置 ID 自动生成，无法写入新组")
        duplicates = (select(groups.c.enemies).group_by(groups.c.enemies, groups.c.region)
                      .having(func.count() > 1).limit(1))
        if conn.execute(duplicates).first():
            log.warning("PCRDFans 存在重复防守组，将合并读取并保留原记录")

    async def _open(self):
        async with self._init_lock:
            if time.monotonic() < self._retry_at:
                raise ConnectionError('PCRDFans PostgreSQL 暂不可用')
            if self.engine is not None:
                return self.engine
            if self.url:
                if not self.url.startswith('postgresql+asyncpg://'):
                    raise ValueError('AUTOPCR_ARENA_PGSQL_URL 需使用 postgresql+asyncpg')
                url = self.url
                # current_query owns one store per event loop.
                options = dict(connect_args=dict(timeout=3, command_timeout=4),
                               pool_size=3, max_overflow=2, pool_timeout=3, pool_pre_ping=True)
            else:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                url = URL.create('sqlite+aiosqlite', database=str(self.path))
                options = dict(poolclass=NullPool, connect_args=dict(timeout=3))
            engine = create_async_engine(url, **options, hide_parameters=True)
            try:
                async with engine.begin() as conn:
                    if self.url:
                        await conn.run_sync(self._check_shared)
                    else:
                        await conn.exec_driver_sql('BEGIN IMMEDIATE')
                        await conn.run_sync(schema.create_all)
                if self.url:
                    try:
                        async with engine.begin() as conn:
                            await conn.run_sync(lambda c: extra.create(c, checkfirst=True))
                            await conn.execute(select(extra).limit(0))
                    except Exception as exc:
                        self.details = False
                        log.warning("PCRDFans 扩展表不可用，仅使用共享表 (%s)", type(exc).__name__)
            except BaseException as exc:
                if self.url and isinstance(exc, Exception):
                    self._retry_at = time.monotonic() + 15
                await engine.dispose()
                raise
            self.engine = engine
            return engine

    @asynccontextmanager
    async def _connection(self):
        engine = await self._open()
        try:
            async with engine.begin() as conn:
                yield conn
        except PoolTimeout:
            if self.url:
                self._retry_at = max(self._retry_at, time.monotonic() + 2)
            raise
        except (OSError, asyncio.TimeoutError, InterfaceError, OperationalError):
            if self.url:
                self._retry_at = time.monotonic() + 15
            raise

    async def close(self):
        if self.engine is not None:
            await self.engine.dispose()
            self.engine = None

    async def read(self, defense, region, *, fresh=False, approximate=False, other_regions=()):
        # Initialize before choosing whether to join the optional detail table.
        await self._open()
        source = groups.join(rows, groups.c.id == rows.c.id)
        fields = [groups.c.enemies, groups.c.region, rows.c.attackers, rows.c.up, rows.c.down, rows.c.timestamp]
        if self.details:
            source = source.outerjoin(extra, and_(extra.c.id == rows.c.id, extra.c.enemies == groups.c.enemies,
                                      extra.c.attackers == rows.c.attackers, extra.c.timestamp == rows.c.timestamp,
                                      extra.c.up == rows.c.up, extra.c.down == rows.c.down))
            fields.append(extra.c.payload)
        query = select(*fields).select_from(source).where(groups.c.region.in_([int(region), 1, *other_regions]))
        if approximate:
            matched = (select(units.c.id).where(units.c.unit.in_(defense)).group_by(units.c.id)
                       .having(func.count(func.distinct(units.c.unit)) >= 4))
            query = query.where(groups.c.id.in_(matched))
        else:
            query = query.where(groups.c.enemies == team_key(defense))
        if fresh:
            query = query.where(rows.c.timestamp >= int(time.time()) - 5 * DAY)
        async with self._connection() as conn:
            result = await conn.execute(query.order_by(rows.c.timestamp.desc(),
                                        (groups.c.region == int(region)).desc(), rows.c.id))
        jobs = {}
        for item in result:
            atk, defend = decode(item.attackers), decode(item.enemies)
            if (atk and defend and min(item.up, item.down) >= 0
                    and (not approximate or len(set(defend).intersection(defense)) >= 4)):
                # ALL and the requested region form one tier, then try other regions in order.
                tier = int(region) if item.region == 1 else item.region
                jobs.setdefault((tier, defend, atk), Job(atk, defend, item.up, item.down, item.timestamp,
                                (item.payload or '') if self.details else '', item.region))
        return list(jobs.values())

    async def frequent(self, limit=100):
        query = (select(rows.c.attackers).where(rows.c.timestamp >= int(time.time()) - 30 * DAY)
                 .group_by(rows.c.attackers)
                 .order_by((func.sum(rows.c.up) >= func.sum(rows.c.down)).desc(),
                           func.count().desc(), rows.c.attackers).limit(limit))
        async with self._connection() as conn:
            return [team for key in await conn.scalars(query) if (team := decode(key))]

    async def save(self, jobs, region, *, merge):
        batches = {}
        for job in jobs:
            if valid_ids(job.defense) and valid_ids(job.attack) and min(job.up, job.down) >= 0:
                enemy, attack = team_key(job.defense), team_key(job.attack)
                batches.setdefault(enemy, {})[attack] = job
            else:
                merge = True
        if not batches:
            return
        async with self._connection() as conn:
            if not self.url:
                await conn.exec_driver_sql('BEGIN IMMEDIATE')
            for enemies, attacks in sorted(batches.items()):
                await self._save_group(conn, enemies, attacks, int(region), merge)

    async def _save_group(self, conn, enemies, attacks, region, merge):
        if self.url:
            # A missing row cannot be locked with FOR UPDATE. Serialize AutoPCR writers too.
            await conn.execute(text("SELECT pg_advisory_xact_lock(hashtext(:team))"), dict(team=enemies))
        # ALL is a read fallback. A regional refresh must never delete ALL jobs.
        query = (select(groups.c.id).where(groups.c.enemies == enemies, groups.c.region == region)
                 .order_by(groups.c.id).with_for_update())
        existing = (await conn.scalars(query)).all()
        if existing:
            gid = existing[0]
            if len(existing) > 1:
                log.warning("PCRDFans 防守缓存存在重复组，保留原记录")
        else:
            result = await conn.execute(insert(groups).values(enemies=enemies, region=region))
            gid = result.inserted_primary_key[0]
        # Only replace returned attacks for a four-unit query. Details describe the group.
        match = rows.c.id == gid
        if merge:
            match = and_(match, rows.c.attackers.in_(attacks.keys()))
        await conn.execute(delete(rows).where(match))
        values = [dict(id=gid, attackers=key, timestamp=j.timestamp, up=j.up, down=j.down)
                  for key, j in attacks.items()]
        await conn.execute(insert(rows), values)
        if not merge:
            await conn.execute(delete(units).where(units.c.id == gid))
        present = set(await conn.scalars(select(units.c.unit).where(units.c.id == gid))) if merge else set()
        missing = [dict(id=gid, unit=u) for u in decode(enemies) if u not in present]
        if missing:
            await conn.execute(insert(units), missing)
        if self.details:
            try:
                async with conn.begin_nested():
                    match = extra.c.id == gid
                    if merge:
                        match = and_(match, extra.c.attackers.in_(attacks.keys()))
                    await conn.execute(delete(extra).where(match))
                    details = [dict(row, enemies=enemies, payload=attacks[row['attackers']].payload)
                               for row in values if attacks[row['attackers']].payload]
                    if details:
                        await conn.execute(insert(extra), details)
            except Exception as exc:
                log.warning("PCRDFans 扩展详情未保存 (%s)", type(exc).__name__)
