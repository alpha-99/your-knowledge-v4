"""
采集节点 — 合并 GitHub 多查询采集与 RSS 多源采集

GitHub 部分已抽到 workflows/github_collector.py：
原先写死的一条查询（`ai agent llm stars:>100` + sort=stars）导致每天采到
同一个 top 5，现改为多查询配置 + 跨天去重 + star 增速排序。
本节点只负责调度与结果合并。
"""

from tests.security import sanitize_input
from workflows.github_collector import collect_github_sources
from workflows.rss_collector import collect_rss_sources
from workflows.state import KBState


def _sanitize(sources: list[dict]) -> list[dict]:
    """对每条 source 的文本字段做清洗（防注入）

    在出 collect 之前统一处理，GitHub 与 RSS 两条链路共用同一份清洗逻辑。
    """
    total_warnings = 0
    for s in sources:
        for field in ("title", "description"):
            if field in s and isinstance(s[field], str):
                cleaned, warnings = sanitize_input(s[field])
                s[field] = cleaned
                total_warnings += len(warnings)
                if warnings:
                    print(f"[Security] {s.get('url', '?')} {field} 检出注入模式：{warnings}")
    if total_warnings > 0:
        print(f"[Security] collect 阶段共拦截 {total_warnings} 处可疑输入")
    return sources


def collect_node(state: KBState) -> dict:
    """采集节点：合并 GitHub 多查询结果与 RSS 多源结果"""
    print("[Collector] 开始采集...")

    plan = state.get("plan", {}) or {}
    per_source_limit = int(plan.get("per_source_limit", 10))

    # GitHub 多查询采集（topic 分层 + 星段分层 + star 增速，跨天去重）
    sources, error_count = collect_github_sources(per_source_limit=per_source_limit)
    _sanitize(sources)

    normal_count = len(sources) - error_count

    # ★ 多源扩展：合并 RSS 数据源（Hacker News / arXiv / 博客等）
    rss_sources, rss_error_count = collect_rss_sources(per_source_limit=per_source_limit)
    sources.extend(rss_sources)
    error_count += rss_error_count

    # 失败源明细汇总（GitHub 查询失败 + RSS 源失败的 [ERROR] 占位条目）。
    # analyzer 会跳过这些条目，这里单独提取供 pipeline 末尾告警：
    # 失败只留在日志里没人看——Reddit 两源零产出一个月才被发现。
    collect_errors = [
        f"{s.get('title', '?')} — {s.get('description', '')}"
        for s in sources
        if str(s.get("title", "")).startswith("[ERROR]")
    ]

    print(
        f"[Collector] 合并后共 {len(sources)} 条 "
        f"(GitHub {normal_count} + RSS {len(rss_sources) - rss_error_count}), "
        f"失败源 {error_count} 个"
    )

    return {"sources": sources, "collect_errors": collect_errors}