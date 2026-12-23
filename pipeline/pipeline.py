"""
pipeline/pipeline.py — V4 知识库采集分析流水线

【V4 的关键演进：继承 V3 的 LangGraph 工作流】

V1 (Week1) → 手动 Agent + OpenCode
V2 (Week2) → 自动化四步流水线 (关键词匹配)
V3 (Week3) → LangGraph + Planner/Reviewer + 审核循环 (真 LLM)
V4 (Week4) → V3 LangGraph 的基础上 + 分发层 (formatter/publisher) + 容器化

本文件是 V3 的 LangGraph `workflows.graph.app` 的**薄封装** ——
在流水线跑完后追加一步：分发 (publish)。

调用关系:
    workflows.graph.app.invoke(state)  ← 核心 Review Loop
            │
            ▼
    distribution.publisher.publish_daily_digest()  ← V4 新增
"""

import asyncio
import json
import logging
import os
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

# 确保可以 import workflows 和 patterns（从项目根目录启动时）
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

load_dotenv()

logger = logging.getLogger(__name__)


def _notify_failures(errors: list[str]) -> None:
    """采集失败时推飞书群（FEISHU_WEBHOOK_URL 未配置则跳过；发送失败只记日志）

    背景：失败源原来只留在 run log 里没人看——Reddit 两源零产出一个月才被发现。
    """
    url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    if not url:
        logger.info("[V4 Pipeline] 未配置 FEISHU_WEBHOOK_URL，跳过采集失败告警推送")
        return
    text = "⚠️ V4 知识库采集失败告警\n" + "\n".join(f"· {e}" for e in errors[:20])
    payload = json.dumps({"msg_type": "text", "content": {"text": text}}).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=payload, headers={"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            logger.info(f"[V4 Pipeline] 采集失败告警已推送飞书 (HTTP {resp.status})")
    except Exception as e:
        logger.warning(f"[V4 Pipeline] 采集失败告警推送失败: {e}")


async def run_pipeline(publish: bool = True) -> list[dict]:
    """运行完整的 V4 流水线。

    阶段:
    1. V3 LangGraph 工作流 (plan → collect → analyze → organize → review → save)
    2. V4 新增：发布每日简报到各渠道 (Telegram / Feishu / File)

    Args:
        publish: 是否在流水线完成后发布每日简报

    Returns:
        本次运行生成/更新的知识条目列表
    """
    logger.info("=" * 60)
    logger.info(f"[V4 Pipeline] 开始执行 — {datetime.now().isoformat()}")
    logger.info("=" * 60)

    # ------ Stage A: 运行 V3 LangGraph 工作流 ------
    logger.info("[V4 Pipeline] Stage A: V3 LangGraph 工作流")
    from workflows.graph import build_graph
    from workflows.state import KBState

    app = build_graph()

    initial_state: KBState = {
        "plan": {},
        "sources": [],
        "collect_errors": [],
        "analyses": [],
        "articles": [],
        "review_feedback": "",
        "review_passed": False,
        "iteration": 0,
        "needs_human_review": False,
        "cost_tracker": {},
    }

    # 流式执行观察每个节点
    final_state: dict = {}
    current_plan: dict = {}
    for event in app.stream(initial_state):
        node_name = list(event.keys())[0]
        node_output = event[node_name]
        final_state.update(node_output)
        if "plan" in node_output:
            current_plan = node_output["plan"] or {}
            logger.info(f"[Pipeline] plan 策略: {current_plan.get('strategy', '?')}")
        if "sources" in node_output:
            logger.info(f"[Pipeline] collect: {len(node_output['sources'])} 条")
        if "articles" in node_output:
            logger.info(f"[Pipeline] organize: {len(node_output['articles'])} 条")
        if "review_passed" in node_output:
            max_iter = current_plan.get("max_iterations", 3)
            passed = "通过" if node_output["review_passed"] else "未通过"
            logger.info(f"[Pipeline] review: {passed} ({node_output.get('iteration', '?')}/{max_iter})")
        if node_output.get("needs_human_review"):
            logger.warning(
                "[Pipeline] ⚠️ 审核循环耗尽，本批条目为降级放行（未经审核门槛），"
                "原文已留档 knowledge/pending_review/，建议人工抽查"
            )

    articles = final_state.get("articles", [])
    cost = final_state.get("cost_tracker", {}).get("total_cost_yuan", 0)
    logger.info(f"[V4 Pipeline] Stage A 完成：{len(articles)} 条文章，成本 ¥{cost}")

    # ------ 采集失败告警：日志 + 飞书 webhook（未配置则跳过）------
    collect_errors = final_state.get("collect_errors", []) or []
    if collect_errors:
        logger.warning(
            f"[V4 Pipeline] 本次采集有 {len(collect_errors)} 个查询/RSS 源失败:\n  "
            + "\n  ".join(collect_errors)
        )
        _notify_failures(collect_errors)

    # ------ Stage B: V4 新增 — 分发每日简报 ------
    if publish and articles:
        logger.info("[V4 Pipeline] Stage B: 发布每日简报")
        try:
            from distribution.publisher import publish_daily_digest

            results = await publish_daily_digest()
            for r in results:
                status = "成功" if r.success else f"失败({r.error})"
                logger.info(f"[V4 Pipeline] {r.channel}: {status}")
        except ImportError as e:
            logger.warning(f"[V4 Pipeline] distribution 模块未装，跳过发布: {e}")
        except Exception as e:
            logger.error(f"[V4 Pipeline] 发布失败: {e}")
    elif not publish:
        logger.info("[V4 Pipeline] 跳过发布（--no-publish）")
    else:
        logger.info("[V4 Pipeline] 无新文章，跳过发布")

    logger.info("=" * 60)
    logger.info(f"[V4 Pipeline] 完成 — 总成本 ¥{cost}")
    logger.info("=" * 60)

    return articles


# ============================================================
# CLI 入口
# ============================================================

if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )

    publish = "--no-publish" not in sys.argv
    asyncio.run(run_pipeline(publish=publish))
