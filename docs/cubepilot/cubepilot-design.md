# CubePilot · Cloud for Agents 简化设计

**状态：** Draft
**原则：** 平台能力 API 化；Agent 负责理解、规划和汇总，平台负责执行、授权和记录。

> CubePilot 的核心是“每个用户一个管理 CubeStack 的 Agent”。本文保留未来扩展的接口，但不将 Agent 市场、多 Runtime、代码托管或通用 Agent 云作为当前架构前提。

---

# 1. 目标与边界

## 1.1 核心功能

- Portal/API 中与用户自己的平台管理 Agent 对话，并获得流式回答。入口：各页面右下角按钮弹浮窗对话（session 全局统一、不按模块区分），cubepilot 模块页另设独立对话 tab（非弹窗）。
- Agent 以用户最小权限查询或操作已支持的 CubeStack 资源。
- 用户创建定时巡检任务，获得带证据链的报告。
- 每个用户的会话、记忆和运行数据相互隔离，并能跨实例重启保留。
- 平台管理实例生命周期；写操作加**尽力而为的简单 HITL**（命令匹配命中即确认，不保证完全防住）。

## 1.2 不属于当前核心

- 不实现 Agent 市场、跨用户共享、用户自定义容器或多 Agent 协作。
- 只运行 OpenClaw，不实现多个 Runtime。
- 不为每个 CRD 编写专用工具；通用 Kubernetes 能力基于用户权限动态发现和执行。
- 不建设独立 Tool Gateway、Credential Registry、统一模型代理或统一 fallback（用 OpenClaw 原生 skill）。

这些能力可在不改变本文接口的情况下增加，但不是当前设计的前置条件。

## 1.3 核心决策

1. 一个内置模板：`cubepilot`。
2. 每用户一个实例：`(user, cubepilot)` 对应一个 Runtime Pod 和一个 PVC。
3. 一个 Runtime 接口、一个实现：平台依赖 `AgentRuntime`，当前唯一实现是 `OpenClawRuntime`。
4. 工具用 **OpenClaw 原生 skill + exec kubectl** 执行（用户最小权限 + RBAC 兜底）；写操作加**尽力而为的简单 HITL**（命令匹配命中即确认，不保证防住所有变体）。MCP Gateway 是阶段二统一执行边界，阶段一不建。
5. 能力分两层：generic（kubectl 执行 + schema 发现，零登记）+ skill（经**技能市场**发布、一键安装的 SKILL.md 目录）。不单独建 Model CRD——模型 provider 内联在 AgentTemplate 的 `providers` 列表（每个 provider 一份端点/凭据，服务多个模型 id，支持外部端点）。
6. 声明配置在控制面，私有状态在 PVC：PVC 不作为 Agent 配置真源。平台渲染进 workspace 的内容由平台收敛（§3.7），其余 workspace 内容归 Agent。

---

# 2. 总体架构

```mermaid
flowchart TB
    U["用户 / Portal / API"] --> S["CubePilot Service\n路由 · SSE · 配置 resolve 与下发 · 技能发布"]
    S --> IM["Instance Manager\n实例就绪等待 · 状态查询"]
    S --> DB["平台元数据（CRD）"]
    SCH["Scheduler\nTaskTemplate → Task → TaskRun"] --> DB

    OP["operator\nPod / Service / PVC · 每用户身份 · 渲染共享网关配置 Secret"]
    OP -- 创建 / 自愈 --> RT
    OP -- 渲染 --> S

    subgraph RT["AgentInstance Runtime Pod"]
      SUP["supervisor（pid 1）\n拉取配置与 skill tar · 渲染 · 解压 · 守护网关"]
      OC["OpenClaw 网关（子进程）\n对话 · 规划 · 汇总\n扫目录加载 skill · exec kubectl"]
      PVC["PVC\n会话 · 记忆 · 渲染结果"]
      SUP -- 写 openclaw.json / AGENTS.md / 解压 skill --> PVC
      SUP -- 启动并守护 --> OC
      OC <--> PVC
    end

    SK["技能仓库\n共享文件卷（CephFS RWX）"]
    S -- 发布：写 skill tar --> SK
    SK -- 读取 tar --> S
    S -- internal API：配置 + skill tar --> SUP

    S -- chat/runTask --> OC
    SCH -- runTask --> OC
    OC -- exec kubectl（简单 HITL）--> K["Kubernetes API\n用户最小权限凭据"]
    OC --> L["LLM Endpoint"]
```

> 阶段一用 OpenClaw 原生 skill + exec kubectl 执行，写操作加尽力而为的简单 HITL；MCP Gateway 是阶段二统一执行边界，阶段一不建。

| 组件 | 职责 | 不负责什么 |
|---|---|---|
| Portal/API | 认证、对话入口（浮窗 + 独立 tab）、配置、任务与报告查询 | 不持有 Agent 会话状态 |
| CubePilot Service | Agent 路由、SSE 转发、chat/runTask 转发（OpenClaw 客户端）、实例查找、配置 resolve 并经 internal API 下发、技能发布（写技能仓库 + Skill CRD） | 不执行 LLM 编排或 kubectl |
| Instance Manager | 实例就绪等待与状态查询（等 CR Ready、Service 可达） | 不创建 Pod |
| operator | 创建、更新、自愈 Pod / Service / PVC 与每用户身份（SA + kubeconfig Secret）；从 AgentTemplate 渲染共享的网关配置 Secret | 不参与配置 resolve |
| supervisor（pod 内 pid 1） | 经 internal API 拉取配置与 skill tar；写 openclaw.json 与 AGENTS.md 托管段、解压 skill 到 workspace/skills；每个 poll 校验并收敛（§3.7）；启动并守护 OpenClaw 网关 | 不持有 CRD 读权限、不做 Agent 规划 |
| OpenClaw 进程 | 对话/规划/汇总；扫目录加载 skill；exec kubectl（简单 HITL） | 不决定 RBAC 或管理 Pod |
| Scheduler | 触发任务、调用实例、写入 TaskRun | 不持有用户资源权限 |

