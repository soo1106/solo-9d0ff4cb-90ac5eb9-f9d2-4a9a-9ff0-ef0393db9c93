"""Pydantic 请求/响应模型。"""
from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class VolumeCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128, description="卷名，唯一")
    guarantee: int = Field(default=0, ge=0, description="保底块数")


class VolumeOut(BaseModel):
    id: int
    name: str
    guarantee: int
    used_blocks: int
    created_at: str | None = None


class GuaranteeUpdate(BaseModel):
    guarantee: int = Field(ge=0, description="新的保底块数（绝对值）")


class BatchGuaranteeItem(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    guarantee: int = Field(ge=0)


class BatchGuaranteeUpdate(BaseModel):
    items: list[BatchGuaranteeItem] = Field(min_length=1)

    @field_validator("items")
    @classmethod
    def _no_duplicate_names(cls, v: list[BatchGuaranteeItem]) -> list[BatchGuaranteeItem]:
        names = [item.name for item in v]
        if len(names) != len(set(names)):
            raise ValueError("同一批里卷名不得重复")
        return v


class BlockOp(BaseModel):
    index: int = Field(ge=0, description="卷内块下标，从 0 开始")
    # base64 文本，解码后必须正好等于 BLOCK_SIZE_BYTES
    data: str = Field(description="Base64 编码的块数据，解码后字节数必须等于固定块大小")


class ReleaseOp(BaseModel):
    index: int = Field(ge=0)


class BatchBlockRequest(BaseModel):
    writes: list[BlockOp] = Field(default_factory=list)
    releases: list[ReleaseOp] = Field(default_factory=list)

    @field_validator("writes")
    @classmethod
    def _no_duplicate_writes(cls, v: list[BlockOp]) -> list[BlockOp]:
        indexes = [op.index for op in v]
        if len(indexes) != len(set(indexes)):
            raise ValueError("writes 中 index 不得重复")
        return v

    @field_validator("releases")
    @classmethod
    def _no_duplicate_releases(cls, v: list[ReleaseOp]) -> list[ReleaseOp]:
        indexes = [op.index for op in v]
        if len(indexes) != len(set(indexes)):
            raise ValueError("releases 中 index 不得重复")
        return v


class BlockOut(BaseModel):
    index: int
    data: str = Field(description="Base64 编码的块数据")


class BatchBlockResult(BaseModel):
    volume: str
    writes_applied: int
    new_blocks: int
    overwrites: int
    releases_applied: int
    used_blocks_after: int


class PoolStatus(BaseModel):
    capacity_blocks: int
    block_size_bytes: int
    used_blocks: int
    reserved_unused_blocks: int
    committed_blocks: int
    free_blocks: int
    volumes: list[VolumeOut]
