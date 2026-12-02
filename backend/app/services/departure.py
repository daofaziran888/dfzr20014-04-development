"""发车判定服务的同义模块入口（兼容 ``departure`` 命名）。

承保发车判定的实现主体在 :mod:`app.services.underwrite`；
调度侧凭回执下发的方法在 :class:`app.services.dispatch.DispatchService`
（``release_with_receipt``）。
"""
from __future__ import annotations

from app.services.underwrite import UnderwriteError, UnderwriteService

DepartureService = UnderwriteService
DepartureGateService = UnderwriteService

__all__ = ["UnderwriteService", "DepartureService", "DepartureGateService", "UnderwriteError"]
