"""
GitHub 多查询采集模块测试（全部离线，不触发网络请求）

覆盖:
  - build_query 的时间窗口展开
  - build_query 的 star 下限注入（只抬高、不压低）
  - min_stars 的 yaml/环境变量取值
  - resolve_query_limit 的两层配置
  - load_github_queries 的配置解析与容错
  - load_collected_repos / is_collected 的跨天去重（含 TTL）
  - rank_by_velocity 的增速排序与退化行为
"""

import io
import json
import urllib.error
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from workflows.github_collector import (
    _MAX_ATTEMPTS,
    _to_source,
    build_query,
    dedup_ttl_days,
    is_collected,
    load_collected_repos,
    load_github_queries,
    min_stars,
    oversample_count,
    rank_by_velocity,
    resolve_query_limit,
)


@pytest.fixture(autouse=True)
def _no_star_sleep(monkeypatch):
    """增速重排会逐个 sleep 做礼貌退避，测试里关掉"""
    import workflows.github_collector as gc
    monkeypatch.setattr(gc, "_STAR_INTERVAL", 0)


@pytest.fixture(autouse=True)
def _reset_min_stars(monkeypatch):
    """load_github_queries 会改写模块级的 star 下限，测试之间互不污染"""
    import workflows.github_collector as gc
    monkeypatch.delenv("GITHUB_MIN_STARS", raising=False)
    monkeypatch.setattr(gc, "_config_min_stars", gc._DEFAULT_MIN_STARS)


@pytest.fixture(autouse=True)
def _reset_warn_once(monkeypatch):
    """_warn_once 的去重集合是模块级状态，测试之间必须清空"""
    import workflows.github_collector as gc
    monkeypatch.setattr(gc, "_warned", set())


# ============================================================
# build_query
# ============================================================

class TestBuildQuery:
    def test_only_base_query(self):
        assert build_query({"query": "topic:llm stars:>500"}) == "topic:llm stars:>500"

    def test_created_window(self):
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        q = build_query({"query": "topic:ai stars:>500", "created_window_days": 45}, now)
        assert q == "topic:ai stars:>500 created:>2026-10-27"

    def test_pushed_window(self):
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        q = build_query({"query": "ai agent llm stars:>100", "pushed_window_days": 7}, now)
        assert q == "ai agent llm stars:>100 pushed:>2026-12-04"

    def test_both_windows_created_first(self):
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        q = build_query(
            {"query": "topic:ai", "created_window_days": 10, "pushed_window_days": 3}, now
        )
        assert q == "topic:ai created:>2026-12-01 pushed:>2026-12-08"

    def test_invalid_windows_are_ignored(self):
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        q = build_query({"query": "topic:ai", "created_window_days": 0}, now)
        assert "created:" not in q

    def test_empty_query(self):
        assert build_query({}, datetime(2026, 12, 11, tzinfo=timezone.utc)) == ""


class TestBuildQueryMinStars:
    """全局 star 下限只抬高查询的下界，从不压低查询自己写的更高下界"""

    def test_appends_clause_when_absent(self):
        assert build_query({"query": "topic:ai"}, min_stars=1000) == "topic:ai stars:>1000"

    def test_raises_a_low_bound(self):
        assert build_query({"query": "topic:llm stars:>500"}, min_stars=1000) \
            == "topic:llm stars:>1000"

    def test_keeps_a_higher_bound(self):
        assert build_query({"query": "topic:rag stars:>2000"}, min_stars=1000) \
            == "topic:rag stars:>2000"

    def test_equal_bound_is_a_noop(self):
        assert build_query({"query": "topic:rag stars:>1000"}, min_stars=1000) \
            == "topic:rag stars:>1000"

    def test_supports_gte_syntax(self):
        assert build_query({"query": "topic:ai stars:>=500"}, min_stars=1000) \
            == "topic:ai stars:>1000"

    def test_preserves_upper_bound_and_windows(self):
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        q = build_query(
            {"query": "topic:ai stars:>500 stars:<8000", "created_window_days": 45},
            now, min_stars=1000,
        )
        assert q == "topic:ai stars:>1000 stars:<8000 created:>2026-10-27"

    def test_zero_floor_disables_injection(self):
        assert build_query({"query": "topic:ai stars:>100"}, min_stars=0) \
            == "topic:ai stars:>100"


# ============================================================
# 两层配置
# ============================================================

