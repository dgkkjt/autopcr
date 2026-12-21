"""Preflight and observed write outcomes for both counterattack sources."""

import asyncio

from ..core.apiclient import ApiException
from ..model.common import ChangeRarityUnit, DeckListData
from ..model.enums import ePartyType
from ..model.requests import LoadIndexRequest
from ..model.custom import ArenaQueryType
from .arena_support import valid_slots, valid_team
from .arena_training import needs_five_star_change, training_profile


class DeckReadbackError(Exception):
    """Readback diagnostics containing field names, never raw account responses."""


def deck_units(deck):
    if deck is None:
        raise ValueError("未返回进攻队伍")
    values = [getattr(deck, f"unit_id_{i}", None) for i in range(1, 6)]
    invalid = [f"unit_id_{i}" for i, value in enumerate(values, 1)
               if type(value) is not int or value < 0]
    if invalid:
        raise ValueError("进攻队伍缺少有效槽位字段：" + ",".join(invalid))
    return values


async def read_arena_attack_deck(client):
    """Prefer arena/info; missing deck data requires an independent fresh read.

    client.data.deck_list cannot verify a write: DeckUpdateResponse updates that
    local cache from the submitted request, even without echoing server state.
    """
    try:
        info = await client.get_arena_info()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        raise DeckReadbackError(f"arena/info 读取失败（{type(error).__name__}）") from None

    try:
        return deck_units(getattr(info, "attack_deck", None))
    except ValueError:
        pass

    try:
        fresh = await client.request(LoadIndexRequest(carrier="OPPO"))
    except asyncio.CancelledError:
        raise
    except Exception as error:
        raise DeckReadbackError(
            f"arena/info 未返回完整进攻队伍；load/index 读取失败（{type(error).__name__}）"
        ) from None

    decks = [deck for deck in (getattr(fresh, "deck_list", None) or [])
             if getattr(deck, "deck_number", None) == ePartyType.ARENA]
    if len(decks) != 1:
        raise DeckReadbackError("arena/info 未返回完整进攻队伍；load/index 缺少唯一的竞技场进攻队伍")
    try:
        return deck_units(decks[0])
    except ValueError as error:
        raise DeckReadbackError("load/index：" + str(error)) from None


def numbered_decks(decks, numbers, source):
    """Require every requested slot from one response, without silent overwrites."""
    selected = [[deck for deck in (decks or []) if getattr(deck, "deck_number", None) == number]
                for number in numbers]
    invalid = [str(int(number)) for number, matches in zip(numbers, selected) if len(matches) != 1]
    if invalid:
        raise DeckReadbackError(f"{source} 缺少或重复公主竞技场进攻队伍编号：" + ",".join(invalid))
    try:
        return [deck_units(matches[0]) for matches in selected]
    except ValueError as error:
        raise DeckReadbackError(source + "：" + str(error)) from None


async def read_grand_arena_attack_decks(client, count):
    numbers = [getattr(ePartyType, f"GRAND_ARENA_{i + 1}") for i in range(count)]
    try:
        info = await client.get_grand_arena_info()
    except asyncio.CancelledError:
        raise
    except Exception as error:
        raise DeckReadbackError(f"grand_arena/info 读取失败（{type(error).__name__}）") from None

    try:
        return numbered_decks(getattr(info, "attack_deck_list", None), numbers, "grand_arena/info")
    except DeckReadbackError as error:
        primary_reason = str(error)

    try:
        fresh = await client.request(LoadIndexRequest(carrier="OPPO"))
    except asyncio.CancelledError:
        raise
    except Exception as error:
        raise DeckReadbackError(
            f"{primary_reason}；load/index 读取失败（{type(error).__name__}）"
        ) from None
    # Never mix the primary response or local cache with this new snapshot.
    try:
        return numbered_decks(getattr(fresh, "deck_list", None), numbers, "load/index")
    except DeckReadbackError as error:
        raise DeckReadbackError(primary_reason + "；" + str(error)) from None


def bound_to_defenses(groups, defenses, pjjc):
    if not defenses:
        return False
    if pjjc:
        slots = getattr(defenses, 'slots', ())
        if len(defenses) not in (2, 3) or len(groups) != 3 or not valid_slots(slots, len(defenses)):
            return False
        expected = {slot: tuple(sorted(d)) for slot, d in zip(slots, defenses)}
    else:
        expected = {1: tuple(sorted(defenses))}
    targeted = 0
    for slot, entry in enumerate(groups, 1):
        if pjjc and getattr(entry, '_slot', None) != slot:
            return False
        if entry.query_type == ArenaQueryType.PLACEHOLDER:
            if not pjjc or entry._target:
                return False
        elif slot not in expected or getattr(entry, '_target', None) != expected[slot]:
            return False
        else:
            targeted += 1
    return targeted >= 1


