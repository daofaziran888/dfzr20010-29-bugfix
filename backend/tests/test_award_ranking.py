"""奖项与排名衔接测试：候选颁奖凭据、同组隔离、排名更正留痕、签发校验。"""
from __future__ import annotations

import importlib
import os
import sys
from unittest.mock import patch

import pytest


@pytest.fixture
def fresh_store(tmp_path):
    """为每个测试创建独立的临时数据库。"""
    db_path = str(tmp_path / "test.sqlite3")

    for key in list(sys.modules):
        if key.startswith("app.") or key == "app":
            del sys.modules[key]

    with patch.dict(os.environ, {"WORKBENCH_DB": db_path}):
        import app.store as mod_store
        mod_store.store = mod_store.Store()

        names = [
            "athlete", "award", "certificate", "contingency", "equipment",
            "legacy", "match_slot", "media_broadcast", "protest", "ranking",
            "referee", "score_entry", "sport_event", "summary", "team_roster",
            "timeline", "venue_plan", "volunteer",
        ]
        for n in names:
            importlib.reload(importlib.import_module(f"app.services.{n}"))
        importlib.reload(importlib.import_module("app.services"))

        yield mod_store.store


def _add_event(store, event_id, name, group):
    with store.edit("sport_event"):
        store.rows("sport_event").append({
            "id": event_id, "status": "已确认", "pending": False, "abnormal": False,
            "项目名称": name, "组别分类": group,
            "场地需求": "主体育场", "裁判人数": "1",
            "登记编号": f"SPOR-{event_id:04d}", "负责人": "测试",
            "生效版本": "v1.0", "备注说明": group,
        })


def _seed_confirmed_score(store, event, participant, score):
    """登记一条已确认成绩，满足排名确认对成绩依据的校验。"""
    with store.edit("score_entry"):
        rows = store.rows("score_entry")
        new_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1
        rows.append({
            "id": new_id, "status": "已确认", "pending": False, "abnormal": False,
            "对应场次": event, "参赛方": participant, "得分": score, "排名": "",
            "登记编号": f"SCOR-{new_id:04d}", "负责人": "测试",
            "生效版本": "v1.0", "备注说明": "测试成绩",
        })


def _make_ranking(rank_svc, event, group, participant, place, store=None):
    if store is not None:
        _seed_confirmed_score(store, event, participant, "9.90")
    entry, missing = rank_svc.create_entry({
        "计算依据": event,
        "组别分类": group,
        "排名规则": participant,
        "当前排名": place,
    })
    assert entry is not None, missing
    return entry


def _make_champion_award(award_svc, event, group):
    entry, missing = award_svc.create_entry({
        "奖项名称": "冠军",
        "奖励类别": "金牌",
        "颁发对象": "待定",
        "关联赛项": event,
        "组别分类": group,
        "颁发名次": "1",
    })
    assert entry is not None, missing
    return entry


# 独立赛项，避免与种子数据中的男子100米排名叠加
EVENT = "测试锦标赛100米"


