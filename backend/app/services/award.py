"""奖项设置领域服务：按候选颁奖凭据确认奖项，并把排名确认/更正与颁发衔接留痕。

颁奖凭据（奖项详情中的「颁奖依据」）始终指向同一条已确认排名记录：
- 未签发的奖项随排名确认/更正自动刷新颁发对象与凭据；
- 已颁发（已确认）的奖项不再改写登记对象，排名更正只追加「更正记录」；
- 匹配严格限定在同一赛项、同一组别、同一名次，同名奖项互不影响。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService
from app.store import store

# 名称中没有显式名次字段时，按这些关键词推断颁发名次
_RANK_KEYWORDS = [
    ("冠军", "1"),
    ("亚军", "2"),
    ("季军", "3"),
]
# 仍待排名填补的占位颁发对象
PENDING_OBJECTS = {"", "待定", "待评选", "待确定", "待排名"}


class AwardService(BaseModuleService):
    MODULE = "award"
    ENTITY = "奖项"
    OPERATION_TERM = "确认奖项"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "奖项名称", "奖励类别", "颁发对象", "关联赛项", "组别分类",
        "颁发名次", "颁奖顺序", "颁奖依据", "登记编号", "负责人",
        "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["奖项名称", "奖励类别", "颁发对象"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认奖项": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    # ------------------------------------------------------------------
    # 推断辅助：从奖项记录解析赛项/组别/名次
    # ------------------------------------------------------------------
    @staticmethod
    def infer_event(award: dict[str, Any]) -> str:
        event = (award.get("关联赛项") or "").strip()
        if event:
            return event
        name = (award.get("奖项名称") or "").strip()
        for keyword in ("冠军", "亚军", "季军"):
            if keyword in name:
                return name.split(keyword, 1)[0].strip()
        return ""

    @staticmethod
    def infer_place(award: dict[str, Any]) -> str:
        place = str(award.get("颁发名次") or "").strip()
        if place:
            return place
        name = str(award.get("奖项名称") or "")
        for keyword, rank in _RANK_KEYWORDS:
            if keyword in name:
                return rank
        return ""

    @staticmethod
    def _resolve_group(award: dict[str, Any]) -> str:
        group = str(award.get("组别分类") or "").strip()
        if group:
            return group
        event = AwardService.infer_event(award)
        if not event:
            return ""
        # 活跃事务内通过同一连接读取，避免读不到未提交的赛项/排名变更。
        events = store.read_current("sport_event")
        matches = [e for e in events if (e.get("项目名称") or "").strip() == event]
        # 赛项唯一时可安全回填组别；存在同名多组别时必须显式区分，不能猜。
        if len(matches) == 1:
            return str(matches[0].get("组别分类") or "").strip()
        return ""

    # ------------------------------------------------------------------
    # 排名侧：解析某条排名记录所属组别
    # ------------------------------------------------------------------
    @staticmethod
    def resolve_ranking_group(ranking: dict[str, Any]) -> str:
        group = str(ranking.get("组别分类") or "").strip()
        if group:
            return group
        event = (ranking.get("计算依据") or "").strip()
        events = store.read_current("sport_event")
        matches = [e for e in events if (e.get("项目名称") or "").strip() == event]
        if len(matches) == 1:
            return str(matches[0].get("组别分类") or "").strip()
        return ""

    # ------------------------------------------------------------------
    # 核心匹配：同赛项 + 同组别 + 同名次
    # ------------------------------------------------------------------
    @staticmethod
    def find_ranking_for_award(
        award: dict[str, Any],
        rankings: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        event = AwardService.infer_event(award)
        place = AwardService.infer_place(award)
        if not event or not place:
            return None
        group = AwardService._resolve_group(award)
        if rankings is None:
            rankings = store.cross_read("ranking")

        candidates = [
            r for r in rankings
            if (r.get("计算依据") or "").strip() == event
            and str(r.get("当前排名") or "").strip() == place
            and r.get("status") == "已确认"
        ]
        if not candidates:
            return None
        if group:
            # 同名赛项存在多个组别时，未标注组别的排名归属有歧义，不能采用；
            # 只有明确落在本组的唯一排名才是有效凭据。
            events = store.read_current("sport_event")
            ambiguous = len([
                e for e in events
                if (e.get("项目名称") or "").strip() == event
            ]) > 1
            if ambiguous:
                scoped = [
                    r for r in candidates
                    if AwardService.resolve_ranking_group(r) == group
                ]
            else:
                # 单组别赛项：未标注组别的历史排名同样有效。
                scoped = [
                    r for r in candidates
                    if not AwardService.resolve_ranking_group(r)
                    or AwardService.resolve_ranking_group(r) == group
                ]
            if not scoped:
                return None
        else:
            if len(candidates) > 1:
                # 同名赛项多组别且奖项未标明组别，归属无法界定，不做猜测。
                return None
            scoped = candidates
        # 同组同名次可能留存多版已确认排名，id 最大的一条为当前有效依据。
        return max(scoped, key=lambda r: int(r.get("id", 0)))

    @staticmethod
    def build_credential(ranking: dict[str, Any]) -> dict[str, Any]:
        return {
            "排名编号": ranking.get("id"),
            "计算依据": (ranking.get("计算依据") or "").strip(),
            "组别分类": AwardService.resolve_ranking_group(ranking),
            "当前排名": str(ranking.get("当前排名") or "").strip(),
            "颁发对象": (ranking.get("排名规则") or "").strip(),
            "登记编号": ranking.get("登记编号"),
            "办理时间": datetime.now().isoformat(timespec="seconds"),
        }

    @staticmethod
    def _append_history(award: dict[str, Any], credential: dict[str, Any],
                        source: str) -> None:
        history = award.setdefault("依据历史", [])
        history.append({"来源": source, **credential})

    @staticmethod
    def _append_correction(award: dict[str, Any], credential: dict[str, Any],
                           old_object: str) -> None:
        corrections = award.setdefault("更正记录", [])
        corrections.append({
            "原颁发对象": old_object,
            "更正后对象": credential["颁发对象"],
            "来源": "排名更正",
            **credential,
        })

    # ------------------------------------------------------------------
    # 排名确认/更正入口：把一条已确认排名同步到匹配奖项
    # ------------------------------------------------------------------
    def sync_awards_with_ranking(self, ranking: dict[str, Any],
                                 source: str = "排名确认") -> list[dict[str, Any]]:
        event = (ranking.get("计算依据") or "").strip()
        place = str(ranking.get("当前排名") or "").strip()
        if not event or not place or ranking.get("status") != "已确认":
            return []

        ranking_group = self.resolve_ranking_group(ranking)
        with store.edit("award"):
            # 嵌套事务里重新读取会拿到排名模块的旧快照（本次更正尚未提交），
            # 因此用入参的当前排名覆盖同 id 记录，保证匹配基于最新状态。
            rankings = [
                r for r in store.read_current("ranking")
                if r.get("id") != ranking.get("id")
            ]
            rankings.append(ranking)
            awards = store.rows("award")
            affected: list[dict[str, Any]] = []
            for award in awards:
                if self.infer_event(award) != event or self.infer_place(award) != place:
                    continue
                award_group = self._resolve_group(award)
                # 严格同组：明确标注了其他组别的奖项不受本次排名影响。
                if award_group and ranking_group and award_group != ranking_group:
                    continue
                matched = self.find_ranking_for_award(award, rankings)
                if matched is None or matched.get("id") != ranking.get("id"):
                    # 本次排名不是该奖项当前有效依据（别的组别/更早版本），跳过。
                    continue
                credential = self.build_credential(ranking)
                new_object = credential["颁发对象"]

                if award.get("status") == "已确认":
                    # 已颁发奖项：登记对象与凭据冻结，仅当对象确有变化时单独留痕。
                    old_object = (award.get("颁发对象") or "").strip()
                    if old_object != new_object:
                        self._append_correction(award, credential, old_object)
                        award["abnormal"] = True
                else:
                    if not award.get("关联赛项"):
                        award["关联赛项"] = event
                    if not award.get("组别分类") and credential["组别分类"]:
                        award["组别分类"] = credential["组别分类"]
                    if not award.get("颁发名次"):
                        award["颁发名次"] = place
                    award["颁发对象"] = new_object
                    award["颁奖依据"] = credential
                    self._append_history(award, credential, source)
                affected.append(award)
            return affected

    # ------------------------------------------------------------------
    # 创建后：若同组同名次排名已确认，立即挂接候选颁奖凭据
    # ------------------------------------------------------------------
    def _cross_create_post(self, entry: dict[str, Any], values: dict[str, Any]) -> None:
        ranking = self.find_ranking_for_award(entry)
        if ranking is None or entry.get("status") == "已确认":
            return
        credential = self.build_credential(ranking)
        if not entry.get("关联赛项"):
            entry["关联赛项"] = credential["计算依据"]
        if not entry.get("组别分类") and credential["组别分类"]:
            entry["组别分类"] = credential["组别分类"]
        if not entry.get("颁发名次"):
            entry["颁发名次"] = credential["当前排名"]
        entry["颁发对象"] = credential["颁发对象"]
        entry["颁奖依据"] = credential
        self._append_history(entry, credential, "排名确认")

    # ------------------------------------------------------------------
    # 签发校验：确认奖项必须能对上同一次领奖依据
    # ------------------------------------------------------------------
    def _check_credential(self, entry: dict[str, Any]) -> str | None:
        ranking = self.find_ranking_for_award(entry)
        if ranking is None:
            event = self.infer_event(entry) or "未关联"
            place = self.infer_place(entry)
            return (
                f"奖项「{entry.get('奖项名称')}」缺少可查的候选颁奖凭据"
                f"（赛项「{event}」第 {place or '?'} 名暂无匹配的已确认排名），无法签发"
            )
        credential = self.build_credential(ranking)
        stored = entry.get("颁奖依据")
        if stored and stored.get("排名编号") != ranking.get("id"):
            return (
                f"奖项「{entry.get('奖项名称')}」登记的颁奖依据（排名 {stored.get('排名编号')}）"
                f"与当前同赛项同组别同名次排名（{ranking.get('id')}）不一致，"
                "请先依据最新排名接续处理"
            )
        current_object = (entry.get("颁发对象") or "").strip()
        if current_object not in PENDING_OBJECTS and current_object != credential["颁发对象"]:
            return (
                f"奖项「{entry.get('奖项名称')}」颁发对象「{current_object}」"
                f"与颁奖依据「{credential['颁发对象']}」不一致，无法签发"
            )
        return None

    def _cross_action_validate(self, entry_id: int, action: str,
                               entry: dict[str, Any]) -> str | None:
        if action in ("提交确认", "确认奖项"):
            return self._check_credential(entry)
        return None

    def _cross_action_post(self, entry_id: int, action: str, entry: dict[str, Any],
                           old_status: str) -> None:
        """签发时把奖项固化到当前候选颁奖凭据，保证各环节指向同一次领奖依据。"""
        if action not in ("提交确认", "确认奖项"):
            return
        ranking = self.find_ranking_for_award(entry)
        if ranking is None:
            return
        credential = self.build_credential(ranking)
        event = self.infer_event(entry)
        if not entry.get("关联赛项"):
            entry["关联赛项"] = event
        if not entry.get("组别分类") and credential["组别分类"]:
            entry["组别分类"] = credential["组别分类"]
        if not entry.get("颁发名次"):
            entry["颁发名次"] = credential["当前排名"]
        if (entry.get("颁发对象") or "").strip() in PENDING_OBJECTS:
            entry["颁发对象"] = credential["颁发对象"]
        if not entry.get("颁奖依据"):
            entry["颁奖依据"] = credential
            self._append_history(entry, credential, "奖项签发")
