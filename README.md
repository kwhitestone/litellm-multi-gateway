<div align="center">

# 🚀 litellm-multi-gateway

**One gateway, multiple LLM backends. Route Claude Code, Hermes, or any OpenAI-compatible client to ARK / Anthropic / Zhipu — with Admin UI, per-client usage tracking, and automatic vision-to-text conversion for text-only backends.**

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)
[![Docker](https://img.shields.io/badge/Docker-✓-2496ED?logo=docker&logoColor=white)](https://www.docker.com/)
[![LiteLLM](https://img.shields.io/badge/Powered%20by-LiteLLM-blueviolet)](https://github.com/BerriAI/litellm)
[![Claude Code](https://img.shields.io/badge/Works%20with-Claude%20Code-D97757)](https://docs.anthropic.com/en/docs/claude-code)
[![PRs Welcome](https://img.shields.io/badge/PRs-welcome-ff69b4.svg)](CONTRIBUTING.md)

[English](#english) · [中文](#中文)

</div>

---

# English

A self-hosted **multi-backend AI gateway** built on [LiteLLM](https://github.com/BerriAI/litellm). It solves a real pain: you want to use a **cheap coding plan** (text-only endpoint like ARK/GLM), but it **doesn't support images**. Meanwhile, you also want an **Admin UI** for usage tracking, key management, and multi-provider routing — all from a single endpoint your clients never need to reconfigure.

```
Claude Code  ─(sk-cc-xxx, Anthropic)──▶┐  litellm (:4001)                              │
                                        │  ├─ vision_hook (auto image→text or passthrough)
Hermes / Any OpenAI client              │  ├─ router → provider (ARK/Anthropic/Zhipu)
       ─(sk-xxx, OpenAI)───────────────▶┤  ├─ Admin UI (:4001/ui)
             http://127.0.0.1:4001      │  └─ postgres (per-client usage tracking)
                                        └──────────────────────────────────────────────────┘
```

## ✨ Features

| Feature | Description |
|---|---|
| 🔀 **Multi-backend routing** | Load ARK, Anthropic, Zhipu (or any LiteLLM-supported provider) simultaneously. Route by virtual key aliases — switch backends without touching client config. |
| 🖼️ **Auto vision-to-text** | Text-only backends (ARK/GLM coding plans) automatically get images converted to text descriptions via a vision model. Multimodal backends get images passed through as-is. |
| 📊 **Admin UI + usage tracking** | Built-in LiteLLM Admin UI at `:4001/ui`. Per-client usage broken down by user/key. Create/manage virtual keys visually. |
| 🔑 **Virtual key management** | One `keys.sh` script handles everything: create, update routing, list, delete keys. Each client gets its own key — usage is tracked separately. |
| 🏠 **Dual protocol support** | Anthropic format (Claude Code) and OpenAI format (Hermes, OpenAI clients) connect to the same gateway simultaneously. |
| 🔒 **Local-only by default** | All ports bind to `127.0.0.1`. No external exposure unless you explicitly configure it. |

## Quick Start

**Prerequisites:** [Docker](https://docs.docker.com/get-docker/) (Docker Desktop or Colima)

```bash
git clone https://github.com/kwhitestone/litellm-multi-gateway.git
cd litellm-multi-gateway
cp .env.example .env
# Edit .env: add your provider API keys (ARK_API_KEY, CLAUDE_CODE_KEY, Z_AI_API_KEY)

./keys.sh gen-config            # Generate litellm config from backends.yaml (first run only)
docker compose up -d            # Starts litellm + postgres (~40s for first init)
```

Verify it's running:
```bash
curl -s -o /dev/null -w "Gateway: HTTP %{http_code}\n" http://127.0.0.1:4001/health/liveness   # → 200
```

Open **http://127.0.0.1:4001/ui** for the Admin UI.

### Connect Claude Code

```bash
./keys.sh new cc --backend claude   # Create a key routed to Anthropic backend
# Or: --backend ark / zai / ark,claude (comma-separated for multi-backend)
```

Add the returned key to `~/.claude/settings.json`:
```jsonc
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:4001",
    "ANTHROPIC_AUTH_TOKEN": "<your-virtual-key>"
  }
}
```

That's it. No `*_MODEL` env needed — Claude Code's default model names are routed by the key's aliases.

### Connect OpenAI-compatible clients (Hermes, etc.)

```bash
./keys.sh new hermes --backend ark,claude   # Multi-backend key
```

Point your client to:
- `base_url = http://127.0.0.1:4001/v1`
- `api_key = <your-virtual-key>`
- Send `model=ark` or `model=claude` to select backend

## How vision-to-text works

The gateway includes a [LiteLLM CustomLogger hook](litellm/hooks/vision_hook.py) that rewrites the request before it hits the backend:

- **`needs_vision: true`** (text-only backends like ARK/GLM): Images are sent to a vision model (default: Zhipu GLM-5V-Turbo, configurable to GPT-4o etc.) and converted to detailed text descriptions.
- **`needs_vision: false`** (multimodal backends like Anthropic): Images are passed through untouched.
- **All models**: Strips `thinking`/`server_tool_use` blocks and `cache_control.ttl` for protocol normalization.

It implements **two** hook methods, because LiteLLM's two request chains have different
hook points — `async_pre_request_hook` is only ever called from the Anthropic
pass-through handler, so a hook implementing it alone silently does nothing on
`/v1/chat/completions`:

| Hook method | Covers | `model` value seen |
|---|---|---|
| `async_pre_call_hook` | all proxy endpoints (`/v1/chat/completions`, `/v1/messages`, …) — runs *before* routing | `model_name` alias, e.g. `zai-glm-5.2` |
| `async_pre_request_hook` | `/v1/messages` only — runs *after* routing | `litellm_params.model`, e.g. `anthropic/glm-5.2` |

The `needs_vision` lookup table is keyed by **both** forms, so either hook resolves the
same answer. On `/v1/messages` both hooks fire; the first converts the images and the
second is a no-op.

The vision requirement is configured per-backend in `backends.yaml` via the `needs_vision` flag:
```yaml
backends:
  ark:
    needs_vision: true          # text-only endpoint → images converted to text
    models:
      glm-5.2: { litellm_model: anthropic/glm-5.2 }
```

> **Trade-off:** With `needs_vision: true`, the backend receives a text description of the image rather than pixels. This works well for screenshots, UI mockups, and diagrams — but pixel-perfect tasks will have some loss.

## Key Management (`keys.sh`)

```bash
./keys.sh                          # Show help + list existing keys
./keys.sh new cc --backend ark     # Create key for user "cc" routed to ARK
./keys.sh new hermes --backend claude,zai  # Multi-backend key (send model=claude or model=zai)
./keys.sh list                     # List all keys with backend info
./keys.sh update <key> --backend zai  # Dynamically change routing (no restart needed!)
./keys.sh delete <key-prefix>      # Delete a key
```

## Configuration

### Backend config: `litellm/profiles/backends.yaml`

This is the **single source of truth** for backends — provider endpoints, API keys, models,
`needs_vision` flags, and how Claude model names map to each backend's models. Edit it to add
a backend, add a model, or change routing. Then regenerate and restart:

```bash
./keys.sh gen-config          # regenerates litellm/profiles/multi.yaml from backends.yaml
docker compose up -d          # restart litellm to pick up the new config
```

`multi.yaml` is **generated** — never edit it by hand.

#### Mapping syntax

Each backend declares its `models` and an optional `mapping` (Claude name → backend model).
Omit `mapping` for an identity backend (like `claude`); use it to reroute names:

```yaml
backends:
  ark:
    models:
      glm-5.2: { litellm_model: anthropic/glm-5.2 }
      glm-4.6: { litellm_model: anthropic/glm-4.6 }
    mapping:
      "*": glm-5.2                 # default: all Claude names → glm-5.2
      "claude-haiku-*": glm-4.6    # but haiku → the smaller glm-4.6
      "claude-sonnet-5": glm-5.2   # exact name (highest priority)
```

Mapping keys, highest priority first: exact name (`claude-sonnet-5`) > prefix wildcard
(`claude-haiku-*`, `*` only at end) > catch-all (`*`).

### Vision model: `.env`

```bash
VISION_API_KEY=sk-...                          # Default: uses Z_AI_API_KEY
VISION_BASE_URL=https://api.openai.com/v1      # Default: Zhipu BigModel
VISION_MODEL=gpt-4o                            # Default: glm-5v-turbo
```

Any OpenAI-compatible vision model works.

## Architecture

```
litellm-multi-gateway/
├─ docker-compose.yml           # litellm + postgres (vision hook runs in-process)
├─ litellm/
│  ├─ profiles/multi.yaml       # LiteLLM config (generated from backends.yaml — do not edit)
│  ├─ profiles/backends.yaml    # ← backend config: single source of truth (edit this)
│  ├─ profiles/gen_config.py    # backends.yaml → multi.yaml generator + mapping resolver
│  └─ hooks/vision_hook.py      # CustomLogger: auto image→text or passthrough
├─ keys.sh                      # Virtual key management CLI
├─ .env.example                 # Configuration template
└─ README.md
```

## FAQ

<details>
<summary><b>Admin UI shows 502 / can't connect</b></summary>

You likely have a system proxy (Clash, etc.) intercepting localhost. Add `127.0.0.1`/`localhost` to your proxy bypass rules, or temporarily disable the proxy.
</details>

<details>
<summary><b><code>No connected db</code> error</b></summary>

Postgres isn't ready yet. Check with `docker compose ps` — wait for `db` to show `healthy`.
</details>

<details>
<summary><b>ARK reports <code>Model only support text input</code></b></summary>

Images aren't being converted. Check the backend's `needs_vision: true` flag in `backends.yaml` (then `./keys.sh gen-config && docker compose up -d`), and look for vision_hook logs: `docker compose logs litellm | grep vision_hook`.
</details>

<details>
<summary><b>Port 4001 unreachable (Colima)</b></summary>

Colima's port forwarding occasionally breaks. Run `colima restart` to rebuild it.
</details>

## Deploy to PaaS (Railway / Render / Fly)

The repo ships a single `Dockerfile` for public cloud deployment. Postgres uses a managed instance (connection string via env); key management uses a friendly web UI at `/manage/` — no CLI needed.

**Steps:**
1. Import the repo into your PaaS — it auto-builds from the root `Dockerfile` (single container: LiteLLM + manage page + vision hook).
2. Provision a managed Postgres, set env vars (see [SECURITY.md](SECURITY.md) §4 for the full list): `DATABASE_URL`, `GATEWAY_MASTER_KEY`, `ARK_API_KEY`, `CLAUDE_CODE_KEY`, `Z_AI_API_KEY`, `UI_USERNAME`/`UI_PASSWORD`.
3. PaaS assigns an HTTPS domain.
4. Open `https://<your-domain>/manage/?k=<GATEWAY_MASTER_KEY>` → create keys (pick backend, set budget) → get `sk-...` client keys.
5. Point clients at `https://<your-domain>` with the created key.

The PaaS provides TLS termination — no certificate setup needed. The container auto-runs `prisma db push` on startup, so a fresh empty database migrates itself.

**Verify the image locally without touching production:**
```bash
./scripts/verify-image.sh   # port 4002 + isolated db, auto-cleans on exit
```

## Contributing

PRs welcome! This project aims to be a practical, no-nonsense gateway for multi-backend LLM routing. If you've added support for a new provider, improved the vision hook, or found a bug — open an issue or submit a PR.

## License

[MIT](LICENSE) © 2026 kwhitestone

---

# 中文

基于 [LiteLLM](https://github.com/BerriAI/litellm) 的**多后端 AI 网关**。核心解决一个痛点：你想用**便宜的 coding plan**（纯文本端点），但它**不支持图片**；同时又想要 **Admin UI 看用量、管 key、配多 provider**。

```
Claude Code  ─(sk-cc-xxx, anthropic)──▶┐  litellm(:4001)                           │
                                        │  ├─ vision_hook（按模型 needs_vision 转图/透传）
Hermes       ─(sk-xxx, openai)─────────▶┤  ├─ router → provider(ark/claude/zai，按 key alias)
       http://127.0.0.1:4001            │  ├─ Admin UI (:4001/ui)
                                        │  └─ postgres(用量按 user/key 分开统计)
```

## 为什么需要

- 想用**便宜的 coding plan**（纯文本端点），但它**不支持图片**。
- 又想要 **Admin UI 看用量、管 key、配多 provider**。
- 多个客户端（Claude Code、Hermes…）共用一个网关，但**用量要按客户端分开统计**。
- 客户端**固定指向一个地址**，切后端 profile 不用改 base_url；vision 按 profile 自动决定图片转文字还是原图透传。

## 快速开始

前置：装好 [Docker](https://docs.docker.com/get-docker/)（Docker Desktop 或 Colima）。

```bash
git clone https://github.com/kwhitestone/litellm-multi-gateway.git
cd litellm-multi-gateway
cp .env.example .env
# 编辑 .env：填三个后端的 key

./keys.sh gen-config            # 从 backends.yaml 生成 litellm 配置（首次必须跑）
docker compose up -d            # 起 litellm + postgres（首次约 40s）
```

验证：
```bash
curl -s -o /dev/null -w "litellm: HTTP %{http_code}\n" http://127.0.0.1:4001/health/liveness   # 200
```

浏览器打开 **http://127.0.0.1:4001/ui** 看 Admin UI。

### Claude Code 接入

```bash
./keys.sh new cc --backend claude   # 这个 key 走 claude 后端
# 或 --backend ark / zai / ark,claude（逗号多选）
```

填进 `~/.claude/settings.json`：
```jsonc
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:4001",
    "ANTHROPIC_AUTH_TOKEN": "<上一步返回的虚拟 key>"
  }
}
```

**不用配 `*_MODEL`**：Claude Code 发的默认名由虚拟 key 的 `aliases` 路由到指定后端。

### Hermes / OpenAI 客户端接入

```bash
./keys.sh new hermes --backend ark,claude   # 多后端 key
```

- `base_url = http://127.0.0.1:4001/v1`
- `api_key = <虚拟 key>`
- 发 `model=ark` 或 `model=claude` 选后端

## vision hook 做了什么

vision 是 litellm 的 CustomLogger（`litellm/hooks/vision_hook.py`），在请求发往后端**之前**改写：

- **`needs_vision: true`**（ark 等纯文本后端）：图片块用视觉模型转成文字描述
- **`needs_vision: false`**（claude/zai 原生多模态）：图片块原图透传
- **所有模型**：剥离 `thinking`/`server_tool_use` 及配对 `tool_result` + 剥掉 `cache_control.ttl`

它实现了**两个** hook 方法，因为 litellm 两条请求链的钩子点不同 ——
`async_pre_request_hook` 只有 anthropic pass-through handler 一个调用点，
只实现它的话在 `/v1/chat/completions` 上会静默失效：

| hook 方法 | 覆盖范围 | 拿到的 `model` |
|---|---|---|
| `async_pre_call_hook` | 所有 proxy 端点（`/v1/chat/completions`、`/v1/messages` 等），路由**前**跑 | `model_name` 别名，如 `zai-glm-5.2` |
| `async_pre_request_hook` | 仅 `/v1/messages`，路由**后**跑 | `litellm_params.model`，如 `anthropic/glm-5.2` |

`needs_vision` 映射表两种 key 都建了一份，两个 hook 查到的结果一致。
`/v1/messages` 上两个 hook 都会跑：第一个转完图，第二个是 no-op。

在 `backends.yaml` 里按后端标记：
```yaml
backends:
  ark:
    needs_vision: true          # 纯文本端点 → 图片转文字
    models:
      glm-5.2: { litellm_model: anthropic/glm-5.2 }
```

> **取舍**：`needs_vision: true` 时后端拿到的是图片的文字描述而非像素，看截图/UI/图够用；`false` 时原图透传无损失。

## Key 管理（`keys.sh`）

```bash
./keys.sh                          # 帮助 + 现有 key 列表
./keys.sh new cc --backend ark     # 创建绑 user=cc 的 key，走 ark 后端
./keys.sh new hermes --backend claude,zai  # 多后端 key
./keys.sh list                     # 列出所有 key
./keys.sh update <key> --backend zai  # 动态改路由（不重启 litellm，秒级生效）
./keys.sh delete <key-prefix>      # 删除 key
```

## 配置

- **后端**：`litellm/profiles/backends.yaml`（单一真相源，编辑后跑 `./keys.sh gen-config` 重生成 multi.yaml，再 `docker compose up -d`）
- **视觉模型**：`.env` 里 `VISION_API_KEY` / `VISION_BASE_URL` / `VISION_MODEL`（任何 OpenAI 兼容视觉模型都行）

### Codex 后端

`codex` 使用公司 OpenAI 兼容网关，`.env` 中配置 `CODEX_API_KEY`。
默认模型是 `codex-gpt-6-astra`；还可指定 `codex-gpt-5.5`、`codex-gpt-5.6`、
`codex-gpt-5.6-sol`、`codex-gpt-5.6-terra`、`codex-gpt-5.6-luna`。

管理页的后端配置另存于 Postgres；已有部署需先在 `/manage/backends` 中加入同一
`codex` 配置并保存，保留已有后端，再执行下面的生成和重建步骤。
保存后重建容器，创建 key 表单才会读取到新后端。

```bash
./keys.sh gen-config
docker compose up -d --build --no-deps --force-recreate litellm
./keys.sh new codex-user --backend codex
```

新增或修改 `.env` 后需要重建容器，`docker compose restart` 不会重新载入环境变量。

客户端用生成的网关虚拟 key（不是上游 `CODEX_API_KEY`）访问
`http://127.0.0.1:4001/v1/responses`，请求模型名为 `codex-gpt-6-astra`。
Claude Code 可用同一个虚拟 key 和 `ANTHROPIC_BASE_URL=http://127.0.0.1:4001`；
该 key 的 Claude 模型名统一映射到 `codex-gpt-6-astra`，既有 key 的路由不变。

## 部署到 PaaS（Railway / Render / Fly）

仓库根目录的 `Dockerfile` 用于公共云部署：单容器镜像，Postgres 用平台托管实例（连接串走环境变量），key 管理用 `/manage/` 友好管理页，**无需 CLI**。

**步骤：**
1. 把仓库导入 PaaS —— 平台自动用根目录 `Dockerfile` 构建单容器（LiteLLM + 管理页 + vision hook）。
2. 申请一个托管 Postgres，在平台 UI 配环境变量（完整清单见 [SECURITY.md](SECURITY.md) 第四节）：`DATABASE_URL`、`GATEWAY_MASTER_KEY`、`ARK_API_KEY`、`CLAUDE_CODE_KEY`、`Z_AI_API_KEY`、`UI_USERNAME`/`UI_PASSWORD`。
3. 平台分配 HTTPS 域名。
4. 浏览器打开 `https://<你的域名>/manage/?k=<GATEWAY_MASTER_KEY>` → 创建 key（选后端、设预算）→ 拿到 `sk-...` 客户端 key。
5. 客户端用 `https://<你的域名>` 作 BASE_URL + 创建的 key 接入。

PaaS 默认提供 HTTPS（TLS 终止），无需自配证书。容器启动时自动跑 `prisma db push`，全新空库会自动建表迁移。

**本地验证镜像（不影响线上）：**
```bash
./scripts/verify-image.sh   # 用 4002 端口 + 隔离 db，跑完自动清理
```

## 订阅放行名单（共享 PostgreSQL）

管理员使用 master 会话进入 `/manage/subscription`，在“订阅放行名单”面板操作：

1. 先在密钥管理创建虚拟 Key，并显式指定 `codex_subscription-gpt-*` 模型；可同时列出普通模型。空名单、通配符、`all-proxy-models`、`all-team-models`、内部 provider/deployment 名称、管理员、被封禁和过期的 Key 不可放行。
2. 在“现有可放行 Key”中选择并点击“放行所选 Key”；撤销时点击该 Key 旁的“撤销放行”。界面和审计不显示 Key 明文。
3. 点击“读取账号可用模型”，从真实账号目录选取模型并放行；撤销模型也在该面板完成。实际可用模型始终是名单与 Key 自身授权模型的交集。

保存后，所有使用同一 PostgreSQL 的新版 Pod 在后续请求鉴权时检查名单版本，立即采用变更，无需重启或发布。已开始的请求不被中断。内容缓存为 5 秒，但每次使用都核对数据库版本；数据库不可读时拒绝订阅请求，普通后端流量不依赖这份名单。空 Key 名单或空模型名单均无法发起订阅调用。

`manage.subscription_allowlist` 是唯一真相源，`manage.subscription_allowlist_audit` 记录 master 会话、时间、来源 IP、动作和引用前 12 位或模型名称。`SUBSCRIPTION_APPROVED_REFS` / `SUBSCRIPTION_VERIFIED_MODELS` 仅在首次创建名单时导入，后续重启不会覆盖管理员的变更。

混合 Key 的普通模型和 aliases 仍走 LiteLLM 原生权限与路由；订阅请求必须使用完整 `codex_subscription-` 模型名，且同时满足不可变 Key 引用登记、实时 Key 模型权限和订阅模型白名单。模型发现返回原生普通模型与获准订阅模型的并集；订阅数据库不可读时，此发现接口也拒绝访问。修改现有 Key 时保留原密钥、预算、历史和 metadata；不要用空 models 表示混合访问。

订阅 Responses 支持原生 `web_search`：声明仅接受 `type`、布尔值 `external_web_access` 和由 `text`/`image` 组成的 `search_content_types`。搜索调用、URL 引用及其会话回放通过同一订阅鉴权与原生 ChatGPT provider；未知声明字段、`custom`/freeform 工具和其他托管工具仍拒绝。Codex 使用 `web_search = "live"` 启用；实际调用及引用应出现在 Responses SSE 和 Codex 事件中，普通文本回复不构成搜索验收。

首次升级时，须完成新旧镜像的蓝绿切换后再编辑名单；旧版 Pod 和回滚到旧镜像的 Pod 仍按环境变量鉴权，不能读取热更新名单。回滚前应核对环境变量是否符合期望的放行范围。只要配置 PostgreSQL，名单始终由 PG 管理，与 `SUBSCRIPTION_OWNER_DIR` 凭据存储方式无关；不配置数据库的文件模式使用静态名单。

## 常见问题

- **Admin UI 502**：全局代理拦截了 localhost，放行 `127.0.0.1` 或关代理。
- **`No connected db`**：postgres 没起来，`docker compose ps` 看状态。
- **ark 报 `Model only support text input`**：图片没被转换，检查 `needs_vision: true` 标记。
- **端口不通（Colima）**：`colima restart`。

## 开源协议

[MIT](LICENSE) © 2026 kwhitestone