## 2.1 请求路径

1. Portal 通过 OIDC 认证，向 Service 发送消息。
2. Service 定位用户实例；不存在或不健康时由 Instance Manager 创建/更新 AgentInstance 并等待就绪，Pod 的创建与自愈由 operator 负责。
3. Service 调用 `AgentRuntime.chat` 并转发统一事件流。
4. Runtime 加载 skill，需要工具时经 exec 执行 kubectl（写操作命中简单 HITL 规则即确认）。
5. RBAC 是最终授权边界，无权限被 API Server 拒绝，返回结构化结果。
6. Runtime 汇总结果，将私有会话状态写入 PVC。

## 2.2 依赖的平台存储（Ceph）

CubePilot 依赖平台安装时提供的 Ceph 存储：

| 存储 | 用途 |
|---|---|
| 共享文件卷（CephFS，RWX） | 技能仓库，存技能 tar 包（§3.4） |
| 文件型 StorageClass | 每实例数据 PVC（RWO，存会话/记忆/配置） |

**平台安装时需提供**：

- 一个**共享文件卷**（CephFS，RWX，如 `cubepilot-skills`）——技能仓库；
- 一个**文件型 StorageClass**（如 `cubepilot-data`）——供每实例数据 PVC 使用。

---

# 3. 核心对象与数据归属

## 3.1 AgentTemplate

当前只有一个平台内置模板 `cubepilot`。它不是完整 Agent Registry，也不是可由用户创建的市场对象。

```yaml
apiVersion: ai.cubestack.io/v1alpha1
kind: AgentTemplate
metadata:
  name: cubepilot
spec:
  runtime: OpenClaw
  displayName: 平台管理助手
  defaultModel: platform/deepseek-v4-flash    # 一个 <provider>/<modelId> ref
  providers:                                  # 内联 provider 清单（无独立 Model CRD）
    - name: platform                          # provider 名，DNS-1123 label：网关 provider key + 模型 ref 前缀（本 API 建的凭据 Secret 名派生为 llm-<name>）
      endpoint: https://api.deepseek.com      # 必填，OpenAI 兼容 base URL
      credentialRef: { name: cubepilot-llm }  # 可选；这里是平台自建的 Secret（非派生名 llm-platform）；不需要凭据的 provider 没有
      models: [deepseek-v4-flash]             # 它服务的后端模型 id 列表，原样发给 endpoint，可含 /
    - name: vllm
      endpoint: http://vllm.ai.svc:8000/v1
      models: [qwen3-32b, qwen3-8b]           # 一份端点 + 一份凭据服务多个 id，只写一条 provider
  instructions: |
    你是 CubeStack 平台管理助手。优先使用已登记能力；
    不确定资源或权限时先解释并请求用户澄清。
  skills: [kubectl-platform, cluster-inspection]   # 引用技能（技能市场发布，见 §3.4）
  approvalPolicy: Allowlist                # 审批策略（None | Allowlist 默认 | AlwaysAsk）：命中安全 allowlist 自动放行，其余 interactive 操作需用户确认
  # allowlist: [...]                      # 可选：模板默认的额外安全命令（与平台内置取并集），未设则仅平台内置
```

模板变更生成不可变 `revision`，供审计与回滚。实例引用模板名（不钉版），模板更新在下次实例 reconcile 或重启时生效，不能静默改变正在运行的行为。审批策略（`approvalPolicy`）定义在 **AgentTemplate 层而非 skill 层**：不同 AgentTemplate 复用同一 skill 时可有不同审批策略；skill 只承载语义与脚本、不携带权限/确认字段（权限由 RBAC 决定，确认由 AgentTemplate 的 `approvalPolicy` + 简单 HITL 执行，阶段二收敛到 MCP Gateway）。模板的审批策略是**默认值**，实例可覆盖（见 §3.2）。有效 allowlist = 平台内置安全命令（kubectl 读动词 + 只读 shell 工具；平台代码内置，非模板 CR 携带）∪ 模板 `spec.allowlist` ∪ 实例自己的手写条目 ∪ 用户学到的授权（聊天里 allow-always）；四者恒取并集，实例只会增加、不能删减。

## 3.2 AgentInstance

用户按需创建 AgentInstance（一个用户对一个模板至多一个），保存受模板约束的用户配置和运行状态。平台自身不预建实例：没有实例就没有该用户的凭据。

```yaml
apiVersion: ai.cubestack.io/v1alpha1
kind: AgentInstance
metadata:
  name: zhang-wei-cubepilot
spec:
  owner: zhang.wei
  templateRef: cubepilot           # 引用模板名（不钉版；模板更新在下次 reconcile/重启时生效）
  selectedModel: platform/deepseek-v4-flash  # 模板里的一个模型 ref（覆盖 defaultModel）
  enabledSkills: [kubectl-platform, cluster-inspection]   # 启用的 skill 子集
  userInstructions: "回答尽量简洁，使用中文。"
  # approvalPolicy: None             # 可选：#120 起可覆盖模板默认（None | Allowlist | AlwaysAsk）；缺省 = 继承模板
  # allowlist: [{ pattern: helm }]  # 可选：实例自己的额外安全命令；空 = 不额外增加（恒与内置/模板/授权取并集）
  dataVolume: { pvc: pvc-zhang-wei-cubepilot }
  identity: { mode: user, principalRef: { userRef: zhang.wei } }
status:
  phase: Ready
  podName: agent-zhang-wei-cubepilot
```

