"""请求/响应模型与开单校验。"""

from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, Field, field_validator

MAX_LINES = 10          # 每单最多 10 行
MAX_PIECES_PER_LINE = 30  # 每行最多 30 粒
MAX_TYPE_ID_LEN = 24
MAX_COUNT = 10_000


class LineIn(BaseModel):
    """一行：原排与改稿，均为字粒种类编号序列。"""

    original: List[str] = Field(..., description="原排字粒种类编号序列")
    revised: List[str] = Field(..., description="改稿字粒种类编号序列")

    @field_validator("original", "revised")
    @classmethod
    def _check_seq(cls, v: List[str]) -> List[str]:
        if len(v) > MAX_PIECES_PER_LINE:
            raise ValueError(f"每行最多 {MAX_PIECES_PER_LINE} 粒")
        for tid in v:
            if not isinstance(tid, str) or not tid or len(tid) > MAX_TYPE_ID_LEN:
                raise ValueError("字粒种类编号须为 1~24 位非空字符串")
        return v


class OrderCreate(BaseModel):
    """开单：最多 10 行的原排/改稿 + 各类散字数。"""

    title: Optional[str] = Field(None, max_length=80, description="单据备注名")
    lines: List[LineIn] = Field(..., description="原排与改稿，最多 10 行")
    loose: Dict[str, int] = Field(default_factory=dict, description="各类散字现存数")

    @field_validator("lines")
    @classmethod
    def _check_lines(cls, v: List[LineIn]) -> List[LineIn]:
        if not v:
            raise ValueError("至少填写一行")
        if len(v) > MAX_LINES:
            raise ValueError(f"每单最多 {MAX_LINES} 行")
        return v

    @field_validator("loose")
    @classmethod
    def _check_loose(cls, v: Dict[str, int]) -> Dict[str, int]:
        for tid, n in v.items():
            if not tid or len(tid) > MAX_TYPE_ID_LEN:
                raise ValueError("字粒种类编号须为 1~24 位非空字符串")
            if not isinstance(n, int) or n < 0 or n > MAX_COUNT:
                raise ValueError(f"散字数须为 0~{MAX_COUNT} 的整数")
        return v


class BorrowIn(BaseModel):
    """师傅登记实借：各类字数。"""

    pieces: Dict[str, int] = Field(..., description="本次实借各类字数")

    @field_validator("pieces")
    @classmethod
    def _check(cls, v: Dict[str, int]) -> Dict[str, int]:
        if not v:
            raise ValueError("至少登记一类借字")
        for tid, n in v.items():
            if not tid or len(tid) > MAX_TYPE_ID_LEN:
                raise ValueError("字粒种类编号须为 1~24 位非空字符串")
            if not isinstance(n, int) or n <= 0 or n > MAX_COUNT:
                raise ValueError(f"每类实借数须为 1~{MAX_COUNT} 的正整数")
        return v


class ReportIn(BaseModel):
    """报工：按实做顺序报某行完工。"""

    line_index: int = Field(..., ge=0, description="行号（从 0 起）")
    expected_version: Optional[int] = Field(
        None, description="可选乐观锁：台账版本不符则拒收（409）"
    )


class LineOut(BaseModel):
    index: int
    original: List[str]
    revised: List[str]
    changed: bool
    status: str  # untouched / pending / done
    completed_at: Optional[str] = None


class OrderOut(BaseModel):
    order_id: str
    title: Optional[str]
    version: int
    lines: List[LineOut]
    loose: Dict[str, int]
    borrowed_total: Dict[str, int]
    created_at: str
    updated_at: str


class BorrowOut(BaseModel):
    order_id: str
    version: int
    added: Dict[str, int]
    added_total: int
    loose: Dict[str, int]
    borrowed_total: Dict[str, int]


class ReportOut(BaseModel):
    order_id: str
    version: int
    line_index: int
    status: str
    already_done: bool
    consumed: Dict[str, int]
    returned: Dict[str, int]
    loose: Dict[str, int]


class RejectOut(BaseModel):
    detail: str


class StepOut(BaseModel):
    seq: int
    line_index: int
    borrow: Dict[str, int]
    borrow_total: int
    borrowed_after: Dict[str, int]
    loose_after: Dict[str, int]


class PlanOut(BaseModel):
    order_id: str
    version: int
    pending_line_indices: List[int]
    order: List[int]
    borrow_total: int
    borrow_by_type: Dict[str, int]
    final_loose: Dict[str, int]
    steps: List[StepOut]
