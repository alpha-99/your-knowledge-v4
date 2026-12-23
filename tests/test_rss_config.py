"""
RSS 采集条数两层配置的本地验证测试（无网络、不调用 LLM）

覆盖:
  - resolve_feed_limit: 源级 limit 优先 / 未配置回退全局 / 非法配置回退
  - load_rss_sources: yaml 中 limit 的解析与非法值容错
  - collect_rss_sources: 逐源按两层配置抓取（monkeypatch fetch_feed，不发真实请求）
  - fetch_feed 重试: 429 限流按 Retry-After 退避重试、达到上限才放弃、404 不重试
  - 跨天去重: index.json 已入库的标题跳过、TTL 过期后重新可采
  - 失败源: fetch 失败生成 [ERROR] 占位条目（含失败原因）
  - oversample: 去重前多抓余量，去重后仍截断到 limit
"""

from datetime import date, timedelta

import urllib.error

import pytest

import workflows.rss_collector as rc


# ============================================================
# fetch_feed 重试 — 429 限流 / 5xx / 超时的恢复行为
# ============================================================

_RSS_XML = b"""<rss><channel>
  <item><title>T1</title><link>https://x.example/1</link><description>d1</description></item>
  <item><title>T2</title><link>https://x.example/2</link><description>d2</description></item>
</channel></rss>"""


class _FakeResp:
    """urlopen 的返回值：支持 with 语法，read() 返回预设的 XML 字节"""

    def __init__(self, payload: bytes = _RSS_XML):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _http_error(code: int, retry_after: str | None = "2") -> urllib.error.HTTPError:
    headers = {"Retry-After": retry_after} if retry_after is not None else {}
    return urllib.error.HTTPError(
        "https://x.example/rss", code, f"HTTP {code}", headers, None
    )


def test_fetch_feed_retries_429_then_succeeds(monkeypatch):
    """429 限流后按 Retry-After 等待并成功取回条目（arXiv 限流的恢复路径）"""
    waits: list[float] = []
    calls = {"n": 0}

    def flaky_urlopen(req, timeout):
        calls["n"] += 1
        if calls["n"] < 3:
            raise _http_error(429)
        return _FakeResp()

    monkeypatch.setattr(rc.urllib.request, "urlopen", flaky_urlopen)
    monkeypatch.setattr(rc.time, "sleep", lambda s: waits.append(s))

    items, err, detail = rc.fetch_feed({"name": "A", "url": "https://x.example/rss"}, 10)

    assert err == 0
    assert detail == ""
    assert [it["title"] for it in items] == ["T1", "T2"]
    assert calls["n"] == 3
    assert waits == [2.0, 2.0]  # 尊重 Retry-After=2


def test_fetch_feed_gives_up_after_max_attempts(monkeypatch):
    """限流持续不退：重试到上限即失败，不无限等待"""
    waits: list[float] = []
    monkeypatch.setattr(
        rc.urllib.request, "urlopen",
        lambda req, timeout: (_ for _ in ()).throw(_http_error(429)),
    )
    monkeypatch.setattr(rc.time, "sleep", lambda s: waits.append(s))

    items, err, detail = rc.fetch_feed({"name": "A", "url": "https://x.example/rss"}, 10)

    assert (items, err) == ([], 1)
    assert "429" in detail  # 失败原因随 [ERROR] 占位条目进 state
    assert len(waits) == rc._MAX_ATTEMPTS - 1  # 最后一次失败不再 sleep


def test_fetch_feed_caps_retry_after(monkeypatch):
    """Retry-After 远超上限时截断到 _RETRY_AFTER_CAP，避免拖爆每日任务超时"""
    waits: list[float] = []
    monkeypatch.setattr(
        rc.urllib.request, "urlopen",
        lambda req, timeout: (_ for _ in ()).throw(_http_error(429, "3600")),
    )
    monkeypatch.setattr(rc.time, "sleep", lambda s: waits.append(s))

    rc.fetch_feed({"name": "A", "url": "https://x.example/rss"}, 10)
    assert all(w <= rc._RETRY_AFTER_CAP for w in waits)


def test_fetch_feed_does_not_retry_404(monkeypatch):
    """非限流错误（如 404）立即失败，不做无谓重试"""
    waits: list[float] = []
    calls = {"n": 0}

    def not_found(req, timeout):
        calls["n"] += 1
        raise _http_error(404)

    monkeypatch.setattr(rc.urllib.request, "urlopen", not_found)
    monkeypatch.setattr(rc.time, "sleep", lambda s: waits.append(s))

    items, err, detail = rc.fetch_feed({"name": "A", "url": "https://x.example/rss"}, 10)
    assert (items, err) == ([], 1)
    assert "404" in detail
    assert calls["n"] == 1
    assert waits == []