class TestAwardRankingCredential:
    """排名确认入口报成功后，奖项详情必须真正更新并保留可查凭据。"""

    def test_01_ranking_confirm_persists_award_object_and_credential(self, fresh_store):
        from app.services.ranking import RankingService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        rank_svc, award_svc = RankingService(), AwardService()
        ranking = _make_ranking(rank_svc, EVENT, "成年组", "王飞人", "1", store)
        award = _make_champion_award(award_svc, EVENT, "成年组")

        ok, msg = rank_svc.run_action(ranking["id"], "确认排名")
        assert ok is not None, msg

        refreshed = store.find("award", award["id"])
        assert refreshed["颁发对象"] == "王飞人"
        assert refreshed["颁奖依据"] is not None
        assert refreshed["颁奖依据"]["排名编号"] == ranking["id"]
        assert refreshed["颁奖依据"]["计算依据"] == EVENT
        assert refreshed["颁奖依据"]["组别分类"] == "成年组"
        assert refreshed["颁奖依据"]["当前排名"] == "1"
        assert refreshed["颁奖依据"]["颁发对象"] == "王飞人"
        assert refreshed["依据历史"][0]["来源"] == "排名确认"

    def test_02_award_created_after_ranking_attaches_existing_credential(self, fresh_store):
        """排名先确认、奖项后登记时，创建即挂接已有候选颁奖凭据。"""
        from app.services.ranking import RankingService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        rank_svc, award_svc = RankingService(), AwardService()
        ranking = _make_ranking(rank_svc, EVENT, "成年组", "王飞人", "1", store)
        rank_svc.run_action(ranking["id"], "确认排名")

        award = _make_champion_award(award_svc, EVENT, "成年组")
        refreshed = store.find("award", award["id"])
        assert refreshed["颁发对象"] == "王飞人"
        assert refreshed["颁奖依据"]["排名编号"] == ranking["id"]

    def test_03_cannot_issue_award_without_matching_ranking(self, fresh_store):
        """没有同赛项同组别同名次排名时，签发请求必须被拒绝。"""
        from app.services.award import AwardService

        award_svc = AwardService()
        award = _make_champion_award(award_svc, "不存在的赛项", "成年组")

        ok, msg = award_svc.run_action(award["id"], "提交确认")
        assert ok is None
        assert "候选颁奖凭据" in msg

        ok, msg = award_svc.run_action(award["id"], "确认奖项")
        assert ok is None
        assert "候选颁奖凭据" in msg


class TestSameNameAwardGroupIsolation:
    """两张同名冠军奖来自不同组别，更新只能命中同赛项同组别同名次的排名。"""

    def test_04_same_named_champions_are_group_isolated(self, fresh_store):
        from app.services.ranking import RankingService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        _add_event(store, 7, EVENT, "青年组")
        rank_svc, award_svc = RankingService(), AwardService()

        adult_ranking = _make_ranking(rank_svc, EVENT, "成年组", "A", "1", store)
        adult_award = _make_champion_award(award_svc, EVENT, "成年组")
        youth_award = _make_champion_award(award_svc, EVENT, "青年组")

        rank_svc.run_action(adult_ranking["id"], "确认排名")
        adult = store.find("award", adult_award["id"])
        youth = store.find("award", youth_award["id"])
        assert adult["颁发对象"] == "A"
        assert youth["颁发对象"] == "待定"  # 别的组排名不能改变本奖项
        assert youth["颁奖依据"] is None

        # 青年组自己的排名确认后才更新青年组奖项
        youth_ranking = _make_ranking(rank_svc, EVENT, "青年组", "C", "1", store)
        rank_svc.run_action(youth_ranking["id"], "确认排名")
        youth = store.find("award", youth_award["id"])
        adult = store.find("award", adult_award["id"])
        assert youth["颁发对象"] == "C"
        assert youth["颁奖依据"]["组别分类"] == "青年组"
        assert adult["颁发对象"] == "A"

    def test_05_ranking_confirm_requires_group_when_event_name_duplicated(self, fresh_store):
        from app.services.ranking import RankingService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        _add_event(store, 7, EVENT, "青年组")
        rank_svc = RankingService()
        ranking, missing = rank_svc.create_entry({
            "计算依据": EVENT, "排名规则": "X", "当前排名": "1",
        })
        assert ranking is not None, missing
        ok, msg = rank_svc.run_action(ranking["id"], "确认排名")
        assert ok is None
        assert "组别分类" in msg


