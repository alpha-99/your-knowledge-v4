"""
GitHub 多查询采集模块 — 读取 pipeline/github_sources.yaml 并调用 Search API

改造背景
--------
原先 collector.py 里写死了一条查询 `ai agent llm stars:>100 pushed:>{7天前}`
且 sort=stars（按累计总星数排序）。大仓库每天都在提交，`pushed:` 过滤不掉
任何一条，于是每天采到的都是同一个 top 5——实测 33 天 125 条 GitHub 条目
只有 6 个不同仓库。

本模块的三处变化
----------------
1. 多查询并行: 查询条件外置到 pipeline/github_sources.yaml，
   topic 分层 + 星段分层 + 新创建窗口，多样性来自查询本身
2. star 增速: `velocity: true` 的查询用 stargazers API 的 since 游标算出
   精确新增 star 数并按增速重排。该端点要求认证（未认证返回 401
   Requires authentication），无 GITHUB_TOKEN 时自动退化为按累计星数，不报错
3. 跨天去重: 直接复用 knowledge/articles/index.json。GitHub 条目的 title
   就是 `owner/repo`，id 前 10 位是采集日期，因此不必逐个打开文章文件
4. star 下限: yaml 顶层 `min_stars`（默认 1000）+ `GITHUB_MIN_STARS` 覆盖。
   展开查询时把每条查询的 stars 下界抬到这个值，抓回结果后再按
   stargazers_count 校验一遍，低于下限的一律不采

输出结构与原 GitHub 采集一致，可直接进入 analyze 节点。
"""

import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import yaml

# 配置文件与索引路径
DEFAULT_CONFIG_PATH = Path(__file__).resolve().parent.parent / "pipeline" / "github_sources.yaml"
INDEX_PATH = Path(__file__).resolve().parent.parent / "knowledge" / "articles" / "index.json"

# owner/repo 形态（GitHub 条目的 title 就是 full_name）
_REPO_TITLE_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
# index.json 的 id 形如 2026-12-07-000，前 10 位是采集日期
_ID_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-")

_VALID_SORTS = frozenset({"stars", "updated", "best"})

_DEDUP_TTL_ENV = "GITHUB_DEDUP_TTL_DAYS"   # 0=永久去重, N=N 天前的记录重新可采
_OVERSAMPLE_ENV = "GITHUB_OVERSAMPLE"     # 去重前多抓的余量，默认 6
_MIN_STARS_ENV = "GITHUB_MIN_STARS"      # 全局 star 下限，覆盖 yaml 的 min_stars
_DEFAULT_MIN_STARS = 1000                # 未配置时的 star 下限

# 查询里已有的 star 下界（stars:>100 / stars:>=100），用于判断要不要被全局下限抬高
_STARS_LO_RE = re.compile(r"stars:>=?\s*(\d+)")

# ── 重试策略（与 rss_collector 对齐）────────────────────────
# 注意 403 不在这里：实测 fine-grained PAT 访问范围外的仓库会 403，
# 重试三次纯烧配额。403 只在带 Retry-After 时重试（那是二级限流的信号）。
_RETRYABLE_HTTP = frozenset({429, 500, 502, 503, 504})
_MAX_ATTEMPTS = 3
_RETRY_AFTER_CAP = 120
_RETRY_BACKOFF = 5
_SEARCH_INTERVAL = 1.2   # 未认证时 Search API 限 10 次/分钟，查询之间留间隔
_STAR_INTERVAL = 0.4     # stargazers 调用间隔（认证后限额充裕，仅作礼貌退避）


def github_enabled() -> bool:
    """是否启用 GitHub 采集（默认开启）"""
    return os.getenv("GITHUB_ENABLED", "1").lower() in ("1", "true", "yes", "on")


