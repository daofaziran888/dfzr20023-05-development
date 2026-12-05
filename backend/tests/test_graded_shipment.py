"""分级装运链路测试 —— S12/Q4 验收场景的全部关键不变量。

覆盖：
* 合同 S12 的 600kg 一级 / 400kg 二级分级额度各自核销（放行 400kg 一级后
  一级余额 200、二级余额仍 400）；
* 质检报告同时校验实际等级、合同上限、累计已签数量与批次占用；
* 生成装运放行号并同步合同待办；凭放行号签收、回执编号幂等不重复核销；
* Q4 剩余 200kg 降级复核只影响未实装部分，保留预计装运/已装运两类事实，
  已签收 400kg 查回执仍按当时一级显示；
* 降级与签收同时到达时挂待处理差额，不核销；接收二级生成新放行号，
  或退回仓库待重新配货并明确承办；
* 二级不能顶替一级；S13 已签收重量不能被 S12 再次占用；
* 通用模块路由、别名路由与销售合同待办镜像同步。
"""
from __future__ import annotations

import os
import tempfile
import threading
import unittest
from pathlib import Path

from fastapi.testclient import TestClient


class GradedShipmentScenarioTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory()
        db_path = str(Path(cls.tempdir.name) / "graded.sqlite3")
        os.environ["WORKBENCH_DB"] = db_path
        # 同进程先执行的测试类可能已把单例 store 绑到被清理的临时库，
        # 这里显式重绑到本类的有效数据库并补齐种子。
        from app.store import store

        store.bind(db_path)
        from app.main import app
        from app.services.graded_shipment import graded_service

        cls.app = app
        cls.client = TestClient(app)
        cls.svc = graded_service
        # 无论库中残留什么，把分级场景重置为标准答案种子。
        cls.svc.reset_demo()

    @classmethod
    def tearDownClass(cls):
        # 让进程内单例 store 停留在标准 S12/Q4 种子状态，便于同进程后续测试；
        # 临时库目录随容器/进程销毁，不在此删除以免单例 store 指向已删除文件。
        try:
            cls.svc.reset_demo()
        except Exception:
            pass

    def setUp(self):
        # 每个用例都从 S12/Q4 标准场景出发，保证顺序无关、可重复。
        self.svc.reset_demo()

    # ---- 便捷断言 ---------------------------------------------------------

    def post(self, path: str, body: dict | None = None):
        resp = self.client.post(path, json=body or {})
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    def get(self, path: str):
        return self.client.get(path)

    def confirmation(self, contract_no: str = "S12") -> dict:
        resp = self.get(f"/api/graded_shipment/contracts/{contract_no}/confirmation")
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()

    @staticmethod
    def ledger_map(conf: dict) -> dict[str, dict]:
        return {row["等级"]: row for row in conf["ledger"]}

    def submit_downgrade(self, **overrides) -> dict:
        body = {
            "batch_no": "Q4",
            "release_no": "RF-S12-Q4-001",
            "weight_kg": 200,
            "review_grade": "二级",
            "qc_report_no": "QC-Q4-20261205-RV",
            "reviewer": "林敏",
            "reason": "抽测规格回落，未达一级",
        }
        body.update(overrides)
        return self.post("/api/graded_shipment/reviews", body)

    # ---- 1. 种子场景：分级余额与历史回执 ----------------------------------

    def test_01_seed_contract_balances_and_historical_receipt(self):
        conf = self.confirmation("S12")
        ledger = self.ledger_map(conf)
        self.assertEqual(ledger["一级"]["合同上限kg"], 600)
        self.assertEqual(ledger["一级"]["累计已签kg"], 400)
        self.assertEqual(ledger["一级"]["余额kg"], 200)
        self.assertEqual(ledger["一级"]["指令在途kg"], 200)
        self.assertEqual(ledger["一级"]["可继续放行kg"], 0)
        self.assertEqual(ledger["二级"]["合同上限kg"], 400)
        self.assertEqual(ledger["二级"]["累计已签kg"], 0)
        self.assertEqual(ledger["二级"]["余额kg"], 400)
        self.assertEqual(ledger["二级"]["可继续放行kg"], 400)

        # 已签收的 400kg 回执按当时实际等级一级保留
        signoffs = conf["original_signoffs"]
        self.assertEqual(len(signoffs), 1)
        self.assertEqual(signoffs[0]["回执编号"], "HZ-Q4-20261205-01")
        self.assertEqual(signoffs[0]["当时实际等级"], "一级")
        self.assertEqual(signoffs[0]["重量kg"], 400)

        facts = self.get("/api/graded_shipment/batches/Q4/facts").json()
        planned = [(f["放行号"], f["指令等级"], f["重量kg"]) for f in facts["planned_shipments"]]
        shipped = [(f["回执编号"], f["当时实际等级"], f["重量kg"]) for f in facts["shipped_shipments"]]
        self.assertIn(("RF-S12-Q4-001", "一级", 600), planned)
        self.assertIn(("HZ-Q4-20261205-01", "一级", 400), shipped)

        # 另一个合同 S13 的 300kg 已签收独立存在
        s13 = self.confirmation("S13")
        s13_ledger = self.ledger_map(s13)
        self.assertEqual(s13_ledger["一级"]["累计已签kg"], 300)
        self.assertEqual(s13_ledger["一级"]["余额kg"], 0)
        self.assertEqual(s13["original_signoffs"][0]["回执编号"], "HZ-Q7-20261204-01")

        # 通用模块列表也能看到放行单
        listing = self.get("/api/graded_shipment?size=200").json()
        self.assertGreaterEqual(listing["total"], 2)
        self.assertTrue(any(item["放行号"] == "RF-S12-Q4-001" for item in listing["items"]))

    # ---- 2. 放行校验：实际等级 × 合同上限 × 累计已签 × 批次占用 -----------

    def test_02_release_validation_three_way_rules(self):
        # 未知合同
        res = self.post("/api/graded_shipment/releases", {
            "contract_no": "S99", "batch_no": "Q6", "grade": "一级", "weight_kg": 10,
        })
        self.assertFalse(res["ok"])
        self.assertIn("S99", res["message"])

        # 新登记一个额度充足的合同 S14，尝试占用已被 S13 签收的 Q7 批次
        contract = self.post("/api/graded_shipment/contracts", {
            "合同编号": "S14", "收购商": "跨合同测试收购商", "品种": "大黄鱼",
            "分级额度": {"一级": 1000},
        })
        self.assertTrue(contract["ok"], contract.get("message"))
        res = self.post("/api/graded_shipment/releases", {
            "contract_no": "S14", "batch_no": "Q7",
            "qc_report_no": "QC-Q7-20261203", "weight_kg": 10,
        })
        self.assertFalse(res["ok"])
        self.assertIn("占用", res["message"])
        self.assertIn("S13", res["message"])

        # 登记一个二级批次，按 S12 二级额度放行 400kg —— 不影响一级余额
        created = self.post("/api/graded_shipment/batches", {
            "batch_no": "Q9", "品种": "大黄鱼", "实际等级": "二级",
            "批次重量kg": 500, "质检报告": "QC-Q9-20261205",
        })
        self.assertTrue(created["ok"], created.get("message"))
        rel = self.post("/api/graded_shipment/releases", {
            "contract_no": "S12", "batch_no": "Q9", "grade": "二级", "weight_kg": 400,
        })
        self.assertTrue(rel["ok"], rel.get("message"))
        self.assertTrue(rel["release"]["放行号"].startswith("RF-S12-Q9-"))

        conf = self.confirmation("S12")
        ledger = self.ledger_map(conf)
        self.assertEqual(ledger["一级"]["累计已签kg"], 400)
        self.assertEqual(ledger["一级"]["余额kg"], 200)  # 二级放行不动一级承诺
        self.assertEqual(ledger["二级"]["指令在途kg"], 400)
        self.assertEqual(ledger["二级"]["可继续放行kg"], 0)

        # 再放 1kg 二级即突破合同上限（已签 + 在途 + 本次）
        over = self.post("/api/graded_shipment/releases", {
            "contract_no": "S12", "batch_no": "Q9", "grade": "二级", "weight_kg": 1,
        })
        self.assertFalse(over["ok"])
        self.assertIn("上限", over["message"])

        # 质检报告等级（二级）与批次 Q4 实际等级（一级）不一致 → 拒绝（质检别名路由）
        mismatch = self.post("/api/quality/7/graded-release", {
            "contract_no": "S12", "batch_no": "Q4", "weight_kg": 200,
        })
        self.assertFalse(mismatch["ok"])
        self.assertIn("不一致", mismatch["message"])

        # 用一级质检报告 id=6 让 S14 占用 Q4 → Q4 已被 S12 的 RF-01 占用
        occupied = self.post("/api/quality/6/graded-release", {
            "contract_no": "S14", "batch_no": "Q4", "weight_kg": 1,
        })
        self.assertFalse(occupied["ok"])
        self.assertIn("占用", occupied["message"])
        self.assertIn("S12", occupied["message"])

    # ---- 3. 降级复核：范围、事实保留、不可重复 -----------------------------

    def test_03_downgrade_review_scope_and_facts(self):
        res = self.submit_downgrade()
        self.assertTrue(res["ok"], res.get("message"))
        review = res["review"]
        self.assertEqual(review["status"], "待处置")
        self.assertEqual(review["对象重量kg"], 200)
        self.assertEqual(review["原等级"], "一级")
        self.assertEqual(review["复核等级"], "二级")
        self.assertTrue(review["复核编号"].startswith("RV-Q4-"))
        # 复核快照同时保留两类事实
        self.assertEqual(len(review["预计装运事实"]), 1)
        self.assertEqual(review["预计装运事实"][0]["放行号"], "RF-S12-Q4-001")
        self.assertEqual(len(review["已装运事实"]), 1)
        self.assertEqual(review["已装运事实"][0]["当时实际等级"], "一级")
        self.assertEqual(review["已装运事实"][0]["重量kg"], 400)

        conf = self.confirmation("S12")
        ledger = self.ledger_map(conf)
        # 降级动作本身不核销：一级已签仍是 400、余额仍是 200
        self.assertEqual(ledger["一级"]["累计已签kg"], 400)
        self.assertEqual(ledger["一级"]["余额kg"], 200)
        # 争议 200 从原指令在途中移出，仓库立刻看到还可继续装 200kg 一级
        self.assertEqual(ledger["一级"]["指令在途kg"], 0)
        self.assertEqual(ledger["一级"]["可继续放行kg"], 200)
        self.assertEqual(ledger["二级"]["余额kg"], 400)
        # 合同确认页出现待处理差额与处置待办
        self.assertTrue(any(d["类型"] == "降级复核待处置" for d in conf["pending_differences"]))
        owners = {(t["类型"], t["承办"]) for t in conf["todos"]}
        self.assertIn(("分级差额处置", "仓库主管"), owners)
        self.assertIn(("继续分级配货", "仓库"), owners)

        # 超范围复核被拒
        too_much = self.submit_downgrade(weight_kg=201)
        self.assertFalse(too_much["ok"])
        self.assertIn("尚未装走", too_much["message"])
        # 同一余量重复复核被拒（余量已被第一张复核占用）
        duplicate = self.submit_downgrade()
        self.assertFalse(duplicate["ok"])

    # ---- 4. 降级与签收同时到达：挂差额 → 接收二级 → 新放行号签收 → 幂等 ----

    def test_04_race_sign_then_accept_grade2_and_idempotent_receipt(self):
        rv = self.submit_downgrade()
        review_no = rv["review"]["复核编号"]

        # 签收端拿着旧一级指令送来 200kg 回执，与降级同时到达
        race = self.post("/api/graded_shipment/receipts", {
            "release_no": "RF-S12-Q4-001",
            "receipt_no": "HZ-RACE-01",
            "weight_kg": 200,
            "signer": "装车口-周敏",
        })
        self.assertTrue(race["ok"], race.get("message"))
        self.assertFalse(race["settled"])
        self.assertEqual(race["reconciliation"], "downgrade_pending")
        self.assertIn("待处理差额", race["message"])

        conf = self.confirmation("S12")
        ledger = self.ledger_map(conf)
        self.assertEqual(ledger["一级"]["累计已签kg"], 400)  # 争议段未核销
        self.assertTrue(any(
            d.get("回执编号") == "HZ-RACE-01" and d["类型"] == "迟到回执待核对"
            for d in conf["pending_differences"]
        ))

        # 重复提交同一回执号 → 幂等，不再挂账/核销
        again = self.post("/api/graded_shipment/receipts", {
            "release_no": "RF-S12-Q4-001", "receipt_no": "HZ-RACE-01", "weight_kg": 200,
        })
        self.assertTrue(again["duplicate"])
        conf = self.confirmation("S12")
        self.assertEqual(self.ledger_map(conf)["一级"]["累计已签kg"], 400)

        # 仓库主管选择按合同二级额度接收
        accept = self.post(f"/api/graded_shipment/reviews/{review_no}/accept", {})
        self.assertTrue(accept["ok"], accept.get("message"))
        new_no = accept["release"]["放行号"]
        self.assertEqual(new_no, "RF-S12-Q4-002")
        self.assertEqual(accept["release"]["等级"], "二级")
        self.assertEqual(accept["release"]["重量kg"], 200)
        self.assertEqual(accept["review"]["status"], "已按二级接收")

        # 迟到的旧一级回执申报等级仍是一级 → 留档不核销
        snap = self.get("/api/graded_shipment/overview").json()
        race_receipt = next(r for r in snap["receipts"] if r["回执编号"] == "HZ-RACE-01")
        self.assertEqual(race_receipt["status"], "已留档不核销")

        # 收购方用新放行号签收同一笔 200kg 二级
        sign = self.post("/api/graded_shipment/receipts", {
            "release_no": new_no, "receipt_no": "HZ-Q4-20261205-02",
            "weight_kg": 200, "signer": "周敏（闽海生鲜签收员）",
        })
        self.assertTrue(sign["ok"], sign.get("message"))
        self.assertTrue(sign["settled"])

        conf = self.confirmation("S12")
        ledger = self.ledger_map(conf)
        # 一级/二级各自核销：一级停在 400 已签、余额 200；二级 200 已签、余额 200
        self.assertEqual(ledger["一级"]["累计已签kg"], 400)
        self.assertEqual(ledger["一级"]["余额kg"], 200)
        self.assertEqual(ledger["二级"]["累计已签kg"], 200)
        self.assertEqual(ledger["二级"]["余额kg"], 200)

        # 重复签收同一回执号不会再次核销
        dup = self.post("/api/graded_shipment/receipts", {
            "release_no": new_no, "receipt_no": "HZ-Q4-20261205-02", "weight_kg": 200,
        })
        self.assertTrue(dup["duplicate"])
        conf = self.confirmation("S12")
        self.assertEqual(self.ledger_map(conf)["二级"]["累计已签kg"], 200)

        # 原 400kg 一级回执查回执时仍按当时实际等级显示
        old_release = self.get("/api/graded_shipment/releases/RF-S12-Q4-001").json()["release"]
        old_receipt = next(r for r in old_release["receipts"] if r["回执编号"] == "HZ-Q4-20261205-01")
        self.assertEqual(old_receipt["签收等级"], "一级")
        self.assertEqual(old_receipt["重量kg"], 400)

        # Q4 批次事实：已装运两类等级并存，原一级事实不改写
        facts = self.get("/api/graded_shipment/batches/Q4/facts").json()
        shipped = {(f["回执编号"]): f["当时实际等级"] for f in facts["shipped_shipments"]}
        self.assertEqual(shipped["HZ-Q4-20261205-01"], "一级")
        self.assertEqual(shipped["HZ-Q4-20261205-02"], "二级")

        # 复核处置重复提交幂等
        accept_again = self.post(f"/api/graded_shipment/reviews/{review_no}/resolve",
                                 {"decision": "accept"})
        self.assertTrue(accept_again["idempotent"])

    # ---- 5. 退回路径：退回待重新配货，明确承办与一级缺口 --------------------

    def test_05_return_to_reallocation_path(self):
        rv = self.submit_downgrade()
        review_no = rv["review"]["复核编号"]

        ret = self.post(f"/api/graded_shipment/reviews/{review_no}/return", {
            "owner": "仓库配货员-吴仓",
        })
        self.assertTrue(ret["ok"], ret.get("message"))
        task = ret["task"]
        self.assertTrue(task["任务号"].startswith("RA-Q4-"))
        self.assertEqual(task["status"], "待重新配货")
        self.assertEqual(task["承办"], "仓库配货员-吴仓")
        self.assertEqual(ret["review"]["status"], "已退回重新配货")

        conf = self.confirmation("S12")
        ledger = self.ledger_map(conf)
        # 二级额度原封不动；一级承诺余额仍是 200，可继续装一级
        self.assertEqual(ledger["一级"]["余额kg"], 200)
        self.assertEqual(ledger["一级"]["可继续放行kg"], 200)
        self.assertEqual(ledger["二级"]["累计已签kg"], 0)
        self.assertEqual(ledger["二级"]["余额kg"], 400)
        todo_ids = [t["todo_id"] for t in conf["todos"]]
        self.assertTrue(any("RA-Q4" in tid for tid in todo_ids))
        self.assertIn("TD-S12-LOAD-一级", todo_ids)
        # 下一步由仓库配货员办理的信息出现在 next_steps
        self.assertTrue(any("仓库配货员" in (s.get("承办") or "") for s in conf["next_steps"]))

        # 任务办结
        done = self.post(f"/api/graded_shipment/reallocations/{task['任务号']}/complete",
                         {"result": "200kg 改配其他合同"})
        self.assertTrue(done["ok"])
        self.assertEqual(done["task"]["status"], "已完成")
        done_again = self.post(f"/api/graded_shipment/reallocations/{task['任务号']}/complete", {})
        self.assertTrue(done_again["idempotent"])

        # 旧一级放行号的 200 已转出，迟到签收被拒且不核销
        stale = self.post("/api/graded_shipment/receipts", {
            "release_no": "RF-S12-Q4-001", "receipt_no": "HZ-STALE-RET", "weight_kg": 200,
        })
        self.assertFalse(stale["ok"])
        conf = self.confirmation("S12")
        self.assertEqual(self.ledger_map(conf)["一级"]["累计已签kg"], 400)

    # ---- 6. 并发重复回执：同一回执号只核销一次 ----------------------------

    def test_06_concurrent_duplicate_receipts_write_off_once(self):
        results: list[dict] = []
        lock = threading.Lock()

        def submit():
            result = self.svc.sign_receipt({
                "release_no": "RF-S12-Q4-001",
                "receipt_no": "HZ-CONCURRENT-01",
                "weight_kg": 200,
                "signer": "并发装车口",
            })
            with lock:
                results.append(result)

        threads = [threading.Thread(target=submit) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        settled = [r for r in results if r.get("ok") and r.get("settled") and not r.get("duplicate")]
        duplicates = [r for r in results if r.get("duplicate")]
        self.assertEqual(len(settled), 1, f"应只有一笔真实核销，实际 {len(settled)}")
        self.assertEqual(len(duplicates) + len(settled), 8)

        conf = self.svc.contract_confirmation("S12")
        ledger = {row["等级"]: row for row in conf["ledger"]}
        # 种子已签 400 一级 + 本次恰好 200 = 600，绝不是 400+8*200
        self.assertEqual(ledger["一级"]["累计已签kg"], 600)
        receipts = [r for r in self.svc.snapshot()["receipts"] if r.get("回执编号") == "HZ-CONCURRENT-01"]
        self.assertEqual(len(receipts), 1)
        self.assertEqual(receipts[0]["status"], "已核销")

    # ---- 7. 通用动作路由 + 连字符/合同别名路由 -----------------------------

    def test_07_generic_actions_and_alias_routes(self):
        # 连字符前缀总览
        resp = self.get("/api/graded-shipment/overview")
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.json()["ok"])

        # 销售合同别名确认页
        resp = self.get("/api/sale_contract/confirmation/S12")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["contract_no"], "S12")

        # 通用资源动作：在放行单 id=100（RF-S12-Q4-001）上提交降级复核
        action = self.post("/api/graded_shipment/100/actions", {"action": "提交降级复核"})
        self.assertTrue(action["ok"], action.get("message"))
        self.assertEqual(action["entry"]["status"], "待处置")

        # 通用动作：按二级接收（自动找到该放行单最新待处置复核）
        accept = self.post("/api/graded_shipment/100/actions", {"action": "按二级接收"})
        self.assertTrue(accept["ok"], accept.get("message"))
        self.assertIn("RF-S12-Q4-002", accept["message"])

        # 销售合同用放行号签收别名
        sign = self.post("/api/sale_contract/sign-by-release", {
            "release_no": "RF-S12-Q4-002", "receipt_no": "HZ-ALIAS-01", "weight_kg": 200,
        })
        self.assertTrue(sign["ok"], sign.get("message"))
        conf = self.confirmation("S12")
        self.assertEqual(self.ledger_map(conf)["二级"]["累计已签kg"], 200)

        # 未知放行号 404
        missing = self.get("/api/graded_shipment/releases/RF-NOPE-000")
        self.assertEqual(missing.status_code, 404)
        # 缺少放行号的签收给出业务错误
        no_release = self.post("/api/graded_shipment/receipts", {"receipt_no": "X"})
        self.assertFalse(no_release["ok"])

    # ---- 8. 放行结论同步到销售合同待办镜像 --------------------------------

    def test_08_sale_contract_mirror_todo_sync(self):
        rv = self.submit_downgrade()
        self.post(f"/api/graded_shipment/reviews/{rv['review']['复核编号']}/accept", {})
        self.post("/api/graded_shipment/receipts", {
            "release_no": "RF-S12-Q4-002", "receipt_no": "HZ-MIRROR-01", "weight_kg": 200,
        })
        resp = self.get("/api/sale_contract/6")
        self.assertEqual(resp.status_code, 200)
        mirror = resp.json()
        self.assertEqual(mirror["合同编号"], "S12")
        self.assertEqual(mirror["分级核销"]["一级"], 400)
        self.assertEqual(mirror["分级核销"]["二级"], 200)
        self.assertEqual(mirror["分级余额"]["一级"], 200)
        self.assertEqual(mirror["分级余额"]["二级"], 200)
        release_nos = {todo.get("放行号") for todo in mirror["合同待办"] if todo.get("放行号")}
        # RF-02 已签收后不应再有它的签收待办；一级继续配货待办应在
        self.assertNotIn("RF-S12-Q4-002", release_nos)
        self.assertTrue(any(t.get("类型") == "继续分级配货" and t.get("等级") == "一级"
                            for t in mirror["合同待办"]))

    # ---- 9. 重置接口恢复标准场景 ------------------------------------------

    def test_09_reset_restores_canonical_scenario(self):
        self.submit_downgrade()
        reset = self.post("/api/graded_shipment/reset", {})
        self.assertTrue(reset["ok"])
        conf = self.confirmation("S12")
        self.assertEqual(conf["reviews"], [])
        ledger = self.ledger_map(conf)
        self.assertEqual(ledger["一级"]["累计已签kg"], 400)
        self.assertEqual(ledger["一级"]["余额kg"], 200)
        self.assertEqual(ledger["二级"]["累计已签kg"], 0)
        self.assertTrue(all(r["放行号"] != "RF-S12-Q4-002" for r in conf["releases"]))

    # ---- 10. 路由别名、放行单维度复核与一级续装容量 ------------------------

    def test_10_extra_aliases_and_grade1_continuation(self):
        # 裸模块路径 POST /api/graded_shipment 被专用路由接管（不是通用登记）
        bare = self.post("/api/graded_shipment", {})
        self.assertFalse(bare["ok"])
        self.assertIn("合同编号", bare["message"])

        # 销售合同路径式确认页别名
        resp = self.get("/api/sale_contract/S12/confirmation")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["contract_no"], "S12")

        # 质检无 id 别名路由可达（缺参数走领域校验）
        qalias = self.post("/api/quality/graded-release", {})
        self.assertFalse(qalias["ok"])
        self.assertIn("合同编号", qalias["message"])

        # 放行单维度提交复核：只给放行号+重量+等级，批次/合同自动推断
        rv = self.post("/api/graded_shipment/releases/RF-S12-Q4-001/review", {
            "weight_kg": 200, "review_grade": "二级",
            "qc_report_no": "QC-Q4-20261205-RV",
        })
        self.assertTrue(rv["ok"], rv.get("message"))
        self.assertEqual(rv["review"]["批次"], "Q4")
        review_no = rv["review"]["复核编号"]

        # 接收二级并签收
        accept = self.post(f"/api/graded_shipment/reviews/{review_no}/accept", {})
        self.assertTrue(accept["ok"], accept.get("message"))
        self.post("/api/graded_shipment/receipts", {
            "release_no": accept["release"]["放行号"],
            "receipt_no": "HZ-T10-02", "weight_kg": 200,
        })

        # 一级承诺仍有 200kg 缺口，可从备用批次 Q6 继续放行 200kg 一级
        cont = self.post("/api/graded_shipment/releases", {
            "contract_no": "S12", "batch_no": "Q6",
            "qc_report_no": "QC-Q6-20261202", "weight_kg": 200,
        })
        self.assertTrue(cont["ok"], cont.get("message"))
        self.assertEqual(cont["release"]["放行号"], "RF-S12-Q6-001")
        # 再装 1kg 一级即超合同上限（400 已签 + 200 Q6 在途 + 1）
        over = self.post("/api/graded_shipment/releases", {
            "contract_no": "S12", "batch_no": "Q6",
            "qc_report_no": "QC-Q6-20261202", "weight_kg": 1,
        })
        self.assertFalse(over["ok"])
        self.assertIn("上限", over["message"])

        # 最终台账：一级已签 400、Q6 在途 200、余额 200；二级已签 200、余额 200
        conf = self.confirmation("S12")
        ledger = self.ledger_map(conf)
        self.assertEqual(ledger["一级"]["累计已签kg"], 400)
        self.assertEqual(ledger["一级"]["指令在途kg"], 200)
        self.assertEqual(ledger["一级"]["余额kg"], 200)
        self.assertEqual(ledger["二级"]["累计已签kg"], 200)
        self.assertEqual(ledger["二级"]["余额kg"], 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