class TestRankingCorrectionAndIssuance:
    """为 A 发起颁发未签字时更正第一名为 B；已颁发奖项更正只单独留痕。"""

    def test_06_correction_before_signature_refreshes_unissued_award(self, fresh_store):
        from app.services.ranking import RankingService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        rank_svc, award_svc = RankingService(), AwardService()
        ranking = _make_ranking(rank_svc, EVENT, "成年组", "A", "1", store)
        award = _make_champion_award(award_svc, EVENT, "成年组")
        rank_svc.run_action(ranking["id"], "确认排名")

        # 发起颁发（提交确认），尚未签字
        ok, msg = award_svc.run_action(award["id"], "提交确认")
        assert ok is not None, msg
        assert store.find("award", award["id"])["status"] == "待确认"

        # 排名更正：第一名 A -> B，重新确认
        with store.edit("ranking"):
            store.find("ranking", ranking["id"])["排名规则"] = "B"
        ok, msg = rank_svc.run_action(ranking["id"], "确认排名")
        assert ok is not None, msg

        refreshed = store.find("award", award["id"])
        assert refreshed["颁发对象"] == "B"
        assert refreshed["颁奖依据"]["颁发对象"] == "B"
        assert refreshed["颁奖依据"]["排名编号"] == ranking["id"]
        assert len(refreshed["依据历史"]) == 2
        assert refreshed["依据历史"][-1]["来源"] == "排名更正"

        # 同组奖项下一步可以依据 B 完成签发
        ok, msg = award_svc.run_action(award["id"], "确认奖项")
        assert ok is not None, msg
        issued = store.find("award", award["id"])
        assert issued["status"] == "已确认"
        assert issued["颁发对象"] == "B"
        assert issued["颁奖依据"]["颁发对象"] == "B"

    def test_07_correction_after_issuance_keeps_object_and_logs_separately(self, fresh_store):
        from app.services.ranking import RankingService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        rank_svc, award_svc = RankingService(), AwardService()
        ranking = _make_ranking(rank_svc, EVENT, "成年组", "A", "1", store)
        award = _make_champion_award(award_svc, EVENT, "成年组")
        rank_svc.run_action(ranking["id"], "确认排名")
        award_svc.run_action(award["id"], "确认奖项")

        # 颁发完成后排名更正 A -> D
        with store.edit("ranking"):
            store.find("ranking", ranking["id"])["排名规则"] = "D"
        rank_svc.run_action(ranking["id"], "确认排名")

        issued = store.find("award", award["id"])
        # 登记对象与签发依据冻结，仍可查
        assert issued["颁发对象"] == "A"
        assert issued["颁奖依据"]["颁发对象"] == "A"
        assert issued["status"] == "已确认"
        # 更正有单独办理记录
        assert len(issued["更正记录"]) == 1
        correction = issued["更正记录"][0]
        assert correction["原颁发对象"] == "A"
        assert correction["更正后对象"] == "D"
        assert correction["来源"] == "排名更正"
        assert correction["当前排名"] == "1"
        assert issued["abnormal"] is True

    def test_08_repeated_confirm_with_same_winner_adds_no_correction(self, fresh_store):
        """已颁发奖项在冠军未变时重复确认排名，不应制造更正记录。"""
        from app.services.ranking import RankingService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        rank_svc, award_svc = RankingService(), AwardService()
        ranking = _make_ranking(rank_svc, EVENT, "成年组", "A", "1", store)
        award = _make_champion_award(award_svc, EVENT, "成年组")
        rank_svc.run_action(ranking["id"], "确认排名")
        award_svc.run_action(award["id"], "确认奖项")

        rank_svc.run_action(ranking["id"], "确认排名")
        issued = store.find("award", award["id"])
        assert issued.get("更正记录", []) == []

    def test_09_youth_group_issuance_blocked_until_own_basis_ready(self, fresh_store):
        """另一组同名奖项执行相同动作，只受本组依据影响。"""
        from app.services.ranking import RankingService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        _add_event(store, 7, EVENT, "青年组")
        rank_svc, award_svc = RankingService(), AwardService()

        adult_ranking = _make_ranking(rank_svc, EVENT, "成年组", "A", "1", store)
        adult_award = _make_champion_award(award_svc, EVENT, "成年组")
        youth_award = _make_champion_award(award_svc, EVENT, "青年组")
        rank_svc.run_action(adult_ranking["id"], "确认排名")
        award_svc.run_action(adult_award["id"], "确认奖项")

        # 青年组暂无本组排名，签发被挡
        ok, msg = award_svc.run_action(youth_award["id"], "确认奖项")
        assert ok is None
        assert "候选颁奖凭据" in msg

        # 青年组排名就绪后可签发，且不影响已签发的成年组
        youth_ranking = _make_ranking(rank_svc, EVENT, "青年组", "C", "1", store)
        rank_svc.run_action(youth_ranking["id"], "确认排名")
        ok, msg = award_svc.run_action(youth_award["id"], "确认奖项")
        assert ok is not None, msg
        assert store.find("award", youth_award["id"])["颁发对象"] == "C"
        assert store.find("award", adult_award["id"])["颁发对象"] == "A"


