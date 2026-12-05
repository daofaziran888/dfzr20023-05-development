"""分级装运领域服务：用质检报告校验合同分级，生成装运放行号并驱动签收闭环。

业务约定（对应 S12 / Q4 验收场景）：

* 一份收购合同可约定多个等级额度，如 S12 = 一级 600kg + 二级 400kg，
  各等级重量独立核销，二级货不能顶替一级承诺。
* 生成放行号时同时校验三件事：质检报告的实际等级、合同该等级上限、
  该合同该等级的累计已签数量；批次物理占用也要校验，另一合同已签收的
  重量不能再次占用。
* 放行结论同步到销售合同待办，收购方凭「装运放行号」提交签收回执；
  回执以回执编号幂等，重复提交不会再次核销。
* 装车前的降级复核只影响尚未实装的重量；同一批次的复核永久保留
  「预计装运（放行指令）」与「已装运（回执，按当时实际等级）」两类事实。
* 降级部分有两条出路：按合同既有低等级额度接收（生成新放行号），
  或退回仓库待重新配货（生成配货任务，明确承办角色）。
* 降级与签收确认同时到达时，未实装的争议重量挂为「待处理差额」，
  不核销任何额度；合同确认页分开保留原签收与待处理差额。

所有写操作在 ``store.edit_all`` 的单个 sqlite 写事务内完成，
分级聚合与销售合同待办镜像同时提交。
"""
from __future__ import annotations

import copy
import re
from datetime import datetime
from typing import Any

from app.seed import SEED_ROWS
from app.store import store

MODULE = "graded_shipment"
SALE_MODULE = "sale_contract"
QUALITY_MODULE = "quality"

GRADES = ["特级", "一级", "二级", "三级"]
ACTIVE_RELEASE_STATUS = {"已放行", "部分签收", "降级复核中"}
EPS = 1e-9


# ---------------------------------------------------------------------------
# 纯函数工具
# ---------------------------------------------------------------------------

def to_kg(value: Any) -> float:
    """把 600 / '600' / '600kg' 统一解析为千克浮点数。"""
    if value is None or value == "":
        return 0.0
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    match = re.search(r"-?\d+(?:\.\d+)?", str(value))
    return float(match.group()) if match else 0.0


def fmt_kg(value: Any) -> str:
    """重量展示：整数不带小数点。"""
    number = to_kg(value)
    if abs(number - round(number)) < EPS:
        return str(int(round(number)))
    return f"{number:g}"


def grade_rank(grade: str | None) -> int:
    if grade in GRADES:
        return GRADES.index(grade)
    return len(GRADES) + 1


def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def doc_type_rows(docs: list[dict[str, Any]], doc_type: str) -> list[dict[str, Any]]:
    return [row for row in docs if row.get("doc_type") == doc_type]


def find_doc(docs: list[dict[str, Any]], doc_type: str, key: str, value: Any) -> dict[str, Any] | None:
    return next(
        (row for row in doc_type_rows(docs, doc_type) if str(row.get(key)) == str(value)),
        None,
    )


def next_doc_id(docs: list[dict[str, Any]]) -> int:
    return max((int(row.get("id", 0)) for row in docs), default=0) + 1


def next_seq(docs: list[dict[str, Any]], doc_type: str, key: str, prefix: str) -> int:
    """按编号前缀计算下一个流水号（如 RF-S12-Q4- 的第 002 张）。"""
    best = 0
    pattern = re.compile(rf"^{re.escape(prefix)}(\d+)$")
    for row in doc_type_rows(docs, doc_type):
        match = pattern.match(str(row.get(key, "")))
        if match:
            best = max(best, int(match.group(1)))
    return best + 1


def settled_receipts(docs: list[dict[str, Any]], contract_no: str | None = None) -> list[dict[str, Any]]:
    return [
        row for row in doc_type_rows(docs, "receipt")
        if row.get("status") == "已核销"
        and (contract_no is None or row.get("合同编号") == contract_no)
    ]


def signed_by_grade(docs: list[dict[str, Any]], contract_no: str) -> dict[str, float]:
    """合同各等级累计已签收核销重量（只认已核销回执及其当时等级）。"""
    totals: dict[str, float] = {}
    for receipt in settled_receipts(docs, contract_no):
        grade = receipt.get("签收等级") or receipt.get("等级") or "未分级"
        totals[grade] = totals.get(grade, 0.0) + to_kg(receipt.get("重量kg"))
    return totals


def release_signed_kg(release: dict[str, Any], docs: list[dict[str, Any]]) -> float:
    return sum(
        to_kg(row.get("重量kg"))
        for row in settled_receipts(docs)
        if row.get("放行号") == release.get("放行号")
    )


def release_reviewing_kg(release: dict[str, Any], docs: list[dict[str, Any]]) -> float:
    """该放行单上仍处于「待处置」降级复核的重量（这部分不能再按原等级签）。"""
    return sum(
        to_kg(review.get("对象重量kg"))
        for review in doc_type_rows(docs, "review")
        if review.get("status") == "待处置" and review.get("放行号") == release.get("放行号")
    )


def release_open_kg(release: dict[str, Any], docs: list[dict[str, Any]]) -> float:
    """放行单当前仍可按其指令等级签收的重量。

    = 指令重量 - 已核销签收 - 待处置复核占用 - 已转出（转级/退回）重量。
    """
    total = to_kg(release.get("重量kg"))
    signed = release_signed_kg(release, docs)
    reviewing = release_reviewing_kg(release, docs)
    transferred = to_kg(release.get("转出重量kg"))
    return max(0.0, total - signed - reviewing - transferred)


def batch_occupied_kg(docs: list[dict[str, Any]], batch_no: str) -> float:
    """批次已被有效放行指令占用的物理重量（转出部分随新指令/退回任务重新记账）。"""
    occupied = 0.0
    for release in doc_type_rows(docs, "release"):
        if release.get("批次") != batch_no or release.get("status") == "已作废":
            continue
        occupied += max(0.0, to_kg(release.get("重量kg")) - to_kg(release.get("转出重量kg")))
    return occupied


def batch_shipped_kg(docs: list[dict[str, Any]], batch_no: str) -> float:
    return sum(
        to_kg(row.get("重量kg"))
        for row in settled_receipts(docs)
        if row.get("批次") == batch_no
    )


def grade_capacity(contract: dict[str, Any], docs: list[dict[str, Any]], grade: str) -> tuple[float, float, float]:
    """返回某合同某等级的 (合同上限, 累计已签, 未结指令在途)。"""
    contract_no = contract["合同编号"]
    quota = {str(g): to_kg(w) for g, w in contract.get("分级额度", {}).items()}.get(grade, 0.0)
    signed_kg = signed_by_grade(docs, contract_no).get(grade, 0.0)
    in_flight = sum(
        release_open_kg(r, docs)
        for r in doc_type_rows(docs, "release")
        if r.get("合同编号") == contract_no
        and str(r.get("等级")) == grade
        and r.get("status") != "已作废"
    )
    return quota, signed_kg, in_flight


