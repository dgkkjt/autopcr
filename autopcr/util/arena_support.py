"""Pure helpers for counterattack queries; no simulator or account state."""

import heapq
from copy import copy
from itertools import combinations

from ..model.custom import ArenaQueryType, ArenaQueryUnit
from .arena_training import ActualArenaQueryResult


class DefenseTeams(list):
    def __init__(self, teams=(), slots=()):
        super().__init__(teams)
        self.slots = tuple(slots)


def valid_team(team, available):
    return len(team) == 5 and len(set(team)) == 5 and all(
        type(uid) is int and uid > 0 and uid in available for uid in team
    )


def attack_ids(result):
    return tuple(sorted(unit.id for unit in result.atk))


def valid_slots(slots, count):
    return (len(slots) == count and all(type(s) is int and 1 <= s <= 3 for s in slots)
            and len(set(slots)) == count)


def _fill(used, gaps, candidates, blocked):
    if not gaps:
        return ()
    banned = blocked.get(gaps[0], ())
    if len(gaps) == 1:
        return next(((entry,) for entry in candidates
                     if entry[0] not in banned and used.isdisjoint(entry[0])), ())
    free = [entry for entry in candidates if used.isdisjoint(entry[0])]
    for first in free:
        if first[0] in banned:
            continue
        taken = set(first[0])
        for second in free:
            if second[0] not in blocked.get(gaps[1], ()) and taken.isdisjoint(second[0]):
                return first, second
    return ()


def _ranked_product(groups, stop):
    """Best-first search. One bit per team lets us discard all conflicts in one step."""
    if not all(groups):
        return
    conflicts = []
    for group in groups:
        by_unit = {}
        for index, (_, ids) in enumerate(group):
            for uid in ids:
                by_unit[uid] = by_unit.get(uid, 0) | (1 << index)
        conflicts.append(by_unit)

    pending = []

    def push(chosen, masks):
        if not all(masks):
            return
        # Each row is sorted by wins then score. The best remaining choice in
        # each row is an upper bound even if those choices conflict with each other.
        best = chosen + tuple((mask & -mask).bit_length() - 1 for mask in masks)
        selected = [row[j][0] for row, j in zip(groups, best)]
        rank = (-sum(r.query_type == ArenaQueryType.MZQ for r in selected),
                -sum(r._score for r in selected), best)
        heapq.heappush(pending, (rank, chosen, masks))

    push((), tuple((1 << len(group)) - 1 for group in groups))
    while pending:
        if stop and stop.is_set():
            return
        rank, chosen, masks = heapq.heappop(pending)
        if not masks:
            selected = [row[j] for row, j in zip(groups, chosen)]
            yield rank[:2], selected, set().union(*(ids for _, ids in selected))
            continue
        # Either skip the leading team, or bind it and prune the remaining rows.
        push(chosen, (masks[0] & (masks[0] - 1), *masks[1:]))
        i = len(chosen)
        j = rank[2][i]
        ids = groups[i][j][1]
        remaining = list(masks[1:])
        for k, lookup in enumerate(conflicts[i + 1:]):
            for uid in ids:
                remaining[k] &= ~lookup.get(uid, 0)
        push((*chosen, j), tuple(remaining))


def select_teams(groups, defenses, slots, available, fillers=(), *, allow_partial=False,
                 limit=9, stop=None, blocked=None):
    """Rank whole plans. Only fill vacant positions, never shift an assigned team."""
    known = valid_slots(slots, len(groups))
    positions = slots if known else tuple(range(1, len(groups) + 1))
    rows = []
    for i, candidates in enumerate(groups):
        unique = {}
        for result in sorted(candidates, key=lambda r: (r.query_type == ArenaQueryType.MZQ, r._score),
                             reverse=True):
            ids = attack_ids(result)
            if valid_team(ids, available) and result._target == tuple(sorted(defenses[i])):
                unique.setdefault(ids, result)
        rows.append([(r, ids) for ids, r in unique.items()])
    if len(groups) == 1:
        return [[r] for r, _ in rows[0][:limit]]
    sources = {}
    for team, origin in fillers:
        if valid_team(team, available):
            sources.setdefault(tuple(sorted(team)), origin)
    spare = list(sources.items())
    minimum = 1 if allow_partial else len(groups)
    for size in range(len(groups), minimum - 1, -1):
        if len(spare) < 3 - size or len(available) < 15:
            continue
        plans = []
        for assigned in combinations(range(len(groups)), size):
            gaps = sorted({1, 2, 3}.difference(positions[i] for i in assigned))
            taken = 0
            for rank, selected, used in _ranked_product([rows[i] for i in assigned], stop):
                choices = _fill(used, gaps, spare, blocked or {})
                if len(choices) != 3 - size:
                    continue
                plan = [None, None, None]
                for i, (result, _) in zip(assigned, selected):
                    slot = positions[i]
                    entry = copy(result)
                    entry._slot = slot if known else None
                    plan[slot - 1] = entry
                for slot, (ids, origin) in zip(gaps, choices):
                    entry = ActualArenaQueryResult(
                        atk=[ArenaQueryUnit(id=uid, star=0, equip=False) for uid in ids],
                        query_type=ArenaQueryType.PLACEHOLDER)
                    entry._slot = slot if known else None
                    entry._notes = (origin,)
                    plan[slot - 1] = entry
                plans.append((rank, plan))
                taken += 1
                if taken >= limit:
                    break
        if plans:
            return [plan for _, plan in sorted(plans, key=lambda pair: pair[0])[:limit]]
    return []