可覆盖的字段：模型选择（`selectedModel`，从模板 providers 的模型 ref 里选）、skill 子集（`enabledSkills`）、`userInstructions`，以及审批策略覆盖（`approvalPolicy`，缺省空 = 继承模板默认）与自有 allowlist（`allowlist`，空 = 继承模板有效默认）。**通用继承规则（inherit-or-own）**：实例字段空/缺省 = live 继承模板默认（模板更新流入）；整表类字段（`enabledSkills`）在用户首次显式编辑时才物化为自有值，此后该字段权威、模板更新不再流入；文本类（`userInstructions`）天然隔离（追加在模板指令之后）。**`allowlist` 不是 inherit-or-own**：有效 allowlist = 平台内置 ∪ 模板 `allowlist` ∪ 实例自有条目 ∪ 用户学到的授权，恒为并集——实例条目为空表示「不额外增加」，非空也只是增加，实例无法删掉内置项，平台加固内置列表后也不需要用户做任何事；自有条目**只含 AgentView 手写的规则**（PUT 整表覆盖，须回传要保留的每一条），聊天里 allow-always 学到的授权不进实例 `spec`，而是记在每用户的 grants ConfigMap 里（学习结果是记录态，吊销只删该条授权，不动实例条目）。切换模型 = 改 `selectedModel` → 重新解析并注入（§4 配置注入）；skill 类变更靠文件监听热重载，其余配置变更不支持热重载时退化为重启 OpenClaw（会话与记忆在 PVC，不丢失）。`userInstructions` 仅追加用户偏好，最终指令由平台安全与执行约束、模板 `instructions`、用户指令依次组合；它不能删除、替换或降低模板中的安全边界、工具规则和身份限制，也不得扩大模板定义的能力或权限。

**实例开通（自服务）**：用户通过 Portal「Agent 配置」页或 `POST /api/v1/instances` 开通自己的实例（owner 恒为请求者，服务端强制，防越权；读列表同样只返回自己的实例）。重复开通幂等返回已存在实例，不重复拉起 Pod/PVC。operator 控制器负责后续生命周期（Pod/PVC/Service 创建与自愈），API 只写 AgentInstance CR。平台不预建实例，也没有用户名单：**实例本身就是开通动作**，身份只发给拥有实例的用户（谁能在页面上开通，谁就得到对应的 per-user 身份）。

## 3.3 模型 provider（内联，无独立 CRD）

不单独建 Model CRD：模型配置**内联在 AgentTemplate 的 `providers` 列表**。一条 provider 含 `name`（provider 名）+ `endpoint`（必填，OpenAI 兼容 base URL）+ `credentialRef`（可选，`LocalObjectReference`；不需要凭据的 provider 没有）+ `models`（它服务的后端模型 id 列表，至少一个，id 原样发给 endpoint，可含 `/`）。唯一的例外是 provider 名与 OpenClaw 内置 provider key（`anthropic`、`nvidia`、`xai`、`google` 等）完全同名时会继承该内置 provider 的 model id 归一化，发给 endpoint 的 id 可能被改写；不要这个效果就另取名（如 `nvidia-proxy`）。

- **provider 名**是 DNS-1123 label，承担两件事：网关 provider key 与模型 ref 的前缀。凭据 Secret 名后缀 `llm-<name>` **只对本 API（`/api/v1/llms`）创建的 provider 成立**：`credentialRef` 本身是任意 Secret 引用，内置 `platform` provider 指向的就是平台预建的 `cubepilot-llm`。它**与 `models` 里的 id 无关**：一份端点、一份凭据服务多个 id 时只写一条 provider，而不是每个 id 一条（后者在 id 含 `/` 时还会派生出非法的 Secret 名）。
- **模型 ref** 是 `<provider>/<modelId>`（如 `vllm/qwen3-32b`、`openrouter/anthropic/claude-sonnet-4.5`）：`defaultModel` 与 `AgentInstance.selectedModel` 存的就是它，选择即「哪个 provider 的哪个 id」。id 本身已带 `<provider>/` 前缀时，它自己就是 ref。
- 所有 provider 都是具体端点；`defaultModel` 从模板的模型 ref 里选默认，`AgentInstance.selectedModel` 覆盖。
- 网关配置（providers + allowlist + 网关 token）由 operator 从模板 providers + 凭据 Secret **声明式生成**，写入 `openclaw-config` Secret；不再由安装时环境变量决定。
- 加一个 LLM = 往模板加一条 provider（+ 需要凭据时一个凭据 Secret），Portal「LLM 配置」即可完成；给已有 provider 增加一个模型 id 只是改它的 `models` 列表。
- 多模型路由/模型目录治理是阶段二的事。

## 3.4 技能市场（Skill）

能力分两层：

- **generic**：平台内置的 kubectl 执行 + schema 发现，零登记，自动覆盖全部 CRD。
- **skill**：领域知识 + 受控脚本，是**多文件目录**（`SKILL.md` + 可选 `scripts/`、`references/`），经**技能市场**发布、一键安装到实例。

### 技能形态

skill = 一个目录（打包成 tar），`SKILL.md` 是入口：

```text
harbor/
  SKILL.md         # 用途、命令、示例
  scripts/         # 受控脚本（可选）
  references/      # 参考资料（可选）
```

### 技能登记（Skill CRD）

`Skill` CRD 登记「有什么技能、在哪、什么版本、谁可见」，内容在技能仓库（共享文件卷），不塞 CRD：

```yaml
apiVersion: ai.cubestack.io/v1alpha1
kind: Skill
metadata:
  name: harbor
spec:
  displayName: 镜像管理
  description: 查询 / 清理 Harbor 镜像
  visibility: Platform            # Platform | Tenant | User
  source:
    type: Path                    # Path | S3（判别字段；阶段二启用对象存储时用 S3）
    path: skills/harbor/v1.tar.gz # 仅 type=Path：共享文件卷内路径（相对挂载点），含版本号，不可变
    s3:                           # 仅 type=S3（阶段二）：对象存储寻址
      bucket: cubepilot-skills
      key: harbor/v1.tar.gz
    sha256: "..."                 # 与后端无关，内容校验/审计指纹，Portal 发布自动回填
status:
  phase: Available                # Available | Unreachable
  conditions: [...]
```

