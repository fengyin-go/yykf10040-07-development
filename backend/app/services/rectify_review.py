"""整改复验办理单：承接监理退回后的补件、复验与关闭。

业务约束：

- 复验只关联本整改单对应的工序登记编号：受理时把整改单绑定到唯一工序，
  之后按登记编号精确取单；邻区同名工序（如 I70 之于 I7）会被拒绝。
- 同一轮返工重复提交时挂回原办理单，只保留一张能办结的复验单。
- 进入待补件、以及从待补件恢复办理时，原工序处理结果与上一次退回依据都
  原样保留。
- 原工序验收确认仍在途时可以预约复验人员，回执说明原确认若办成能否接续
  本轮，还是要另约复验人员。
- 复验关闭时结果回写到整改待办；工序验收凭办理单完成材料领用与签认。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from app.services.base import BaseModuleService, DomainError
from app.store import store

OPEN_STATUSES = ("待复验", "复验中", "待补件")
CONTINUE_BY_ORIGINAL = "原验收人员接续"
APPOINT_SEPARATE = "另约复验人员"
CLOSE_TARGET = {"合格": "已确认", "不合格": "已退回"}


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _text(value: Any) -> str:
    return str(value or "").strip()


def _registration(entry: dict[str, Any]) -> str:
    return _text(entry.get("登记编号")) or str(entry.get("id", ""))


def continue_mode(inspector: str, original: str) -> str:
    """未指定或指定为原验收人员，视为原验收人员接续；否则另约。"""
    return CONTINUE_BY_ORIGINAL if (not inspector or inspector == original) else APPOINT_SEPARATE


def is_open(row: dict[str, Any]) -> bool:
    return row.get("status") in OPEN_STATUSES


def open_reviews(rectify_id: Any) -> list[dict[str, Any]]:
    return [
        row for row in store.rows("rectify_review")
        if row.get("整改记录") == rectify_id and is_open(row)
    ]


def sync_original_confirmation(inspection_id: int) -> None:
    """工序验收状态变化后刷新办理单上的"原确认"快照。

    原确认办成后，登记为"原验收人员接续"的轮次施工员可直接继续；
    "另约复验人员"的轮次仍由预约的复验人员认领。
    """
    inspection = store.find("inspection", inspection_id)
    if inspection is None:
        return
    status = _text(inspection.get("status"))
    for entry in store.rows("rectify_review"):
        if entry.get("工序验收") != inspection_id or not is_open(entry):
            continue
        entry["原验收状态"] = status
        entry["原确认在途"] = status == "待确认"
        entry["可直接继续"] = bool(
            status == "已确认" and entry.get("接续方式") == CONTINUE_BY_ORIGINAL
        )
        entry["可认领人"] = (
            _text(entry.get("原验收人员")) if entry["可直接继续"] else _text(entry.get("复验人员"))
        )


class RectifyReviewService(BaseModuleService):
    MODULE = "rectify_review"
    ENTITY = "整改复验办理单"
    OPERATION_TERM = "办理复验"
    LIST_FIELDS = [
        "登记编号", "整改单号", "工序登记编号", "返工材料", "复验申请", "复验人员",
        "原验收结果", "上一次退回依据", "复验结论", "附注",
    ]
    REQUIRED_FIELDS = ["整改单号", "工序登记编号"]
    STATUS_ORDER = ["待复验", "复验中", "待补件", "已关闭", "已退回", "已撤回"]
    ACTION_RULES = {
        "预约复验": "待复验",
        "开始复验": "复验中",
        "退回补件": "待补件",
        "撤回预约": "待补件",
        "关闭复验": "已关闭",
    }
    NEGATIVE_ACTIONS = ["退回补件", "撤回预约"]

    # ------------------------------------------------------------------ 关联校验
    @staticmethod
    def _resolve(module: str, ref: Any) -> int | None:
        """在指定模块里按 id 或登记编号找记录，避免跨模块串用 resolve_id。"""
        try:
            return int(ref)
        except (TypeError, ValueError):
            text = _text(ref)
        if not text:
            return None
        for row in store.rows(module):
            if _text(row.get("登记编号")) == text:
                return int(row["id"])
        return None

    def _rectify(self, ref: Any) -> dict[str, Any]:
        rectify_id = self._resolve("rectify", ref)
        row = store.find("rectify", rectify_id) if rectify_id is not None else None
        if row is None:
            raise DomainError(f"整改单 {ref} 不存在或已归档")
        return row

    def _inspection(self, ref: Any) -> dict[str, Any]:
        inspection_id = self._resolve("inspection", ref)
        row = store.find("inspection", inspection_id) if inspection_id is not None else None
        if row is None:
            raise DomainError(f"工序登记编号 {ref} 不存在或已归档")
        return row

    def _check_link(self, rectify: dict[str, Any], inspection: dict[str, Any]) -> None:
        """复验只能关联本整改单对应的工序登记编号：首次受理即绑定，之后不可换单。"""
        bound = _text(rectify.get("工序登记编号"))
        if bound:
            if _text(inspection.get("登记编号")) != bound:
                raise DomainError(
                    f"复验只能关联本整改单对应的工序登记编号 {bound}，"
                    f"不能使用 {_text(inspection.get('登记编号')) or inspection.get('id')}"
                )
            return
        # 未绑定工序的整改单只能按名称唯一匹配；同名（I7 / I70）一律拒绝，
        # 必须先在本整改单上登记对应的工序登记编号。
        item = _text(rectify.get("整改事项"))
        candidates = [
            row for row in store.rows("inspection")
            if _text(row.get("工序名称")) == item
        ]
        if len(candidates) != 1:
            hint = "存在多条同名工序" if candidates else "找不到同名工序"
            raise DomainError(
                f"整改单 {_registration(rectify)} 尚未登记对应的工序登记编号，且{hint}"
                f"（{item}）；请先在本整改单登记工序登记编号"
            )
        if _text(candidates[0].get("登记编号")) != _text(inspection.get("登记编号")):
            raise DomainError(
                f"工序「{_text(inspection.get('工序名称'))}」不是整改单"
                f"「{item}」对应的工序，复验只能关联本整改单对应的工序登记编号"
            )

    # ------------------------------------------------------------------ 登记
    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        missing = [field for field in self.REQUIRED_FIELDS if not _text(values.get(field))]
        if missing:
            return None, missing
        rectify = self._rectify(values.get("整改单号"))
        inspection = self._inspection(values.get("工序登记编号"))
        self._check_link(rectify, inspection)
        if rectify.get("status") == "已确认" and not open_reviews(rectify.get("id")):
            raise DomainError(f"整改单 {_registration(rectify)} 已办结，无需再办复验")
        rectify["工序登记编号"] = _text(inspection.get("登记编号"))

        rows = store.rows(self.MODULE)
        same_round = open_reviews(rectify.get("id"))
        closed_history = any(
            row.get("整改记录") == rectify.get("id") and not is_open(row) for row in rows
        )
        if same_round and not closed_history:
            # 同轮返工重复提交：只保留原来那张能办结的复验单。
            entry = same_round[0]
            if _text(inspection.get("登记编号")) != _text(entry.get("工序登记编号")):
                raise DomainError(
                    f"整改单 {_registration(rectify)} 本轮已有办理单"
                    f"{entry.get('登记编号')}，对应工序 {entry.get('工序登记编号')}，"
                    "不能改挂其他工序"
                )
            self._refill(entry, values, inspection)
            return entry, []
        # 上一轮已办结且本轮重新退回：新建下一轮办理单，历史办理单保留原单可查。
        next_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        round_no = max(
            (int(row.get("轮次") or 0) for row in rows if row.get("整改记录") == rectify.get("id")),
            default=0,
        ) + 1
        entry = {"id": next_id}
        entry.update({field: values.get(field) for field in self.LIST_FIELDS})
        entry["登记编号"] = _text(values.get("登记编号")) or f"FY-{next_id:04d}"
        entry["整改记录"] = int(rectify["id"])
        entry["工序验收"] = int(inspection["id"])
        entry["整改单号"] = _registration(rectify)
        entry["工序登记编号"] = _text(inspection.get("登记编号"))
        entry["轮次"] = round_no
        entry["原验收人员"] = _text(inspection.get("验收人员"))
        entry["原验收结果"] = _text(inspection.get("验收结果")) or _text(inspection.get("status"))
        entry["原验收状态"] = _text(inspection.get("status"))
        entry["上一次退回依据"] = _text(rectify.get("退回依据"))
        entry["原确认在途"] = _text(inspection.get("status")) == "待确认"
        entry["复验人员"] = _text(values.get("复验人员")) or entry["原验收人员"]
        entry["接续方式"] = continue_mode(_text(entry["复验人员"]), _text(entry["原验收人员"]))
        entry["可直接继续"] = bool(
            entry["接续方式"] == CONTINUE_BY_ORIGINAL
            and _text(inspection.get("status")) == "已确认"
        )
        entry["可认领人"] = entry["原验收人员"] if entry["可直接继续"] else entry["复验人员"]
        entry["签认人"] = ""
        entry["领料签认"] = ""
        entry["复验结论"] = ""
        entry["关闭时间"] = ""
        entry["status"] = "待复验"
        entry["pending"] = True
        entry["abnormal"] = False
        rows.append(entry)
        return entry, []

    def _refill(
        self, entry: dict[str, Any], values: dict[str, Any], inspection: dict[str, Any]
    ) -> None:
        """同轮补件：只覆盖本轮补件内容，保留原工序处理结果与上一次退回依据。"""
        for field in ("返工材料", "复验申请", "附注"):
            if field in values:
                entry[field] = values.get(field)
        requested = _text(values.get("复验人员"))
        if requested:
            entry["复验人员"] = requested
        entry["原验收人员"] = _text(inspection.get("验收人员")) or entry.get("原验收人员")
        entry["原验收状态"] = _text(inspection.get("status"))
        entry["原确认在途"] = _text(inspection.get("status")) == "待确认"
        entry["接续方式"] = continue_mode(_text(entry.get("复验人员")), _text(entry.get("原验收人员")))
        entry["可直接继续"] = bool(
            entry["接续方式"] == CONTINUE_BY_ORIGINAL
            and _text(inspection.get("status")) == "已确认"
        )
        entry["可认领人"] = entry["原验收人员"] if entry["可直接继续"] else entry["复验人员"]
        entry["status"] = "待复验"
        entry["pending"] = True
        entry["abnormal"] = False

    # ------------------------------------------------------------------ 回执
    def _resume_receipt(self, entry: dict[str, Any]) -> str:
        """说明原确认若办成，能否接续本轮复验。"""
        if not entry.get("原确认在途"):
            return ""
        inspector = _text(entry.get("复验人员"))
        original = _text(entry.get("原验收人员")) or "（未登记）"
        if entry.get("接续方式") == CONTINUE_BY_ORIGINAL:
            return (
                f"原工序验收确认仍在途；原确认若办成，由原验收人员{original}接续本轮复验，"
                "无需另约复验人员。"
            )
        return (
            f"原工序验收确认仍在途；本轮已另约复验人员{inspector}，"
            f"原确认即便办成也不接续本轮，由{inspector}独立认领复验。"
        )

    # ------------------------------------------------------------------ 动作
    def run_action(
        self,
        entry_id: int,
        action: str,
        remark: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = values or {}
        with store.edit_many([self.MODULE, "rectify", "inspection"]):
            return self._run_action(entry_id, action, remark, values)

    def _run_action(
        self,
        entry_id: int,
        action: str,
        remark: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        values = values or {}
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        if action not in self.ACTION_RULES:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"
        if action == "预约复验":
            return self._book(entry, values, remark)
        if action == "开始复验":
            return self._start(entry, values)
        if action == "关闭复验":
            return self._close(entry, values, remark)
        return self._back_to_supplement(entry, remark, action)

    def _book(
        self, entry: dict[str, Any], values: dict[str, Any], remark: str | None
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") not in ("待复验", "待补件"):
            return None, f"当前状态「{entry.get('status')}」不能预约复验人员"
        # 原确认仍在途也允许预约，回执会说明能否接续本轮。
        inspector = _text(values.get("复验人员")) or _text(remark)
        if not inspector:
            return None, "请填写预约的复验人员"
        entry["复验人员"] = inspector
        entry["接续方式"] = continue_mode(inspector, _text(entry.get("原验收人员")))
        inspection = store.find("inspection", entry.get("工序验收"))
        live_status = _text(inspection.get("status")) if inspection else ""
        entry["原验收状态"] = live_status or entry.get("原验收状态")
        entry["原确认在途"] = live_status == "待确认"
        entry["可直接继续"] = bool(
            live_status == "已确认" and entry["接续方式"] == CONTINUE_BY_ORIGINAL
        )
        entry["status"] = "待复验"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["可认领人"] = (
            _text(entry.get("原验收人员")) if entry["可直接继续"] else inspector
        )
        message = f"{self.ENTITY}已预约复验人员{inspector}"
        receipt = self._resume_receipt(entry)
        return entry, f"{message}；{receipt}" if receipt else message

    def _start(
        self, entry: dict[str, Any], values: dict[str, Any]
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") == "待补件":
            return None, "办理单处于待补件，施工员补件后会自动恢复为待复验"
        if entry.get("status") != "待复验":
            return None, f"当前状态「{entry.get('status')}」不能开始复验，请先预约复验人员"
        booked = _text(entry.get("复验人员"))
        if not booked:
            return None, "尚未预约复验人员，不能开始复验"
        claimer = _text(values.get("复验人员")) or booked
        if claimer != booked:
            return None, f"本轮复验已预约给{booked}，{claimer}不能认领"
        entry["status"] = "复验中"
        entry["pending"] = True
        entry["abnormal"] = False
        entry["可认领人"] = claimer
        return entry, f"{self.ENTITY}已开始复验，{claimer}认领本轮"

    def _back_to_supplement(
        self, entry: dict[str, Any], remark: str | None, action: str
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") not in ("待复验", "复验中"):
            return None, f"当前状态「{entry.get('status')}」不能退回补件"
        reason = _text(remark) or _text(entry.get("上一次退回依据")) or "复验材料不齐，退回补件"
        entry["上一次退回依据"] = reason
        entry["status"] = "待补件"
        entry["pending"] = True
        entry["abnormal"] = True
        label = "已撤回预约，退回补件" if action == "撤回预约" else "已退回补件"
        return entry, f"{self.ENTITY}{label}，补件提交后自动恢复待复验：{reason}"

    def _close(
        self,
        entry: dict[str, Any],
        values: dict[str, Any],
        remark: str | None,
    ) -> tuple[dict[str, Any] | None, str]:
        if entry.get("status") not in ("待复验", "复验中"):
            return None, f"当前状态「{entry.get('status')}」不能关闭复验"
        verdict = _text(values.get("复验结论")) or _text(remark) or "合格"
        if verdict not in CLOSE_TARGET:
            return None, "复验结论只能是「合格」或「不合格」"
        entry["复验结论"] = verdict
        entry["status"] = "已关闭" if verdict == "合格" else "已退回"
        entry["pending"] = False
        entry["abnormal"] = verdict != "合格"
        entry["关闭时间"] = _now()
        entry["签认人"] = _text(entry.get("复验人员"))
        # 工序验收凭办理单领取材料并签认。
        entry["领料签认"] = f"已签认（{entry['签认人'] or '复验人员'}）" if verdict == "合格" else "未签认"

        rectify = store.find("rectify", entry.get("整改记录"))
        if rectify is not None:
            rectify["status"] = CLOSE_TARGET[verdict]
            rectify["pending"] = verdict != "合格"
            rectify["复核结果"] = f"复验{verdict}"
            rectify["abnormal"] = verdict != "合格"
            if verdict != "合格":
                rectify["退回依据"] = _text(remark) or "复验不合格，退回整改"
        inspection = store.find("inspection", entry.get("工序验收"))
        if inspection is not None and verdict == "合格":
            inspection["验收结果"] = "复验合格"
            inspection["验收人员"] = _text(entry.get("复验人员")) or inspection.get("验收人员")
            note = _text(inspection.get("附注"))
            marker = f"凭办理单{entry.get('登记编号')}领料签认"
            if marker not in note:
                inspection["附注"] = f"{note}；{marker}" if note else marker
        return entry, f"{self.ENTITY}复验{verdict}，已回写整改待办"

    # ------------------------------------------------------------------ 读模型
    def context(self, entry_id: int | None) -> dict[str, Any] | None:
        """整改单的轮次全貌：施工员能继续哪一轮、本轮复验谁可认领。"""
        entry = store.find(self.MODULE, entry_id) if entry_id is not None else None
        if entry is None:
            return None
        rectify = store.find("rectify", entry.get("整改记录"))
        inspection = store.find("inspection", entry.get("工序验收"))
        live_status = _text(inspection.get("status")) if inspection else ""
        rounds = sorted(
            (row for row in store.rows(self.MODULE) if row.get("整改记录") == entry.get("整改记录")),
            key=lambda row: int(row.get("轮次") or 0),
        )
        views: list[dict[str, Any]] = []
        direct_round = None
        current_open = None
        claimable = ""
        for row in rounds:
            can_continue = bool(
                is_open(row)
                and live_status == "已确认"
                and row.get("接续方式") == CONTINUE_BY_ORIGINAL
            )
            if can_continue and int(row.get("轮次") or 0) > int(direct_round or 0):
                direct_round = int(row.get("轮次") or 0)
            if is_open(row) and row.get("status") != "待补件":
                current_open = row
                claimable = _text(row.get("原验收人员")) if can_continue else _text(row.get("复验人员"))
            views.append({
                "轮次": row.get("轮次"),
                "办理单": row.get("登记编号"),
                "status": row.get("status"),
                "复验人员": row.get("复验人员"),
                "接续方式": row.get("接续方式"),
                "可直接继续": can_continue,
                "可认领人": _text(row.get("原验收人员")) if can_continue else _text(row.get("复验人员")),
                "复验结论": row.get("复验结论"),
            })
        if direct_round is not None and current_open is not None:
            explanation = (
                f"原确认已办成，施工员可直接继续第{direct_round}轮复验，"
                f"由原验收人员{_text(current_open.get('原验收人员'))}接续。"
            )
        elif live_status == "待确认" and current_open is not None:
            explanation = (
                f"原确认仍在途，施工员可直接继续第{current_open.get('轮次')}轮补件/复验；"
                f"本轮复验由预约的{_text(current_open.get('复验人员'))}认领。"
            )
        elif current_open is not None and current_open.get("接续方式") == APPOINT_SEPARATE:
            explanation = (
                f"原确认已办成，但本轮已另约复验人员{_text(current_open.get('复验人员'))}，"
                f"由{_text(current_open.get('复验人员'))}认领本轮复验。"
            )
        else:
            explanation = "当前没有可继续的复验轮次。"
        return {
            "办理单": entry,
            "整改记录": rectify,
            "工序验收": inspection,
            "轮次": views,
            "可直接继续轮次": direct_round,
            "可认领人": claimable,
            "说明": explanation,
        }