async def update_counterattack_deck(task, client, recommendations, pjjc=False, *, defenses=None):
    from ..db.database import db

    groups = recommendations if pjjc else [recommendations]
    if not bound_to_defenses(groups, defenses, pjjc):
        task._warn("编队预检失败：原防守槽位缺失、重复或目标不匹配，仅展示推荐")
        return
    snapshots = [getattr(result, '_training_snapshot', None) for result in groups]
    profile = training_profile(db)
    if (any(snapshot is None for snapshot in snapshots)
            or any(result._profile != profile for result in groups)
            or len({snapshot.fingerprint for snapshot in snapshots}) != 1
            or not snapshots[0].matches(client.data, db)):
        task._warn("编队预检失败：练度或版本已变化，或快照不完整，请重新查询，仅展示推荐")
        return
    teams = [[unit.id for unit in result.atk] for result in groups]
    available = frozenset(uid for uid, unit in client.data.unit.items() if (unit.promotion_level or 0) >= 7)
    if (any(not valid_team(team, available) for team in teams)
            or len({uid for team in teams for uid in team}) != sum(map(len, teams))):
        task._warn("编队预检失败：人数、持有情况、品级或跨队重复不符合要求，仅展示推荐")
        return
    verified_units = snapshots[0].units
    if not all(uid in verified_units for team in teams for uid in team):
        task._warn("编队预检失败：所选角色练度缺失，仅展示推荐")
        return
    teams = [db.deck_sort_unit(team) for team in teams]
    if pjjc:
        for entry in groups:
            label = '凑解，未验证' if entry.query_type == ArenaQueryType.PLACEHOLDER else f'针对防守第{entry._slot}队'
            task._log(f'进攻第{entry._slot}队 → {label}')

    # Filler teams retain their existing stars.
    new_ids = [unit.id for result in groups if result.query_type != ArenaQueryType.PLACEHOLDER
               for unit in result.atk]
    changes = [uid for uid in new_ids if needs_five_star_change(client.data.unit[uid])]
    if changes:
        names = "|".join(db.get_unit_name(uid) for uid in changes)
        try:
            await client.unit_change_rarity([ChangeRarityUnit(unit_id=uid, battle_rarity=5) for uid in changes])
            task._log(f"星级调整：确认成功，将{names}调至5星")
        except asyncio.CancelledError:
            task._warn("星级调整：结果未知（请求已取消），未继续提交编队")
            raise
        except ApiException:
            task._warn("星级调整：服务端返回失败，未继续提交编队")
            return
        except Exception:
            task._warn("星级调整：结果未知，正在读回确认")
            try:
                response = await client.request(LoadIndexRequest(carrier="OPPO"))
                units = {unit.id: unit for unit in (response.unit_list or [])}
                if not all(uid in units and units[uid].unit_rarity == 5
                           and not needs_five_star_change(units[uid]) for uid in changes):
                    task._warn("星级调整：读回未确认全部目标星级，未提交编队；已发生的部分变化不会自动回滚")
                    return
                task._log(f"星级调整：读回确认目标星级已生效，角色：{names}")
            except asyncio.CancelledError:
                raise
            except Exception:
                task._warn("星级调整：读回失败，结果仍未知；未提交编队，不自动重试或回滚")
                return

    if changes and (profile != training_profile(db) or not snapshots[0].matches(client.data, db)):
        task._warn("星级调整后练度或版本已变化，未提交编队，已确认的星级调整不会自动回滚")
        return
    under_rank = [uid for uid in new_ids if client.data.unit[uid].promotion_level < db.equip_max_rank - 1]
    if under_rank:
        task._warn("无品级加成：" + "，".join(db.get_unit_name(uid) for uid in under_rank))

    acknowledged = False
    try:
        if pjjc:
            await client.deck_update_list([
                DeckListData(deck_number=getattr(ePartyType, f"GRAND_ARENA_{entry._slot}"), unit_list=team)
                for entry, team in zip(groups, teams)
            ])
        else:
            await client.deck_update(ePartyType.ARENA, teams[0])
        acknowledged = True
        task._log("编队提交：接口确认成功，正在读回队伍")
    except asyncio.CancelledError:
        task._warn("编队提交：结果未知（请求已取消）；已确认的星级调整不会自动回滚")
        raise
    except ApiException:
        task._warn("编队提交：服务端返回失败；已确认的星级调整不会自动回滚")
        return
    except Exception:
        task._warn("编队提交：结果未知，正在读回确认；不自动重试或回滚")

    try:
        if pjjc:
            observed = await read_grand_arena_attack_decks(client, len(teams))
        else:
            observed = [await read_arena_attack_deck(client)]
        if observed == teams:
            task._log("编队读回：确认目标队伍已生效")
        else:
            task._warn("编队读回：当前队伍与目标不一致，可能存在并发修改；不自动重试或回滚")
    except asyncio.CancelledError:
        raise
    except Exception as error:
        reason = str(error) if isinstance(error, DeckReadbackError) else type(error).__name__
        task._warn("编队读回失败：" + ("提交已确认，当前队伍未验证" if acknowledged else "提交结果仍未知")
                   + "；原因：" + reason)