`source.type` 是判别字段（`Path | S3`），阶段一仅 `Path`；`path` 与 `s3` 是互斥臂字段，由 CEL 校验保证与 `type` 一致（`type=Path` 时必须有 `path` 且不能有 `s3`，反之亦然），非法组合被 API server 拒绝。`source.sha256` 可选：Portal 拖拽上传时后端自动计算回填；手动 `kubectl apply` 可留空，此时以 `path` 中的版本号作为审计标识、完整性校验交给共享文件卷传输层。

### 发布与安装

- **发布（模块/管理员）**：Portal「技能管理」页拖拽上传 skill 目录 → 后端打包写入技能仓库共享文件卷（先写临时文件再原子 rename）+ 建 `Skill` CRD。
- **安装（用户）**：Portal「技能市场」浏览搜索 → 点「安装」→ 后端把技能名加入该实例 `enabledSkills` → supervisor 经 internal API 拉取 tar 解压到 workspace/skills → OpenClaw 文件监听热加载。

技能仓库后端（共享文件卷 ↔ 对象存储）对 `Skill` CRD 与 pod 都透明：supervisor 一律经 internal API 取 tar，换后端只改 Service 侧的读取实现（切 `source.type` 为 `S3` 并填 `source.s3`），CRD、下发与热重载都不变。阶段二放开用户私有技能、需要对象级 ACL 时可切回对象存储，不影响 CRD 与热重载。

AgentTemplate 用 `skills: [...]` 声明默认启用，实例 `enabledSkills` 是用户启用的子集。阶段一只有平台级技能；用户私有技能（`visibility: User`）阶段二放开。

generic 是默认能力：执行以实例 owner 的最小权限凭据进行（RBAC 是授权边界），schema 发现见 §5.3；平台不必为每个新 CRD 登记工具。写操作是否需确认由 AgentTemplate 的 `approvalPolicy`（§3.1）决定。

## 3.5 TaskTemplate、Task 与 TaskRun

三者同构「模板 ≠ 实例 ≠ 执行」：`TaskTemplate` 定义「做什么」（参数化、可复用）；`Task` 定义「谁 + 何时做」（用户绑定模板与调度）；`TaskRun` 记录「这次做得怎么样」（一次不可变执行记录）。

```yaml
apiVersion: ai.cubestack.io/v1alpha1
kind: TaskTemplate
metadata:
  name: daily-inspection
spec:
  displayName: 每日集群巡检
  instruction: |
    以只读方式巡检集群（get/list/watch/logs）：检查节点 Ready 与压力、
    GPU 健康、异常 Pod、PVC 使用率与平台组件；异常附证据链并按 P0/P1/P2 分级；禁止写操作。
    巡检范围：{{scope}} 内的 {{target}}。
  paramsSchema:
    - { name: scope, default: all, enum: [all, node-pool, project] }
    - { name: target, default: all }        # node-pool / project 时指明是哪一个，all = 全部都查
  requiredPermissions: { level: ClusterRead }
  skills: [cluster-inspection]              # 声明任务所需 skill（执行时解析当前版本）
  defaultCron: "0 2 * * *"                # 创建向导的默认调度提示；以 Task.cron 为准
```

```yaml
apiVersion: ai.cubestack.io/v1alpha1
kind: Task
metadata:
  name: zhang-wei-daily-inspection
spec:
  owner: zhang.wei
  templateRef: daily-inspection           # 引用模板名（不钉版，下次执行用当前版本）
  params: { scope: all }                  # 只覆盖 paramsSchema 允许的参数
  cron: "0 2 * * *"                       # 空 = 永不自动触发，只能手动（没有独立的 trigger 字段：
                                          # 它可由本字段推出，两者不一致时会静默不触发）
  state: Enabled                          # Enabled | Paused（字符串枚举，不用 bool）
```

```yaml
apiVersion: ai.cubestack.io/v1alpha1
kind: TaskRun
metadata:
  name: zhang-wei-daily-inspection-20260820-020001
spec:
  creatorTaskRef: { name: zhang-wei-daily-inspection, uid: "…" }
  trigger: Cron                           # Cron | Manual —— 记录本次运行是怎么起来的；
                                          # 同一任务可定时也可手触发，故不可由 Task 推出
status:
  phase: Completed                        # Pending → Running → Completed / Failed
  startedAt: "2026-08-20T02:00:01Z"
  finishedAt: "2026-08-20T02:02:30Z"
  templateRevision: 7                     # 运行时解析：本次实际用到的模板版本
  skillRevision: 4                         # 运行时解析：本次实际用到的 skill 版本
  summary: { p0: 0, p1: 1, p2: 3 }
  content: "巡检报告全文……"
  error: ""                               # 失败原因
```

模板只回答「做什么」，调度与归属放在 Task 上。`templateRef` 只存名字、不钉版本，执行时解析当前模板（模板更新下次执行生效，不影响正在跑的一次）；因此 Task 上**不固化 skill 版本**——审计由 TaskRun 在运行时记录实际用到的 revision（见 §7）。`params` 只能覆盖模板 `paramsSchema` 允许的参数。阶段一每用户只有一个 `cubepilot` 实例，可从 `owner` 推导，故不写 `agentInstanceRef`（阶段二多 Agent 时再加回）。每次执行前，Scheduler 重新验证用户有效性与授权；失败时写入 TaskRun，不执行工具操作。

平台预置一组模板作为起点（bootstrap 按「没有就建」种下，已存在的 CR 不被覆盖，因此运维改过的模板不会被平台改回去）。带默认调度的自动跑，没有调度的（`cluster-health-check`、`model-deployment-check`）只能手动触发——它们本来就是「出事了」或「动手前」才跑的：

