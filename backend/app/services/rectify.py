"""整改记录领域服务：退回后接续复验，复验结果回写整改待办。

整改记录只负责确认、撤回与被监理退回；退回之后的补件、复验、关闭都落在
整改复验办理单（rectify_review）上。一张整改单在同一轮只保留一张可办结的
办理单，重复补件会挂回原单。
"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


def _text(value: Any) -> str:
    return str(value or "").strip()


def bound_inspection(rectify: dict[str, Any] | None) -> dict[str, Any] | None:
    """整改单已绑定的对应工序（复验首次办理时绑定，之后不可换单）。"""
    if rectify is None:
        return None
    ref = _text(rectify.get("工序登记编号"))
    if not ref:
        return None
    for row in store.rows("inspection"):
        if _text(row.get("登记编号")) == ref:
            return row
    return None


def _latest_closed_result(rectify_id: Any) -> str:
    closed = [
        row for row in store.rows("rectify_review")
        if row.get("整改记录") == rectify_id and row.get("status") in ("已关闭", "已退回")
    ]
    return _text(closed[-1].get("复验结论")) if closed else ""


class RectifyService(BaseModuleService):
    MODULE = "rectify"
    ENTITY = "整改记录"
    OPERATION_TERM = "确认整改"
    LIST_FIELDS = [
        "整改事项", "责任班组", "整改期限", "复核结果", "工序登记编号",
        "登记编号", "负责人", "附注",
    ]
    REQUIRED_FIELDS = ["整改事项", "责任班组", "整改期限"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已退回", "已撤回"]
    ACTION_RULES = {
        "确认整改": "已确认",
        "提交确认": "待确认",
        "监理退回": "已退回",
        "撤回记录": "已撤回",
    }
    NEGATIVE_ACTIONS = ["撤回记录", "监理退回"]

    def linked_inspections(self, rectify_item: str) -> list[dict[str, Any]]:
        """查找与该整改事项关联的已验收工序（仅用于未绑定工序的旧数据）。"""
        return [
            row for row in store.rows("inspection")
            if rectify_item and rectify_item in str(row.get("工序名称", ""))
        ]

    def _resolve_scope(self, entry: dict[str, Any]) -> tuple[dict[str, Any] | None, bool]:
        """返回(对应工序, 是否已绑定)。绑定后一律按登记编号精确取单。"""
        row = bound_inspection(entry)
        if row is not None:
            return row, True
        linked = self.linked_inspections(str(entry.get("整改事项", "")))
        return (linked[0] if linked else None), False

    def _run_action(
        self, entry_id: int, action: str, remark: str | None = None, values: dict[str, Any] | None = None
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action == "监理退回":
            if entry.get("status") != "已确认":
                return None, "只有已确认的整改记录才能被监理退回"
            open_rows = [
                row for row in store.rows("rectify_review")
                if row.get("整改记录") == entry_id
                and row.get("status") in ("待复验", "复验中", "待补件")
            ]
            if open_rows:
                return None, "该整改记录本轮复验仍在办理，请先在复验办理单办结"
            entry["退回依据"] = _text(remark) or "监理退回，待补件"
            entry["退回轮次"] = int(entry.get("退回轮次") or 0) + 1

        if action == "确认整改":
            scope, bound = self._resolve_scope(entry)
            if scope is None:
                return None, f"未找到「{entry.get('整改事项')}」对应的工序验收记录，无法确认"
            if scope.get("status") != "已确认":
                hint = "（已绑定工序登记编号，须由该工序确认）" if bound else ""
                return None, (
                    f"关联工序「{scope.get('登记编号') or entry.get('整改事项')}」"
                    f"尚未验收，先完成工序验收{hint}"
                )

        entry["status"] = target
        entry["pending"] = target not in ("已确认", "已撤回")
        entry["abnormal"] = action in self.NEGATIVE_ACTIONS
        if target == "已确认":
            result = _latest_closed_result(entry.get("id"))
            if result:
                entry["复核结果"] = f"复验{result}"
                entry["abnormal"] = result != "合格"
        return entry, f"{self.ENTITY}已{action}"