# ============================================================
# resolve_feed_limit — 两层配置的解析规则
# ============================================================

def test_source_limit_takes_precedence_over_global():
    assert rc.resolve_feed_limit({"limit": 3}, 10) == 3
    # 源级 limit 比全局小，同样生效
    assert rc.resolve_feed_limit({"limit": 1}, 10) == 1


def test_falls_back_to_global_when_unset():
    assert rc.resolve_feed_limit({}, 10) == 10
    assert rc.resolve_feed_limit({"limit": None}, 10) == 10


@pytest.mark.parametrize("bad", [0, -3, "5", 2.5, True, []])
def test_invalid_source_limit_falls_back_to_global(bad):
    assert rc.resolve_feed_limit({"limit": bad}, 10) == 10


# ============================================================
# load_rss_sources — yaml 解析
# ============================================================

_YAML = """
sources:
  - name: "A"
    url: "https://a.example/rss"
    category: "综合技术"
    enabled: true
    limit: 3
  - name: "B"
    url: "https://b.example/rss"
    category: "AI研究"
    enabled: true
  - name: "C"
    url: "https://c.example/rss"
    category: "公司博客"
    enabled: true
    limit: 0
  - name: "D-禁用"
    url: "https://d.example/rss"
    category: "框架"
    enabled: false
"""


@pytest.fixture()
def config_file(tmp_path):
    path = tmp_path / "rss_sources.yaml"
    path.write_text(_YAML, encoding="utf-8")
    return path


def test_load_reads_source_level_limit(config_file):
    feeds = rc.load_rss_sources(config_file)
    by_name = {f["name"]: f for f in feeds}
    assert by_name["A"]["limit"] == 3
    # 未配置 limit 的源不携带该字段，交给 resolve_feed_limit 回退全局
    assert "limit" not in by_name["B"]
    # 禁用源不参与采集
    assert "D-禁用" not in by_name


def test_load_drops_invalid_limit(config_file):
    feeds = rc.load_rss_sources(config_file)
    by_name = {f["name"]: f for f in feeds}
    # limit: 0 非法 → 丢弃该字段，回退全局配置
    assert "limit" not in by_name["C"]


# ============================================================
# collect_rss_sources — 逐源生效
# ============================================================

def test_collect_applies_two_layer_limits(monkeypatch):
    monkeypatch.setenv("RSS_ENABLED", "1")
    seen: list[tuple[str, int]] = []
    fake = [
        {"title": f"A-{i}", "url": f"https://a.example/{i}", "description": ""}
        for i in range(20)
    ]

    def fake_fetch(feed, per_feed_limit):
        seen.append((feed["name"], per_feed_limit))
        return fake[:per_feed_limit], 0, ""

    monkeypatch.setattr(rc, "fetch_feed", fake_fetch)
    monkeypatch.setattr(rc, "load_collected_titles", lambda: {})
    # 本用例只验证两层 limit，把 oversample 关掉让 fetch 收到的就是最终 limit
    monkeypatch.setattr(rc, "rss_oversample_count", lambda: 0)
    monkeypatch.setattr(
        rc, "load_rss_sources",
        lambda: [
            {"name": "A", "url": "https://a.example/rss", "category": "综合技术", "limit": 3},
            {"name": "B", "url": "https://b.example/rss", "category": "AI研究"},
        ],
    )

    sources, errs = rc.collect_rss_sources(per_source_limit=10)

    assert errs == 0
    # 源级 limit=3 生效；未配置 limit 的源回退全局 10
    assert seen == [("A", 3), ("B", 10)]
    assert len(sources) == 13
    assert sum(1 for s in sources if s["source"] == "A") == 3
    assert sum(1 for s in sources if s["source"] == "B") == 10


# ============================================================
# collect_rss_sources — 跨天去重 / 失败源标记 / oversample
# ============================================================