| 模板 | 用途 | 默认调度 | 依赖 skill |
|---|---|---|---|
| `daily-inspection` | 每日全量巡检：节点/Pod/存储/平台组件 + AI 智能巡检 | `0 2 * * *` | `cluster-inspection` |
| `cluster-health-check` | 现场定性排查：节点状况、控制面、异常 Pod、Warning 事件，只报当前有问题的 | 手动 | `cluster-inspection` |
| `gpu-inspection` | GPU 节点巡检：显卡清单、可分配 vs 已分配、device plugin 健康、卡位泄漏与硬件报错 | `0 3 * * *` | `cluster-inspection`、`kubectl-platform` |
| `inference-validation` | 推理服务端到端验证：引用解析、副本就绪、端点可达、真实请求 | `0 4 * * *` | `cubestack-platform` |
| `model-deployment-check` | 部署前预检：模型存储可达、RuntimeProfile 接受该模型、GPU 容量与配额 | 手动 | `cubestack-platform` |
| `resource-analysis` | 集群资源分析：各节点池余量、Top 消耗方、空占的 GPU、碎片化与趋势 | `0 8 * * 1` | `cluster-inspection`、`kubectl-platform` |

模板里声明的参数必须在 `instruction` 中以 `{{name}}` 出现：参数只在渲染时插值，没有占位符的参数等于向导上一个不起作用的下拉框。`defaultCron` 只是创建向导的默认值，留空即「只能手动触发」。

预置模板以 YAML 文件维护在 `internal/controller/presets/tasktemplates/`（一个文件一个模板，**文件名即 CR 名**），构建时嵌入、**严格解码**：字段名写错、键写重复都直接报错，而不是静默丢弃 —— 这是 Go 字面量原本由编译器给的保证，也是这次从代码改成文件的先决条件。`cubepilot/builtin` 等标签由加载器统一打，不写在每个文件里（「是否预置」是文件位置的性质，不是单文件的字段）。代价是文件形式多出一类 Go 代码不可能有的静默失败：**删掉一个文件照样构建成功，只是少一个预置**，所以有一份固定名单的测试盯着名单本身。

`gpu-inspection` 与 `inference-validation` 的方法写在 `instruction` 里，不为它们新立 skill。它们要做的事——先发现集群真正使用的显卡资源名、Quantity 是字符串不能直接求和、服务 `Running` 不等于在服务——是这两个任务自带的步骤，不是跨对话复用的领域知识。写在 instruction 里还有个实际好处：模板自足，判据不随「这个 skill 有没有被启用」漂移。代价是这两条 instruction 偏长，这个代价是明知接受的。新领域知识该进 skill 时仍然进 skill。

## 3.6 数据真源

| 数据 | 真源 | 说明 |
|---|---|---|
| AgentTemplate、AgentInstance、Skill、TaskTemplate、Task、TaskRun | CRD / 控制面数据库 | 声明配置、版本、生命周期、报告 |
| skill 内容（tar 包） | 技能仓库（共享文件卷） | 领域知识 + 受控脚本，经 Skill CRD 引用 |
| 会话、消息、记忆、Runtime 缓存 | 实例 PVC | Agent 私有数据，不复制到平台业务表 |
| 运行指标 | 监控模块 / 日志 | 阶段一预留、验收不要求 |
| 工具调用索引、确认决定、trajectory | —（阶段一不落） | 阶段二 MCP Gateway / 审计体系落地后引入 |

启动时，将 AgentTemplate、AgentInstance、Skill 合并为不可变 `ResolvedAgentConfig` 注入 Runtime（§4 配置注入）；模型 provider（名 + 端点 + 凭据引用 + 它服务的模型 id 列表）内联在 AgentTemplate.providers。PVC 不是配置真源。

## 3.7 工作区内容的归属与收敛

同一份 workspace 里有两方在写：平台渲染的内容（skill 目录、AGENTS.md 的托管段、`openclaw.json`）和 Agent 自己的内容（它有 `exec`，能写 workspace 里的一切）。判据只有一条：

> **带平台标记的产物归平台，每个 poll（默认 10s）与平台状态对齐；没有标记的归 Agent，平台不读、不写、不删。**

| 产物 | 平台侧真源 | pod 侧副本 | 对齐方式 |
|---|---|---|---|
| skill 目录 | Skill CR + 技能仓库 tar | `workspace/skills/<name>/` | 每 poll 比对**从 tar 推导的树指纹**，不符即重取重解压；解析身份（revision / tar 路径 / sha256）变化同样重取 |
| AGENTS.md 托管段 | 内嵌人设 + 解析出的 instructions | 两个标记之间 | 每 poll 与磁盘比对后重写 |
| `openclaw.json` | AgentTemplate.providers（平台渲染） | `~/.openclaw/openclaw.json` | 每 poll 读磁盘字节比对 |

支撑它的四条：

1. **信任锚只能来自平台侧**：`skills/<name>/.cubepilot.json` 只作归属记录与诊断，**只读它的存在性、绝不读它的值**——值写在 Agent 可写目录里，读它等于信一个可以被改写的东西。
2. **标记缺失本身算 drift**：平台会把归属记录重新写上，因此不存在"永久脱管"的目录。
3. **失败方向是"保留现状 + 下轮重试"**：仓库不可达时不清内容；技能装不上不阻塞网关启动；模板绕过 API 给出超预算内容时保留上一份好文件。
4. **预算两端口径一致**：API 校验的就是渲染端要写的那份（模板 + 用户合成后），因此 API 接受的一定能落地。

平台**不**承诺一致的三类，归 Agent：`SOUL.md`（语气）、托管段之外的内容、`USER.md`/`MEMORY.md` 以及 Agent 自建的 skill。平台换代对它们不生效——这与 OpenClaw 自身的语义一致（SOUL/MEMORY 属于 Agent，服从更高优先级的指令）。

