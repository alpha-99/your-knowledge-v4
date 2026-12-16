# AGENTS.md — AI 知识库 V3 (Multi-Agent)

> 本文件是项目的"大脑"——OpenCode 启动时自动加载，指导所有 Agent 的行为。
>
> **V3 在 V2 基础上新增**: LangGraph 工作流、设计模式（Router/Supervisor）、生产加固（成本守卫/安全模块/评估测试）。

## 项目定义

**AI Knowledge Base V3（AI 知识库 — Multi-Agent 版）** 是一个多 Agent 协作的技术情报系统。它在 V2 的自动化流水线基础上，引入 LangGraph 状态图实现工作流编排，加入审核循环（Review Loop）保证输出质量，并通过 Router 和 Supervisor 两种设计模式展示不同的 Agent 协作范式。

### 核心价值
- **LangGraph 工作流**: 用状态图编排 采集→分析→整理→审核→保存 流水线
- **审核循环（Review Loop）**: 核心教学点——条件边实现质量门控，最多 3 次迭代
- **设计模式**: Router（意图路由）和 Supervisor（主管调度）两种经典 Agent 模式
- **生产加固**: 成本守卫、安全防护（防注入/PII检测）、评估测试

### V1 → V2 → V3 演进

| 版本 | 核心能力 | 新增模块 |
|------|---------|---------|
| V1 | 骨架项目，Agent 角色定义 | AGENTS.md, .opencode/, knowledge/ |
| V2 | 自动化流水线，Hooks 事件驱动 | pipeline/, hooks/, .github/ |
| **V3** | **Multi-Agent 工作流，设计模式，生产加固** | **workflows/, patterns/, tests/** |

## 项目结构

```
v3-multi-agent/
├── AGENTS.md                          # 项目记忆文件（本文件）
├── README.md                          # 使用说明
├── .env.example                       # 环境变量模板
├── requirements.txt                   # Python 依赖
│
├── workflows/                         # 【V3 核心】LangGraph 工作流
│   ├── state.py                       #   状态定义 (KBState TypedDict)
│   ├── collector.py                   #   采集节点（调度 GitHub + RSS）
│   ├── github_collector.py            #   GitHub 多查询采集（见下方说明）
│   ├── rss_collector.py               #   RSS 多源采集
│   ├── nodes.py                       #   5 个节点函数
│   ├── graph.py                       #   工作流图 + 条件边 (Review Loop)
│   └── model_client.py                #   LLM 调用客户端
│
├── patterns/                          # 【V3 新增】Agent 设计模式
│   ├── router.py                      #   Router 模式 — 意图路由
│   └── supervisor.py                  #   Supervisor 模式 — 主管调度
│
├── tests/                             # 【V3 新增】生产加固
│   ├── cost_guard.py                  #   成本守卫 — Token 预算控制
│   ├── security.py                    #   安全模块 — 防注入/PII/限流
│   └── eval_test.py                   #   评估测试 — pytest 格式
│
├── pipeline/                          # V2 遗留流水线（向后兼容）
│   ├── model_client.py                #   → 复用 workflows/model_client.py
│   ├── pipeline.py                    #   流水线入口
│   ├── rss_sources.yaml              #   RSS 源配置（name/url/category/enabled/limit）
│   └── github_sources.yaml           #   GitHub 查询配置（见下方「GitHub 采集」）
│
├── hooks/                             # V2 遗留 Hooks
│   └── pre_commit.sh                  #   提交前检查
│
├── .opencode/
│   ├── agents/
│   │   ├── collector.md               #   采集 Agent
│   │   ├── analyzer.md                #   分析 Agent
│   │   ├── organizer.md               #   整理 Agent
│   │   ├── reviewer.md                #   审核 Agent（V3 新增）
│   │   └── supervisor.md              #   主管 Agent（V3 新增）
│   └── skills/
│       ├── github-trending/SKILL.md   #   GitHub Trending 采集技能
│       └── tech-summary/SKILL.md      #   技术摘要生成技能
│
├── .github/workflows/
│   └── daily-collect.yml              #   每日自动采集 (GitHub Actions)
│
└── knowledge/
    ├── raw/                           #   原始采集数据
    └── articles/                      #   整理后的知识条目（按天分文件夹）
        ├── index.json                 #   全局索引（含每条目 path 相对路径）
        └── 2026-11-04/                #   一天的采集结果
            └── 2026-11-04-000.json
```

## 编码规范

### 文件命名
- 原始数据：`knowledge/raw/{source}-{YYYY-MM-DD}.json`
- 知识条目：`knowledge/articles/{YYYY-MM-DD}/{YYYY-MM-DD}-{NNN}.json`（按天分文件夹，日期取 id 前 10 位）
- 索引文件：`knowledge/articles/index.json`（含每条目 `path` 相对路径字段）
- 路径读写统一走 `workflows/article_paths.py`（写入用 `date_subdir`，读取用 `iter_article_files`）

### JSON 格式
- 2 空格缩进，UTF-8 编码
- 日期格式：ISO 8601
- 每个条目必须包含：`id`, `title`, `source`, `url`, `collected_at`, `summary`, `tags`, `relevance_score`, `category`, `key_insight`

### 语言约定
- 代码、JSON 键名、文件名：英文
- 摘要、分析、注释：中文
- 标签：英文小写，连字符分隔

## 工作流规则

### LangGraph 工作流（核心）

```
[collect] → [analyze] → [organize] → [review] ─→ [save] → END
                            ↑                      │
                            └──── (未通过) ────────┘
                           Review Loop（最多 3 次）
```

**审核循环是本项目的核心教学点**：
1. `review` 节点评估文章质量（4 个维度，各 1-5 分）
2. 总分 >= 3.5 → 通过 → 进入 `save`
3. 总分 < 3.5 → 未通过 → 反馈给 `organize` → 根据反馈修正 → 重新审核
4. 第 3 次迭代强制通过，防止无限循环

### 设计模式

| 模式 | 文件 | 适用场景 |
|------|------|---------|
| Router | `patterns/router.py` | 单一请求 → 一个处理器（1:1） |
| Supervisor | `patterns/supervisor.py` | 复杂任务 → 多个工人 → 汇总（1:N） |

### Agent 协作规则

1. **单向数据流**：Collector → Analyzer → Organizer → Reviewer → Saver
2. **职责隔离**：每个节点只修改自己负责的状态字段
3. **幂等性**：重复运行不产生重复条目
4. **质量门控**：Review Loop 确保输出质量
5. **成本控制**：CostGuard 追踪每次 LLM 调用的 token 用量

### Agent 调用方式

```
# 方式 1: 运行 LangGraph 工作流（推荐）
python -m workflows.graph

# 方式 2: 使用 Router 模式
python patterns/router.py "搜索最近的 AI Agent 框架"

# 方式 3: 使用 Supervisor 模式
python patterns/supervisor.py "采集并分析今天的 AI 领域进展"

# 方式 4: 在 OpenCode 中调用特定 Agent
@collector 采集今天的 GitHub Trending 数据
@reviewer 审核最新一批知识条目
@supervisor 规划并执行一次完整的采集分析任务
```

### 错误处理
- 网络请求失败：记录错误并跳过，不中断流程
- LLM 调用失败：审核自动通过，保存已有结果
- 预算超标：抛出 `BudgetExceededError`，中止工作流
- Prompt 注入：检测并标记，记入审计日志

### GitHub 采集（多查询 + 跨天去重 + star 增速）

查询条件外置在 `pipeline/github_sources.yaml`，解析逻辑见 `workflows/github_collector.py`。
每条查询独立抓取后合并，因此**多样性来自查询本身**，而非靠 `pushed:` 过滤轮换。

| 字段 | 说明 |
|------|------|
| `query` | GitHub Search 的 q 主体，原样使用（支持 `topic:` 等限定符） |
| `sort` | `stars` / `updated` / `best`，默认 `stars` |
| `pushed_window_days` / `created_window_days` | 运行时展开为 `pushed:>{日期}` / `created:>{日期}`，**不要写死日期** |
| `velocity: true` | 用 stargazers API 按「近 N 天新增 star」重排候选 |
| `limit` | 两层配置下层，优先于全局 `per_source_limit` |
| `min_stars`（sources 的兄弟层级） | star 数下限，低于它的仓库不采。展开查询时把每条 `stars:` 下界抬到这个值（查询自己写了更高的下界则保留），抓回结果后再按 `stargazers_count` 校验一遍 | 1000 |

**star 增速的前提**：`velocity: true` 依赖 `stargazers` 端点，该端点要求认证
（未认证返回 `401 Requires authentication`）。

⚠️ **必须用自建 classic PAT**（`GH_PAT`，勾 `public_repo` scope）。
GitHub Actions 自动注入的 `GITHUB_TOKEN` 只作用于当前仓库，访问别人的公开仓库会
`403 Resource not accessible by personal access token`（已实测）；fine-grained PAT
同理，它只能访问创建时勾选的仓库。无可用 token 时自动退化为按累计星数，不报错。

> 为什么叫 `GH_PAT` 而不是 `GITHUB_PAT`：仓库级 secret / variable 名**不能以
> `GITHUB_` 开头**（Actions 保留该前缀），创建时会报
> `Secret names must not start with GITHUB_`。`GITHUB_PAT` 仍作为本地 `.env`
> 的历史别名被识别，但 Actions 里建不出来。

**跨天去重复用 `knowledge/articles/index.json`**，不必打开任何文章文件：
GitHub 条目的 `title` 就是 `owner/repo`，`id` 前 10 位是采集日期。去重另有同批次内
跨查询去重（`topic:llm` 与 `topic:agents` 会同时命中 AutoGPT）。

| 环境变量 | 含义 | 默认 |
|---------|------|------|
| `GH_PAT` | 自建 classic PAT（`public_repo` scope），star 增速排序用；优先于 `GITHUB_TOKEN`。不能作为 Actions secret 名 `GITHUB_PAT`（`GITHUB_` 前缀被保留），故用 `GH_PAT`；本地 `.env` 仍认 `GITHUB_PAT` 别名 | 未设置 |
| `GITHUB_MIN_STARS` | star 数下限，低于它的仓库不采；覆盖 yaml 顶层的 `min_stars` | 未设置 |
| `GITHUB_DEDUP_TTL_DAYS` | `0`=永久去重；`N`=早于 N 天采过的仓库重新可采 | `0` |
| `GITHUB_OVERSAMPLE` | 去重前多抓的余量，保证去重后仍凑够 limit | `6` |
| `GITHUB_ENABLED` | 关闭 GitHub 采集 | `1` |

> 为什么改：原先写死一条 `ai agent llm stars:>100` + `sort=stars`，按累计总星数排序，
> 而大仓库每天都有提交，`pushed:` 过滤不掉任何一条。实测 33 天 125 条 GitHub 条目
> 只有 6 个不同仓库。

### 采集条数（两层配置）

RSS 每源采集条数采用两层配置，解析逻辑见 `workflows/rss_collector.py` 的 `resolve_feed_limit`：

| 层级 | 配置位置 | 生效条件 |
|------|---------|---------|
| 源级 | `pipeline/rss_sources.yaml` 中该源的 `limit: N` | 配置了即用源级 |
| 全局 | plan 的 `per_source_limit`（三档策略默认，`PER_SOURCE_LIMIT` 环境变量可覆盖） | 源未配置 `limit` 时回退 |

非法的 `limit`（非正整数）会被丢弃并回退到全局配置，同时打印告警。

## 技术栈
- **工作流引擎**：LangGraph (StateGraph + 条件边)
- **LLM**：DeepSeek / Qwen（OpenAI 兼容 API）
- **运行时**：Python 3.11+ / OpenCode
- **数据源**：GitHub Search API v3（多查询配置见 `pipeline/github_sources.yaml`）+ RSS 多源（Hacker News / arXiv / AI 博客等，见 `pipeline/rss_sources.yaml`）
- **测试**：pytest
- **CI/CD**：GitHub Actions