class TestResolveQueryLimit:
    def test_source_level_wins(self):
        assert resolve_query_limit({"limit": 3}, 10) == 3

    def test_fallback_to_global(self):
        assert resolve_query_limit({}, 10) == 10

    @pytest.mark.parametrize("bad", [0, -2, True, "5", None, 2.5])
    def test_invalid_limit_falls_back(self, bad):
        assert resolve_query_limit({"limit": bad}, 7) == 7


# ============================================================
# 配置解析
# ============================================================

def _write_config(tmp_path: Path, content: str) -> Path:
    p = tmp_path / "github_sources.yaml"
    p.write_text(content, encoding="utf-8")
    return p


class TestLoadGithubQueries:
    def test_only_enabled_and_query_present(self, tmp_path):
        p = _write_config(tmp_path, """
sources:
  - name: A
    query: "topic:llm"
    enabled: true
    limit: 3
  - name: B
    query: "topic:rag"
    enabled: false
  - name: C
    enabled: true
  - name: D
    query: "   "
    enabled: true
""")
        queries = load_github_queries(p)
        assert [q["name"] for q in queries] == ["A"]
        assert queries[0]["limit"] == 3

    def test_windows_and_velocity(self, tmp_path):
        p = _write_config(tmp_path, """
sources:
  - name: V
    query: "topic:ai stars:>500"
    enabled: true
    created_window_days: 45
    pushed_window_days: 7
    velocity: true
    velocity_window_days: 14
""")
        q = load_github_queries(p)[0]
        assert q["created_window_days"] == 45
        assert q["pushed_window_days"] == 7
        assert q["velocity"] is True
        assert q["velocity_window_days"] == 14

    def test_velocity_defaults_to_7_days(self, tmp_path):
        p = _write_config(tmp_path, """
sources:
  - name: V
    query: "topic:ai"
    enabled: true
    velocity: true
""")
        assert load_github_queries(p)[0]["velocity_window_days"] == 7

    def test_invalid_limit_warns_and_drops(self, tmp_path, capsys):
        p = _write_config(tmp_path, """
sources:
  - name: Bad
    query: "topic:ai"
    enabled: true
    limit: -3
""")
        queries = load_github_queries(p)
        assert "limit" not in queries[0]
        assert "非法" in capsys.readouterr().out

    def test_missing_config_returns_empty(self, tmp_path):
        assert load_github_queries(tmp_path / "nope.yaml") == []

    def test_empty_velocity_window_falls_back(self, tmp_path):
        p = _write_config(tmp_path, """
sources:
  - name: V
    query: "topic:ai"
    enabled: true
    velocity: true
    velocity_window_days: 0
""")
        assert load_github_queries(p)[0]["velocity_window_days"] == 7


# ============================================================
# 跨天去重（复用 index.json）
# ============================================================

def _write_index(tmp_path: Path, entries: list[dict]) -> Path:
    p = tmp_path / "index.json"
    p.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    return p


class TestLoadCollectedRepos:
    def test_extracts_repo_titles_with_dates(self, tmp_path):
        p = _write_index(tmp_path, [
            {"id": "2026-12-01-000", "title": "langchain-ai/langchain"},
            {"id": "2026-12-07-002", "title": "firecrawl/firecrawl"},
            # 非仓库形态的标题（RSS 文章名）不参与去重
            {"id": "2026-12-07-003", "title": "Some Blog Post About Agents"},
            # id 缺日期前缀 → 跳过
            {"id": "no-date", "title": "openai/whisper"},
        ])
        repos = load_collected_repos(p)
        assert repos == {
            "langchain-ai/langchain": date(2026, 12, 1),
            "firecrawl/firecrawl": date(2026, 12, 7),
        }

    def test_keeps_most_recent_date_for_duplicates(self, tmp_path):
        p = _write_index(tmp_path, [
            {"id": "2026-11-04-000", "title": "NousResearch/hermes-agent"},
            {"id": "2026-12-07-000", "title": "NousResearch/hermes-agent"},
        ])
        assert load_collected_repos(p)["NousResearch/hermes-agent"] == date(2026, 12, 7)

    def test_missing_index_gives_empty(self, tmp_path):
        assert load_collected_repos(tmp_path / "missing.json") == {}

    def test_malformed_index_gives_empty(self, tmp_path):
        p = tmp_path / "index.json"
        p.write_text("{not json", encoding="utf-8")
        assert load_collected_repos(p) == {}