已知边界：收敛窗口是一个 poll（不是实时）；平台 skill 文件在 pod 内为只读（`0444`，tar 携带嵌入源的 mode），Agent 需先 `chmod` 才能改，而文件 mode 不参与判据（只 chmod 不算 drift、chmod 后改内容算）；平台 skill 名优先，Agent 自建目录与之同名时会被平台覆盖。

完整论证与取舍见 `docs/superpowers/specs/2026-09-24-workspace-artifact-ownership-design.md`。

---

# 4. Runtime Adapter

平台仅依赖以下窄接口。当前只实现 `OpenClawRuntime`；OpenClaw 的 session、配置文件和原生事件不会泄漏到 Service、Scheduler 或 Instance Manager。

```ts
interface AgentRuntime {
  start(config: ResolvedAgentConfig): Promise<void>
  stop(): Promise<void>
  chat(request: ChatRequest): AsyncIterable<AgentEvent>
  runTask(request: TaskRequest): AsyncIterable<AgentEvent>
  updateConfig(config: ResolvedAgentConfig): Promise<void>
  health(): Promise<RuntimeHealth>
}
```

统一事件：`message_start`、`agent_thinking`、`message_delta`、`text_replace`、`narration`、`tool_call`、`tool_result`、`confirm_pending`、`confirm_resolved`、`message_done`。

其中 `narration` 承载 agent 在工具之间说的话（"发现了什么、接下来做什么"）：网关的 `chat` 通道按设计**只发最终答复**，解说由网关自己改写为 `agent` 通道上的 `stream=item, kind=preamble` 事件（控制台 UI 读的就是它），投影器把它接成 `narration`。`text` 是整段快照、按 `blockId` 替换，且与答复字段严格分开——答复的三处既有语义（stopped 轮次判定、answer panel、"Final result" 标签）都只认 `text`。

`ResolvedAgentConfig` 包含模型 ref（`<provider>/<modelId>`，来自内联 provider 清单）、系统指令、启用的 skill 列表、用户身份、凭据挂载位置、PVC 路径；不包含明文密钥。

Go 实现中的完整 `AgentRuntime` 组合 `LiveTurnRunner`、`OneShotRunner` 与 `SessionReader` 三个语义面；新增 runtime 只需实现该完整契约，不依赖 OpenClaw 协议。传输按交互语义而非“形式统一”选择：Portal 交互聊天由 OpenClaw adapter 通过 gateway protocol WebSocket 发起并订阅，文本、工具事件、确认和终态共用同一有序实时通道；定时任务是只需要最终结果的 one-shot 调用，保留 OpenAI-compatible HTTP/SSE；session 列表与历史是无状态只读查询，保留 HTTP。生命周期由 operator/K8s 负责；OpenClaw 进程负责对话/规划/汇总、加载 skill、exec kubectl（§5）。

**配置注入**：resolve 在服务侧，落盘在 Pod 侧；resolved config 只有一个契约 `ResolvedAgentConfig`，渲染后的网关配置与 skill tar 作为独立载荷经 internal API 一并提供。

- **operator**：创建、更新、自愈 Pod / Service / PVC 与每用户身份，并从 AgentTemplate 渲染共享的网关配置 Secret（providers、模型白名单、网关 token）。
- **CubePilot Service**：`Instance Manager → resolver` 把 AgentTemplate + AgentInstance + Skill 合并成不可变 `ResolvedAgentConfig`，连同渲染好的网关配置与 skill tar 一起挂在 internal API 上（`/internal/agents/{user}/config`、`/internal/gateway/config/{user}`、`/internal/skills/{name}/tar`），仅集群内可达。
- **Pod（supervisor，pid 1）**：轮询 internal API 拿配置，写 `openclaw.json` 与 `AGENTS.md` 托管段、把 skill tar 解压到 `workspace/skills`，每个 poll 校验并收敛（§3.7），并启动、守护 OpenClaw 网关子进程。
- **变更生效**：网关自己 watch `openclaw.json` 并重扫 workspace 的 skill 目录，所以配置与 skill 变更由网关热重载——supervisor 不因配置变更重启它，只在网关子进程崩溃时重新拉起（会话/内存在 PVC，不受影响）。

supervisor 不是 sidecar：它就是 Pod 的主进程，因此不必把 CRD 读权限发给每个 Pod，也没有每 Pod 一个 watcher——resolve 由 Service 一处负责。曾考虑的备选形态是"sidecar watch CRD 自解析"，它需要给每个 Pod CRD 读权限和一个 watcher，且与 Service 的实例视图重复，未采用。

---

# 5. 工具执行与确认（简单 HITL）

## 5.1 定位

阶段一工具 = OpenClaw 原生 skill + exec kubectl。执行以用户最小权限凭据，RBAC 是最终授权边界。写操作加**尽力而为的简单 HITL**——靠命令匹配（动词/资源白名单或规则）命中即暂停确认，不保证防住所有变体（如 `kubectl delete pod -n ns` 写成 `kubectl delete -n ns pod` 可能匹配不上）。

```text
OpenClaw skill ──► exec kubectl ──► 命令匹配（简单 HITL）──► 命中 → 暂停确认 / 未命中 → 直放
                                     RBAC 兜底（最终授权边界）
```

阶段二：MCP Gateway 统一执行（受控执行、完整 HITL、审计），替换简单 HITL，中间不建过渡组件。

## 5.2 执行约束

- 加载平台内置 generic 工具，以及 AgentTemplate 声明的 skill（技能仓库）。
- Kubernetes 调用使用实例所有者的最小权限凭据，禁止集群管理员凭据。
- RBAC 和资源归属校验是最终授权边界。
- 读操作直放；写操作命中确认规则即暂停确认（简单 HITL，尽力而为，未命中直放）。
- 读操作直放；写操作及未命中 allowlist 的命令在 interactive 会话命中确认即暂停（`Allowlist` 默认）。审批策略由 AgentTemplate 的 `approvalPolicy`（§3.1，`None | Allowlist` 默认 `| AlwaysAsk`）决定，实例可覆盖；`AlwaysAsk` 只把门槛抬到 interactive 会话内全部询问，`task-*`/`inspect-*` 等非 interactive 会话一律不 gate。

