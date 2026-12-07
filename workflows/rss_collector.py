"""
RSS 多数据源采集模块 — 读取 pipeline/rss_sources.yaml 配置并抓取各 feed

实现要点:
1. 用 PyYAML 读取数据源配置，只采集 enabled: true 的源
2. 用标准库 xml.etree.ElementTree 解析 RSS 2.0 / Atom，不引入第三方依赖
3. 每个源独立容错：单个源网络/解析失败只记录日志并跳过，不中断整个采集
4. 429 限流 / 5xx / 超时会重试（尊重 Retry-After，等待封顶），避免单个源
   被限流就整天取空——arXiv export API 按 IP 限流，Actions 出口 IP 池易撞
5. 输出与 GitHub 采集相同的 source 结构，可直接进入 analyze 节点
6. 文本字段同样经过 tests.security.sanitize_input 清洗（防注入）
7. 每源采集条数为两层配置：源级 limit 优先，未配置回退全局 per_source_limit
"""

import os
import re
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

import yaml

from tests.security import sanitize_input

# 配置文件路径（项目根目录下的 pipeline/rss_sources.yaml）
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "pipeline" / "rss_sources.yaml"

def rss_enabled() -> bool:
    """是否启用 RSS 采集，通过环境变量 RSS_ENABLED 控制（默认开启）

    每次调用时读取，而非 import 时定死——便于测试与运行中切换。
    """
    return os.getenv("RSS_ENABLED", "1").lower() in ("1", "true", "yes", "on")

# 每个 feed 的最大抓取条数（全局默认），默认取 plan 的 per_source_limit
DEFAULT_PER_FEED_LIMIT = 10

# YAML 中每源覆盖条数的字段名（两层配置的下层）
SOURCE_LIMIT_KEY = "limit"