# GitHub Actions 自动注入的 GITHUB_TOKEN 只作用于当前仓库，访问别人的公开仓库
# 会 403 "Resource not accessible by personal access token"（已实测）。
# 所以优先读自建的 classic PAT，Actions 里作为 secret 注入。
#
# 注意：仓库级 secret/variable 名**不能以 GITHUB_ 开头**（Actions 保留该前缀，
# 与内置的 GITHUB_TOKEN 等环境变量区分），创建时会直接报
# "Secret names must not start with GITHUB_"。所以 secret 叫 GH_PAT，
# GITHUB_PAT 只作为本地 .env 的历史别名保留。
_PAT_ENVS = ("GH_PAT", "GITHUB_PAT")
_TOKEN_ENVS = _PAT_ENVS + ("GITHUB_TOKEN",)
_ACTIONS_TOKEN_ENV = "GITHUB_TOKEN"
_PAT_ENV = _PAT_ENVS[0]

# 401/403 的通用结论：认证不足。区分"完全没 token"和"只有 Actions 的 token"，
# 否则运维只会看到"star 增速不可用"，无从下手。
_AUTH_HINT = (
    f"；认证不足（401/403）通常是缺少 {_PAT_ENV}，或用的是只作用于本仓库的 "
    "GITHUB_TOKEN——后者访问别人的公开仓库一律 403"
)

_warned: set[str] = set()


def _warn_once(key: str, message: str) -> None:
    """同一类告警只打印一次。

    未认证/认证不足时每个仓库、每条 velocity 查询都会失败一次，
    逐条打印会把真正的信息淹没掉。
    """
    if key in _warned:
        return
    _warned.add(key)
    print(message)


def _token() -> str:
    """读取 API 认证 token，GH_PAT 优先于 GITHUB_TOKEN（含历史别名 GITHUB_PAT）"""
    for name in _TOKEN_ENVS:
        val = os.getenv(name, "").strip()
        if val:
            return val
    return ""


def _token_source() -> str:
    """当前生效的 token 来自哪个环境变量（仅用于日志定位，不返回 token 本身）"""
    for name in _TOKEN_ENVS:
        if os.getenv(name, "").strip():
            return name
    return ""


def _has_token() -> bool:
    return bool(_token())


def dedup_ttl_days() -> int:
    """跨天去重的有效期（天）。0 = 永久去重；N = 早于 N 天采过的仓库重新变得可采

    永久去重会让"知名仓库"很快被耗尽；设一个 TTL（如 90）可以让
    确实有新动态的老项目偶尔重新入选。
    """
    raw = os.getenv(_DEDUP_TTL_ENV, "0").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        print(f"[GitHubCollector] {_DEDUP_TTL_ENV} 非法({raw!r})，按永久去重处理")
        return 0


def oversample_count() -> int:
    """去重前多抓几条余量。抓多了才能在被去重掉之后仍凑够 limit 条"""
    raw = os.getenv(_OVERSAMPLE_ENV, "6").strip()
    try:
        return max(0, int(raw))
    except ValueError:
        print(f"[GitHubCollector] {_OVERSAMPLE_ENV} 非法({raw!r})，使用默认 6")
        return 6


# 由 load_github_queries 从 yaml 顶层 min_stars 读出，环境变量优先于它
_config_min_stars = _DEFAULT_MIN_STARS