## 5.3 通用资源发现与执行

执行走 kubectl：OpenClaw exec kubectl（用户 kubeconfig，RBAC 兜底），写操作加简单 HITL。

schema 发现：runtime Pod 挂**两个 kubeconfig**——用户 kubeconfig（操作）+ 平台只读 CRD kubeconfig（读 schema）。内置一个 skill 教 LLM：查 schema 用 `kubectl --kubeconfig=<只读CRD路径> get crd <kind> -o yaml`（或 `explain`），其余操作一律用默认用户 kubeconfig。

资源类型列表由 LLM 用 `kubectl api-resources` 发现；字段校验由 API server 在 apply 时完成（可先 `--dry-run=server`）。skill 提供领域知识与脚本，不替换执行器。

---

# 6. 身份、凭据与隔离

当前只支持**用户身份**：AgentInstance 的 `owner` 与 `identity.userRef` 必须一致，执行（exec kubectl）使用该用户派生的最小权限凭据。

- 用户被禁用、权限回收或凭据轮换时，Instance Manager 更新或撤销实例挂载的凭据。
- TaskRun 在运行前再次校验身份和授权，不依赖创建任务时的权限。
- 凭据由平台托管为 Secret，以文件挂载或短期令牌注入 Pod；Template、Instance、PVC 和审计记录中不存明文密钥。
- 模型 provider 的端点与凭据内联在 AgentTemplate 的 `providers` 里（每条含 endpoint；credentialRef 可选，不需要凭据的 provider 没有），凭据引用 Secret、不落明文。用户自带模型凭据属于扩展项。
- 每实例独占 Pod 和 PVC，使用非 root、`readOnlyRootFilesystem`、`seccomp RuntimeDefault`、`drop ALL capabilities`、资源限制；egress 白名单延后（依赖 CNI 网络策略，模型端点需按实例动态放行）。

当前实现的信任边界、授权路径与未落地能力见 [security-model.md](./security-model.md)。

---

# 7. 定时任务与报告

Scheduler 只负责触发与记录，不拥有用户资源权限。

1. 到点后读取 Task，解析 `templateRef` 指向的 TaskTemplate 与当前 skill，并检查 owner 状态。
2. 确认实例可用，调用 `AgentRuntime.runTask`。
3. Runtime 通过 skill + exec kubectl 执行 generic 工具及模板声明的能力（按当前版本）。
4. Scheduler 以平台身份写入 TaskRun；Runtime 不需要 CRD 写权限。

TaskRun 至少记录：Task UID、AgentInstance、Template revision（运行时解析）、开始/结束时间、状态、报告摘要、证据引用和失败原因。完整私有会话仍保留在 PVC，需要长期留档时显式导出。

---

# 8. 观测与扩展边界

## 8.1 观测

可观测性非当前重点，代码预留即可（以下为预留清单）：

- 健康检查：Service、Instance Manager、Scheduler、Runtime。
- 实例指标：启动耗时、就绪率、重启次数、PVC 使用率、并发会话数。
- Agent 指标：首 Token 延迟、完成延迟、模型调用量、工具成功率、确认等待时间。
- 故障隔离：单实例、PVC 或 LLM 失败不得阻塞其他用户或 CubeStack 控制面。

## 8.2 可扩展而不推翻核心的能力

| 扩展 | 保持不变的边界 |
|---|---|
| 第二个 Runtime | 实现 `AgentRuntime` 与统一 `AgentEvent` |
| 外置 MCP Gateway | 实现统一执行边界（受控执行 + 完整 HITL + 审计），skill 语义不变 |
| 用户自建技能 | 阶段二放开 `visibility: User`，用户发布/安装私有技能 |
| 用户自建 Agent | 新增可版本化 Template 和 owner，不改变 Instance/PVC/Executor 模型 |
| 服务身份 | 扩展 identity 与凭据派生，仍由 Executor 执行前授权 |
| 外部下游 | 新增专用 skill/Executor，不将业务逻辑写进 Runtime |
| 模型目录 / 多模型路由 | 阶段二引入独立模型目录与路由，不改变 `AgentRuntime` 接口与 `AgentEvent` 契约 |

## 8.3 待验证项

- OpenClaw 事件与任务执行接口的稳定性；skill 热重载（文件监听）需集成验证。
- 简单 HITL 的命令匹配规则覆盖率（尽力而为，接受漏网）。
- 用户最小权限短期凭据的生成、轮换和撤销。
- PVC 容量、水位清理与实例重建后的会话恢复。

## 8.4 实现状态与已知取舍

实现与设计的对比（阶段一落地记录）已移至独立文档 [implementation-status.md](./implementation-status.md)。

---

# 9. 演进方向

本设计刻意不把「Agent 云」作为当前架构前提，但保留通往它的路径。CubePilot 的战略方向是
「给 AI 提供算力 → 给 Agent 提供云（Cloud for Agents × Agents for Cloud）→ Agent-Native Cloud」，
本设计是这条线上的第一站。

```text
现在（本设计）：内置 cubepilot 模板，用户按需实例化
    平台能力 API 化，Agent 只做理解、规划、汇总；平台负责执行、授权、记录。
    │
    ├──► 阶段二：Agent 一等对象落地
            Agent / AgentInstance 版本化 · 用户自建 Agent（配置托管）
            Registry 审核发布 · Tool Gateway 统一 Policy/HITL · service 身份
    │
    └──► 阶段三：平台化与智能演进
            代码托管（container）· Agent Evaluation · 多 Agent · 模板市场
```

