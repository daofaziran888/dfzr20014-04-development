"""货值保险领域服务：货主为运单投保，保费 = 货值金额 × 保费费率。

保单除保费计算外，还承载发车判定所需的覆盖范围：
- 保额：保单赔付上限，必须不小于实际货值；
- 生效开始/生效结束：保单生效区间，覆盖判定以实际发车时刻为准（边界含端点）；
- 承保车辆：保单认可的实际车辆号牌集合，甲车保单不得用于乙车核验；
- 同一保单号下的更正生成新的 ``生效版本``（v1/v2…），旧版本保持已签发、不可改写，
  承保放行回执冻结其实际采用的版本快照。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Callable

from app.services.base import BaseModuleService
from app.store import store


# 保单签发写入钩子：联调/测试可注入阻塞回调，模拟“保单写入延迟”。
# 提交前钩子在签发事务内、提交前调用；抛出异常会使本次签发整体回滚。
POLICY_COMMIT_HOOK: Callable[[dict[str, Any]], None] | None = None

# 签发写入延迟钩子：在开启数据库事务**之前**调用，入参为保单引用。
# 用于模拟“承保人正在签发、保单写入延迟”的在途窗口；阻塞期间已提交的旧版本
# 仍是判定唯一可见的保单状态。
POLICY_WRITE_DELAY: Callable[[Any], None] | None = None

# 更正时允许继承/覆盖的覆盖范围字段
SCOPE_FIELDS = [
    "保额", "生效开始", "生效结束", "承保车辆", "承保承运商",
    "货值金额", "保费费率", "负责人", "备注说明",
]


class InsuranceService(BaseModuleService):
    MODULE = "insurance"
    ENTITY = "投保记录"
    OPERATION_TERM = "确认投保"
    ACTION_HOLD = None
    LIST_FIELDS = [
        "运单号", "货值金额", "保额", "保费费率", "保单号", "生效版本",
        "生效开始", "生效结束", "承保车辆", "承保承运商",
        "登记编号", "负责人", "备注说明",
    ]
    REQUIRED_FIELDS = ["运单号", "货值金额", "保费费率"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "确认投保": "已确认",
        "签发保单": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录"]

    def _validate_business(self, values: dict[str, Any]) -> str | None:
        try:
            amount = float(values.get("货值金额", 0))
            if amount <= 0:
                return "货值金额必须大于0"
        except (ValueError, TypeError):
            return "货值金额必须为有效数字"
        try:
            rate = float(values.get("保费费率", 0))
            if rate <= 0 or rate > 10:
                return "保费费率必须在0-10之间"
        except (ValueError, TypeError):
            return "保费费率必须为有效数字"
        if values.get("保额") not in (None, "",):
            try:
                if float(values.get("保额")) <= 0:
                    return "保额必须大于0"
            except (ValueError, TypeError):
                return "保额必须为有效数字"
        return None

    def compute_premium(self, declared_value: float, rate: float) -> float:
        """计算保费 = 货值 × 费率(‰) ÷ 1000。"""
        return round(declared_value * rate / 1000.0, 2)

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        rows = store.rows(self.MODULE)
        entry = {"id": max((int(row.get("id", 0)) for row in rows), default=0) + 1}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        declared = float(values.get("货值金额", 0))
        rate = float(values.get("保费费率", 0))
        premium = self.compute_premium(declared, rate)
        # 未显式登记保额时按足额投保处理：保额 = 货值金额。
        if entry.get("保额") in (None, ""):
            entry["保额"] = declared
        else:
            entry["保额"] = float(entry["保额"])
        entry["货值金额"] = declared
        entry["保费费率"] = str(rate)
        entry["保费"] = premium
        entry["保单号"] = f"INS-{entry['id']:08d}"
        entry.setdefault("版本序号", 1)
        if not entry.get("生效版本"):
            entry["生效版本"] = "v1"
        entry.setdefault("签发时间", "")
        existing_note = entry.get("备注说明") or ""
        entry["备注说明"] = existing_note + f" 保费:{premium}元" if existing_note else f"保费:{premium}元"
        entry["status"] = self.STATUS_ORDER[0]
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    # ── 保单版本更正与签发 ──

    def find_policy(self, policy_ref: Any) -> dict[str, Any] | None:
        """按记录 id 或保单号定位保单版本记录。"""
        text = str(policy_ref or "").strip()
        rows = store.rows(self.MODULE)
        if text.isdigit():
            hit = next((r for r in rows if int(r.get("id", -1)) == int(text)), None)
            if hit:
                return hit
        return next(
            (r for r in rows if str(r.get("保单号", "")) == text or str(r.get("登记编号", "")) == text),
            None,
        )

    def versions_of(self, policy_no: str) -> list[dict[str, Any]]:
        """同一保单号下的全部版本，按版本序号升序。"""
        versions = [r for r in store.rows(self.MODULE) if str(r.get("保单号")) == str(policy_no)]
        return sorted(versions, key=lambda r: int(r.get("版本序号", r.get("id", 0))))

    def correct_policy(
        self,
        policy_ref: Any,
        changes: dict[str, Any] | None = None,
        *,
        actor: str | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """承保人更正保单生效范围：复制当前版本生成下一版本（同保单号、新版本号）。

        更正版本初始为 ``待确认``，需经 ``issue_policy`` / “签发保单” 后才参与发车核验；
        旧版本保持不变，已生成的放行回执仍冻结在原版本上。
        """
        changes = changes or {}
        with store.edit(self.MODULE):
            source = self.find_policy(policy_ref)
            if source is None:
                return None, f"保单 {policy_ref} 不存在"
            if source.get("status") == "已撤回":
                return None, "已撤回保单不能更正"
            rows = store.rows(self.MODULE)
            same_policy = [r for r in rows if str(r.get("保单号")) == str(source.get("保单号"))]
            seq = max((int(r.get("版本序号", 1)) for r in same_policy), default=1) + 1
            new_id = max((int(r.get("id", 0)) for r in rows), default=0) + 1

            revised = dict(source)
            revised.update({field: source.get(field) for field in self.LIST_FIELDS})
            for key in SCOPE_FIELDS:
                if key in changes and changes[key] is not None:
                    revised[key] = changes[key]
            if actor:
                revised["负责人"] = actor

            declared = float(revised.get("货值金额") or source.get("货值金额") or 0)
            try:
                rate = float(revised.get("保费费率") or source.get("保费费率") or 0)
            except (ValueError, TypeError):
                rate = float(source.get("保费费率", 0) or 0)
            premium = self.compute_premium(declared, rate) if declared > 0 and rate > 0 else source.get("保费")
            if revised.get("保额") in (None, ""):
                revised["保额"] = declared
            else:
                revised["保额"] = float(revised["保额"])
            revised["货值金额"] = declared
            revised["保费费率"] = str(rate)
            revised["保费"] = premium

            revised["id"] = new_id
            revised["版本序号"] = seq
            revised["生效版本"] = changes.get("生效版本") or f"v{seq}"
            revised["更正自ID"] = source.get("id")
            revised["更正自版本"] = source.get("生效版本", "v1")
            revised["签发时间"] = ""
            revised["status"] = "待确认"
            revised["pending"] = True
            revised["abnormal"] = False
            note = f"承保人更正生效范围，基于{source.get('生效版本', 'v1')}生成{revised['生效版本']}"
            if changes.get("更正说明"):
                note += f"：{changes['更正说明']}"
            revised["备注说明"] = f"{source.get('备注说明', '')}；{note} 保费快照:{premium}元"

            rows.append(revised)
            return revised, None

    def issue_policy(
        self,
        policy_ref: Any,
        *,
        now: datetime | None = None,
        commit_hook: Callable[[dict[str, Any]], None] | None = None,
    ) -> tuple[dict[str, Any] | None, str | None]:
        """完成保单签发：版本置为已确认并记录签发时间。

        ``commit_hook`` 仅用于联调/测试模拟写入延迟（在事务提交前执行）。
        """
        delay = POLICY_WRITE_DELAY
        if delay is not None:
            delay(policy_ref)
        with store.edit(self.MODULE):
            entry = self.find_policy(policy_ref)
            if entry is None:
                return None, f"保单 {policy_ref} 不存在"
            if entry.get("status") == "已撤回":
                return None, "已撤回保单不能签发"
            if entry.get("status") == "已确认":
                return entry, "保单已签发，重复签发不重复计保费"
            entry["status"] = "已确认"
            entry["pending"] = False
            entry["abnormal"] = False
            entry["签发时间"] = (now or datetime.now()).strftime("%Y-%m-%d %H:%M")
            hook = commit_hook if commit_hook is not None else POLICY_COMMIT_HOOK
            if hook is not None:
                hook(entry)
            return entry, None
