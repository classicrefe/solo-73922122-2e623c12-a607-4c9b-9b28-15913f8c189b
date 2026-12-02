"""FastAPI 入口：借字核算服务。

接口
----
POST   /orders                 开单（≤10 行，每行 ≤30 粒，散字台账）
GET    /orders/{order_id}      查单（含版本、行状态、散字、累计实借）
POST   /orders/{order_id}/borrow     登记师傅实借（随时可记，入散字台账）
POST   /orders/{order_id}/report     按实做顺序报完工（核对通过才改账）
GET    /orders/{order_id}/plan       最少预借核算（标注台账版本）
GET    /orders/{order_id}/events     台账事件流水（含拒收记录）
GET    /healthz                健康检查
"""

from __future__ import annotations

import os

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from . import db, service
from .schemas import (
    BorrowIn,
    BorrowOut,
    OrderCreate,
    OrderOut,
    PlanOut,
    ReportIn,
    ReportOut,
)

app = FastAPI(
    title="活字印坊借字核算服务",
    version="1.0.0",
    description="排字盘只容一行：待改行逐行拆排，散字 + 本行拆回 + 周转借字核算。",
)


@app.on_event("startup")
def _startup() -> None:
    os.makedirs(os.path.dirname(db.DB_PATH) or ".", exist_ok=True)
    db.init_db()


def conn_dep():
    with db.get_conn() as conn:
        yield conn


@app.exception_handler(service.Reject)
def _reject_handler(request: Request, exc: service.Reject) -> JSONResponse:
    status = {
        "insufficient_pieces": 422,
        "version_conflict": 409,
        "line_not_found": 404,
        "line_untouched": 422,
    }.get(exc.code, 400)
    return JSONResponse(
        status_code=status,
        content={"detail": exc.message, "code": exc.code},
    )


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}


@app.post("/orders", response_model=OrderOut, status_code=201)
def create_order(payload: OrderCreate, conn=Depends(conn_dep)) -> dict:
    return service.create_order(conn, payload)


@app.get("/orders/{order_id}", response_model=OrderOut)
def get_order(order_id: str, conn=Depends(conn_dep)) -> dict:
    try:
        return service.order_to_dict(conn, order_id)
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": "单据不存在"})


@app.post("/orders/{order_id}/borrow", response_model=BorrowOut)
def borrow(order_id: str, payload: BorrowIn, conn=Depends(conn_dep)) -> dict:
    try:
        return service.register_borrow(conn, order_id, payload.pieces)
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": "单据不存在"})


@app.post("/orders/{order_id}/report", response_model=ReportOut)
def report(order_id: str, payload: ReportIn, conn=Depends(conn_dep)) -> dict:
    try:
        return service.report_done(conn, order_id, payload.line_index, payload.expected_version)
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": "单据不存在"})


@app.get("/orders/{order_id}/plan", response_model=PlanOut)
def plan(order_id: str, conn=Depends(conn_dep)) -> dict:
    try:
        return service.make_plan(conn, order_id)
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": "单据不存在"})


@app.get("/orders/{order_id}/events")
def events(order_id: str, conn=Depends(conn_dep)) -> dict:
    if db.get_order_row(conn, order_id) is None:
        raise HTTPException(status_code=404, detail="单据不存在")
    return {"order_id": order_id, "events": db.get_events(conn, order_id)}