def test_failed_feed_appends_error_marker(monkeypatch):
    """fetch 失败的源生成 [ERROR] 占位条目，失败原因随条目进 state"""
    monkeypatch.setenv("RSS_ENABLED", "1")
    monkeypatch.setattr(rc, "load_collected_titles", lambda: {})
    monkeypatch.setattr(
        rc, "fetch_feed",
        lambda feed, per_feed_limit: ([], 1, "HTTP 502 Bad Gateway"),
    )
    monkeypatch.setattr(
        rc, "load_rss_sources",
        lambda: [{"name": "HN", "url": "https://x.example/rss", "category": "综合技术"}],
    )

    sources, errs = rc.collect_rss_sources(per_source_limit=5)

    assert errs == 1
    assert len(sources) == 1
    marker = sources[0]
    assert marker["title"].startswith("[ERROR]")
    assert "HN" in marker["title"]
    assert "502" in marker["description"]
    assert marker["feed_category"] == "综合技术"


def test_cross_day_dedup_skips_collected_titles(monkeypatch):
    """index.json 已入库的标题跳过（跨天去重），TTL 过期的重新可采"""
    monkeypatch.setenv("RSS_ENABLED", "1")
    today = date(2026, 12, 23)
    monkeypatch.setattr(
        rc, "load_collected_titles",
        lambda: {
            "fresh article": today - timedelta(days=1),   # TTL 内 → 跳过
            "stale article": today - timedelta(days=120), # 超出 TTL → 保留
        },
    )
    monkeypatch.setenv("RSS_DEDUP_TTL_DAYS", "90")
    monkeypatch.setattr(
        rc, "fetch_feed",
        lambda feed, per_feed_limit: ([
            {"title": "Fresh Article", "url": "https://x.example/f", "description": ""},
            {"title": "STALE  article", "url": "https://x.example/s", "description": ""},
            {"title": "Brand new", "url": "https://x.example/n", "description": ""},
        ], 0, ""),
    )
    monkeypatch.setattr(rc, "rss_oversample_count", lambda: 0)
    monkeypatch.setattr(
        rc, "load_rss_sources",
        lambda: [{"name": "A", "url": "https://a.example/rss", "category": "综合技术", "limit": 10}],
    )

    sources, errs = rc.collect_rss_sources(per_source_limit=10)

    assert errs == 0
    titles = {s["title"] for s in sources}
    # 去重键不区分大小写与空白差异：Fresh Article 命中 TTL 内记录被跳过，
    # STALE  article（双空格原样保留）超出 90 天 TTL 重新可采
    assert titles == {"STALE  article", "Brand new"}


def test_dedup_is_permanent_by_default(monkeypatch):
    """RSS_DEDUP_TTL_DAYS 默认 0 = 永久去重：同文章隔天不再入库"""
    monkeypatch.setenv("RSS_ENABLED", "1")
    monkeypatch.delenv("RSS_DEDUP_TTL_DAYS", raising=False)
    monkeypatch.setattr(
        rc, "load_collected_titles",
        lambda: {"old article": date(2026, 1, 1)},
    )
    monkeypatch.setattr(
        rc, "fetch_feed",
        lambda feed, per_feed_limit: (
            [{"title": "Old Article", "url": "https://x.example/o", "description": ""}], 0, ""
        ),
    )
    monkeypatch.setattr(rc, "rss_oversample_count", lambda: 0)
    monkeypatch.setattr(
        rc, "load_rss_sources",
        lambda: [{"name": "A", "url": "https://a.example/rss", "category": "综合技术", "limit": 3}],
    )

    sources, errs = rc.collect_rss_sources(per_source_limit=3)

    assert errs == 0
    assert sources == []


def test_oversample_keeps_limit_filled_after_dedup(monkeypatch):
    """去重前多抓余量：fetch 收到 limit+slack，去重后仍截断到 limit 条"""
    monkeypatch.setenv("RSS_ENABLED", "1")
    monkeypatch.setattr(rc, "load_collected_titles", lambda: {})
    seen: list[int] = []

    def fake_fetch(feed, per_feed_limit):
        seen.append(per_feed_limit)
        return [
            {"title": f"N-{i}", "url": f"https://x.example/{i}", "description": ""}
            for i in range(per_feed_limit)
        ], 0, ""

    monkeypatch.setattr(rc, "fetch_feed", fake_fetch)
    monkeypatch.setattr(rc, "rss_oversample_count", lambda: 6)
    monkeypatch.setattr(
        rc, "load_rss_sources",
        lambda: [{"name": "A", "url": "https://a.example/rss", "category": "综合技术", "limit": 3}],
    )

    sources, errs = rc.collect_rss_sources(per_source_limit=10)

    assert errs == 0
    assert seen == [9]  # limit 3 + 余量 6
    assert [s["title"] for s in sources] == ["N-0", "N-1", "N-2"]