class TestIsCollected:
    REPOS = {
        "a/b": date(2026, 12, 1),
        "c/d": date(2026, 9, 1),
    }

    def test_unknown_repo_is_fresh(self):
        assert is_collected(self.REPOS, "x/y", 0) is False

    def test_permanent_dedup(self):
        assert is_collected(self.REPOS, "a/b", 0, today=date(2026, 12, 11)) is True

    def test_ttl_within_window(self):
        assert is_collected(self.REPOS, "a/b", 30, today=date(2026, 12, 11)) is True

    def test_ttl_expired(self):
        # 12-01 距今 10 天，TTL 7 天 → 过期，重新变得可采
        assert is_collected(self.REPOS, "a/b", 7, today=date(2026, 12, 11)) is False

    def test_ttl_releases_old_repo(self):
        assert is_collected(self.REPOS, "c/d", 30, today=date(2026, 12, 11)) is False

    def test_zero_ttl_never_expires(self):
        assert is_collected(self.REPOS, "c/d", 0, today=date(2027, 1, 1)) is True


class TestEnvCoercion:
    def test_dedup_ttl_default_permanent(self, monkeypatch):
        monkeypatch.delenv("GITHUB_DEDUP_TTL_DAYS", raising=False)
        assert dedup_ttl_days() == 0

    def test_dedup_ttl_illegal_falls_back(self, monkeypatch):
        monkeypatch.setenv("GITHUB_DEDUP_TTL_DAYS", "soon")
        assert dedup_ttl_days() == 0

    def test_dedup_ttl_negative_clamped(self, monkeypatch):
        monkeypatch.setenv("GITHUB_DEDUP_TTL_DAYS", "-5")
        assert dedup_ttl_days() == 0

    def test_oversample_default(self, monkeypatch):
        monkeypatch.delenv("GITHUB_OVERSAMPLE", raising=False)
        assert oversample_count() == 6

    def test_oversample_illegal_falls_back(self, monkeypatch):
        monkeypatch.setenv("GITHUB_OVERSAMPLE", "many")
        assert oversample_count() == 6


class TestMinStars:
    """star 下限：yaml 顶层 min_stars 打底，GITHUB_MIN_STARS 覆盖它"""

    def test_default_is_one_thousand(self):
        assert min_stars() == 1000

    def test_env_overrides_config(self, monkeypatch):
        monkeypatch.setenv("GITHUB_MIN_STARS", "5000")
        assert min_stars() == 5000

    def test_env_negative_clamps_to_zero(self, monkeypatch):
        monkeypatch.setenv("GITHUB_MIN_STARS", "-5")
        assert min_stars() == 0

    def test_env_illegal_falls_back_to_config(self, monkeypatch, capsys):
        import workflows.github_collector as gc
        monkeypatch.setattr(gc, "_config_min_stars", 1234)
        monkeypatch.setenv("GITHUB_MIN_STARS", "many")
        assert min_stars() == 1234
        assert "非法" in capsys.readouterr().out

    def test_yaml_min_stars_is_read(self, tmp_path):
        p = _write_config(tmp_path, """
min_stars: 5000
sources:
  - name: A
    query: "topic:ai"
    enabled: true
""")
        load_github_queries(p)
        assert min_stars() == 5000

    def test_invalid_yaml_min_stars_uses_default(self, tmp_path):
        p = _write_config(tmp_path, """
min_stars: -5
sources:
  - name: A
    query: "topic:ai"
    enabled: true
""")
        load_github_queries(p)
        assert min_stars() == 1000


# ============================================================
# star 增速排序
# ============================================================

def _repo(name: str, stars: int) -> dict:
    return {"full_name": name, "html_url": f"https://github.com/{name}",
            "stargazers_count": stars, "description": "", "language": "Python"}


