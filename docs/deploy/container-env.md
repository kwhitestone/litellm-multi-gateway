# 生产容器环境变量与重建来源（lmig-4001 / lmig-4002）

> 只记录**键名**与来源，不含任何值。密钥只存在于宿主机 root-only 的 env 文件里。
> 记录时间：2026-12-09（压缩修复接续：按条目 `default_max_tokens`）。本文件取代此前
> 描述「全局 `DEFAULT_MAX_TOKENS`」方案的记录——那套方案已回退，原因见 §3。

## 1. 真相源在哪

仓库里的 `docker-compose.yml` / `.env.example` / `DEPLOY.md` 是**通用部署模板**。生产上跑的两台网关
`lmig-4001` / `lmig-4002` 不由这些模板启动，而是宿主机（Ubuntu-24.04）上 root-only 脚本以
`docker run --env-file` 拉起：

| 宿主机文件（root 0600，不在任何仓里） | 作用 |
|---|---|
| `/root/lmig/env/c4001.env`、`c4002.env` | 持久化的 `--env-file` 来源（**各 16 项**，无 `DEFAULT_*`） |
| `/root/lmig/recreate-4001.env`、`recreate-4002.env` | 重建实际使用的全量 env-file（= 容器 inspect 的 Env，**27 项**） |
| `/root/lmig/recreate-400X-rescue.sh` | **当前形态的重建脚本** |
| `/root/lmig/rollback-400X-rescue.sh` | 回滚到压缩修复接续之前（defaultmax 形态） |
| `/root/lmig/env/gen_config.py` | bind mount 到 `/app/gen_config.py`（见 §2） |
| `/root/lmig/env/hooks/` | bind mount 到 `/app/hooks` |

改 env 的正确顺序：**先改 `c400X.env`（持久化）→ 同步到 `recreate-400X.env` → 重建容器**。
只改其中一份，下次重建就会漂移。

## 2. 重建来源（从仓重建出与线上等价的容器）

线上容器 = **现有镜像 + 仓库的两个文件 + DB**，三者缺一不可：

| 来源 | 内容 | 核对 |
|---|---|---|
| 镜像 `litellm-multi-gateway:unified-20261208` | `sha256:f545bd0c40a8…`，LiteLLM 1.98.0，内含 `/app/server.py`（`c38f8a15`） | 两台相同 |
| 仓 `litellm/profiles/gen_config.py` | bind mount → `/app/gen_config.py` | 与线上挂载副本**逐字节相同**（md5 `23bec5a3`） |
| 仓 `litellm/profiles/backends.yaml` | DB `manage.gateway_backends` 的内容 = `/app/backends.yaml` | 与线上**逐字节相同**（md5 `72acb339`） |
| DB `manage.gateway_backends` | backends 真相源；容器启动时读取并由 `gen_config.py` 物化 `/app/config.yaml` | `b6b836ae` |

重建（两端错开，先确认另一台在跑）：

```bash
sudo /root/lmig/recreate-4002-rescue.sh   # 先 4002
# 核验 liveness / healthy / 模型集后再做 4001
sudo /root/lmig/recreate-4001-rescue.sh
```

脚本自带护栏：env-file 必须 27 项且**不得含 `DEFAULT_*`**、`gen_config.py` md5 必须为 `23bec5a3`、镜像与挂载文件必须存在。

### 2.1 为什么 `gen_config.py` 必须挂载

镜像烤入的仍是旧版生成器（`89f472cf`，不认 `default_max_tokens` / `max_output_tokens`）。只去掉挂载重建会**静默回退**——条目默认值丢失，glm 回到 4096 截断。`docker restart` 不受影响（挂载仍在），只有 `rm` + 重建才需要留意。

### 2.2 已知不一致（既有，非本次引入）

仓 `server.py`（`f84fe24b`）属未部署的 subscription 分支，**与线上 `c38f8a15` 不同**。因此
「从仓重新构建镜像」得不到当前线上镜像；重建必须复用 `unified-20261208`。

