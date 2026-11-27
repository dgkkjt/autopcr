from ..modulebase import *
from ..config import ConditionalExecutionWrapper, ConditionalNotExecutionClient
from ...core.pcrclient import pcrclient
from ...core.apiclient import apiclient
from ...model.error import *
from ...db.database import db
from ...model.enums import eMissionStatusType
from .hatsune import hatsune_h_sweep, all_in_hatsune, prepare_event_quest
from .autosweep import (
    lazy_normal_sweep, smart_hard_sweep, smart_shiori_sweep,
    mirai_very_hard_sweep, mirai_sp1_h_sweep, mirai_sp1_shiori_sweep,
    smart_very_hard_sweep, smart_sweep, last_normal_quest_sweep,
)


@description('先按既有配置执行扫荡，次数不足时再强制启用任务并忽略执行时间条件，仍完不成则优先扫荡最新活动的最后一张普图或者最新n图。补足职能券任务次数后停止。')
@name('完成职能券任务')
@default(True)
@tag_stamina_consume
class role_mission_get(Module):
    first_order = [
        lazy_normal_sweep,
        smart_very_hard_sweep,
        hatsune_h_sweep,
        smart_sweep,
        mirai_very_hard_sweep,
        smart_hard_sweep,
        smart_shiori_sweep,
        mirai_sp1_h_sweep,
        mirai_sp1_shiori_sweep,
        last_normal_quest_sweep,
        all_in_hatsune,
    ]

    second_order = [
        smart_very_hard_sweep,
        hatsune_h_sweep,
        smart_sweep,
        mirai_very_hard_sweep,
        smart_hard_sweep,
        smart_shiori_sweep,
        mirai_sp1_h_sweep,
        mirai_sp1_shiori_sweep,
        all_in_hatsune,
    ]

    async def get_target_quest(self, client: pcrclient) -> int:
        events = db.get_active_event()
        if events:
            event_id = max(event.event_id for event in events)
            await prepare_event_quest(client, event_id)
            event_quests = client.data.hatsune_quest_dict.get(event_id, {})
            for quest_id in reversed(db.get_event_normal_quests(event_id)):
                if quest_id in event_quests and event_quests[quest_id].clear_flag == 3:
                    return quest_id

        for quest_id, quest in sorted(db.normal_quest_data.items(), reverse=True):
            if db.parse_time(quest.start_time) <= apiclient.datetime and client.data.is_quest_sweepable(quest_id):
                return quest_id
        return 0

    async def get_mission(self, client: pcrclient, mission_id: int):
        top = await client.mission_index()
        missions = [mission for mission in top.missions if mission.mission_id == mission_id]
        if len(missions) > 1:
            raise ValueError("职能券任务不唯一！")
        return missions[0] if missions else None

    async def receive_reward(self, client: pcrclient):
        response = await client.mission_receive(1)
        reward = await client.serialize_reward_summary(response.rewards)
        self._log("领取了职能券任务奖励，获得了:\n" + reward)

    async def do_task(self, client: pcrclient):
        mission_data = db.VIP_mission
        if mission_data is None:
            raise ValueError("未找到职能券任务！")

        mission_id = mission_data.daily_mission_id
        target = mission_data.condition_num
        mission = await self.get_mission(client, mission_id)
        if mission:
            if mission.mission_status == eMissionStatusType.AlreadyReceive:
                raise SkipError("职能券任务已领取")
            if mission.mission_status == eMissionStatusType.EnableReceive:
                await self.receive_reward(client)
                return
            if mission.mission_status != eMissionStatusType.NoClear:
                self._warn("职能券任务当前无法领取")
                return

        progress = (mission.clear_num or 0) if mission else 0
        with client.override_config({'quest_skip_remaining': max(0, target - progress)}):
            def get_remaining() -> int:
                remaining = client.quest_skip_remaining
                if remaining is None:
                    raise RuntimeError("职能券任务扫荡次数未初始化")
                return remaining

            async def refresh_progress() -> bool:
                nonlocal progress
                current = await self.get_mission(client, mission_id)
                if current and current.mission_status == eMissionStatusType.EnableReceive:
                    await self.receive_reward(client)
                    return True
                if current and current.mission_status == eMissionStatusType.AlreadyReceive:
                    self._log("职能券任务已领取")
                    return True
                progress = (current.clear_num or 0) if current else 0
                client.set_quest_skip_remaining(max(0, target - progress))
                return False

            for force, order in [(False, self.first_order), (True, self.second_order)]:
                if get_remaining() <= 0:
                    break
                for module in order:
                    if get_remaining() <= 0:
                        break
                    sweep = module(self._parent)
                    if force:
                        sweep.config_overrides[sweep.key] = True
                        for key, config in sweep.config.items():
                            if isinstance(config, ConditionalNotExecutionClient):
                                sweep.config_overrides[key] = []
                            elif isinstance(config, ConditionalExecutionWrapper):
                                sweep.config_overrides[key] = ['总是执行']

                    before = get_remaining()
                    with client.override_config({'quest_skip_no_stamina': False}):
                        result = await sweep.do_from(client)
                        clear_count = before - get_remaining()
                        if clear_count or client.quest_skip_no_stamina:
                            msg = f"{sweep.name}: 扫荡{clear_count}次"
                            if client.quest_skip_no_stamina:
                                msg += "，体力不足"
                            self._log(msg)
                    if result.status == eResultStatus.PANIC:
                        raise PanicError(f"{sweep.name}执行失败: {result.log}")
                    if result.status == eResultStatus.ERROR:
                        raise ValueError(f"{sweep.name}执行失败: {result.log}")
                    if clear_count and await refresh_progress():
                        return

            if get_remaining() > 0:
                quest_id = await self.get_target_quest(client)
                if not quest_id:
                    self._log("没有可扫荡的活动普图或N图")
                else:
                    while get_remaining() > 0:
                        previous_progress = progress
                        _, clear_count, no_stamina = await client.quest_skip_aware(
                            quest_id, get_remaining(), recover=False
                        )
                        self._log(f"{db.get_quest_name(quest_id)}: 扫荡{clear_count}次")
                        if await refresh_progress():
                            return
                        if no_stamina or progress <= previous_progress:
                            break

            self._warn(f"职能券任务奖励未领取（服务端进度 {progress}/{target}）")