class TestRankByVelocity:
    def test_orders_by_new_stars_not_total(self, monkeypatch):
        import workflows.github_collector as gc
        # stagger 近 7 天新增最多，但累计星数最少 —— 应排到第一
        deltas = {
            "open-webui/open-webui": 120,
            "Klaili09/stagger": 4800,
            "langchain-ai/langchain": 60,
        }
        monkeypatch.setattr(gc, "stars_gained_since", lambda repo, days: deltas[repo])
        items = [_repo("open-webui/open-webui", 160000),
                 _repo("Klaili09/stagger", 3000),
                 _repo("langchain-ai/langchain", 100000)]
        ranked = rank_by_velocity(items, days=7)
        assert [r["full_name"] for r in ranked] == [
            "Klaili09/stagger", "open-webui/open-webui", "langchain-ai/langchain"]

    def test_unknown_velocity_sinks_to_bottom_without_dropping(self, monkeypatch):
        import workflows.github_collector as gc
        calls = []

        def fake(repo, days):
            calls.append(repo)
            return 50 if repo == "a/b" else None

        monkeypatch.setattr(gc, "stars_gained_since", fake)
        ranked = rank_by_velocity([_repo("a/b", 1), _repo("c/d", 2)], days=7)
        # None（测不到）按 0 处理并沉底，但不会被丢弃
        assert [r["full_name"] for r in ranked] == ["a/b", "c/d"]
        assert calls == ["a/b", "c/d"]

    def test_no_token_degrades_to_original_order(self, monkeypatch):
        import workflows.github_collector as gc
        # 未认证时 stars_gained_since 直接返回 None，顺序不变
        monkeypatch.setattr(gc, "stars_gained_since", lambda repo, days: None)
        items = [_repo("a/b", 10), _repo("c/d", 20)]
        assert [r["full_name"] for r in rank_by_velocity(items, 7)] == ["a/b", "c/d"]

    def test_empty_input(self):
        assert rank_by_velocity([], 7) == []


class TestCrossQueryDedup:
    """两条查询主题重叠时，同一个仓库只应出现一次（同批次内去重）"""

    def test_overlapping_queries_yield_no_duplicates(self, tmp_path, monkeypatch):
        import workflows.github_collector as gc

        cfg = tmp_path / "github_sources.yaml"
        cfg.write_text("""
sources:
  - name: A
    query: "topic:llm"
    enabled: true
    limit: 2
  - name: B
    query: "topic:agents"
    enabled: true
    limit: 2
""", encoding="utf-8")
        monkeypatch.setattr(gc, "DEFAULT_CONFIG_PATH", cfg)
        monkeypatch.setattr(gc, "INDEX_PATH", tmp_path / "index.json")

        # 两条查询返回完全相同的候选 —— 若不跨查询去重就会重复采集
        # 星数都在 star 下限（1000）之上，否则会被下限过滤掉
        shared = [_repo("overlap/a", 3000), _repo("overlap/b", 2000), _repo("overlap/c", 1500)]
        monkeypatch.setattr(gc, "search_repositories", lambda q, sort, per_page: (shared, 0))
        monkeypatch.setattr(gc, "oversample_count", lambda: 0)

        sources, err = gc.collect_github_sources(per_source_limit=10)
        assert err == 0
        assert [s["title"] for s in sources] == ["overlap/a", "overlap/b", "overlap/c"]

    def test_repo_collected_today_is_skipped(self, tmp_path, monkeypatch):
        """index.json 里已有该仓库时，同一天不应重复采（跨天去重）"""
        import workflows.github_collector as gc

        cfg = tmp_path / "github_sources.yaml"
        cfg.write_text("""
sources:
  - name: A
    query: "topic:llm"
    enabled: true
    limit: 3
""", encoding="utf-8")
        idx = tmp_path / "index.json"
        idx.write_text(json.dumps([
            {"id": "2026-12-10-000", "title": "overlap/a"},
        ]), encoding="utf-8")
        monkeypatch.setattr(gc, "DEFAULT_CONFIG_PATH", cfg)
        monkeypatch.setattr(gc, "INDEX_PATH", idx)
        monkeypatch.setattr(
            gc, "search_repositories",
            lambda q, sort, per_page: ([_repo("overlap/a", 5000), _repo("overlap/b", 3000)], 0),
        )
        monkeypatch.setattr(gc, "oversample_count", lambda: 0)

        sources, _ = gc.collect_github_sources(per_source_limit=10)
        assert [s["title"] for s in sources] == ["overlap/b"]

    def test_repos_below_star_floor_are_dropped(self, tmp_path, monkeypatch):
        """查询里漏写 stars: 时，抓回结果的 star 下限校验仍要生效"""
        import workflows.github_collector as gc

        cfg = tmp_path / "github_sources.yaml"
        cfg.write_text("""
sources:
  - name: A
    query: "topic:llm"
    enabled: true
    limit: 3
""", encoding="utf-8")
        monkeypatch.setattr(gc, "DEFAULT_CONFIG_PATH", cfg)
        monkeypatch.setattr(gc, "INDEX_PATH", tmp_path / "index.json")
        monkeypatch.setattr(
            gc, "search_repositories",
            lambda q, sort, per_page: ([
                _repo("big/a", 5000), _repo("tiny/b", 999), _repo("tiny/c", 100),
            ], 0),
        )
        monkeypatch.setattr(gc, "oversample_count", lambda: 0)

        sources, err = gc.collect_github_sources(per_source_limit=10)
        assert err == 0
        assert [s["title"] for s in sources] == ["big/a"]


