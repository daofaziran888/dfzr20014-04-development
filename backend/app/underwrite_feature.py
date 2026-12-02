"""承保发车判定接口：发车覆盖核验、承保放行回执、凭回执下发与保单版本更正。

路由在通用资源路由之前注册，固定路径优先于 ``/api/{module}`` 动态匹配。
所有请求体均按宽松字典解析并兼容中文字段名，便于调度/承保/测试客户端直接调用。
"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException

from app.services.dispatch import DispatchService
from app.services.insurance import InsuranceService
from app.services.underwrite import UnderwriteError, UnderwriteService, pick

router = APIRouter(tags=["承保发车判定"])

underwrite_service = UnderwriteService()
insurance_service = InsuranceService()
dispatch_service = DispatchService()


def _decision_response(receipt: dict[str, Any]) -> dict[str, Any]:
    released = receipt.get("承保结果") == "已放行"
    if released:
        message = (
            f"承保发车判定通过，已生成承保放行回执 {receipt.get('回执编号')}："
            f"保单 {receipt.get('保单号')} {receipt.get('保单版本')}，"
            f"车辆 {receipt.get('实际车辆')}，发车 {receipt.get('实际发车时间')}"
        )
    else:
        message = f"承保发车判定未通过，回执 {receipt.get('回执编号')} 保留待办理原因"
    return {
        "ok": released,
        "message": message,
        "entry": receipt,
        "receipt": receipt,
        "回执编号": receipt.get("回执编号"),
        "承保结果": receipt.get("承保结果"),
        "待办理原因": receipt.get("待办理原因", ""),
    }


@router.post("/api/underwrite/decide", summary="发起承保发车判定并生成放行回执")
def decide(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        receipt = underwrite_service.decide_from_payload(payload)
    except UnderwriteError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _decision_response(receipt)


# 语义别名入口：发车检查 / 覆盖核验。
router.add_api_route("/api/underwrite/check", decide, methods=["POST"], summary="发车保单覆盖检查（decide 别名）")
router.add_api_route("/api/underwrite/evaluate", decide, methods=["POST"], summary="承保发车核验（decide 别名）")
router.add_api_route("/api/underwrite/departure-check", decide, methods=["POST"], summary="发车覆盖范围检查（decide 别名）")


@router.get("/api/underwrite/receipts", summary="查询承保放行回执列表")
def list_receipts(
    调度单号: str | None = None,
    承保结果: str | None = None,
    幂等键: str | None = None,
) -> dict[str, Any]:
    rows = list(store_rows("underwrite"))
    if 调度单号:
        rows = [r for r in rows if str(r.get("调度单号")) == str(调度单号).strip()
                or str(r.get("车次编号")) == str(调度单号).strip()]
    if 承保结果:
        rows = [r for r in rows if r.get("承保结果") == 承保结果.strip()]
    if 幂等键:
        rows = [r for r in rows if str(r.get("幂等键") or "") == 幂等键.strip()]
    rows.sort(key=lambda r: int(r.get("id", 0)), reverse=True)
    return {"items": rows, "total": len(rows)}


@router.get("/api/underwrite/receipts/{receipt_ref}", summary="查询单张承保放行回执")
def get_receipt(receipt_ref: str) -> dict[str, Any]:
    receipt = underwrite_service.resolve_receipt(receipt_ref)
    if receipt is None:
        raise HTTPException(status_code=404, detail=f"承保放行回执 {receipt_ref} 不存在")
    return receipt


@router.post("/api/underwrite/receipts/{receipt_ref}/retry", summary="回执重试（幂等，不重复计保费）")
def retry_receipt(receipt_ref: str) -> dict[str, Any]:
    try:
        receipt = underwrite_service.retry_receipt(receipt_ref)
    except UnderwriteError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return _decision_response(receipt)


@router.get("/api/underwrite/trip/{dispatch_ref}", summary="重查调度车次的承保状态与全部回执")
def trip_status(dispatch_ref: str) -> dict[str, Any]:
    try:
        return underwrite_service.trip_status(dispatch_ref)
    except UnderwriteError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


def _release_payload(payload: dict[str, Any] | None, path_dispatch: str | None) -> tuple[Any, Any]:
    payload = payload or {}
    dispatch_ref = path_dispatch or pick(payload, ("调度单号", "dispatch_id", "调度单ID"))
    receipt_ref = pick(payload, ("回执编号", "回执号", "回执ID", "receipt_id", "承保回执号"))
    return dispatch_ref, receipt_ref


@router.post("/api/underwrite/release", summary="调度凭承保放行回执完成下发")
def release_by_receipt(payload: dict[str, Any]) -> dict[str, Any]:
    dispatch_ref, receipt_ref = _release_payload(payload, None)
    if not dispatch_ref:
        raise HTTPException(status_code=422, detail="缺少调度单号")
    dispatch, message = dispatch_service.release_with_receipt(dispatch_ref, receipt_ref)
    if dispatch is None:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True, "message": message, "entry": dispatch, "dispatch": dispatch}


@router.post("/api/dispatch/{dispatch_id}/release", summary="调度单凭承保放行回执下发")
def release_dispatch(dispatch_id: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
    _dispatch_ref, receipt_ref = _release_payload(payload, dispatch_id)
    dispatch, message = dispatch_service.release_with_receipt(dispatch_id, receipt_ref)
    if dispatch is None:
        raise HTTPException(status_code=409, detail=message)
    return {"ok": True, "message": message, "entry": dispatch, "dispatch": dispatch}


# ── 保单版本更正与签发（承保人侧入口） ──

CORRECT_KEYS = (
    "保额", "生效开始", "生效结束", "承保车辆", "承保承运商",
    "货值金额", "保费费率", "负责人", "备注说明", "更正说明", "生效版本",
)


@router.post("/api/insurance/{policy_id}/correct", summary="承保人更正保单生效范围（生成新版本）")
def correct_policy(policy_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    changes = {key: payload[key] for key in CORRECT_KEYS if key in payload}
    actor = pick(payload, ("负责人", "承保人", "actor", "operator"))
    entry, error = insurance_service.correct_policy(policy_id, changes, actor=actor)
    if entry is None:
        raise HTTPException(status_code=404, detail=error)
    return {"ok": True, "message": f"保单已更正并生成新版本 {entry.get('生效版本')}，签发后参与发车核验", "entry": entry}


@router.post("/api/insurance/{policy_id}/issue", summary="完成保单签发（新版本生效）")
def issue_policy(policy_id: str) -> dict[str, Any]:
    entry, error = insurance_service.issue_policy(policy_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=error)
    return {"ok": True, "message": error or f"保单 {entry.get('保单号')} {entry.get('生效版本')} 已签发", "entry": entry}


# 避免在模块顶部引入 store 造成循环观感，列表直接走服务行数据。
def store_rows(module: str) -> list[dict[str, Any]]:
    from app.store import store

    return store.rows(module)
