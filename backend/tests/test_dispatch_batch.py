"""转播改期通知场景测试：批量发放、整批续办、分台送达清单、旧回执归轮与布线登记。"""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from fastapi import HTTPException

from app.dispatch_feature import (
    BatchClaim,
    BatchDelivery,
    BatchRenewal,
    Delivery,
    Lease,
    PlatformTarget,
    Receipt,
    WiringEntry,
    acknowledge,
    acknowledge_notice,
    claim,
    create_batch,
    enqueue,
    get_batch,
    jobs,
    register_wiring,
    renew_batch,
)


class BatchDispatchStoryTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(os.environ, {"DISPATCH_DB": str(Path(temp) / "deliveries.db")})
        )
        self.batch = create_batch(
            BatchDelivery(
                reference="RADIO-017",
                match_name="男子100米决赛",
                match_time="2026-09-05 14:00",
                targets=[
                    PlatformTarget(platform="平台甲", recipient="甲收件人"),
                    PlatformTarget(platform="平台乙", recipient="乙收件人"),
                ],
            )
        )
        self.batch_id = self.batch["id"]

    def _notice_id(self, platform, round_=1):
        detail = get_batch(self.batch_id, round_)
        (item,) = [p for p in detail["platforms"] if p["platform"] == platform]
        return item["rounds"][0]["id"]

    def test_01_batch_issue_and_delivery_sheet(self):
        """一次提交多个平台，分台送达清单逐平台列出，初始均待领取。"""
        self.assertEqual(self.batch["current_round"], 1)
        self.assertEqual(
            sorted(p["platform"] for p in self.batch["platforms"]),
            ["平台乙", "平台甲"],
        )
        for platform in self.batch["platforms"]:
            self.assertEqual(len(platform["rounds"]), 1)
            self.assertEqual(platform["rounds"][0]["state"], "待领取")
            self.assertEqual(
                platform["rounds"][0]["match_time"], "2026-09-05 14:00"
            )
        (stat,) = self.batch["rounds"]
        self.assertEqual(stat, {
            "round": 1,
            "match_time": "2026-09-05 14:00",
            "total": 2,
            "claimed": 0,
            "delivered": 0,
            "wired": 0,
        })
        # 同批次平台重复应被拒绝
        from pydantic import ValidationError
        with self.assertRaises(ValidationError):
            BatchDelivery(
                reference="X",
                match_name="m",
                match_time="t",
                targets=[PlatformTarget(platform="同平台"), PlatformTarget(platform="同平台")],
            )

    def test_02_separate_confirmation_windows_and_group_summary(self):
        """平台甲先回执、乙在途，按整组回执汇总；整批续办后旧轮记录原样保留。"""
        # 甲领取并回执 14:00 通知
        lease_a = claim(BatchClaim(worker="node-a", batch_id=self.batch_id, platform="平台甲"))
        acknowledge_notice(lease_a["id"], Receipt(token=lease_a["token"]))

        # 乙领取后仍未回执（通知在途）
        lease_b = claim(BatchClaim(worker="node-b", batch_id=self.batch_id, platform="平台乙"))
        self.assertNotEqual(lease_a["id"], lease_b["id"])

        detail = get_batch(self.batch_id)
        round_stat = detail["rounds"][0]
        self.assertEqual(round_stat["claimed"], 2)
        self.assertEqual(round_stat["delivered"], 1)
        a = next(p for p in detail["platforms"] if p["platform"] == "平台甲")
        b = next(p for p in detail["platforms"] if p["platform"] == "平台乙")
        self.assertEqual(a["rounds"][0]["state"], "已完成")
        self.assertEqual(b["rounds"][0]["state"], "执行中")
        self.assertIsNotNone(a["rounds"][0]["receipt"])
        self.assertIsNone(b["rounds"][0]["receipt"])
        # 回执固定当时的比赛、轮次、平台、收件人
        receipt = a["rounds"][0]["receipt"]
        self.assertEqual(receipt["round"], 1)
        self.assertEqual(receipt["match_time"], "2026-09-05 14:00")
        self.assertEqual(receipt["platform"], "平台甲")
        self.assertEqual(receipt["recipient"], "甲收件人")

        # 比赛时间更正：整批续办到 15:00
        renewed = renew_batch(self.batch_id, BatchRenewal(new_match_time="2026-09-05 15:00"))
        self.assertEqual(renewed["current_round"], 2)
        self.assertEqual(renewed["current_match_time"], "2026-09-05 15:00")
        for platform in renewed["platforms"]:
            self.assertEqual(len(platform["rounds"]), 2)
            self.assertEqual(platform["rounds"][1]["match_time"], "2026-09-05 15:00")
            self.assertEqual(platform["rounds"][1]["state"], "待领取")

        # 旧轮送达记录仍可按轮次重新核对
        old_round = get_batch(self.batch_id, 1)
        (old_stat,) = old_round["rounds"]
        self.assertEqual(old_stat["delivered"], 1)
        a_old = next(p for p in old_round["platforms"] if p["platform"] == "平台甲")
        self.assertIsNotNone(a_old["rounds"][0]["receipt"])

    def test_03_claim_new_round_under_old_lease_then_late_old_receipt(self):
        """旧租约仍有效时领取乙的新轮通知；旧轮晚到回执仍归旧轮，且不影响新轮布线。"""

        # 第 1 轮：甲完成，乙领取未回执
        a1 = claim(BatchClaim(worker="node-a", batch_id=self.batch_id, platform="平台甲"))
        acknowledge_notice(a1["id"], Receipt(token=a1["token"]))
        b1 = claim(BatchClaim(worker="node-b", batch_id=self.batch_id, platform="平台乙"))
        notice_b1 = b1["id"]
        token_b1 = b1["token"]

        # 续办到 15:00，此时乙的旧租约仍有效（剩余约半分钟）
        renew_batch(self.batch_id, BatchRenewal(new_match_time="2026-09-05 15:00"))

        # 先在旧租约仍有效时为乙领取 15:00（新轮）通知
        b2 = claim(BatchClaim(worker="node-b", batch_id=self.batch_id, platform="平台乙"))
        self.assertNotEqual(b2["id"], notice_b1)
        new_notice = get_batch(self.batch_id, 2)
        b_round2 = next(p for p in new_notice["platforms"] if p["platform"] == "平台乙")
        self.assertEqual(b_round2["rounds"][0]["state"], "执行中")

        # 凭新轮已送达通知登记乙的新布线时间
        acknowledge_notice(b2["id"], Receipt(token=b2["token"]))
        wiring_b = register_wiring(b2["id"], WiringEntry(wired_at="2026-09-05 14:50"))
        self.assertEqual(wiring_b["round"], 2)
        self.assertEqual(wiring_b["platform"], "平台乙")
        self.assertEqual(wiring_b["match_time"], "2026-09-05 15:00")
        self.assertEqual(wiring_b["wired_at"], "2026-09-05 14:50")

        # 旧轮 14:00 的原回执晚到：仍能归回其轮次
        old_receipt = acknowledge_notice(notice_b1, Receipt(token=token_b1))
        self.assertEqual(old_receipt["round"], 1)
        self.assertEqual(old_receipt["match_time"], "2026-09-05 14:00")

        # 核对：旧轮送达记录与 15:00 布线都没有挂错
        detail = get_batch(self.batch_id)
        b = next(p for p in detail["platforms"] if p["platform"] == "平台乙")
        r1, r2 = b["rounds"]
        self.assertEqual(r1["round"], 1)
        self.assertEqual(r1["match_time"], "2026-09-05 14:00")
        self.assertIsNotNone(r1["receipt"])
        self.assertIsNone(r1["wiring"])
        self.assertEqual(r2["round"], 2)
        self.assertEqual(r2["match_time"], "2026-09-05 15:00")
        self.assertIsNotNone(r2["receipt"])
        self.assertIsNotNone(r2["wiring"])
        self.assertEqual(r2["wiring"]["wired_at"], "2026-09-05 14:50")

        # 旧轮通知不能代该平台确认从未收到的布线时间
        with self.assertRaises(HTTPException) as err:
            register_wiring(notice_b1, WiringEntry(wired_at="2026-09-05 13:30"))
        self.assertEqual(err.exception.status_code, 409)
        self.assertIn("有效轮次", err.exception.detail)

    def test_04_platform_a_can_process_its_own_new_round(self):
        """甲在完成自己的 15:00 通知后即可办理甲自己的布线，互不串台。"""

        a1 = claim(BatchClaim(worker="node-a", batch_id=self.batch_id, platform="平台甲"))
        acknowledge_notice(a1["id"], Receipt(token=a1["token"]))
        b1 = claim(BatchClaim(worker="node-b", batch_id=self.batch_id, platform="平台乙"))
        renew_batch(self.batch_id, BatchRenewal(new_match_time="2026-09-05 15:00"))

        a2 = claim(BatchClaim(worker="node-a", batch_id=self.batch_id, platform="平台甲"))
        acknowledge_notice(a2["id"], Receipt(token=a2["token"]))
        wiring_a = register_wiring(a2["id"], WiringEntry(wired_at="2026-09-05 14:40"))
        self.assertEqual(wiring_a["platform"], "平台甲")
        self.assertEqual(wiring_a["round"], 2)

        # 乙未回执新轮通知：甲的登记不能替乙确认
        detail = get_batch(self.batch_id)
        b = next(p for p in detail["platforms"] if p["platform"] == "平台乙")
        self.assertIsNone(b["rounds"][1]["receipt"])
        with self.assertRaises(HTTPException) as err:
            register_wiring(b["rounds"][1]["id"], WiringEntry(wired_at="2026-09-05 14:55"))
        self.assertEqual(err.exception.status_code, 409)

    def test_05_idempotent_receipt_not_double_booked(self):
        """已确认平台重复递交同份通知回执，返回原回执且不再次记账。"""

        lease = claim(BatchClaim(worker="node-a", batch_id=self.batch_id, platform="平台甲"))
        first = acknowledge_notice(lease["id"], Receipt(token=lease["token"]))
        again = acknowledge_notice(lease["id"], Receipt(token=lease["token"]))
        self.assertEqual(first["id"], again["id"])
        detail = get_batch(self.batch_id, 1)
        # 每平台每轮只有一条通知、一份回执
        self.assertEqual(
            sum(1 for p in detail["platforms"] for r in p["rounds"] if r["receipt"]),
            1,
        )

    def test_06_wiring_requires_current_round_delivered_notice(self):
        """未送达通知不能登记布线；布线时间冲突返回 409，相同时间幂等。"""

        lease = claim(BatchClaim(worker="node-a", batch_id=self.batch_id, platform="平台甲"))
        # 尚未回执即登记 -> 拒绝
        with self.assertRaises(HTTPException) as err:
            register_wiring(lease["id"], WiringEntry(wired_at="2026-09-05 13:30"))
        self.assertEqual(err.exception.status_code, 409)

        acknowledge_notice(lease["id"], Receipt(token=lease["token"]))
        wiring = register_wiring(lease["id"], WiringEntry(wired_at="2026-09-05 13:30"))
        # 相同布线时间重复登记：幂等返回原记录
        same = register_wiring(lease["id"], WiringEntry(wired_at="2026-09-05 13:30"))
        self.assertEqual(same["id"], wiring["id"])
        # 不同布线时间：冲突
        with self.assertRaises(HTTPException) as err:
            register_wiring(lease["id"], WiringEntry(wired_at="2026-09-05 13:45"))
        self.assertEqual(err.exception.status_code, 409)

    def test_07_expired_lease_rejects_receipt_and_reclaim_keeps_numbering(self):
        """租约失效后旧 token 回执被拒；队列中断后按原编号补领，已确认的不重复。"""

        lease = claim(BatchClaim(worker="node-a", batch_id=self.batch_id, platform="平台甲"))
        stale_id, stale_token = lease["id"], lease["token"]
        with patch("app.dispatch_feature.time.time", return_value=lease["expires"] + 1):
            with self.assertRaises(HTTPException) as err:
                acknowledge_notice(stale_id, Receipt(token=stale_token))
            self.assertEqual(err.exception.status_code, 409)

            # 租约失效后可按原编号重新领取同一条通知（编号不变）
            again = claim(BatchClaim(worker="node-a2", batch_id=self.batch_id, platform="平台甲"))
            self.assertEqual(again["id"], stale_id)
            self.assertNotEqual(again["token"], stale_token)

        # 新租约在真实时间下仍然有效，完成回执
        acknowledge_notice(again["id"], Receipt(token=again["token"]))
        # 已确认的平台不会再被领取
        with self.assertRaises(HTTPException) as err:
            claim(BatchClaim(worker="node-a3", batch_id=self.batch_id, platform="平台甲"))
        self.assertEqual(err.exception.status_code, 409)

    def test_08_legacy_single_jobs_contract_kept(self):
        """旧的单条投递/领取/回执接口契约保持不变（独立数据库）。"""
        with tempfile.TemporaryDirectory() as temp:
            with patch.dict(os.environ, {"DISPATCH_DB": str(Path(temp) / "legacy.db")}):
                original = enqueue(Delivery(reference="LEGACY-1", message="旧接口消息"))
                lease = claim(Lease(worker="one"))
                self.assertEqual(lease["id"], original["id"])
                with self.assertRaises(HTTPException) as error:
                    acknowledge(original["id"], Receipt(token="stale"))
                self.assertEqual(error.exception.status_code, 409)
                acknowledge(original["id"], Receipt(token=lease["token"]))
                self.assertEqual(
                    enqueue(Delivery(reference="LEGACY-1", message="旧接口消息"))["state"],
                    "已完成",
                )
                listed = jobs()
                self.assertEqual(len(listed), 1)
                self.assertEqual(listed[0]["reference"], "LEGACY-1")
                with self.assertRaises(HTTPException) as error:
                    enqueue(Delivery(reference="LEGACY-1", message="另一条消息"))
                self.assertEqual(error.exception.status_code, 409)

    def test_09_legacy_table_migration_keeps_numbers_and_receipts(self):
        """旧 deliveries 表按原编号迁移：已完成记录补登回执，未完成记录保留租约。"""
        import sqlite3

        with tempfile.TemporaryDirectory() as temp:
            db_path = str(Path(temp) / "migration.db")
            conn = sqlite3.connect(db_path)
            try:
                conn.execute(
                    "CREATE TABLE deliveries (id INTEGER PRIMARY KEY, reference TEXT UNIQUE NOT NULL, "
                    "message TEXT NOT NULL, worker TEXT, token TEXT, expires REAL, "
                    "done INTEGER NOT NULL DEFAULT 0)"
                )
                conn.execute(
                    "INSERT INTO deliveries VALUES (10,'DONE-1','已完成消息','node-x','tok-x',NULL,1)"
                )
                conn.execute(
                    "INSERT INTO deliveries VALUES (11,'OPEN-1','在途消息','node-y','tok-y',9999999999.0,0)"
                )
                conn.commit()
            finally:
                conn.close()

            with patch.dict(os.environ, {"DISPATCH_DB": db_path}):
                listed = jobs()
                by_ref = {row["reference"]: row for row in listed}
                # 原编号不变
                self.assertEqual(by_ref["DONE-1"]["id"], 10)
                self.assertEqual(by_ref["DONE-1"]["state"], "已完成")
                self.assertEqual(by_ref["OPEN-1"]["id"], 11)
                self.assertEqual(by_ref["OPEN-1"]["message"], "在途消息")

                # 已完成记录重放仍幂等，且有归属于第 1 轮的回执
                detail = get_batch(10)
                self.assertEqual(detail["current_round"], 1)
                receipt = detail["platforms"][0]["rounds"][0]["receipt"]
                self.assertIsNotNone(receipt)
                self.assertEqual(receipt["round"], 1)
                self.assertEqual(receipt["match_time"], "已完成消息")

                # 在途记录保留原租约：同 worker 视角仍是执行中，未到期前不可被重新领取
                open_notice = get_batch(11)["platforms"][0]["rounds"][0]
                self.assertEqual(open_notice["state"], "执行中")
                self.assertEqual(open_notice["worker"], "node-y")
                with self.assertRaises(HTTPException) as err:
                    claim(Lease(worker="node-z"))
                self.assertEqual(err.exception.status_code, 409)


if __name__ == "__main__":
    unittest.main()
