# -*- coding: utf-8 -*-
"""把失败的模板生成任务重置为 queued(供 worker 重试)。
用法: .venv/bin/python deploy/requeue_failed.py [模板ID, 默认全部 failed]"""
import os, sqlite3, sys, time

state = os.environ.get("RESEARCH_STATE_FILE", "var/v2-state/research.sqlite")
db = sqlite3.connect(state)
cursor = db.execute("UPDATE template_scene_jobs SET status='queued', error=NULL, lease=NULL, "
                    "leased_until=NULL, stage='preparing', updated_at=? WHERE status='failed'",
                    (int(time.time()),))
db.commit()
print("requeued rows:", cursor.rowcount)