def min_stars() -> int:
    """采集 star 数下限，低于该值的仓库不采（`GITHUB_MIN_STARS` 覆盖 yaml 配置）"""
    raw = os.getenv(_MIN_STARS_ENV, "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            print(f"[GitHubCollector] {_MIN_STARS_ENV} 非法({raw!r})，使用配置值")
    return _config_min_stars


# ============================================================
# 配置读取
# ============================================================

def _days(value: object) -> int:
    """把 YAML 里的天数配置规范成正整数，非法/未配置返回 0"""
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value if value > 0 else 0


def _coerce_limit(value: object) -> int | None:
    """把 YAML 里的条数配置规范成正整数，非法/未配置返回 None"""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if value > 0 else None


def _coerce_min_stars(value: object) -> int:
    """把 YAML 顶层的 min_stars 规范成非负整数，非法/未配置返回默认下限"""
    if isinstance(value, bool) or not isinstance(value, int):
        return _DEFAULT_MIN_STARS
    return value if value >= 0 else _DEFAULT_MIN_STARS


def resolve_query_limit(query: dict, global_limit: int) -> int:
    """两层配置解析：查询自身 limit 优先，未配置回退全局 per_source_limit

    Example:
        >>> resolve_query_limit({"limit": 3}, 10)
        3
        >>> resolve_query_limit({}, 10)
        10
    """
    return _coerce_limit(query.get("limit")) or global_limit


def load_github_queries(config_path: Path | None = None) -> list[dict]:
    """读取 GitHub 查询配置，返回启用的查询列表

    Returns:
        list[dict]: 每项含 name/query/sort/category，以及可选的
        limit/pushed_window_days/created_window_days/velocity/velocity_window_days
    """
    global _config_min_stars
    path = config_path or DEFAULT_CONFIG_PATH
    if not path.exists():
        print(f"[GitHubCollector] 配置文件不存在: {path}")
        return []

    with open(path, "r", encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}

    _config_min_stars = _coerce_min_stars(data.get("min_stars"))

    queries: list[dict] = []
    for item in data.get("sources", []):
        if not item.get("enabled", False):
            continue
        if not str(item.get("query", "")).strip():
            continue
        query = {
            "name": item.get("name", "github"),
            "query": str(item["query"]).strip(),
            "category": item.get("category", "AI大模型"),
            "sort": item.get("sort", "stars"),
        }
        limit = _coerce_limit(item.get("limit"))
        if limit is None:
            if "limit" in item:
                print(f"[GitHubCollector] {query['name']} 的 limit 非法"
                      f"({item['limit']!r})，回退到全局配置")
        else:
            query["limit"] = limit
        if (w := _days(item.get("pushed_window_days"))):
            query["pushed_window_days"] = w
        if (w := _days(item.get("created_window_days"))):
            query["created_window_days"] = w
        if item.get("velocity"):
            query["velocity"] = True
            query["velocity_window_days"] = _days(item.get("velocity_window_days")) or 7
        queries.append(query)
    return queries


def build_query(spec: dict, now: datetime | None = None, min_stars: int = 0) -> str:
    """把查询配置展开成 GitHub Search 的 q 参数

    时间窗口在运行时算成相对日期，配置里因此不必写死日期。

    min_stars > 0 时把查询里的 star 下界抬高到该值（原有下界更高则保留），
    保证全局下限不会因为某条查询漏写 stars: 而失效。

    Example:
        >>> build_query({"query": "topic:ai stars:>500", "created_window_days": 45},
        ...              datetime(2026, 12, 11, tzinfo=timezone.utc))
        'topic:ai stars:>500 created:>2026-10-27'
        >>> build_query({"query": "topic:ai"}, min_stars=1000)
        'topic:ai stars:>1000'
    """
    base = (now or datetime.now(timezone.utc)).date()
    q = spec.get("query", "").strip()
    if min_stars > 0:
        m = _STARS_LO_RE.search(q)
        bound = int(m.group(1)) if m else -1
        if bound < min_stars:
            clause = f"stars:>{min_stars}"
            q = (q[:m.start()] + clause + q[m.end():]).strip() if m \
                else f"{q} {clause}".strip()
    parts = [q]
    if (w := _days(spec.get("created_window_days"))):
        parts.append(f"created:>{(base - timedelta(days=w)).isoformat()}")
    if (w := _days(spec.get("pushed_window_days"))):
        parts.append(f"pushed:>{(base - timedelta(days=w)).isoformat()}")
    return " ".join(p for p in parts if p)


# ============================================================
# 跨天去重 — 复用 knowledge/articles/index.json
# ============================================================

def load_collected_repos(index_path: Path | str | None = None) -> dict[str, date]:
    """从 index.json 读出已采集过的 GitHub 仓库及其最近一次采集日期

    index.json 只有 id/title/category/relevance_score/path 五个字段，没有 url，
    但 GitHub 条目的 title 就是 `owner/repo`，id 前 10 位就是采集日期，
    所以无需打开任何文章文件就能去重。

    Returns:
        dict[str, date]: {owner/repo: 最近一次采集日期}
    """
    path = Path(index_path) if index_path else INDEX_PATH
    repos: dict[str, date] = {}
    if not path.exists():
        return repos
    try:
        entries = json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        print(f"[GitHubCollector] 读取 index.json 失败: {e}")
        return repos
    if not isinstance(entries, list):
        return repos

    for entry in entries:
        if not isinstance(entry, dict):
            continue
        title = str(entry.get("title", "")).strip()
        if not _REPO_TITLE_RE.match(title):
            continue
        m = _ID_DATE_RE.match(str(entry.get("id", "")))
        if not m:
            continue
        try:
            collected = date.fromisoformat(m.group(1))
        except ValueError:
            continue
        # 同一仓库可能被采过多次，保留最近一次日期（TTL 判断要用）
        if title not in repos or collected > repos[title]:
            repos[title] = collected
    return repos


def is_collected(repos: dict[str, date], full_name: str,
                ttl_days: int, today: date | None = None) -> bool:
    """该仓库是否已在 TTL 窗口内采过

    ttl_days <= 0 表示永久去重：只要采过就返回 True。
    """
    collected = repos.get(full_name)
    if collected is None:
        return False
    if ttl_days <= 0:
        return True
    ref = today or date.today()
    return (ref - collected).days < ttl_days


# ============================================================
# GitHub API 调用
# ============================================================

def _headers(star_media: bool = False) -> dict:
    h = {
        "Accept": "application/vnd.github.v3.star+json" if star_media
                  else "application/vnd.github.v3+json",
        "User-Agent": "your-knowledge/4.0",
    }
    token = _token()
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h


def _retry_wait_seconds(retry_after: str) -> int:
    """按 Retry-After 计算等待秒数，缺失/非法时回退固定退避"""
    try:
        wait = int(retry_after)
    except (TypeError, ValueError):
        wait = _RETRY_BACKOFF
    return max(1, min(wait, _RETRY_AFTER_CAP))


def search_repositories(q: str, sort: str = "stars", per_page: int = 10) -> tuple[list[dict], int]:
    """单次 Search API 调用，返回 (items, error 0/1)

    单查询容错：失败只记日志并返回空列表，不影响其它查询。
    403/429/5xx 会在 _MAX_ATTEMPTS 次内重试（尊重 Retry-After）。
    """
    sort = sort if sort in _VALID_SORTS else "stars"
    url = (f"https://api.github.com/search/repositories?"
           f"q={urllib.parse.quote(q)}&sort={sort}&per_page={per_page}")

    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            req = urllib.request.Request(url, headers=_headers())
            with urllib.request.urlopen(req, timeout=20) as resp:
                data = json.loads(resp.read().decode())
            return data.get("items", []), 0
        except urllib.error.HTTPError as e:
            retry_after = e.headers.get("Retry-After", "") if e.headers else ""
            detail = f"[GitHubCollector] Search 失败 q={q!r}: HTTP {e.code} {e.reason}"
            if retry_after:
                detail += f", Retry-After={retry_after}s"
            # 403 只在带 Retry-After 时才是二级限流；权限不足的 403 立即失败
            retryable = (e.code in _RETRYABLE_HTTP
                          or (e.code == 403 and bool(retry_after)))
            if retryable and attempt < _MAX_ATTEMPTS:
                wait = _retry_wait_seconds(retry_after)
                print(f"{detail}; 第 {attempt} 次尝试，{wait}s 后重试")
                time.sleep(wait)
                continue
            print(detail)
            return [], 1
        except Exception as e:
            if attempt < _MAX_ATTEMPTS:
                print(f"[GitHubCollector] Search 异常 q={q!r}: {type(e).__name__}: {e}; "
                      f"第 {attempt} 次尝试，{_RETRY_BACKOFF}s 后重试")
                time.sleep(_RETRY_BACKOFF)
                continue
            print(f"[GitHubCollector] Search 失败 q={q!r}: {type(e).__name__}: {e}")
            return [], 1
    return [], 1


def stars_gained_since(repo: str, days: int,
                       now: datetime | None = None) -> int | None:
    """用 stargazers API 的 since 游标算出该仓库最近 days 天新增的 star 数

    原理：per_page=1 时，响应 Link 头里 rel="last" 的页码就等于 since 之后的
    star 事件总数，即窗口内新增 star 数。

    该端点要求认证——未认证返回 401 Requires authentication，此时返回 None，
    由调用方决定退化策略（本模块退化为按累计星数排序）。
    """
    if not _has_token():
        _warn_once(
            "no_token",
            f"[GitHubCollector] ⚠️ 未配置 {_PAT_ENV} / GITHUB_TOKEN，"
            "star 增速排序不可用（stargazers 端点要求认证）",
        )
        return None

    since = ((now or datetime.now(timezone.utc)) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    url = (f"https://api.github.com/repos/{repo}/stargazers"
           f"?since={urllib.parse.quote(since)}&per_page=1")
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url, headers=_headers(star_media=True)), timeout=20
        ) as resp:
            link = resp.headers.get("Link", "")
    except urllib.error.HTTPError as e:
        hint = _AUTH_HINT if e.code in (401, 403) else ""
        _warn_once(
            f"http_{e.code}",
            f"[GitHubCollector] ⚠️ stargazers 失败 {repo}: "
            f"HTTP {e.code} {e.reason}{hint}",
        )
        return None
    except Exception as e:
        print(f"[GitHubCollector] stargazers 失败 {repo}: {type(e).__name__}: {e}")
        return None

    for part in link.split(","):
        if 'rel="last"' in part:
            try:
                return int(part.split("page=")[-1].split(">")[0])
            except ValueError:
                return None
    return 0