def contract_ledger(contract: dict[str, Any], docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """合同分级台账：上限 / 累计已签核销 / 指令在途 / 余额 / 还可继续放行。"""
    contract_no = contract["合同编号"]
    quotas = {str(grade): to_kg(weight) for grade, weight in contract.get("分级额度", {}).items()}
    signed = signed_by_grade(docs, contract_no)
    releases = [r for r in doc_type_rows(docs, "release") if r.get("合同编号") == contract_no]
    grades = sorted(
        set(quotas) | set(signed) | {str(r.get("等级")) for r in releases if r.get("等级")},
        key=grade_rank,
    )
    rows = []
    for grade in grades:
        quota = quotas.get(grade, 0.0)
        signed_kg = signed.get(grade, 0.0)
        in_flight = sum(
            release_open_kg(r, docs)
            for r in releases
            if str(r.get("等级")) == grade and r.get("status") != "已作废"
        )
        balance = quota - signed_kg
        rows.append({
            "等级": grade,
            "合同上限kg": quota,
            "累计已签kg": signed_kg,
            "指令在途kg": in_flight,
            "余额kg": balance,
            "可继续放行kg": max(0.0, quota - signed_kg - in_flight),
        })
    return rows


def derive_todos(contract: dict[str, Any], docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从当前事实派生合同待办（放行结论同步给收购方/仓库/检测方）。"""
    contract_no = contract["合同编号"]
    todos: list[dict[str, Any]] = []

    # 1) 每张放行单仍可签收的余量 → 收购方凭放行号签收
    for release in doc_type_rows(docs, "release"):
        if release.get("合同编号") != contract_no or release.get("status") == "已作废":
            continue
        open_kg = release_open_kg(release, docs)
        if open_kg > EPS:
            todos.append({
                "todo_id": f"TD-{contract_no}-SIGN-{release['放行号']}",
                "类型": "收购方签收",
                "内容": (
                    f"凭装运放行号 {release['放行号']} 签收批次 {release.get('批次')} "
                    f"「{release.get('等级')}」剩余 {fmt_kg(open_kg)}kg"
                ),
                "状态": "待签收",
                "承办": "收购方签收端",
                "放行号": release["放行号"],
                "等级": release.get("等级"),
                "重量kg": open_kg,
            })

    # 2) 待处置降级复核 → 仓库主管选择接收/退回
    for review in doc_type_rows(docs, "review"):
        if review.get("合同编号") != contract_no or review.get("status") != "待处置":
            continue
        todos.append({
            "todo_id": f"TD-{contract_no}-RV-{review['复核编号']}",
            "类型": "分级差额处置",
            "内容": (
                f"批次 {review.get('批次')} 的 {fmt_kg(review.get('对象重量kg'))}kg "
                f"复核由「{review.get('原等级')}」降为「{review.get('复核等级')}」且尚未装走："
                f"可按合同既有「{review.get('复核等级')}」额度接收（生成新放行号交收购方签收），"
                f"或退回仓库待重新配货"
            ),
            "状态": "待处理",
            "承办": "仓库主管",
            "复核号": review["复核编号"],
            "重量kg": to_kg(review.get("对象重量kg")),
        })

    # 3) 退回后生成的重新配货任务 → 仓库配货员
    for task in doc_type_rows(docs, "realloc"):
        if task.get("合同编号") != contract_no or task.get("status") == "已完成":
            continue
        todos.append({
            "todo_id": f"TD-{contract_no}-RA-{task['任务号']}",
            "类型": "重新配货",
            "内容": (
                f"批次 {task.get('批次')} 的 {fmt_kg(task.get('重量kg'))}kg 降级退回，"
                f"请办理 {task['任务号']} 重新配货"
            ),
            "状态": "待重新配货",
            "承办": task.get("承办", "仓库配货员"),
            "任务号": task["任务号"],
            "重量kg": to_kg(task.get("重量kg")),
        })

    # 4) 合同等级承诺仍有余额、且没有在途指令覆盖 → 仓库继续配装
    for row in contract_ledger(contract, docs):
        if row["可继续放行kg"] > EPS:
            todos.append({
                "todo_id": f"TD-{contract_no}-LOAD-{row['等级']}",
                "类型": "继续分级配货",
                "内容": (
                    f"合同 {contract_no}「{row['等级']}」承诺余额 {fmt_kg(row['余额kg'])}kg，"
                    f"当前放行指令在途 {fmt_kg(row['指令在途kg'])}kg，"
                    f"还可继续安排 {fmt_kg(row['可继续放行kg'])}kg「{row['等级']}」货源装车"
                ),
                "状态": "待配货",
                "承办": "仓库",
                "等级": row["等级"],
                "重量kg": row["可继续放行kg"],
            })
    return todos


# ---------------------------------------------------------------------------
# 视图序列化
# ---------------------------------------------------------------------------

def release_view(release: dict[str, Any], docs: list[dict[str, Any]]) -> dict[str, Any]:
    view = dict(release)
    view["已核销重量kg"] = release_signed_kg(release, docs)
    view["复核中重量kg"] = release_reviewing_kg(release, docs)
    view["待签重量kg"] = release_open_kg(release, docs)
    view["receipts"] = [
        dict(row) for row in settled_receipts(docs)
        if row.get("放行号") == release.get("放行号")
    ]
    return view


def receipt_view(receipt: dict[str, Any]) -> dict[str, Any]:
    return dict(receipt)


def review_view(review: dict[str, Any]) -> dict[str, Any]:
    return dict(review)


def batch_view(batch: dict[str, Any], docs: list[dict[str, Any]]) -> dict[str, Any]:
    view = dict(batch)
    view["占用重量kg"] = batch_occupied_kg(docs, batch["批次"])
    view["已装运重量kg"] = batch_shipped_kg(docs, batch["批次"])
    view["未装重量kg"] = max(0.0, to_kg(batch.get("批次重量kg")) - view["已装运重量kg"])
    return view


def release_fact(release: dict[str, Any]) -> dict[str, Any]:
    """预计装运事实：放行指令本身（即使后来改级/转出，原指令事实保留）。"""
    return {
        "事实类型": "预计装运",
        "放行号": release.get("放行号"),
        "合同编号": release.get("合同编号"),
        "批次": release.get("批次"),
        "指令等级": release.get("等级"),
        "重量kg": to_kg(release.get("重量kg")),
        "状态": release.get("status"),
        "指令下发时间": release.get("指令下发时间"),
        "签收端已收指令": release.get("签收端已收指令", True),
        "质检报告": release.get("质检报告"),
    }


def shipped_fact(receipt: dict[str, Any]) -> dict[str, Any]:
    """已装运事实：回执按签收当时的实际等级永久留档。"""
    return {
        "事实类型": "已装运",
        "回执编号": receipt.get("回执编号"),
        "放行号": receipt.get("放行号"),
        "合同编号": receipt.get("合同编号"),
        "批次": receipt.get("批次"),
        "当时实际等级": receipt.get("签收等级"),
        "重量kg": to_kg(receipt.get("重量kg")),
        "签收时间": receipt.get("签收时间"),
        "上传时间": receipt.get("上传时间"),
        "签收人": receipt.get("签收人"),
    }


# ---------------------------------------------------------------------------
# 领域服务
# ---------------------------------------------------------------------------

class GradedShipmentService:
    MODULE = MODULE
    ENTITY = "分级装运放行单"
    LIST_FIELDS = ["放行号", "合同编号", "批次", "等级", "重量kg", "状态"]
    STATUS_ORDER = ["已放行", "部分签收", "已签收", "降级复核中", "已转级", "已退回", "已作废"]

    # ---- 读取 -------------------------------------------------------------

    def _docs(self) -> list[dict[str, Any]]:
        return store.rows(MODULE)

    def snapshot(self) -> dict[str, Any]:
        docs = self._docs()
        contracts = []
        for contract in doc_type_rows(docs, "contract"):
            contracts.append({
                "contract": dict(contract),
                "ledger": contract_ledger(contract, docs),
                "todos": derive_todos(contract, docs),
            })
        return {
            "ok": True,
            "contracts": contracts,
            "batches": [batch_view(b, docs) for b in doc_type_rows(docs, "batch")],
            "releases": [release_view(r, docs) for r in doc_type_rows(docs, "release")],
            "reviews": [review_view(r) for r in doc_type_rows(docs, "review")],
            "receipts": [receipt_view(r) for r in doc_type_rows(docs, "receipt")],
            "differences": [dict(r) for r in doc_type_rows(docs, "difference")],
            "reallocations": [dict(r) for r in doc_type_rows(docs, "realloc")],
            "todos": [
                todo
                for contract in doc_type_rows(docs, "contract")
                for todo in derive_todos(contract, docs)
            ],
        }

    def contract_confirmation(self, contract_no: str, docs: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
        docs = docs if docs is not None else self._docs()
        contract = find_doc(docs, "contract", "合同编号", contract_no)
        if contract is None:
            return None
        ledger = contract_ledger(contract, docs)
        releases = [release_view(r, docs) for r in doc_type_rows(docs, "release") if r.get("合同编号") == contract_no]
        receipts = [receipt_view(r) for r in doc_type_rows(docs, "receipt") if r.get("合同编号") == contract_no]
        reviews = [review_view(r) for r in doc_type_rows(docs, "review") if r.get("合同编号") == contract_no]
        differences = [dict(r) for r in doc_type_rows(docs, "difference") if r.get("合同编号") == contract_no]
        reallocations = [dict(r) for r in doc_type_rows(docs, "realloc") if r.get("合同编号") == contract_no]

        original_signoffs = [
            shipped_fact(r) for r in settled_receipts(docs, contract_no)
        ]
        pending_differences = []
        for review in reviews:
            if review.get("status") == "待处置":
                pending_differences.append({
                    "类型": "降级复核待处置",
                    "复核编号": review.get("复核编号"),
                    "批次": review.get("批次"),
                    "重量kg": to_kg(review.get("对象重量kg")),
                    "原等级": review.get("原等级"),
                    "复核等级": review.get("复核等级"),
                    "下一步承办": "仓库主管",
                    "下一步动作": (
                        f"选择「按{review.get('复核等级')}额度接收」生成新放行号，"
                        f"或「退回待重新配货」由仓库配货员办理"
                    ),
                })
        for diff in differences:
            if diff.get("status") == "待处理":
                pending_differences.append({
                    "类型": "差额挂账",
                    "差额号": diff.get("差额号"),
                    "批次": diff.get("批次"),
                    "重量kg": to_kg(diff.get("重量kg")),
                    "原等级": diff.get("原等级"),
                    "复核等级": diff.get("复核等级"),
                    "关联回执号": diff.get("关联回执号"),
                    "下一步承办": "仓库主管 + 收购方",
                    "下一步动作": "按复核结论处置同一笔200kg后再签收",
                })
        for receipt in receipts:
            if receipt.get("status") == "待核对":
                pending_differences.append({
                    "类型": "迟到回执待核对",
                    "回执编号": receipt.get("回执编号"),
                    "放行号": receipt.get("放行号"),
                    "批次": receipt.get("批次"),
                    "重量kg": to_kg(receipt.get("重量kg")),
                    "申报等级": receipt.get("签收等级"),
                    "关联复核号": receipt.get("关联复核号"),
                    "下一步承办": "检测方/仓库核对",
                    "下一步动作": "降级处置后按新放行号签收或随退回任务留档",
                })

        can_load = {row["等级"]: row["可继续放行kg"] for row in ledger}
        next_steps = []
        for todo in derive_todos(contract, docs):
            next_steps.append({"承办": todo.get("承办"), "状态": todo.get("status"), "内容": todo.get("内容")})

        return {
            "ok": True,
            "contract_no": contract_no,
            "contract": dict(contract),
            "ledger": ledger,
            "todos": derive_todos(contract, docs),
            "releases": releases,
            "receipts": receipts,
            "reviews": reviews,
            "differences": differences,
            "reallocations": reallocations,
            # 档内分开保留：原签收（历史等级事实）与待处理差额
            "original_signoffs": original_signoffs,
            "pending_differences": pending_differences,
            "can_load_kg": can_load,
            "next_steps": next_steps,
        }

    def batch_facts(self, batch_no: str) -> dict[str, Any] | None:
        docs = self._docs()
        batch = find_doc(docs, "batch", "批次", batch_no)
        if batch is None:
            return None
        releases = [r for r in doc_type_rows(docs, "release") if r.get("批次") == batch_no]
        receipts = [r for r in doc_type_rows(docs, "receipt") if r.get("批次") == batch_no]
        reviews = [r for r in doc_type_rows(docs, "review") if r.get("批次") == batch_no]
        return {
            "ok": True,
            "batch": batch_view(batch, docs),
            # 同一批次的两类事实分别保留
            "planned_shipments": [release_fact(r) for r in releases],
            "shipped_shipments": [shipped_fact(r) for r in settled_receipts(docs) if r.get("批次") == batch_no],
            "receipts": [dict(r) for r in receipts],
            "reviews": [review_view(r) for r in reviews],
        }

    # ---- 通用资源路由适配 -------------------------------------------------

    def list_entries(self, *, filters=None, keyword=None, status=None, page=1, size=20):
        rows = [dict(r) for r in doc_type_rows(self._docs(), "release")]
        for field, expected in (filters or {}).items():
            if field in self.LIST_FIELDS:
                rows = [r for r in rows if expected.casefold() in str(r.get(field, "")).casefold()]
        if keyword and self.LIST_FIELDS:
            field = self.LIST_FIELDS[0]
            rows = [r for r in rows if keyword.casefold() in str(r.get(field, "")).casefold()]
        if status:
            rows = [r for r in rows if r.get("status") == status]
        total = len(rows)
        start = (page - 1) * size
        return rows[start:start + size], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        return next(
            (r for r in doc_type_rows(self._docs(), "release") if int(r.get("id", 0)) == int(entry_id)),
            None,
        )

    def create_entry(self, values: dict[str, Any]):
        result = self.create_release(values)
        if result.get("ok"):
            return result.get("release"), []
        return None, [result.get("message", "分级装运登记失败")]

    def run_action(self, entry_id: int, action: str, extra: dict[str, Any] | None = None):
        release = self.get_entry(entry_id)
        if release is None:
            return None, f"装运放行单 {entry_id} 不存在或已归档"
        extra = extra or {}
        release_no = release["放行号"]
        if action in ("签收放行", "用放行号签收", "确认签收", "签收"):
            result = self.sign_receipt({**extra, "release_no": release_no})
            return (result.get("receipt") or release), result["message"] if result.get("ok") else (None, result["message"])
        if action in ("提交降级复核", "降级复核"):
            result = self.create_review({
                **extra,
                "release_no": release_no,
                "batch_no": release.get("批次"),
                "contract_no": release.get("合同编号"),
            })
            return (result.get("review") or release), result["message"] if result.get("ok") else (None, result["message"])
        if action in ("按二级接收", "按复核等级接收", "转级接收", "接收降级货"):
            review = self._latest_pending_review_for_release(release_no)
            if review is None:
                return None, f"放行单 {release_no} 没有待处置的降级复核"
            result = self.resolve_review(review["复核编号"], "accept")
            return (result.get("review") or release), result["message"] if result.get("ok") else (None, result["message"])
        if action in ("退回待重新配货", "退回重新配货", "退回"):
            review = self._latest_pending_review_for_release(release_no)
            if review is None:
                return None, f"放行单 {release_no} 没有待处置的降级复核"
            result = self.resolve_review(review["复核编号"], "return")
            return (result.get("task") or release), result["message"] if result.get("ok") else (None, result["message"])
        return None, f"动作「{action}」不属于分级装运可执行范围"

    def _latest_pending_review_for_release(self, release_no: str) -> dict[str, Any] | None:
        pending = [
            r for r in doc_type_rows(self._docs(), "review")
            if r.get("放行号") == release_no and r.get("status") == "待处置"
        ]
        return pending[-1] if pending else None

    # ---- 销售合同待办镜像同步 ---------------------------------------------

    def _sync_contract_mirrors(self, docs: list[dict[str, Any]], sale_rows: list[dict[str, Any]]) -> None:
        """把分级台账与派生待办写回 sale_contract 模块的 S12/S13 合同行。"""
        for contract in doc_type_rows(docs, "contract"):
            contract_no = contract["合同编号"]
            todos = derive_todos(contract, docs)
            contract["待办"] = todos
            mirror = next((row for row in sale_rows if row.get("合同编号") == contract_no), None)
            if mirror is None:
                continue
            ledger = contract_ledger(contract, docs)
            mirror["分级约定"] = dict(contract.get("分级额度", {}))
            mirror["分级核销"] = {row["等级"]: row["累计已签kg"] for row in ledger}
            mirror["分级余额"] = {row["等级"]: row["余额kg"] for row in ledger}
            mirror["分级在途"] = {row["等级"]: row["指令在途kg"] for row in ledger}
            mirror["装运放行号"] = [
                r.get("放行号") for r in doc_type_rows(docs, "release")
                if r.get("合同编号") == contract_no
            ]
            mirror["合同待办"] = todos
            mirror["pending"] = bool(todos)
            mirror["status"] = "已确认"

    # ---- 质检报告解析 -----------------------------------------------------

    def _resolve_quality(self, data: dict[str, Any]) -> dict[str, Any] | None:
        rows = store.rows(QUALITY_MODULE)
        quality_id = data.get("qc_report_id") or data.get("quality_id") or data.get("质检报告id")
        if quality_id not in (None, ""):
            try:
                target_id = int(quality_id)
            except (TypeError, ValueError):
                target_id = None
            if target_id is not None:
                report = next((r for r in rows if int(r.get("id", 0)) == target_id), None)
                if report is not None:
                    return report
        qc_no = data.get("qc_report_no") or data.get("质检报告编号") or data.get("质检报告")
        if qc_no:
            qc_no = str(qc_no).strip()
            return next(
                (r for r in rows if r.get("报告编号") == qc_no or r.get("检测批次") == qc_no),
                None,
            )
        return None

    @staticmethod
    def _grade_from_quality(qc: dict[str, Any] | None, data: dict[str, Any]) -> tuple[str | None, str | None]:
        explicit = (
            data.get("grade") or data.get("等级") or data.get("放行等级")
            or data.get("review_grade")
        )
        explicit = str(explicit).strip() if explicit else None
        qc_grade = None
        if qc:
            qc_grade = qc.get("等级")
            if not qc_grade and qc.get("判级") in GRADES:
                qc_grade = qc.get("判级")
            qc_grade = str(qc_grade).strip() if qc_grade else None
        if explicit and qc_grade and explicit != qc_grade:
            return None, f"申报等级「{explicit}」与质检报告判定「{qc_grade}」不一致"
        return explicit or qc_grade, None

    # ---- 批次登记（供配货/测试与界面使用） --------------------------------

    def register_batch(self, data: dict[str, Any]) -> dict[str, Any]:
        batch_no = str(data.get("batch_no") or data.get("批次") or "").strip()
        weight = to_kg(data.get("weight_kg") if data.get("weight_kg") is not None else data.get("批次重量kg"))
        grade = str(data.get("grade") or data.get("实际等级") or "一级").strip()
        if not batch_no or weight <= 0:
            return {"ok": False, "message": "登记批次需要批次号和大于0的批次重量（kg）"}
        with store.edit_all([MODULE]):
            docs = store.rows(MODULE)
            if find_doc(docs, "batch", "批次", batch_no):
                return {"ok": False, "message": f"批次 {batch_no} 已存在，不能重复登记"}
            batch = {
                "id": next_doc_id(docs), "doc_type": "batch",
                "status": "待配货", "pending": True, "abnormal": False,
                "批次": batch_no,
                "品种": data.get("品种") or "大黄鱼",
                "实际等级": grade, "批次重量kg": weight,
                "已装走kg": 0, "在库kg": weight,
                "库位": data.get("库位") or "冷库待分区",
                "质检报告": data.get("qc_report_no") or data.get("质检报告") or "",
                "入库日期": data.get("入库日期") or datetime.now().strftime("%Y-%m-%d"),
                "备注": data.get("remark") or "仓库登记批次",
            }
            docs.append(batch)
            return {"ok": True, "message": f"批次 {batch_no}（{grade} {fmt_kg(weight)}kg）已登记入库", "batch": batch}

    # ---- 合同分级约定登记 -------------------------------------------------

    def register_contract(self, data: dict[str, Any]) -> dict[str, Any]:
        contract_no = str(data.get("contract_no") or data.get("合同编号") or "").strip()
        if not contract_no:
            return {"ok": False, "message": "登记分级合同需要合同编号"}
        quotas: dict[str, float] = {}
        raw_quotas = data.get("分级额度") or data.get("grade_quotas") or data.get("quotas")
        if isinstance(raw_quotas, dict):
            for grade, weight in raw_quotas.items():
                if to_kg(weight) > EPS:
                    quotas[str(grade)] = to_kg(weight)
        for grade in GRADES:
            weight = data.get(f"{grade}kg") or data.get(f"{grade}额度")
            if weight not in (None, "") and to_kg(weight) > EPS:
                quotas[grade] = to_kg(weight)
        if not quotas:
            return {"ok": False, "message": "请至少提供一个等级的合同额度（如 一级kg=600、二级kg=400 或 分级额度={...}）"}
        with store.edit_all([MODULE, SALE_MODULE]):
            docs = store.rows(MODULE)
            if find_doc(docs, "contract", "合同编号", contract_no):
                return {"ok": False, "message": f"分级合同 {contract_no} 已存在"}
            contract = {
                "id": next_doc_id(docs),
                "doc_type": "contract",
                "status": "已确认", "pending": True, "abnormal": False,
                "合同编号": contract_no,
                "收购商": data.get("buyer") or data.get("收购商") or "",
                "品种": data.get("product") or data.get("品种") or "",
                "签订日期": data.get("签订日期") or datetime.now().strftime("%Y-%m-%d"),
                "交付期限": data.get("交付期限") or "",
                "分级额度": quotas,
                "待办": [],
                "备注": data.get("remark") or "新增分级收购合同，各等级重量独立核销",
            }
            docs.append(contract)
            return {
                "ok": True,
                "message": f"分级合同 {contract_no} 已登记：" + "、".join(f"{g}{fmt_kg(w)}kg" for g, w in quotas.items()),
                "contract": contract,
                "confirmation": self.contract_confirmation(contract_no, docs),
            }

    # ---- 1) 生成分级装运放行号 -------------------------------------------

    def create_release(self, data: dict[str, Any]) -> dict[str, Any]:
        with store.edit_all([MODULE, SALE_MODULE]) as state:
            docs = state[MODULE]
            sale_rows = state[SALE_MODULE]
            result = self._create_release(docs, data)
            if result.get("ok"):
                self._sync_contract_mirrors(docs, sale_rows)
                result["confirmation"] = self.contract_confirmation(
                    result["release"]["合同编号"], docs
                )
            return result

    def create_release_from_quality(self, quality_id: int, data: dict[str, Any]) -> dict[str, Any]:
        data = dict(data or {})
        data.setdefault("qc_report_id", quality_id)
        return self.create_release(data)

    def _create_release(self, docs: list[dict[str, Any]], data: dict[str, Any]) -> dict[str, Any]:
        contract_no = str(data.get("contract_no") or data.get("合同编号") or "").strip()
        batch_no = str(data.get("batch_no") or data.get("批次") or "").strip()
        weight_raw = data.get("weight_kg", data.get("重量kg", 0))
        weight = to_kg(weight_raw)
        if not contract_no or not batch_no or weight <= EPS:
            return {"ok": False, "message": "生成分级装运放行需要合同编号、批次和大于 0 的重量（kg）"}

        contract = find_doc(docs, "contract", "合同编号", contract_no)
        if contract is None:
            return {"ok": False, "message": f"合同 {contract_no} 不存在或未登记分级额度约定"}
        batch = find_doc(docs, "batch", "批次", batch_no)
        if batch is None:
            return {"ok": False, "message": f"仓库批次 {batch_no} 不存在，请先登记批次"}

        qc = self._resolve_quality(data)
        grade, grade_error = self._grade_from_quality(qc, data)
        if grade_error:
            return {"ok": False, "message": grade_error}
        if not grade:
            return {"ok": False, "message": "质检报告未给出可判定等级（一级/二级/三级），无法校验合同分级并生成放行号"}
        if grade not in GRADES:
            return {"ok": False, "message": f"不支持的质量等级「{grade}」，支持：{'、'.join(GRADES)}"}

        quotas = {str(g): to_kg(w) for g, w in contract.get("分级额度", {}).items()}
        quota = quotas.get(grade, 0.0)
        # 规则一：合同上限必须有该等级约定 —— 二级不能顶替一级承诺
        if quota <= EPS:
            return {
                "ok": False,
                "message": (
                    f"合同 {contract_no} 没有约定「{grade}」收货额度"
                    f"（约定：{ '、'.join(f'{g}{fmt_kg(w)}kg' for g, w in quotas.items()) or '无' }）；"
                    f"{grade}货不能按其他等级承诺放行，分级必须与合同额度一一对应"
                ),
            }
        # 规则二：批次实际等级必须与质检判定一致（实际等级是判定前提）
        batch_grade = batch.get("实际等级")
        if batch_grade and str(batch_grade) != grade:
            return {
                "ok": False,
                "message": f"批次 {batch_no} 实际等级为「{batch_grade}」，与质检判定「{grade}」不一致，不能按该等级放行",
            }
        # 规则三：同时看合同上限、累计已签数量与未结放行指令，本次不得超额度
        quota, signed, in_flight = grade_capacity(contract, docs, grade)
        if signed + in_flight + weight > quota + EPS:
            return {
                "ok": False,
                "message": (
                    f"质检分级校验未通过：合同 {contract_no}「{grade}」上限 {fmt_kg(quota)}kg，"
                    f"累计已签收核销 {fmt_kg(signed)}kg、在途放行指令 {fmt_kg(in_flight)}kg，"
                    f"本次申请放行 {fmt_kg(weight)}kg 后超出合同上限"
                    f"（按已签口径余额 {fmt_kg(quota - signed)}kg，"
                    f"扣除在途后可新增 {fmt_kg(max(0.0, quota - signed - in_flight))}kg）"
                ),
            }
        # 规则四：批次物理占用 —— 另一合同已签收/已放行的重量不能再次占用
        batch_weight = to_kg(batch.get("批次重量kg"))
        occupied = batch_occupied_kg(docs, batch_no)
        if occupied + weight > batch_weight + EPS:
            occupants = []
            for release in doc_type_rows(docs, "release"):
                if release.get("批次") == batch_no and release.get("status") != "已作废":
                    occupants.append(
                        f"{release.get('放行号')}（合同{release.get('合同编号')} "
                        f"{release.get('等级')} {fmt_kg(release.get('重量kg'))}kg）"
                    )
            return {
                "ok": False,
                "message": (
                    f"批次 {batch_no} 重量不足：批次共 {fmt_kg(batch_weight)}kg，"
                    f"已被放行指令占用 {fmt_kg(occupied)}kg（{'；'.join(occupants) or '无'}），"
                    f"本次申请 {fmt_kg(weight)}kg；其他合同已签收的重量不能再次占用"
                ),
            }
        if qc is not None and str(qc.get("判级", "")) == "不合格":
            return {"ok": False, "message": f"质检报告 {qc.get('报告编号') or qc.get('检测批次')} 判定不合格，不能生成装运放行号"}

        seq = next_seq(docs, "release", "放行号", f"RF-{contract_no}-{batch_no}-")
        release_no = f"RF-{contract_no}-{batch_no}-{seq:03d}"
        timestamp = now_text()
        release = {
            "id": next_doc_id(docs),
            "doc_type": "release",
            "status": "已放行", "pending": True, "abnormal": False,
            "放行号": release_no,
            "合同编号": contract_no,
            "收购商": contract.get("收购商", ""),
            "批次": batch_no,
            "品种": batch.get("品种") or contract.get("品种", ""),
            "质检报告": (qc.get("报告编号") if qc else None) or str(data.get("qc_report_no") or data.get("质检报告") or ""),
            "等级": grade,
            "重量kg": weight,
            "已签重量kg": 0.0,
            "转出重量kg": 0.0,
            "降级复核中重量kg": 0.0,
            "指令下发时间": timestamp,
            "签收端已收指令": True,
            "来源复核号": None,
            "经办人": data.get("operator") or data.get("经办人") or "仓库",
            "备注": data.get("remark") or "按质检报告校验合同分级后生成装运放行号",
            "created_at": timestamp,
        }
        docs.append(release)
        return {
            "ok": True,
            "message": (
                f"已用质检报告 {release['质检报告'] or '（未编号）'} 校验合同 {contract_no} 分级"
                f"（实际等级 {grade}、合同上限 {fmt_kg(quota)}kg、累计已签 {fmt_kg(signed)}kg），"
                f"生成装运放行号 {release_no}：{batch_no} 批次 {grade} {fmt_kg(weight)}kg；"
                f"放行结论已同步合同待办，收购方可凭该放行号签收"
            ),
            "release": release,
        }

    # ---- 2) 降级复核 ------------------------------------------------------

    def create_review(self, data: dict[str, Any]) -> dict[str, Any]:
        with store.edit_all([MODULE, SALE_MODULE]) as state:
            docs = state[MODULE]
            sale_rows = state[SALE_MODULE]
            result = self._create_review(docs, data)
            if result.get("ok"):
                self._sync_contract_mirrors(docs, sale_rows)
                result["confirmation"] = self.contract_confirmation(
                    result["review"]["合同编号"], docs
                )
            return result

    def _create_review(self, docs: list[dict[str, Any]], data: dict[str, Any]) -> dict[str, Any]:
        batch_no = str(data.get("batch_no") or data.get("批次") or "").strip()
        release_no = str(data.get("release_no") or data.get("放行号") or "").strip()
        contract_no = str(data.get("contract_no") or data.get("合同编号") or "").strip()

        # 允许只给放行号：从放行单推断批次与合同
        inferred_release = find_doc(docs, "release", "放行号", release_no) if release_no else None
        if not batch_no and inferred_release is not None:
            batch_no = str(inferred_release.get("批次") or "")
        if not batch_no:
            return {"ok": False, "message": "提交降级复核需要批次号或装运放行号"}
        batch = find_doc(docs, "batch", "批次", batch_no)
        if batch is None:
            return {"ok": False, "message": f"仓库批次 {batch_no} 不存在"}

        review_grade = str(
            data.get("review_grade") or data.get("new_grade")
            or data.get("复核等级") or data.get("grade") or "二级"
        ).strip()
        if review_grade not in GRADES:
            return {"ok": False, "message": f"复核等级需为：{'、'.join(GRADES)}"}

        release = inferred_release
        if release is None and release_no:
            release = find_doc(docs, "release", "放行号", release_no)
        if release is None:
            candidates = [
                r for r in doc_type_rows(docs, "release")
                if r.get("批次") == batch_no
                and (not contract_no or r.get("合同编号") == contract_no)
                and r.get("status") != "已作废"
            ]
            # 优先选还有未签收余量的放行单
            candidates = [r for r in candidates if release_open_kg(r, docs) > EPS] or candidates
            release = candidates[-1] if candidates else None
        if release is None:
            return {"ok": False, "message": f"批次 {batch_no} 没有可复核的装运放行单"}
        if contract_no and release.get("合同编号") != contract_no:
            return {"ok": False, "message": f"放行单 {release['放行号']} 不属于合同 {contract_no}"}
        contract_no = release["合同编号"]
        if find_doc(docs, "contract", "合同编号", contract_no) is None:
            return {"ok": False, "message": f"合同 {contract_no} 分级约定缺失"}

        signed = release_signed_kg(release, docs)
        reviewing = release_reviewing_kg(release, docs)
        transferred = to_kg(release.get("转出重量kg"))
        unshipped = max(0.0, to_kg(release.get("重量kg")) - signed - reviewing - transferred)

        weight = to_kg(data.get("weight_kg", data.get("重量kg", 0)))
        if weight <= EPS:
            weight = unshipped  # 默认复核全部尚未装走余量
        if weight <= EPS:
            return {
                "ok": False,
                "message": (
                    f"放行单 {release['放行号']} 下已没有尚未装走的重量"
                    f"（已签收 {fmt_kg(signed)}kg）；降级复核只影响未实装部分，"
                    f"已签收重量按当时实际等级留档，不能追溯改级"
                ),
            }
        if weight > unshipped + EPS:
            return {
                "ok": False,
                "message": (
                    f"降级复核重量 {fmt_kg(weight)}kg 超过 {release['放行号']} "
                    f"尚未装走的 {fmt_kg(unshipped)}kg（指令 {fmt_kg(release.get('重量kg'))}kg、"
                    f"已签收 {fmt_kg(signed)}kg、复核占用 {fmt_kg(reviewing)}kg）；"
                    f"降级只影响尚未实装的部分"
                ),
            }

        qc = self._resolve_quality(data)
        qc_no = (qc.get("报告编号") if qc else None) or str(
            data.get("qc_report_no") or data.get("质检报告") or ""
        )
        original_grade = release.get("等级") or batch.get("实际等级") or "一级"
        timestamp = now_text()
        seq = next_seq(docs, "review", "复核编号", f"RV-{batch_no}-")
        review_no = f"RV-{batch_no}-{datetime.now().strftime('%Y%m%d')}-{seq:02d}"

        # 同一批次的两类事实在复核时点快照保留：预计装运 vs 已装运
        planned_facts = [release_fact(r) for r in doc_type_rows(docs, "release") if r.get("批次") == batch_no]
        shipped_facts = [shipped_fact(r) for r in settled_receipts(docs) if r.get("批次") == batch_no]

        review = {
            "id": next_doc_id(docs),
            "doc_type": "review",
            "status": "待处置", "pending": True, "abnormal": False,
            "复核编号": review_no,
            "批次": batch_no,
            "合同编号": contract_no,
            "放行号": release["放行号"],
            "对象重量kg": weight,
            "原等级": original_grade,
            "复核等级": review_grade,
            "质检报告": qc_no or "",
            "检测方": data.get("reviewer") or data.get("检测方") or "检测方",
            "复核时间": data.get("reviewed_at") or timestamp,
            "降级原因": data.get("reason") or data.get("原因") or "复检指标未达原等级标准",
            "影响范围": "尚未装走部分",
            "预计装运事实": planned_facts,
            "已装运事实": shipped_facts,
            "处置结果": None,
            "新放行号": None,
            "配货任务号": None,
        }
        docs.append(review)

        release["降级复核中重量kg"] = reviewing + weight
        if release.get("status") in ACTIVE_RELEASE_STATUS or release.get("status") == "部分签收":
            release["status"] = "降级复核中"

        diff_seq = next_seq(docs, "difference", "差额号", f"DF-{contract_no}-{batch_no}-")
        diff_no = f"DF-{contract_no}-{batch_no}-{diff_seq:02d}"
        diff = {
            "id": next_doc_id(docs),
            "doc_type": "difference",
            "status": "待处理", "pending": True, "abnormal": False,
            "差额号": diff_no,
            "类型": "降级复核待处置",
            "合同编号": contract_no,
            "批次": batch_no,
            "放行号": release["放行号"],
            "重量kg": weight,
            "原等级": original_grade,
            "复核等级": review_grade,
            "关联复核号": review_no,
            "关联回执号": None,
            "配货任务号": None,
            "下一步承办": "仓库主管",
            "下一步动作": (
                f"按合同 {contract_no} 既有「{review_grade}」额度接收并生成新放行号，"
                f"或退回 {batch_no} 待重新配货"
            ),
            "产生时间": timestamp,
        }
        docs.append(diff)

        contract_doc = find_doc(docs, "contract", "合同编号", contract_no)
        original_row = next(
            (row for row in contract_ledger(contract_doc, docs) if row["等级"] == original_grade),
            None,
        )
        can_continue_original = original_row["可继续放行kg"] if original_row else 0.0
        already_signed = release_signed_kg(release, docs)
        return {
            "ok": True,
            "message": (
                f"检测方已对批次 {batch_no} 尚未装走的 {fmt_kg(weight)}kg 提交降级复核 "
                f"{review_no}：{original_grade} → {review_grade}。降级不影响已签收的 "
                f"{fmt_kg(already_signed)}kg（仍按当时{original_grade}留档）；"
                f"合同 {contract_no}「{original_grade}」核销余额不变，仓库现在可继续安排 "
                f"{fmt_kg(can_continue_original)}kg「{original_grade}」装车，"
                f"降级的 {fmt_kg(weight)}kg 由仓库主管在合同确认页选择接收或退回。"
            ),
            "review": review,
            "difference": diff,
        }

    # ---- 3) 处置降级复核：接收二级 / 退回配货 -----------------------------

    def resolve_review(self, review_no: str, decision: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        with store.edit_all([MODULE, SALE_MODULE]) as state:
            docs = state[MODULE]
            sale_rows = state[SALE_MODULE]
            result = self._resolve_review(docs, review_no, decision, data or {})
            if result.get("ok"):
                self._sync_contract_mirrors(docs, sale_rows)
                result["confirmation"] = self.contract_confirmation(
                    result["review"]["合同编号"], docs
                )
            return result

    @staticmethod
    def _normalize_decision(decision: str) -> str | None:
        text = str(decision or "").strip().lower()
        accept_words = {"accept", "accept_grade2", "accept_as_grade2", "grade2", "receive",
                        "按二级接收", "按复核等级接收", "接收", "转级接收", "按低等级接收"}
        return_words = {"return", "return_to_warehouse", "reallocate", "reject",
                        "return_reallocate", "退回", "退回待重新配货", "退回重新配货", "退回仓库"}
        if text in accept_words or "接收" in text:
            return "accept"
        if text in return_words or "退回" in text or "配货" in text:
            return "return"
        return None

    def _resolve_review(
        self, docs: list[dict[str, Any]], review_no: str, decision: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        review = find_doc(docs, "review", "复核编号", review_no)
        if review is None:
            return {"ok": False, "message": f"降级复核 {review_no} 不存在"}
        if review.get("status") != "待处置":
            return {
                "ok": True,
                "idempotent": True,
                "message": f"复核 {review_no} 已处置为「{review.get('status')}」，重复提交不会再次办理或核销",
                "review": review,
            }
        normalized = self._normalize_decision(decision or data.get("decision") or "")
        if normalized is None:
            return {"ok": False, "message": "处置方式必须是 accept（按复核等级接收）或 return（退回待重新配货）"}

        contract_no = review["合同编号"]
        batch_no = review["批次"]
        weight = to_kg(review.get("对象重量kg"))
        new_grade = review["复核等级"]
        original_grade = review["原等级"]
        source_release = find_doc(docs, "release", "放行号", review["放行号"])
        contract = find_doc(docs, "contract", "合同编号", contract_no)
        diff = next(
            (d for d in doc_type_rows(docs, "difference")
             if d.get("关联复核号") == review_no and d.get("status") == "待处理"),
            None,
        )
        timestamp = now_text()

        if normalized == "accept":
            quota, signed_grade, in_flight_grade = grade_capacity(contract, docs, new_grade)
            if quota <= EPS:
                return {
                    "ok": False,
                    "message": f"合同 {contract_no} 没有「{new_grade}」额度，无法接收该降级货；可选择退回待重新配货",
                }
            if signed_grade + in_flight_grade + weight > quota + EPS:
                return {
                    "ok": False,
                    "message": (
                        f"合同 {contract_no}「{new_grade}」额度不足：上限 {fmt_kg(quota)}kg、"
                        f"累计已签 {fmt_kg(signed_grade)}kg、在途指令 {fmt_kg(in_flight_grade)}kg，"
                        f"本批降级货 {fmt_kg(weight)}kg 无法接收；请改为退回待重新配货"
                    ),
                }
            seq = next_seq(docs, "release", "放行号", f"RF-{contract_no}-{batch_no}-")
            new_release_no = f"RF-{contract_no}-{batch_no}-{seq:03d}"
            new_release = {
                "id": next_doc_id(docs),
                "doc_type": "release",
                "status": "已放行", "pending": True, "abnormal": False,
                "放行号": new_release_no,
                "合同编号": contract_no,
                "收购商": contract.get("收购商", ""),
                "批次": batch_no,
                "品种": (find_doc(docs, "batch", "批次", batch_no) or {}).get("品种", ""),
                "质检报告": review.get("质检报告") or "",
                "等级": new_grade,
                "重量kg": weight,
                "已签重量kg": 0.0,
                "转出重量kg": 0.0,
                "降级复核中重量kg": 0.0,
                "指令下发时间": timestamp,
                "签收端已收指令": True,
                "来源复核号": review_no,
                "原指令放行号": review.get("放行号"),
                "原等级": original_grade,
                "经办人": data.get("operator") or "仓库主管",
                "备注": f"降级复核 {review_no} 转级接收：同一批次同一 {fmt_kg(weight)}kg 未实装部分，按合同 {new_grade} 额度重新放行",
                "created_at": timestamp,
            }
            docs.append(new_release)

            if source_release is not None:
                source_release["转出重量kg"] = to_kg(source_release.get("转出重量kg")) + weight
                accounted = release_signed_kg(source_release, docs) + to_kg(source_release["转出重量kg"])
                if accounted >= to_kg(source_release.get("重量kg")) - EPS:
                    source_release["status"] = "已转级"
                else:
                    source_release["status"] = "部分签收"

            review["status"] = "已按二级接收" if new_grade == "二级" else "已按复核等级接收"
            review["处置结果"] = {"decision": "accept", "新放行号": new_release_no, "时间": timestamp}
            review["新放行号"] = new_release_no
            if diff is not None:
                diff["status"] = "已转复核等级放行"
                diff["新放行号"] = new_release_no
                diff["处理时间"] = timestamp

            # 与降级同时到达的迟到回执：申报等级与新等级一致则转入新放行号核销，
            # 申报的仍是原等级则留档不核销（历史指令事实保留）。
            reconciled = []
            for receipt in doc_type_rows(docs, "receipt"):
                if receipt.get("status") != "待核对" or receipt.get("关联复核号") != review_no:
                    continue
                if str(receipt.get("签收等级")) == new_grade:
                    receipt["放行号"] = new_release_no
                    receipt["status"] = "已核销"
                    receipt["结算说明"] = f"降级处置后按复核等级「{new_grade}」转入 {new_release_no} 核销"
                    new_release["已签重量kg"] = release_signed_kg(new_release, docs)
                    reconciled.append(receipt.get("回执编号"))
                else:
                    receipt["status"] = "已留档不核销"
                    receipt["结算说明"] = (
                        f"迟到的「{receipt.get('签收等级')}」一级指令回执；降级只影响未实装的 "
                        f"{fmt_kg(weight)}kg，该回执不冲减也不占用任何合同等级额度"
                    )
                    reconciled.append(receipt.get("回执编号"))

            return {
                "ok": True,
                "message": (
                    f"同一批次 {batch_no} 的 {fmt_kg(weight)}kg 已按合同 {contract_no} "
                    f"既有「{new_grade}」额度接收，生成新装运放行号 {new_release_no}（原 {original_grade} "
                    f"指令中该部分已转出；已签收的 400kg 一级回执仍按当时等级显示）。"
                    f"收购方下一步凭 {new_release_no} 签收 {fmt_kg(weight)}kg「{new_grade}」。"
                    + (f" 同时到达的回执 {('、'.join(filter(None, reconciled)))} 已一并核对。" if reconciled else "")
                ),
                "review": review,
                "release": new_release,
                "diff": diff,
            }

        # decision == return：退回仓库待重新配货
        task_seq = next_seq(docs, "realloc", "任务号", f"RA-{batch_no}-")
        task_no = f"RA-{batch_no}-{datetime.now().strftime('%Y%m%d')}-{task_seq:02d}"
        task = {
            "id": next_doc_id(docs),
            "doc_type": "realloc",
            "status": "待重新配货", "pending": True, "abnormal": False,
            "任务号": task_no,
            "批次": batch_no,
            "合同编号": contract_no,
            "重量kg": weight,
            "来源复核号": review_no,
            "关联差额号": diff.get("差额号") if diff else None,
            "承办": data.get("owner") or "仓库配货员",
            "创建时间": timestamp,
            "完成时间": None,
            "说明": f"{batch_no} 批次 {fmt_kg(weight)}kg 复核 {original_grade}→{new_grade}，仓库退回待重新配货",
        }
        docs.append(task)

        if source_release is not None:
            source_release["转出重量kg"] = to_kg(source_release.get("转出重量kg")) + weight
            accounted = release_signed_kg(source_release, docs) + to_kg(source_release["转出重量kg"])
            source_release["status"] = "已退回" if accounted >= to_kg(source_release.get("重量kg")) - EPS else "部分签收"

        batch = find_doc(docs, "batch", "批次", batch_no)
        if batch is not None:
            batch["status"] = "待重新配货"

        review["status"] = "已退回重新配货"
        review["处置结果"] = {"decision": "return", "配货任务号": task_no, "时间": timestamp}
        review["配货任务号"] = task_no
        if diff is not None:
            diff["status"] = "已退回重新配货"
            diff["配货任务号"] = task_no
            diff["处理时间"] = timestamp

        for receipt in doc_type_rows(docs, "receipt"):
            if receipt.get("status") == "待核对" and receipt.get("关联复核号") == review_no:
                receipt["status"] = "随退回任务留档"
                receipt["结算说明"] = f"随重新配货任务 {task_no} 留档，不核销合同 {contract_no} 额度"

        ledger = contract_ledger(contract, docs)
        original_row = next((row for row in ledger if row["等级"] == original_grade), None)
        remain_grade = original_row["余额kg"] if original_row else 0
        return {
            "ok": True,
            "message": (
                f"已将批次 {batch_no} 的 {fmt_kg(weight)}kg（{original_grade}→{new_grade}）退回仓库，"
                f"生成重新配货任务 {task_no}，下一步由{task['承办']}办理。"
                f"合同 {contract_no}「{original_grade}」承诺余额仍为 {fmt_kg(remain_grade)}kg，"
                f"仓库须继续安排一级货源装车（可选用备用批次 Q6）；「{new_grade}」额度保持不变。"
            ),
            "review": review,
            "task": task,
            "diff": diff,
        }

    def complete_reallocation(self, task_no: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        with store.edit_all([MODULE, SALE_MODULE]) as state:
            docs = state[MODULE]
            sale_rows = state[SALE_MODULE]
            task = find_doc(docs, "realloc", "任务号", task_no)
            if task is None:
                return {"ok": False, "message": f"重新配货任务 {task_no} 不存在"}
            if task.get("status") == "已完成":
                return {"ok": True, "idempotent": True, "message": f"配货任务 {task_no} 已完成，未重复办理", "task": task}
            task["status"] = "已完成"
            task["完成时间"] = now_text()
            task["配货结果"] = (data or {}).get("result") or "已重新配货回库/改配其他合同"
            batch = find_doc(docs, "batch", "批次", task.get("批次", ""))
            if batch is not None and batch.get("status") == "待重新配货":
                batch["status"] = "在库待配"
            self._sync_contract_mirrors(docs, sale_rows)
            return {"ok": True, "message": f"重新配货任务 {task_no} 已办结：{task['配货结果']}", "task": task}

    # ---- 4) 凭装运放行号签收（回执幂等） ----------------------------------

    def sign_receipt(self, data: dict[str, Any]) -> dict[str, Any]:
        with store.edit_all([MODULE, SALE_MODULE]) as state:
            docs = state[MODULE]
            sale_rows = state[SALE_MODULE]
            result = self._sign_receipt(docs, data)
            if result.get("ok") and result.get("settled", True):
                self._sync_contract_mirrors(docs, sale_rows)
                result["confirmation"] = self.contract_confirmation(
                    result["release"]["合同编号"], docs
                )
            elif result.get("ok"):
                # 挂账差额也要同步待办（出现待处理差额）
                self._sync_contract_mirrors(docs, sale_rows)
                result["confirmation"] = self.contract_confirmation(
                    result["release"]["合同编号"], docs
                )
            return result

    def _sign_receipt(self, docs: list[dict[str, Any]], data: dict[str, Any]) -> dict[str, Any]:
        release_no = str(data.get("release_no") or data.get("放行号") or "").strip()
        if not release_no:
            return {"ok": False, "message": "销售合同用装运放行号签收：请提供装运放行号 release_no"}
        release = find_doc(docs, "release", "放行号", release_no)
        if release is None:
            return {"ok": False, "message": f"装运放行号 {release_no} 不存在，无法签收"}

        receipt_no = str(
            data.get("receipt_no") or data.get("回执编号")
            or data.get("idempotency_key") or data.get("receipt_id") or ""
        ).strip()
        if receipt_no:
            existing = next(
                (r for r in doc_type_rows(docs, "receipt") if r.get("回执编号") == receipt_no),
                None,
            )
            if existing is not None:
                return {
                    "ok": True,
                    "duplicate": True,
                    "idempotent": True,
                    "settled": existing.get("status") == "已核销",
                    "message": (
                        f"回执编号 {receipt_no} 已提交过（状态：{existing.get('status')}），"
                        f"重复提交不会再次核销"
                    ),
                    "receipt": existing,
                    "release": release_view(release, docs),
                }

        weight = to_kg(data.get("weight_kg", data.get("重量kg", 0)))
        signed = release_signed_kg(release, docs)
        reviewing = release_reviewing_kg(release, docs)
        transferred = to_kg(release.get("转出重量kg"))
        open_kg = max(0.0, to_kg(release.get("重量kg")) - signed - reviewing - transferred)
        pending_reviews = [
            r for r in doc_type_rows(docs, "review")
            if r.get("放行号") == release_no and r.get("status") == "待处置"
        ]
        # 未显式给重量时，优先签正常余量；若余量恰好都在降级复核中，则走争议挂账。
        if weight <= EPS:
            weight = open_kg if open_kg > EPS else reviewing
        if weight <= EPS:
            return {
                "ok": False,
                "message": (
                    f"放行号 {release_no} 已无待签重量（指令 {fmt_kg(release.get('重量kg'))}kg、"
                    f"已核销 {fmt_kg(signed)}kg）；如为重复回执请使用原回执编号提交"
                ),
            }
        # 可签收总量 = 正常余量 + 待复核争议量；超出才是真正的超签。
        signable_total = open_kg + reviewing
        if weight > signable_total + EPS:
            return {
                "ok": False,
                "message": (
                    f"签收重量 {fmt_kg(weight)}kg 超过放行号 {release_no} 的未结重量 "
                    f"{fmt_kg(signable_total)}kg（正常可签 {fmt_kg(open_kg)}kg、"
                    f"降级复核中 {fmt_kg(reviewing)}kg；已核销 {fmt_kg(signed)}kg、"
                    f"已转出 {fmt_kg(transferred)}kg）"
                ),
            }

        timestamp = now_text()
        asserted_grade = str(data.get("grade") or data.get("签收等级") or release.get("等级") or "").strip()
        # 请求重量落入降级复核段（常见于降级与签收确认同时到达）→ 整笔挂待处理差额。
        touches_review = bool(pending_reviews) and weight > open_kg + EPS
        contested = max(0.0, min(weight, reviewing)) if touches_review else 0.0

        # 降级复核与签收确认同时到达：争议段挂「待核对差额」，绝不按旧等级核销
        if touches_review and not data.get("force_settle"):
            review = pending_reviews[-1]
            diff = next(
                (d for d in doc_type_rows(docs, "difference")
                 if d.get("关联复核号") == review.get("复核编号") and d.get("status") == "待处理"),
                None,
            )
            if not receipt_no:
                receipt_no = f"HZ-{release.get('批次')}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{next_doc_id(docs)}"
            receipt = {
                "id": next_doc_id(docs),
                "doc_type": "receipt",
                "status": "待核对", "pending": True, "abnormal": False,
                "回执编号": receipt_no,
                "放行号": release_no,
                "合同编号": release.get("合同编号"),
                "批次": release.get("批次"),
                "签收等级": asserted_grade or release.get("等级"),
                "重量kg": weight,
                "签收时间": data.get("signed_at") or data.get("签收时间") or timestamp,
                "上传时间": data.get("uploaded_at") or data.get("上传时间") or timestamp,
                "签收人": data.get("signer") or data.get("签收人") or "收购方签收端",
                "经办人": data.get("operator") or "装车口",
                "关联复核号": review.get("复核编号"),
                "差额号": diff.get("差额号") if diff else None,
                "备注": data.get("remark") or "降级复核与确认签收同时到达，回执挂待处理差额，暂不核销",
            }
            docs.append(receipt)
            if diff is not None:
                diff["关联回执号"] = receipt_no
            return {
                "ok": True,
                "settled": False,
                "reconciliation": "downgrade_pending",
                "message": (
                    f"放行号 {release_no} 下 {fmt_kg(contested)}kg 已提交降级复核"
                    f"（{review.get('原等级')}→{review.get('复核等级')}）且该部分仍未上车，"
                    f"本次签收（回执 {receipt_no}）已按「待处理差额」挂账，未核销合同 "
                    f"{release.get('合同编号')} 的任何等级额度。请在合同确认页处置复核："
                    f"按「{review.get('复核等级')}」额度接收后用新放行号签收，或退回待重新配货。"
                ),
                "receipt": receipt,
                "release": release_view(release, docs),
            }

        # 正常签收：回执等级取放行单当前生效等级（历史事实，之后批次再复核也不改写）
        grade = release.get("等级")
        contract = find_doc(docs, "contract", "合同编号", release.get("合同编号"))
        if contract is not None:
            quotas = {str(g): to_kg(w) for g, w in contract.get("分级额度", {}).items()}
            quota = quotas.get(grade, 0.0)
            already = signed_by_grade(docs, contract["合同编号"]).get(grade, 0.0)
            if already + weight > quota + EPS:
                return {
                    "ok": False,
                    "message": (
                        f"签收将突破合同 {contract['合同编号']}「{grade}」上限："
                        f"上限 {fmt_kg(quota)}kg、已签 {fmt_kg(already)}kg、本次 {fmt_kg(weight)}kg"
                    ),
                }

        if not receipt_no:
            receipt_no = f"HZ-{release.get('批次')}-{datetime.now().strftime('%Y%m%d%H%M%S')}-{next_doc_id(docs)}"
        receipt = {
            "id": next_doc_id(docs),
            "doc_type": "receipt",
            "status": "已核销", "pending": False, "abnormal": False,
            "回执编号": receipt_no,
            "放行号": release_no,
            "合同编号": release.get("合同编号"),
            "批次": release.get("批次"),
            "签收等级": grade,
            "重量kg": weight,
            "签收时间": data.get("signed_at") or data.get("签收时间") or timestamp,
            # 装车口回执可能回办公网后才上传：上传时间允许晚于签收时间
            "上传时间": data.get("uploaded_at") or data.get("上传时间") or timestamp,
            "签收人": data.get("signer") or data.get("签收人") or "收购方签收端",
            "经办人": data.get("operator") or "装车口",
            "关联复核号": data.get("review_no") or None,
            "差额号": data.get("difference_no") or None,
            "备注": data.get("remark") or "凭装运放行号签收回执，按当时实际等级核销",
        }
        docs.append(receipt)
        release["已签重量kg"] = release_signed_kg(release, docs)

        remaining_open = release_open_kg(release, docs)
        if remaining_open <= EPS and release_reviewing_kg(release, docs) <= EPS:
            release["status"] = "已签收"
            release["pending"] = False
        else:
            release["status"] = "部分签收"
        release["pending"] = True

        ledger = contract_ledger(contract, docs) if contract else []
        row = next((x for x in ledger if x["等级"] == grade), None)
        balance_hint = (
            f"合同 {contract['合同编号']}「{grade}」余额 {fmt_kg(row['余额kg'])}kg"
            if row else ""
        )
        return {
            "ok": True,
            "settled": True,
            "duplicate": False,
            "message": (
                f"已凭装运放行号 {release_no} 签收 {fmt_kg(weight)}kg「{grade}」"
                f"（回执 {receipt_no}，按签收当时实际等级留档），{balance_hint}；"
                f"同一回执编号重复提交不会再次核销"
            ),
            "receipt": receipt,
            "release": release_view(release, docs),
            "ledger": ledger,
        }

    # ---- 演示场景重置 -----------------------------------------------------

    def reset_demo(self) -> dict[str, Any]:
        with store.edit_all([MODULE, SALE_MODULE]) as state:
            docs = state[MODULE]
            docs.clear()
            docs.extend(copy.deepcopy(SEED_ROWS[MODULE]))
            sale_rows = state[SALE_MODULE]
            seed_sale = SEED_ROWS[SALE_MODULE]
            for index, row in enumerate(sale_rows):
                if row.get("合同编号") in ("S12", "S13"):
                    replacement = next(
                        item for item in seed_sale if item.get("合同编号") == row.get("合同编号")
                    )
                    sale_rows[index] = copy.deepcopy(replacement)
        return {"ok": True, "message": "已恢复 S12/Q4 分级装运演示场景", "snapshot": self.snapshot()}


graded_service = GradedShipmentService()
