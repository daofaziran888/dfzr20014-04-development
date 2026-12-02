"""承保发车判定服务的同义模块入口（兼容 ``underwriting`` 命名）。

实现主体在 :mod:`app.services.underwrite`，此处仅导出常用别名，
业务数据与路由仍统一使用 ``underwrite`` 模块。
"""
from __future__ import annotations

from app.services.underwrite import (
    UnderwriteError,
    UnderwriteService,
    normalize_plate,
    parse_moment,
    parse_plate_scope,
    pick,
)

UnderwritingService = UnderwriteService
InsuranceDepartureGate = UnderwriteService

__all__ = [
    "UnderwriteService",
    "UnderwritingService",
    "InsuranceDepartureGate",
    "UnderwriteError",
    "parse_moment",
    "parse_plate_scope",
    "normalize_plate",
    "pick",
]