def rank_by_velocity(items: list[dict], days: int = 7) -> list[dict]:
    """按近 days 天新增 star 数降序重排候选仓库

    测不到增速的仓库（API 失败 / 仓库已删）按 0 处理并沉底，不丢弃，
    保证查询结果不会因为个别失败而变少。
    """
    if not items:
        return items

    scored: list[tuple[int, dict]] = []
    degraded = False
    for it in items:
        delta = stars_gained_since(it.get("full_name", ""), days)
        if delta is None:
            degraded = True
            delta = 0
        scored.append((delta, it))
        time.sleep(_STAR_INTERVAL)

    scored.sort(key=lambda p: p[0], reverse=True)
    if degraded:
        src = _token_source()
        if src == _ACTIONS_TOKEN_ENV:
            reason = (
                "只有 Actions 注入的 GITHUB_TOKEN，它只作用于本仓库，"
                "访问别人的公开仓库会 403；请在仓库 Settings → Secrets and variables → "
                f"Actions 里配置自建 classic PAT（名字 {_PAT_ENV}，勾 public_repo scope）"
            )
        elif not src:
            reason = f"未配置 {_PAT_ENV} / GITHUB_TOKEN"
        else:
            reason = f"{_PAT_ENV} 已配置但 stargazers 请求仍失败"
        print(f"[GitHubCollector] ⚠️ star 增速不可用（{reason}），退化为按累计星数排序")
    else:
        top = [(it.get("full_name"), d) for d, it in scored[:5]]
        print(f"[GitHubCollector] 近 {days} 天 star 增速 top5: "
              + ", ".join(f"{n}(+{d})" for n, d in top))
    return [it for _, it in scored]