**关键认知：两层架构是「往哪去」，不是「现在建什么」。** 本设计已经把「与具体 Agent 无关」的部分
收敛为稳定接口——`AgentRuntime`（§4）、统一 `AgentEvent` 契约、`ResolvedAgentConfig`。
未来引入第二个 Agent、第二个 Runtime、集中 MCP 网关，都是在这些接口上的加法实现（§8.2），不重建核心对象模型。

用户自建 Agent 与内置 cubepilot 的能力差异 = Agent 定义（tools / instructions / identity）的差异，
而非平台能力的差异；平台层新增任何能力，内置与自建 Agent 同时受益。这一演进不改动本设计的接口。

---

# 附录 A · 能力与 skill 细节

正文 §3.4 已给出能力骨架，此处补充与阶段一实现相关的细节，作为参考而非独立规范。

## A.1 模块负担递减

| 层 | 是什么 | 谁提供 | 模块要做什么 |
|---|---|---|---|
| generic | kubectl 执行（受控）+ schema 发现 | 平台内置 | 零登记 |
| skill | 领域知识 + 受控脚本（SKILL.md 目录，经技能市场发布） | 模块提供 | 写 SKILL.md（+ 脚本）并发布 |

## A.2 加载策略（缓解工具爆炸）

```text
① group 分片：Agent 声明 groups + RBAC 过滤，上下文只放需要的模块
② 操作分片：读（get / list）常驻；写（create / delete / update）按需加载 + 默认确认
③ 发现兜底：schema 动态发现（阶段一只读 CRD kubeconfig / 最终 describe-kind），长尾 CRD 即用
```

---

# 附录 B · 安全清单

正文 §6 是当前阶段（用户身份）的规范安全设计；下表为阶段二/三相关完整清单，作为演进检查表。

| 维度 | 设计 | 阶段 |
|---|---|---|
| 身份与授权 | Keycloak OIDC 鉴权；工具资源归属复用平台 RBAC；Agent 定义/实例 owner 与身份派生关系可审计 | 一（OIDC）/ 二（Agent 维度） |
| 凭据最小化 | 实例仅持声明且经授权的类型化凭据；定期轮换、失效即时吊销；禁止集群管理员凭据 | 一 |
| 物理隔离 | 一实例一 Pod 一 PVC；内置与自建 Agent 数据互相隔离 | 一 |
| Prompt 注入防护 | 用户输入与系统指令区分；工具返回作数据不作指令；高危操作须确认 | 一 |
| 实例最小权限 | 非 root、seccomp RuntimeDefault、drop ALL capabilities、readOnlyRootFilesystem、资源限制（egress 白名单延后） | 一 |
| 确认护栏 | 阶段一简单 HITL（命令匹配、尽力而为）；阶段二完整 HITL（本人确认、拒绝/超时 fail-closed、不重试被拒） | 一（简单）/ 二（完整） |
| Agent 配额 | 每用户 Agent 数 + 全平台实例数上限；超限拒绝创建 | 三 |
| 自定义 Agent 边界 | 阶段二配置托管（工具来自技能市场）；阶段三代码托管需镜像审核 + 强化沙箱 + 评测 | 二 / 三 |
| 模型凭据 | 平台外端点 API Key 平台托管、不落明文；共享凭据记录使用方审计；egress 白名单 | 二 |
| 限流防滥用 | 按用户 / Agent / 工具 / LLM 维度限速 | 三 |

---

# 阶段一交付清单

## 要完成的需求

阶段一完成后，用户能通过智能助手，用**自然语言管理 CubeStack 资源**——创建开发环境（DevEnvironment）、部署推理服务（InferenceService）、查异常 Pod / GPU 状态、巡检集群等，全程以用户最小权限执行、越权被 RBAC 拒绝。

| 需求 | 内容 | 达到的效果 |
|---|---|---|
| 对话闭环 | Portal 对话（各页浮窗 + 独立 tab，session 全局统一）+ SSE 流式 | 用户在任意页面唤出助手，自然语言对话、流式看到回答与工具调用 |
| 每用户实例 | 一个 `cubepilot` 模板，每用户一个 Pod + PVC | 用户间物理隔离；会话/记忆跨重启保留 |
| 平台资源操作 | OpenClaw skill + exec kubectl（用户最小权限 + RBAC 兜底）+ schema 发现（两个 kubeconfig + 内置 skill） | **自然语言创建 DevEnvironment、部署 InferenceService、查异常 Pod / GPU / 资源状态**，越权被 RBAC 拒绝 |
| 简单 HITL | 写操作命令匹配命中即确认（尽力而为，不保证防住变体） | 常见写操作（如 `kubectl delete`）有确认，变体可能漏网（接受） |
| 定时巡检 | TaskTemplate/Task/TaskRun，预置一组巡检与检查模板（见 §3.5） | 每日自动出 P0/P1/P2 巡检报告，附证据链；GPU 巡检、推理服务验证、升级前检查按需触发 |
| 技能市场与配置注入 | skill 经技能市场发布/安装（Skill CRD + 共享文件卷）；提示词/模型注入配置 | 模块发布技能、用户一键安装；改模型/提示词即时生效 |

## 阶段一明确不做（缺口，待后续阶段补）

- MCP Gateway（统一执行边界 / 完整 HITL / 审计）——阶段二；
- trajectory / 工具调用索引 / 确认决定——阶段二；
- 可观测性验收——代码预留即可；
- Model CRD——模型 provider 内联在 AgentTemplate.providers（支持外部端点）；
- 用户自建技能（`visibility: User`）——阶段二；
- 多 Runtime、Agent 市场、用户自建 Agent、service 身份、RAG、长期记忆、多模态、多模型路由。

## 验收锚点

1. Portal 里（浮窗或独立 tab）用自然语言创建开发环境 / 查异常 Pod，Agent 以用户最小权限执行，越权被拒；
2. 每日自动出巡检报告，异常附证据链并按 P0/P1/P2 分级；
3. 每用户会话/记忆互相隔离，实例重建不丢；
4. 常见写操作（如 `kubectl delete`）触发确认。