class TestTokenPrecedence:
    """Actions 注入的 GITHUB_TOKEN 只作用于当前仓库，
    所以必须支持一个能访问任意公开仓库的自建 PAT。"""

    def test_prefers_pat(self, monkeypatch):
        import workflows.github_collector as gc
        monkeypatch.setenv("GH_PAT", "pat")
        monkeypatch.setenv("GITHUB_TOKEN", "actions")
        assert gc._token() == "pat"

    def test_falls_back_to_actions_token(self, monkeypatch):
        import workflows.github_collector as gc
        monkeypatch.setenv("GH_PAT", "")
        monkeypatch.setenv("GITHUB_TOKEN", "actions")
        assert gc._token() == "actions"

    def test_no_token_at_all(self, monkeypatch):
        import workflows.github_collector as gc
        monkeypatch.delenv("GH_PAT", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        assert gc._token() == ""
        assert gc._has_token() is False

    def test_source_reports_pat_first(self, monkeypatch):
        import workflows.github_collector as gc
        monkeypatch.setenv("GH_PAT", "pat")
        monkeypatch.setenv("GITHUB_TOKEN", "actions")
        assert gc._token_source() == "GH_PAT"

    def test_source_reports_actions_token_without_pat(self, monkeypatch):
        import workflows.github_collector as gc
        monkeypatch.setenv("GH_PAT", "")
        monkeypatch.setenv("GITHUB_TOKEN", "actions")
        assert gc._token_source() == "GITHUB_TOKEN"

    def test_source_empty_when_no_token(self, monkeypatch):
        import workflows.github_collector as gc
        monkeypatch.delenv("GH_PAT", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        assert gc._token_source() == ""

    def test_whitespace_is_not_a_source(self, monkeypatch):
        """CI 把 GITHUB_TOKEN 覆盖成空串时，不应被当成已认证"""
        import workflows.github_collector as gc
        monkeypatch.setenv("GH_PAT", "   ")
        monkeypatch.setenv("GITHUB_TOKEN", "")
        assert gc._token_source() == ""
        assert gc._has_token() is False

    def test_legacy_github_pat_alias_still_works(self, monkeypatch):
        """本地 .env 里旧的 GITHUB_PAT 仍被识别"""
        import workflows.github_collector as gc
        monkeypatch.delenv("GH_PAT", raising=False)
        monkeypatch.setenv("GITHUB_PAT", "legacy")
        assert gc._token() == "legacy"
        assert gc._token_source() == "GITHUB_PAT"

    def test_gh_pat_wins_over_legacy_alias(self, monkeypatch):
        import workflows.github_collector as gc
        monkeypatch.setenv("GH_PAT", "new")
        monkeypatch.setenv("GITHUB_PAT", "legacy")
        assert gc._token() == "new"

    def test_primary_pat_env_does_not_use_reserved_prefix(self):
        """回归守卫：Actions 保留 GITHUB_ 前缀，仓库级 secret 名不能用它。

        曾经把 secret 命名成 GITHUB_PAT，GitHub 直接报
        "Secret names must not start with GITHUB_"，那行配置永远是空串，
        velocity 全程空转。这里约束的是"Actions 里该建的那个名字"。
        """
        import workflows.github_collector as gc
        assert not gc._PAT_ENV.startswith("GITHUB_")


class TestWarnOnce:
    """认证不足时的提示：可操作、且不刷屏"""

    def test_same_key_prints_only_once(self, capsys):
        import workflows.github_collector as gc
        gc._warn_once("k", "msg")
        gc._warn_once("k", "msg")
        assert capsys.readouterr().out.count("msg") == 1

    def test_distinct_keys_both_print(self, capsys):
        import workflows.github_collector as gc
        gc._warn_once("a", "A")
        gc._warn_once("b", "B")
        out = capsys.readouterr().out
        assert "A" in out and "B" in out

    def test_missing_token_warns_once_across_repos(self, monkeypatch, capsys):
        """未认证时每个仓库都会失败一次，日志里只能出现一条提示"""
        import workflows.github_collector as gc
        monkeypatch.delenv("GH_PAT", raising=False)
        monkeypatch.delenv("GITHUB_TOKEN", raising=False)
        for repo in ("a/b", "c/d", "e/f"):
            assert gc.stars_gained_since(repo, 7) is None
        out = capsys.readouterr().out
        assert out.count("未配置 GH_PAT") == 1

    def test_velocity_degrade_tells_operator_to_set_pat(self, monkeypatch, capsys):
        """只有 Actions token 时，退化日志要直接指出该配 GH_PAT"""
        import workflows.github_collector as gc
        monkeypatch.delenv("GH_PAT", raising=False)
        monkeypatch.setenv("GITHUB_TOKEN", "actions")
        monkeypatch.setattr(gc, "stars_gained_since",
                           lambda repo, days, now=None: None)
        ranked = gc.rank_by_velocity([_repo("a/b", 1), _repo("c/d", 2)], 7)
        assert [r["full_name"] for r in ranked] == ["a/b", "c/d"]
        assert "GH_PAT" in capsys.readouterr().out


class TestToSource:
    def test_shape_and_stable_source_field(self):
        spec = {"name": "新晋爆款", "category": "AI大模型"}
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        s = _to_source(spec, _repo("Klaili09/stagger", 3000), now)
        # source 固定为 "github"，避免下游按 source 判断的逻辑失效
        assert s["source"] == "github"
        assert s["title"] == "Klaili09/stagger"
        assert s["github_query"] == "新晋爆款"
        assert s["stars"] == 3000
        assert s["collected_at"].startswith("2026-12-11T00:00:00")

    def test_missing_description_and_language_defaulted(self):
        now = datetime(2026, 12, 11, tzinfo=timezone.utc)
        s = _to_source({"name": "q"}, {"full_name": "a/b"}, now)
        assert s["description"] == ""
        assert s["language"] == ""
        assert s["stars"] == 0


# ============================================================
# 重试策略：权限不足的 403 不该重试
# ============================================================

class TestRetryPolicy:
    """实测教训：fine-grained PAT 访问范围外的仓库会 403，
    把它当限流重试三次纯属白烧配额（X-RateLimit-Remaining 仍满额）。"""

    @staticmethod
    def _always_fail(code: int, body: bytes,
                     retry_after: str | None = None) -> tuple:
        """构造一个总是抛 HTTPError 的 urlopen 替身，并记录调用次数"""
        calls: list[str] = []

        def fake_open(req, timeout):
            calls.append(req.full_url)
            headers = {} if retry_after is None else {"Retry-After": retry_after}
            raise urllib.error.HTTPError(
                req.full_url, code, "reason", headers, io.BytesIO(body)
            )

        return fake_open, calls

    def test_permission_403_is_not_retried(self, monkeypatch):
        import workflows.github_collector as gc
        fake_open, calls = self._always_fail(
            403, b'{"message":"Resource not accessible by personal access token"}')
        monkeypatch.setattr(gc.urllib.request, "urlopen", fake_open)

        items, err = gc.search_repositories("topic:ai")
        assert err == 1
        assert items == []
        assert len(calls) == 1   # 权限问题不该重试

    def test_403_with_retry_after_is_secondary_limit(self, monkeypatch):
        """带 Retry-After 的 403 是二级限流信号，这时才值得重试"""
        import workflows.github_collector as gc
        fake_open, calls = self._always_fail(
            403, b'{"message":"secondary rate limit"}', retry_after="1")
        monkeypatch.setattr(gc.urllib.request, "urlopen", fake_open)
        monkeypatch.setattr(gc.time, "sleep", lambda _s: None)

        gc.search_repositories("topic:ai")
        assert len(calls) == _MAX_ATTEMPTS

    def test_429_is_retried(self, monkeypatch):
        import workflows.github_collector as gc
        fake_open, calls = self._always_fail(429, b'{}', retry_after="1")
        monkeypatch.setattr(gc.urllib.request, "urlopen", fake_open)
        monkeypatch.setattr(gc.time, "sleep", lambda _s: None)

        gc.search_repositories("topic:ai")
        assert len(calls) == _MAX_ATTEMPTS

    def test_5xx_is_retried_then_fails(self, monkeypatch):
        import workflows.github_collector as gc
        fake_open, calls = self._always_fail(503, b'{}')
        monkeypatch.setattr(gc.urllib.request, "urlopen", fake_open)
        monkeypatch.setattr(gc.time, "sleep", lambda _s: None)

        items, err = gc.search_repositories("topic:ai")
        assert (items, err) == ([], 1)
        assert len(calls) == _MAX_ATTEMPTS