# ============================================================
# 组装与主流程
# ============================================================

def _to_source(spec: dict, repo: dict, now: datetime) -> dict:
    """把 Search API 的仓库对象转成统一 source 结构

    注意 source 固定为 "github"，与改造前一致，避免下游按 source 判断的逻辑失效；
    查询名放在 github_query 里做溯源。
    """
    return {
        "source": "github",
        "title": repo.get("full_name", ""),
        "url": repo.get("html_url", ""),
        "description": repo.get("description", "") or "",
        "stars": repo.get("stargazers_count", 0),
        "language": repo.get("language", "") or "",
        "collected_at": now.isoformat(),
        "github_query": spec.get("name", ""),
        "feed_category": spec.get("category", "AI大模型"),
    }


def _error_entry(name: str, detail: str, now: datetime) -> dict:
    """采集失败时的占位条目，title 以 [ERROR] 开头，与原 collector 行为一致"""
    return {
        "source": "github",
        "title": f"[ERROR] GitHub 查询 {name} 失败",
        "url": "",
        "description": detail,
        "stars": 0,
        "language": "",
        "collected_at": now.isoformat(),
        "github_query": name,
        "feed_category": spec.get("category", "AI大模型"),
    }


# 配置缺失时的兜底查询：退化成改造前的固定查询，而不是什么都不采
_LEGACY_QUERY = {"name": "经典热榜(兜底)", "query": "ai agent llm stars:>1000",
                  "pushed_window_days": 7, "sort": "stars",
                  "category": "AI大模型"}


