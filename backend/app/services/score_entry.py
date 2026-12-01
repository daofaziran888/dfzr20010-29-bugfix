"""成绩录入领域服务：录入成绩后自动触发排名重算。"""
from __future__ import annotations

from typing import Any

from app.services.award import AwardService
from app.services.base import BaseModuleService
from app.store import store


class ScoreEntryService(BaseModuleService):
    MODULE = "score_entry"
    ENTITY = "成绩记录"
    OPERATION_TERM = "录入成绩"
    ACTION_HOLD = None
    LIST_FIELDS = ["对应场次", "参赛方", "得分", "排名", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["对应场次", "参赛方", "得分"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"录入成绩": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_create_validate(self, values: dict[str, Any]) -> str | None:
        match_name = (values.get("对应场次") or "").strip()
        if match_name:
            match_slots = store.cross_read("match_slot")
            match = next((m for m in match_slots if str(m.get("id", "")) == match_name
                         or m.get("所属赛项") == match_name), None)
            if match is None:
                return f"对应场次「{match_name}」不存在"

        # 校验参赛方是否有合法运动员
        participant = (values.get("参赛方") or "").strip()
        if participant:
            athletes = store.cross_read("athlete")
            athlete_match = next(
                (a for a in athletes
                 if (a.get("姓名") or "").strip() == participant
                 and a.get("status") == "已确认"),
                None
            )
            if athlete_match is None:
                return f"参赛方「{participant}」不存在或尚未确认"

        # 校验得分是否为有效数字
        score = (values.get("得分") or "").strip()
        if score:
            try:
                float(score)
            except ValueError:
                return f"得分「{score}」不是有效数字"

        return None

    def _cross_action_validate(self, entry_id: int, action: str, entry: dict[str, Any]) -> str | None:
        if action == "录入成绩":
            # Check if entry has been frozen by protest action
            if entry.get("frozen_by_protest"):
                return f"成绩记录已被申诉「{entry.get('frozen_by_protest')}」冻结，无法修改"

            match_name = (entry.get("对应场次") or "").strip()
            if match_name:
                match_slots = store.cross_read("match_slot")
                confirmed_matches = [m for m in match_slots
                                    if m.get("status") == "已确认"
                                    and (m.get("所属赛项") == match_name
                                         or str(m.get("id")) == match_name
                                         or m.get("对阵双方") == match_name)]
                if not confirmed_matches:
                    any_matches = [m for m in match_slots
                                  if m.get("所属赛项") == match_name]
                    if not any_matches:
                        return f"对应场次「{match_name}」不存在"
                    else:
                        return f"对应场次「{match_name}」尚未发布赛程"

            # 校验选手是否属于该赛项
            if match_name:
                participant = (entry.get("参赛方") or "").strip()
                if participant:
                    athletes = store.cross_read("athlete")
                    athlete = next(
                        (a for a in athletes
                         if (a.get("姓名") or "").strip() == participant),
                        None
                    )
                    if athlete:
                        athlete_event = (athlete.get("报名项目") or "").strip()
                        if athlete_event and athlete_event != match_name:
                            return f"运动员「{participant}」报名项目为「{athlete_event}」，与场次「{match_name}」不匹配"

        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        """成绩确认后自动触发排名重算。"""
        if action == "录入成绩":
            match_name = (entry.get("对应场次") or "").strip()
            if match_name:
                self._trigger_ranking_recalc(match_name)

    def _trigger_ranking_recalc(self, event_name: str) -> None:
        """根据当前确认成绩重新计算并更新排名记录。"""
        score_entries = [
            s for s in store.rows("score_entry")
            if s.get("status") == "已确认"
            and (s.get("对应场次") or "").strip() == event_name.strip()
        ]
        if not score_entries:
            return

        # 查找赛项类型决定排序方式
        events = store.cross_read("sport_event")
        same_name_events = [
            e for e in events if (e.get("项目名称") or "").strip() == event_name.strip()
        ]
        event = same_name_events[0] if same_name_events else None
        # 仅当赛项名称唯一时自动界定组别；同名多组别需人工在排名确认时标注。
        event_group = (
            str(event.get("组别分类") or "").strip()
            if event and len(same_name_events) == 1 else ""
        )
        reverse = not any(kw in event_name for kw in ["跑", "接力", "游泳", "跳水"])

        ranked = sorted(
            score_entries,
            key=lambda x: float(str(x.get("得分", "0")).strip() or "0"),
            reverse=reverse,
        )

        # Persist ranking changes in a separate transaction
        with store.edit("ranking"):
            rankings = store.rows("ranking")
            # 仅替换本赛项、本组别的旧排名；同名多组别且组别不明时不删除其他组记录。
            if event_group:
                rankings[:] = [
                    r for r in rankings
                    if not (
                        (r.get("计算依据") or "").strip() == event_name.strip()
                        and str(r.get("组别分类") or "").strip() == event_group
                    )
                ]
            else:
                rankings[:] = [
                    r for r in rankings
                    if (r.get("计算依据") or "").strip() != event_name.strip()
                ]

            # Upsert new rankings
            for idx, se in enumerate(ranked):
                participant = (se.get("参赛方") or "").strip()
                score = (se.get("得分") or "").strip()
                existing = next(
                    (r for r in rankings
                     if (r.get("计算依据") or "").strip() == event_name.strip()
                     and str(r.get("组别分类") or "").strip() == event_group
                     and (r.get("排名规则") or "").strip() == participant.strip()),
                    None
                )
                if existing:
                    existing["当前排名"] = str(idx + 1)
                    existing["组别分类"] = event_group
                    existing["status"] = "已确认"
                    existing["pending"] = False
                else:
                    new_id = max((int(r.get("id", 0)) for r in rankings), default=0) + 1
                    rankings.append({
                        "id": new_id,
                        "status": "已确认",
                        "pending": False,
                        "abnormal": False,
                        "计算依据": event_name,
                        "组别分类": event_group,
                        "排名规则": participant,
                        "当前排名": str(idx + 1),
                        "计算时间": "自动触发",
                        "登记编号": f"RANK-{new_id:04d}",
                        "负责人": "系统自动",
                        "生效版本": "v1.0",
                        "备注说明": f"成绩录入后自动计算，得分={score}",
                    })

        # 自动重算同样要把候选颁奖凭据同步给同组同名次的未签发奖项。
        # 同名多组别且组别无法自动界定时不做联动，避免把无组别排名误配到某个组的奖项。
        if event_group:
            award_service = AwardService()
            refreshed = store.cross_read("ranking")
            for ranking in refreshed:
                if (ranking.get("计算依据") or "").strip() == event_name.strip() \
                        and str(ranking.get("组别分类") or "").strip() == event_group \
                        and ranking.get("status") == "已确认":
                    award_service.sync_awards_with_ranking(ranking, source="成绩更正")

        # Update score entry rankings too
        for idx, se in enumerate(ranked):
            se["排名"] = str(idx + 1)