class TestAutoRecalcLinkage:
    """成绩更正触发自动重算时，未签发奖项同样接续到新的候选颁奖凭据。"""

    def test_10_score_recalc_refreshes_pending_award(self, fresh_store):
        from app.services.match_slot import MatchSlotService
        from app.services.score_entry import ScoreEntryService
        from app.services.award import AwardService
        from app.store import store

        _add_event(store, 6, EVENT, "成年组")
        # 补一名执裁测试赛项的裁判，避免发布赛程被资格校验挡住
        with store.edit("referee"):
            refs = store.rows("referee")
            ref_id = max((int(r.get("id", 0)) for r in refs), default=0) + 1
            refs.append({
                "id": ref_id, "status": "已确认", "pending": False, "abnormal": False,
                "裁判姓名": "测试裁判", "执裁项目": EVENT,
                "资格等级": "国家级", "可执裁时段": "2026-09-02",
                "登记编号": f"REFE-{ref_id:04d}", "负责人": "测试",
                "生效版本": "v1.0", "备注说明": "测试裁判",
            })
        match_svc, score_svc, award_svc = MatchSlotService(), ScoreEntryService(), AwardService()
        # 注册报名测试赛项的已确认运动员，满足成绩确认的参赛资格校验
        with store.edit("athlete"):
            athletes = store.rows("athlete")
            base_id = max((int(r.get("id", 0)) for r in athletes), default=0)
            for idx, name in enumerate(("王飞人", "李快跑"), start=1):
                athletes.append({
                    "id": base_id + idx, "status": "已确认", "pending": False,
                    "abnormal": False, "姓名": f"测试{name}", "所属队伍": "北京队",
                    "参赛号码": f"TST-{idx:03d}", "报名项目": EVENT,
                    "登记编号": f"ATHL-T{idx:03d}", "负责人": "测试",
                    "生效版本": "v1.0", "备注说明": "测试运动员",
                })
        match, _ = match_svc.create_entry({
            "所属赛项": EVENT,
            "比赛时间": "2026-09-02",
            "对阵双方": "重算衔接组",
            "场地名称": "田径场沙坑",
            "裁判安排": "测试裁判",
        })
        assert match is not None
        match_svc.run_action(match["id"], "发布赛程")

        award = _make_champion_award(award_svc, EVENT, "成年组")

        s1, _ = score_svc.create_entry({
            "对应场次": EVENT, "参赛方": "测试王飞人", "得分": "9.85",
        })
        score_svc.run_action(s1["id"], "录入成绩")
        s2, _ = score_svc.create_entry({
            "对应场次": EVENT, "参赛方": "测试李快跑", "得分": "10.05",
        })
        score_svc.run_action(s2["id"], "录入成绩")

        refreshed = store.find("award", award["id"])
        assert refreshed["颁发对象"] == "测试王飞人"  # 9.85 更快
        assert refreshed["颁奖依据"] is not None
        assert refreshed["颁奖依据"]["当前排名"] == "1"