def _coerce_limit(value: object) -> int | None:
    """把 YAML 里的条数配置规范成正整数，非法/未配置返回 None"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def resolve_feed_limit(feed: dict, global_limit: int) -> int:
    """两层配置解析：源自身 limit 优先，未配置则回退到全局 per_source_limit

    Example:
        >>> resolve_feed_limit({"limit": 3}, 10)
        3
        >>> resolve_feed_limit({}, 10)
        10
    """
    return _coerce_limit(feed.get(SOURCE_LIMIT_KEY)) or global_limit


def _localname(tag: str) -> str:
    """去掉 XML 命名空间前缀，返回局部标签名

    Example:
        "{http://www.w3.org/2005/Atom}title" -> "title"
    """
    if "}" in tag:
        return tag.split("}", 1)[1]
    return tag


def _text(element: ET.Element, name: str) -> str:
    """取子元素的文本（忽略命名空间），无则返回空串"""
    for child in element:
        if _localname(child.tag) == name and child.text:
            return child.text.strip()
    return ""


def _link_href(element: ET.Element) -> str:
    """取 Atom 条目的链接 href（优先 rel=alternate，其次第一个 link）"""
    links = [child for child in element if _localname(child.tag) == "link"]
    if not links:
        return ""
    for link in links:
        if link.get("rel") in (None, "alternate"):
            return link.get("href", "")
    return links[0].get("href", "")


def load_rss_sources(config_path: Path | None = None) -> list[dict]:
    """读取 RSS 数据源配置，返回启用的源列表

    Returns:
        list[dict]: 每个元素 {name, url, category}，
        源内配置了 limit 时额外带 {"limit": int}（两层配置的下层）
    """
    path = config_path or DEFAULT_CONFIG_PATH
    if not path.exists():
        print(f"[RSSCollector] 配置文件不存在: {path}")
        return []

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    sources = []
    for item in data.get("sources", []):
        if not item.get("enabled", False):
            continue
        if not item.get("url"):
            continue
        source = {
            "name": item.get("name", "rss"),
            "url": item["url"],
            "category": item.get("category", "其他"),
        }
        limit = _coerce_limit(item.get(SOURCE_LIMIT_KEY))
        if limit is None:
            if SOURCE_LIMIT_KEY in item:
                print(f"[RSSCollector] {source['name']} 的 {SOURCE_LIMIT_KEY} 非法"
                      f"({item[SOURCE_LIMIT_KEY]!r})，回退到全局配置")
        else:
            source[SOURCE_LIMIT_KEY] = limit
        sources.append(source)
    return sources


def parse_feed(xml_bytes: bytes) -> list[dict]:
    """解析 RSS 2.0 或 Atom 的 XML 字节流，返回条目列表

    Returns:
        list[dict]: 每项 {title, url, description}
    """
    root = ET.fromstring(xml_bytes)
    items: list[dict] = []

    # RSS 2.0: <rss><channel><item>
    if _localname(root.tag) == "rss":
        entries = [
            el
            for el in root.iter()
            if _localname(el.tag) == "item"
        ]
        for entry in entries:
            title = _text(entry, "title")
            link = _text(entry, "link")
            description = _text(entry, "description") or _text(entry, "summary")
            if title and link:
                items.append({"title": title, "url": link, "description": description})

    # Atom: <feed><entry>
    elif _localname(root.tag) == "feed":
        entries = [el for el in root.iter() if _localname(el.tag) == "entry"]
        for entry in entries:
            title = _text(entry, "title")
            link = _link_href(entry)
            description = _text(entry, "summary") or _text(entry, "content")
            if title and link:
                items.append({"title": title, "url": link, "description": description})

    return items


# 失败响应正文 → 可读文本：先剥 HTML 标签，再压缩空白
_SNIPPET_TAG_RE = re.compile(r"<[^>]+>")
_SNIPPET_WS_RE = re.compile(r"\s+")

# ── 重试策略 ────────────────────────────────────────────────────
# 值得重试的 HTTP 状态码：429（限流）与 5xx（服务端瞬时故障）。
# arXiv export API 按 IP 限流，而 GitHub Actions 的出口 IP 池是多工作流共用，
# 很容易被别的作业先撞满配额——此时一次重试往往就能拿到数据。
_RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3      # 每源最多尝试次数（含首次请求）
_RETRY_AFTER_CAP = 120  # 单次等待上限（秒）：每日任务总超时 15 分钟，不能无限等
_RETRY_BACKOFF = 5     # 超时/连接失败、或 Retry-After 缺失/非法时的退避秒数


def _retry_wait_seconds(error: urllib.error.HTTPError) -> int:
    """按响应头 Retry-After 计算重试等待秒数

    Retry-After 缺失、不是纯数字（HTTP-date 形式）或超出上限时，
    回退到固定退避并夹在 [1, _RETRY_AFTER_CAP] 内。
    """
    raw = error.headers.get("Retry-After", "") if error.headers else ""
    try:
        wait = int(raw)
    except (TypeError, ValueError):
        wait = _RETRY_BACKOFF
    return max(1, min(wait, _RETRY_AFTER_CAP))


def _body_snippet(error: urllib.error.HTTPError, limit: int = 200) -> str:
    """取失败响应的正文片段（去标签后的可读文本，最多 limit 字符）

    用途：日志里区分"真的 404"和"被拦"——Reddit 拦请求时正文里通常带
    blocked / rate limit / whoa there 字样。取不到就返回空串，不影响主流程。
    """
    try:
        data = error.read()
    except Exception:
        return ""
    text = _SNIPPET_TAG_RE.sub(" ", data.decode("utf-8", "replace"))
    return _SNIPPET_WS_RE.sub(" ", text).strip()[:limit]


def fetch_feed(feed: dict, per_feed_limit: int = DEFAULT_PER_FEED_LIMIT) -> tuple[list[dict], int]:
    """抓取单个 feed，返回 (条目列表, 错误码 0/1)

    单源容错：任何异常只记录日志，不抛出，避免中断整个采集。
    429 限流 / 5xx / 超时会在 _MAX_ATTEMPTS 次内重试（尊重 Retry-After，
    等待时长封顶 _RETRY_AFTER_CAP），其余错误立即失败。
    最终失败时把 HTTP 状态码 / Retry-After / 正文片段打进日志，
    这样每日采集的 run log 里就能直接看出是 404、429 限流还是网络超时。
    """
    name = feed.get("name", "?")
    url = feed["url"]

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "your-knowledge/4.0"})
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
            return parse_feed(raw)[:per_feed_limit], 0
        except urllib.error.HTTPError as e:
            # HTTP 有应答但非 2xx：限流/服务端故障则重试，其余直接失败
            retry_after = e.headers.get("Retry-After", "") if e.headers else ""
            snippet = _body_snippet(e)
            detail = f"[RSSCollector] 抓取失败 [{name}] {url}: HTTP {e.code} {e.reason}"
            if retry_after:
                detail += f", Retry-After={retry_after}s"
            if snippet:
                detail += f", body={snippet!r}"
            if e.code in _RETRYABLE_HTTP and attempt < _MAX_ATTEMPTS:
                wait = _retry_wait_seconds(e)
                print(f"[RSSCollector] {detail}; 第 {attempt} 次尝试，{wait}s 后重试"
                      f" (剩 {_MAX_ATTEMPTS - attempt} 次)")
                time.sleep(wait)
                continue
            print(detail)
            return [], 1
        except Exception as e:
            # 连不上 / 超时 / 解析失败：带上异常类型，日志里能区分网络问题和解析问题
            if attempt < _MAX_ATTEMPTS:
                print(f"[RSSCollector] 抓取异常 [{name}] {url}: {type(e).__name__}: {e}; "
                      f"第 {attempt} 次尝试，{_RETRY_BACKOFF}s 后重试")
                time.sleep(_RETRY_BACKOFF)
                continue
            print(f"[RSSCollector] 抓取失败 [{name}] {url}: {type(e).__name__}: {e}")
            return [], 1

    # 理论上不可达：循环内必定 return 或 continue 成功
    return [], 1


def collect_rss_sources(per_source_limit: int = DEFAULT_PER_FEED_LIMIT) -> tuple[list[dict], int]:
    """采集所有启用的 RSS 源，合并为统一 source 结构

    每源条数为两层配置：per_source_limit 是全局配置（来自 plan / PER_SOURCE_LIMIT），
    源自身在 rss_sources.yaml 里配的 limit 优先于全局配置。

    Args:
        per_source_limit: 全局每源上限，源未配置 limit 时生效

    Returns:
        (sources, error_count):
        sources 每项: {source, title, url, description, stars, language,
                       collected_at, feed_category}
    """
    if not rss_enabled():
        print("[RSSCollector] RSS 采集已禁用 (RSS_ENABLED=0)")
        return [], 0

    feeds = load_rss_sources()
    if not feeds:
        print("[RSSCollector] 没有启用的 RSS 源")
        return [], 0

    # 逐源解析两层配置：源级 limit 优先，未配置回退到全局 per_source_limit
    limits = [resolve_feed_limit(f, per_source_limit) for f in feeds]
    overridden = [
        f"{f['name']}={l}"
        for f, l in zip(feeds, limits)
        if _coerce_limit(f.get(SOURCE_LIMIT_KEY))
    ]
    print(f"[RSSCollector] 开始采集 {len(feeds)} 个源 (全局上限 {per_source_limit})...")
    if overridden:
        print("[RSSCollector] 源级 limit 覆盖全局配置: " + ", ".join(overridden))

    sources: list[dict] = []
    error_count = 0
    now = datetime.now(timezone.utc).isoformat()

    for feed, limit in zip(feeds, limits):
        items, err = fetch_feed(feed, limit)
        error_count += err
        for it in items:
            sources.append({
                "source": feed["name"],
                "title": it["title"],
                "url": it["url"],
                "description": it["description"],
                "stars": 0,
                "language": "",
                "collected_at": now,
                "feed_category": feed["category"],
            })

    # 对每条 source 的文本字段做清洗（防注入），与 GitHub 采集保持一致
    cleaned_sources = []
    total_warnings = 0
    for s in sources:
        for field in ("title", "description"):
            if field in s and isinstance(s[field], str):
                cleaned, warnings = sanitize_input(s[field])
                s[field] = cleaned
                total_warnings += len(warnings)
                if warnings:
                    print(f"[RSSCollector] {s.get('url', '?')} {field} 检出注入模式：{warnings}")
        cleaned_sources.append(s)

    if total_warnings > 0:
        print(f"[RSSCollector] 共拦截 {total_warnings} 处可疑输入")

    print(f"[RSSCollector] 采集完成 — {len(cleaned_sources)} 条, 失败源 {error_count} 个")
    return cleaned_sources, error_count


if __name__ == "__main__":
    sources, errs = collect_rss_sources()
    print(f"\n共 {len(sources)} 条, 失败 {errs} 个源")
    for s in sources[:10]:
        print(f"  - [{s['source']}] {s['title'][:60]}")
