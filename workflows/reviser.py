"""
修订节点 — 将审核反馈注入 prompt 调用 LLM 修改 analyses

只修订审核员**实际看过**的那几条（analyses[:MAX_ANALYSES]）。

原先整批回传有三个问题（2026-12-15 实测因此整天 0 条入库）：
1. 反馈只针对那 5 条，全批一起改属于无据修改；
2. 全批回传要求 LLM 一次性输出整批 JSON 数组，默认 max_tokens=2000 远不够，
   输出被截断后整包解析失败；
3. prompt 文本越大越容易触发内容过滤，此时返回空 content，
   `_extract_json("")` 抛 "Expecting value: line 1 column 1 (char 0)"。

失败时重试一次，仍失败则保留原始条目并打印醒目告警（不再静默）。
"""

import json

from tests.cost_guard import BudgetExceededError
from workflows.model_client import accumulate_usage, chat_json
from workflows.reviewer import MAX_ANALYSES
from workflows.state import KBState

# 修订输出要装下被修订条目的完整 JSON，给足预算（默认 2000 不够）
REVISION_MAX_TOKENS = 8000
RETRY_ATTEMPTS = 2

# 只允许 LLM 覆盖这些"分析产出"字段；采集字段（url/source/title 等）一律保留原值
ANALYSIS_FIELDS = ("summary", "tags", "relevance_score", "category", "key_insight")


def _coerce_list(result: object) -> list | None:
    """把 LLM 返回值收敛成列表；无法收敛返回 None

    兼容模型把数组包在 {"analyses": [...]} 这类外壳里返回的情况。
    """
    if isinstance(result, list):
        return result
    if isinstance(result, dict):
        for value in result.values():
            if isinstance(value, list):
                return value
    return None


def _merge_positionally(original: list, improved: list) -> tuple[list, int]:
    """按位置合并修订结果，保证条目数量与字段结构不漂移

    LLM 可能漏条、多条或返回空壳。逐位置校验：
    仅当对应位置的返回值是非空 dict 时，才用其中的分析字段覆盖原条目；
    采集类字段（title/url/source/...）永远取原值。

    Returns:
        (合并后的条目列表, 实际被更新的条数)
    """
    merged = list(original)
    updated = 0
    for idx, item in enumerate(improved):
        if idx >= len(merged):
            break
        if not isinstance(item, dict) or not item:
            continue
        patch = {f: item[f] for f in ANALYSIS_FIELDS if f in item}
        if not patch:
            continue
        merged[idx] = {**original[idx], **patch}
        updated += 1
    return merged, updated


def revise_node(state: KBState) -> dict:
    """修订节点：把审核反馈注入 prompt，定向修正被审核的那几条 analyses

    依赖：
    - chat_json(prompt, system=..., temperature=..., max_tokens=..., node_name=...)
    - accumulate_usage(tracker, usage)
    - KBState: analyses, review_feedback, cost_tracker

    返回：{"analyses": revised, "cost_tracker": tracker}
    当 analyses 或 review_feedback 为空时返回 {}。
    """
    analyses = state.get("analyses", [])
    feedback = state.get("review_feedback", "")
    tracker = state.get("cost_tracker", {})

    if not analyses or not feedback:
        print("[Reviser] analyses 或 feedback 为空，跳过修订")
        return {}

    # 与 review_node 的抽样范围严格对齐：审核员只看前 5 条，修订也只动这 5 条
    sample_size = min(MAX_ANALYSES, len(analyses))
    head = analyses[:sample_size]

    print(
        f"[Reviser] 开始修订（审核仅覆盖前 {sample_size} 条，"
        f"整批 {len(analyses)} 条中其余保持原样）..."
    )

    prompt = f"""你是知识库编辑。以下是审核员的反馈，请据此改进**这几条**分析条目。

审核反馈:
{feedback}

当前分析条目 (JSON):
{json.dumps(head, ensure_ascii=False, indent=2)}

请根据反馈逐条修正，返回改进后的完整分析条目列表（JSON 数组），保持相同字段结构。
不要增删条目，也不要修改 title/url/source 等原始信息。"""

    improved_head: list | None = None
    last_error: Exception | None = None

    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            result, usage = chat_json(
                prompt,
                system="你是专业的知识库编辑，擅长根据审核反馈精准修正技术条目。仅输出 JSON 数组。",
                temperature=0.4,
                max_tokens=REVISION_MAX_TOKENS,
                node_name="reviser",
            )
            tracker = accumulate_usage(tracker, usage)

            items = _coerce_list(result)
            if items is None:
                raise ValueError(f"修订结果不是 JSON 数组 (实际类型 {type(result).__name__})")

            improved_head = items
            break
        except BudgetExceededError:
            # 预算熔断必须向上抛，不能被当成"修订失败"重试或忽略
            raise
        except Exception as e:
            last_error = e
            print(f"[Reviser] 第 {attempt}/{RETRY_ATTEMPTS} 次修订失败: {e}")

    if improved_head is None:
        # 修订未生效 → 下一轮审核看到的仍是原条目，几乎必然二次不通过。
        # 这里必须显眼告警，否则整条链路的失败原因只会以"score 6.45 < 7.0"的形式浮出水面。
        print(f"[Reviser] ⚠️ 修订未生效，保留原始 analyses: {last_error}")
        return {"cost_tracker": tracker}

    revised_head, updated_count = _merge_positionally(head, improved_head)
    revised = revised_head + analyses[sample_size:]

    if updated_count < sample_size:
        print(
            f"[Reviser] ⚠️ 仅 {updated_count}/{sample_size} 条被有效更新"
            f"（LLM 漏条或返回空壳，其余保留原条目）"
        )
    print(
        f"[Reviser] 完成修订，共 {len(revised)} 条 analyses"
        f"（{updated_count} 条已按反馈更新，采集字段保持原值）"
    )
    return {"analyses": revised, "cost_tracker": tracker}