def collect_github_sources(per_source_limit: int = 10) -> tuple[list[dict], int]:
    """采集全部启用的 GitHub 查询，返回 (sources, error_count)

    流程：逐查询抓取（多抓 oversample 余量）→ star 下限 → 跨天去重（复用 index.json）
    → 可选按 star 增速重排 → 截断到该查询的 limit → 合并输出。

    Args:
        per_source_limit: 全局每源上限，查询自身配了 limit 时以查询级为准
    """
    if not github_enabled():
        print("[GitHubCollector] GitHub 采集已禁用 (GITHUB_ENABLED=0)")
        return [], 0

    queries = load_github_queries()
    if not queries:
        print("[GitHubCollector] 没有启用的查询，回退到内置兜底查询")
        queries = [dict(_LEGACY_QUERY)]

    repos = load_collected_repos()
    ttl = dedup_ttl_days()
    slack = oversample_count()
    floor = min_stars()
    now = datetime.now(timezone.utc)

    print(f"[GitHubCollector] 开始采集 {len(queries)} 条查询 "
          f"(全局上限 {per_source_limit}, 已采仓库 {len(repos)} 个, "
          f"去重 TTL {ttl} 天, 多抓余量 {slack}, star 下限 {floor})...")

    sources: list[dict] = []
    error_count = 0
    deduped = 0
    below_floor = 0
    # 多条查询的主题会重叠（topic:llm 和 topic:agents 都命中 AutoGPT），
    # 若不做同批次去重，同一个仓库会被重复送进 analyze 节点白烧一次 LLM 调用，
    # 也白白占掉一个名额，等于多样性打折。
    seen_names: set[str] = set()

    for i, spec in enumerate(queries):
        name = spec.get("name", "?")
        limit = resolve_query_limit(spec, per_source_limit)
        per_page = min(limit + slack, 30)

        q = build_query(spec, min_stars=floor)
        items, err = search_repositories(q, spec.get("sort", "stars"), per_page)
        if err:
            error_count += 1
            sources.append(_error_entry(name, f"Search API 请求失败: {q}", now))
            continue

        # 三级筛选：star 下限 → 跨天去重（index.json）→ 同批次内（多条查询之间）
        fresh = []
        for it in items:
            full_name = it.get("full_name", "")
            if floor and int(it.get("stargazers_count", 0) or 0) <= floor:
                below_floor += 1
                continue
            if is_collected(repos, full_name, ttl, today=now.date()):
                deduped += 1
                continue
            if full_name in seen_names:
                deduped += 1
                continue
            fresh.append(it)
        if not fresh:
            print(f"[GitHubCollector] {name}: 候选全部已采过，跳过")
            continue

        # 可选：按近 N 天新增 star 数重排
        if spec.get("velocity"):
            fresh = rank_by_velocity(fresh, spec.get("velocity_window_days", 7))

        for it in fresh[:limit]:
            seen_names.add(it.get("full_name", ""))
            sources.append(_to_source(spec, it, now))

        # 未认证时 Search 限 10 次/分钟，查询之间留间隔
        if i < len(queries) - 1 and not _has_token():
            time.sleep(_SEARCH_INTERVAL)

    if deduped:
        print(f"[GitHubCollector] 跨天去重跳过 {deduped} 个已采过的仓库")
    if below_floor:
        print(f"[GitHubCollector] star 下限过滤掉 {below_floor} 个仓库（≤ {floor} ⭐）")

    normal = [s for s in sources if not s.get("title", "").startswith("[ERROR]")]
    print(f"[GitHubCollector] 采集完成 — 正常 {len(normal)} 条, 错误 {error_count} 条")
    return sources, error_count


if __name__ == "__main__":
    srcs, errs = collect_github_sources()
    print(f"\n共 {len(srcs)} 条, 失败查询 {errs} 个")
    for s in srcs[:20]:
        print(f"  - [{s.get('github_query', '?')}] {s['title']} "
              f"({s.get('stars', 0)}⭐)")