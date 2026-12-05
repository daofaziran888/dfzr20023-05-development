"""分级装运接口：放行号生成、降级复核、按放行号签收、合同确认页与批次事实。

主路径使用与模块 key 一致的 ``/api/graded_shipment/...``，同时登记
``/api/graded-shipment/...``、``/api/shipment/...`` 以及挂在
销售合同/质检模块下的别名，方便不同调用方按业务语言接入。

业务校验全部在 ``app.services.graded_shipment`` 内完成；规则不通过时
沿用平台约定返回 HTTP 200 + ``{ok: false, message}``，只有资源不存在
的查询返回 404。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Body, HTTPException

from app.services.graded_shipment import graded_service

router = APIRouter(tags=["分级装运"])

# 所有写接口都直接接收原始 JSON 字典，兼容 {values: {...}} 与扁平字段两种写法。
def _payload(body: dict[str, Any]) -> dict[str, Any]:
    if isinstance(body, dict) and isinstance(body.get("values"), dict):
        merged = dict(body["values"])
        for key, value in body.items():
            if key != "values" and value is not None:
                merged.setdefault(key, value)
        return merged
    return body or {}


# ---------------------------------------------------------------------------
# 总览与合同确认页
# ---------------------------------------------------------------------------

@router.get("/api/graded_shipment/overview")
@router.get("/api/graded-shipment/overview")
def shipment_overview() -> dict[str, Any]:
    return graded_service.snapshot()


@router.get("/api/graded_shipment/todos")
@router.get("/api/graded-shipment/todos")
def shipment_todos() -> dict[str, Any]:
    return {"ok": True, "todos": graded_service.snapshot()["todos"]}


@router.get("/api/graded_shipment/contracts")
@router.get("/api/graded-shipment/contracts")
def list_contracts() -> dict[str, Any]:
    snap = graded_service.snapshot()
    return {"ok": True, "items": snap["contracts"], "total": len(snap["contracts"])}


@router.post("/api/graded_shipment/contracts")
@router.post("/api/graded-shipment/contracts")
def register_contract(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.register_contract(_payload(body))


@router.get("/api/graded_shipment/contracts/{contract_no}")
@router.get("/api/graded_shipment/contracts/{contract_no}/confirmation")
@router.get("/api/graded-shipment/contracts/{contract_no}/confirmation")
@router.get("/api/sale_contract/confirmation/{contract_no}")
@router.get("/api/sale_contract/{contract_no}/confirmation")
def contract_confirmation(contract_no: str) -> dict[str, Any]:
    result = graded_service.contract_confirmation(contract_no)
    if result is None:
        raise HTTPException(status_code=404, detail=f"分级装运合同 {contract_no} 不存在")
    return result


# ---------------------------------------------------------------------------
# 批次与同一批次的两类事实
# ---------------------------------------------------------------------------

@router.get("/api/graded_shipment/batches")
@router.get("/api/graded-shipment/batches")
def list_batches() -> dict[str, Any]:
    snap = graded_service.snapshot()
    return {"ok": True, "items": snap["batches"], "total": len(snap["batches"])}


@router.get("/api/graded_shipment/batches/{batch_no}/facts")
@router.get("/api/graded-shipment/batches/{batch_no}/facts")
def batch_facts(batch_no: str) -> dict[str, Any]:
    result = graded_service.batch_facts(batch_no)
    if result is None:
        raise HTTPException(status_code=404, detail=f"仓库批次 {batch_no} 不存在")
    return result


@router.post("/api/graded_shipment/batches")
@router.post("/api/graded-shipment/batches")
def register_batch(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.register_batch(_payload(body))


# ---------------------------------------------------------------------------
# 装运放行单：用质检报告校验合同分级并生成放行号
# ---------------------------------------------------------------------------

@router.get("/api/graded_shipment/releases")
@router.get("/api/graded-shipment/releases")
def list_releases() -> dict[str, Any]:
    snap = graded_service.snapshot()
    return {"ok": True, "items": snap["releases"], "total": len(snap["releases"])}


@router.get("/api/graded_shipment/releases/{release_no}")
@router.get("/api/graded-shipment/releases/{release_no}")
def get_release(release_no: str) -> dict[str, Any]:
    result = graded_service.snapshot()
    release = next((r for r in result["releases"] if r.get("放行号") == release_no), None)
    if release is None:
        raise HTTPException(status_code=404, detail=f"装运放行号 {release_no} 不存在")
    return {"ok": True, "release": release}


@router.post("/api/graded_shipment/releases")
@router.post("/api/graded-shipment/releases")
@router.post("/api/shipment/releases")
@router.post("/api/graded_shipment")
@router.post("/api/graded-shipment")
def create_release(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.create_release(_payload(body))


# 质检模块别名：POST /api/quality/{quality_id}/graded-release
@router.post("/api/quality/{quality_id}/graded-release")
def create_release_from_quality(
    quality_id: int, body: dict[str, Any] = Body(default_factory=dict)
) -> dict[str, Any]:
    return graded_service.create_release_from_quality(quality_id, _payload(body))


# 质检模块别名（不带报告 id，报告编号放在 body 中）
@router.post("/api/quality/graded-release")
@router.post("/api/quality/graded_shipment")
def create_release_from_quality_ref(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.create_release(_payload(body))


# ---------------------------------------------------------------------------
# 降级复核与处置
# ---------------------------------------------------------------------------

@router.post("/api/graded_shipment/reviews")
@router.post("/api/graded-shipment/reviews")
@router.post("/api/shipment/reviews")
def create_review(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.create_review(_payload(body))


@router.post("/api/graded_shipment/releases/{release_no}/review")
@router.post("/api/graded_shipment/releases/{release_no}/downgrade")
@router.post("/api/graded-shipment/releases/{release_no}/review")
def review_for_release(
    release_no: str, body: dict[str, Any] = Body(default_factory=dict)
) -> dict[str, Any]:
    data = _payload(body)
    data["release_no"] = release_no
    return graded_service.create_review(data)


@router.post("/api/graded_shipment/reviews/{review_no}/resolve")
@router.post("/api/graded-shipment/reviews/{review_no}/resolve")
def resolve_review(
    review_no: str, body: dict[str, Any] = Body(default_factory=dict)
) -> dict[str, Any]:
    data = _payload(body)
    return graded_service.resolve_review(review_no, str(data.get("decision", "")), data)


@router.post("/api/graded_shipment/reviews/{review_no}/accept")
@router.post("/api/graded-shipment/reviews/{review_no}/accept")
def accept_review(review_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.resolve_review(review_no, "accept", _payload(body))


@router.post("/api/graded_shipment/reviews/{review_no}/return")
@router.post("/api/graded-shipment/reviews/{review_no}/return")
def return_review(review_no: str, body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.resolve_review(review_no, "return", _payload(body))


# ---------------------------------------------------------------------------
# 签收回执：销售合同用装运放行号签收（幂等）
# ---------------------------------------------------------------------------

@router.post("/api/graded_shipment/receipts")
@router.post("/api/graded-shipment/receipts")
@router.post("/api/shipment/receipts")
@router.post("/api/graded_shipment/sign")
@router.post("/api/graded-shipment/sign")
@router.post("/api/sale_contract/sign-by-release")
@router.post("/api/sale_contract/by-release/sign")
def sign_receipt(body: dict[str, Any] = Body(default_factory=dict)) -> dict[str, Any]:
    return graded_service.sign_receipt(_payload(body))


@router.post("/api/graded_shipment/releases/{release_no}/sign")
@router.post("/api/graded-shipment/releases/{release_no}/sign")
def sign_release(
    release_no: str, body: dict[str, Any] = Body(default_factory=dict)
) -> dict[str, Any]:
    data = _payload(body)
    data["release_no"] = release_no
    return graded_service.sign_receipt(data)


# ---------------------------------------------------------------------------
# 重新配货任务办结 / 演示数据重置
# ---------------------------------------------------------------------------

@router.post("/api/graded_shipment/reallocations/{task_no}/complete")
@router.post("/api/graded-shipment/reallocations/{task_no}/complete")
def complete_reallocation(
    task_no: str, body: dict[str, Any] = Body(default_factory=dict)
) -> dict[str, Any]:
    return graded_service.complete_reallocation(task_no, _payload(body))


@router.post("/api/graded_shipment/reset")
@router.post("/api/graded-shipment/reset")
def reset_scenario() -> dict[str, Any]:
    return graded_service.reset_demo()
