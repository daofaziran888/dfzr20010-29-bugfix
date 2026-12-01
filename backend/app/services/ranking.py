"""排名计算领域服务：按积分/成绩排序，确认后向奖项模块颁发同组同名次的候选颁奖凭据。"""
from __future__ import annotations

from typing import Any

from app.services.award import AwardService
from app.services.base import BaseModuleService
from app.store import store


class RankingService(BaseModuleService):
    MODULE = "ranking"
    ENTITY = "排名结果"
    OPERATION_TERM = "确认排名"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "计算依据", "组别分类", "排名规则", "当前排名", "计算时间",
        "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["计算依据", "排名规则", "当前排名"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认排名": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _cross_action_validate(self, entry_id: int, action: str, entry: dict[str, Any]) -> str | None:
        if action == "确认排名":
            event_name = (entry.get("计算依据") or "").strip()
            if event_name:
                events = store.cross_read("sport_event")
                matched_events = [
                    e for e in events if (e.get("项目名称") or "").strip() == event_name
                ]
                if not matched_events:
                    return f"计算依据「{event_name}」对应的赛项不存在"

                # 同名赛项存在多个组别时，排名必须显式标注组别，否则无法界定颁奖范围。
                group = (entry.get("组别分类") or "").strip()
                if not group and len(matched_events) > 1:
                    groups = "、".join(
                        str(e.get("组别分类") or "未分组") for e in matched_events
                    )
                    return (
                        f"赛项「{event_name}」存在多个组别（{groups}），"
                        "确认排名前必须填写组别分类"
                    )

                # 检查是否有足够已确认的成绩记录
                scores = store.cross_read("score_entry")
                confirmed_scores = [
                    s for s in scores
                    if s.get("status") == "已确认"
                    and (s.get("对应场次") or "").strip() == event_name
                ]
                if not confirmed_scores:
                    return f"赛项「{event_name}」暂无已确认成绩，无法生成排名"
        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        """排名确认/更正后，向同赛项同组别同名次的奖项下发候选颁奖凭据。"""
        if action != "确认排名":
            return
        event_name = (entry.get("计算依据") or "").strip()
        if not event_name or not str(entry.get("当前排名") or "").strip():
            return

        # 单组别赛项自动回填组别，保证奖项匹配可按组隔离。
        if not (entry.get("组别分类") or "").strip():
            events = store.cross_read("sport_event")
            matched = [
                e for e in events if (e.get("项目名称") or "").strip() == event_name
            ]
            if len(matched) == 1:
                entry["组别分类"] = (matched[0].get("组别分类") or "").strip()

        # 重新确认已确认排名即视为排名更正，已颁发奖项据此留下单独办理记录。
        source = "排名更正" if old_status == "已确认" else "排名确认"
        AwardService().sync_awards_with_ranking(entry, source=source)
