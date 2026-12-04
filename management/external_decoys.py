"""Operator view of external device behavior and deployment receipts."""
import json
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from management.layout import page, table
from research.external_decoys import Store

ACTIVITY = {"config_read": "查看配置", "log_read": "查看日志", "document_read": "查看资料",
            "service_probe": "尝试访问服务"}
STATUS = {"queued": "待处理", "generating": "生成中", "ready": "待设备部署", "deployed": "设备已确认部署",
          "failed": "失败", "skipped": "跳过", "expired": "已到期"}
SOURCE = {"preset": "预置蜜饵", "model": "AI 生成", "fallback": "AI 失败后使用预置蜜饵"}


def records():
    if not os.environ.get("HONEYNET_EXTERNAL_STATE_FILE"):
        return []
    now = datetime.now(timezone.utc).timestamp()
    rows = Store.configured().recent()
    for row in rows:
        if row["expires"] <= now and row["status"] in ("queued", "generating", "ready", "deployed"):
            row["status"] = "expired"
    return rows


def timestamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds") if value else "—"


def external_router(require_operator):
    router = APIRouter(dependencies=[Depends(require_operator)])

    @router.get("/api/external-decoys")
    def api():
        return {"jobs": records()}

    @router.get("/external-decoys")
    def dashboard():
        rows = ((
            row["device"], row["session"], row["event_id"], row["id"],
            " → ".join(ACTIVITY[item] for item in json.loads(row["activities"])),
            "文件" if row["kind"] == "file" else "独立 HTTP 实例", SOURCE[row["source"]],
            STATUS[row["status"]], row["reason"] or "—", row["world_version"] or "—",
            timestamp(row["created"]), timestamp(row["hit"]),
        ) for row in records())
        empty = "尚无外部设备投放任务" if os.environ.get("HONEYNET_EXTERNAL_STATE_FILE") else "外部设备投放未启用"
        body = '<section class="panel">' + table(
            ("设备", "会话", "触发事件", "投放任务", "近期行为", "投放类型", "内容来源", "状态", "原因",
             "DWS 版本", "任务时间", "首次核验命中"), rows, empty,
        ) + "</section>"
        return page("/external-decoys", "外部设备投放", "查看行为触发、设备部署回执及首次核验命中。", body)

    return router