## 3. 不要用全局 `DEFAULT_MAX_TOKENS` / `DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS`

2026-12-08 曾把这两个变量设为 131072，**已回退**，env-file 里不得再出现。

原因：anthropic 线不传 `max_tokens` 时，网关用 `AnthropicConfig.get_max_tokens_for_model(裸模型名)`
查 LiteLLM 内置价目表，查不到则回退 `DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS`（默认 4096）。这是**进程级
全局值**，会连带抬高所有「内置表无条目」的模型，包括上限低于 131072 的——mock 实测对上限 65536
的条目直接 **400**。`model_info.max_output_tokens` 不参与该计算（只用于向客户端声明）。

正确做法是 spec 级 `default_max_tokens` → `litellm_params.max_tokens`，只影响写了该键的模型：

```yaml
# litellm/profiles/backends.yaml
models:
  glm-flash:
    litellm_model: anthropic/glm-5.3-flash
    max_output_tokens: 131072     # model_info：向客户端声明上限
    default_max_tokens: 131072    # litellm_params.max_tokens：客户端不传时的线上值
```

客户端显式传的 `max_tokens` / `max_completion_tokens` **优先于**条目值（Router 合并时请求 kwargs 在后）。

## 4. 容器 Env 键名清单（27 项）

### 4.1 `--env-file`（`recreate-400X.env`，27 项）

容器 inspect 的 Env 与这份文件逐项一致（两台均 27 项），由两类键组成。

**运行时/镜像层键 9 项**（原样写入 env-file）：`PORT`（4001 / 4002）、`PATH`、`SSL_CERT_FILE`、
`PRISMA_BINARY_CACHE_DIR`、`PRISMA_CLI_PATH`、`PRISMA_CLI_QUERY_ENGINE_TYPE`、`PRISMA_OFFLINE_MODE`、
`CONFIG_FILE_PATH`（`/app/config.yaml`）、`PYTHONPATH`（`/app/hooks:/app`）。

**应用层键 18 项** = 两台共有 17 项 + 每容器独有 1 项。

两台共有 17 项：

| 类别 | 键 |
|---|---|
| 网关 / DB / UI（4） | `GATEWAY_MASTER_KEY`、`DATABASE_URL`、`UI_USERNAME`、`UI_PASSWORD` |
| 上游密钥（5） | `ARK_API_KEY`、`Z_AI_API_KEY`、`CLAUDE_CODE_KEY`、`CODEX_API_KEY`、`SUB_ARK_API_KEY` |
| 聚合网关 / 视觉（4） | `SUB_ARK_BASE_URL`、`VISION_API_KEY`、`VISION_MODEL`、`VISION_BASE_URL`（`http://localhost:<port>/v1`） |
| headroom / 其它（4） | `HEADROOM_API_BASE`、`HEADROOM_UNREACHABLE`、`LITELLM_DISABLE_NO_REDIS_WARNING`、`STORE_PROMPTS_IN_SPEND_LOGS`（`false`） |

每容器独有 1 项：`lmig-4001: STORE_MODEL_IN_DB`；`lmig-4002: GATEWAY_NETWORK`。

与持久化文件 `c400X.env` 的关系：后者各 16 项 = 上表里除 `VISION_BASE_URL`、
`STORE_PROMPTS_IN_SPEND_LOGS` 外的 15 项 + 该容器独有的 1 项；这两项只在重建 env-file 里。

### 4.3 一致性

| 项 | lmig-4001 | lmig-4002 |
|---|---|---|
| Env 总数 | 27 | 27 |
| 独有键 | `STORE_MODEL_IN_DB` | `GATEWAY_NETWORK` |
| 值随端口不同 | `PORT`、`VISION_BASE_URL` | 同左 |
| `DEFAULT_*` | 无 | 无 |
| 进程内默认值 | `DEFAULT_MAX_TOKENS=4096`、`DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS=4096` | 同左 |
