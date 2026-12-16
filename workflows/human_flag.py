"""HumanFlag Agent — 人工介入节点（审核循环耗尽后的兜底）

设计要点：留档 + 降级放行，而不是整批丢弃。

早先这里是异常终点（直接 END），审核循环没跑过就把当天全部条目写进
knowledge/pending_review/ 后丢弃 —— 2026-12-15 实测因此整天 0 条入库。
现在改为：pending 文件仍照写（作为审计留档），同时把条目交回 organize
正常产出，只是标记 needs_human_review。
"""

import json
import os
from datetime import datetime, timezone

from workflows.state import KBState


def human_flag_node(state: KBState) -> dict:
    """审核循环超过上限时的兜底 —— 留档到 pending_review/ 并放行到 organize"""
    analyses = state.get("analyses", [])
    iteration = state.get("iteration", 0)
    feedback = state.get("review_feedback", "")
    print(f"[HumanFlag] ⚠️ 达到 {iteration} 次审核仍未通过")
    print(f"[HumanFlag] 最后反馈: {feedback[:200]}")
    base = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    pending_dir = os.path.join(base, "knowledge", "pending_review")
    os.makedirs(pending_dir, exist_ok=True)

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d-%H%M%S")
    filepath = os.path.join(pending_dir, f"pending-{today}.json")
    with open(filepath, "w", encoding="utf-8") as f:
        json.dump({
            "timestamp": today,
            "iterations_used": iteration,
            "last_feedback": feedback,
            "analyses": analyses,
        }, f, ensure_ascii=False, indent=2)

    print(f"[HumanFlag] 已留档到 {filepath}")
    print(f"[HumanFlag] 降级放行：{len(analyses)} 条 analyses 交给 organize 正常产出")

    # review_passed=True：这批条目到此为止，不再进循环。
    # review_feedback=""（关键）：organize 见"有 feedback 且 iteration>0"就会把
    # 整批条目发给 LLM 改写，把"审核意见"当"修改要求"，可能改写掉条目数量和来源。
    return {
        "needs_human_review": True,
        "review_passed": True,
        "review_feedback": "",
    }
    
