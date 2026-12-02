"""请求体模型（Pydantic v2）。"""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Union

from pydantic import BaseModel, Field

ObservationKind = Literal["return", "outward"]
ObservationSource = Literal["field", "video", "manual"]
ApplicationStatus = Literal["open", "closed"]
ResolutionCode = Literal["upheld", "rejected", "other"]


class StartIn(BaseModel):
    start_time: datetime | None = None  # 省略时以服务端当前时间作为发令时刻
    note: str | None = Field(default=None, max_length=200)


class BoatIn(BaseModel):
    boat_id: str = Field(min_length=1, max_length=64, description="帆号或船名标识")
    note: str | None = Field(default=None, max_length=200)


class BoatRef(BaseModel):
    boat_id: str = Field(min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=200)


class RecallListIn(BaseModel):
    """整单替换抢线名单；元素可以是帆号字符串或 {boat_id, note}。"""

    boats: list[Union[str, BoatRef]] = Field(default_factory=list, max_length=200)


class ObservationIn(BaseModel):
    boat_id: str = Field(min_length=1, max_length=64)
    kind: ObservationKind = Field(
        description="return=船身完全退回起航侧；outward=再次向赛道过线"
    )
    observed_at: datetime | None = Field(
        default=None, description="事件时刻（ISO-8601）；省略取服务端当前时间"
    )
    source: ObservationSource = "field"
    note: str | None = Field(default=None, max_length=500)


class ObservationPatch(BaseModel):
    boat_id: str | None = Field(default=None, min_length=1, max_length=64)
    kind: ObservationKind | None = None
    observed_at: datetime | None = None
    source: ObservationSource | None = None
    note: str | None = Field(default=None, max_length=500)


class NoticeIssueIn(BaseModel):
    """签发起航裁定通知；boat_id 省略时面向当前在列的全部抢线船。"""

    boat_id: str | None = Field(default=None, min_length=1, max_length=64)
    note: str | None = Field(default=None, max_length=500)


class ApplicationIn(BaseModel):
    """船队凭通知号提交异议说明。"""

    notice_id: str = Field(min_length=1, max_length=64)
    statement: str = Field(min_length=1, max_length=4000, description="异议说明")
    submitted_by: str | None = Field(default=None, max_length=128)


class ApplicationCloseIn(BaseModel):
    """裁判办结申请；body 可整体省略（空体按默认办结处理）。"""

    resolution: ResolutionCode | None = Field(
        default=None, description="upheld=异议成立 / rejected=驳回 / other=其他"
    )
    resolution_note: str | None = Field(default=None, max_length=1000)
    handled_by: str | None = Field(default=None, max_length=128)


class HandoverSheetIn(BaseModel):
    note: str | None = Field(default=None, max_length=500)
