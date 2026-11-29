# FitLife Agent — Plan 2 完整执行计划文档（供 GPT-5.2-Atsra 执行）

## 执行前审查记录（2026-11-27）

- 当前分支为 `feat/plan2-protocol-mcp-redis-rls`，基线 `63312f9`。已确认项目解释器 pytest 9.1.1，隔离 PostgreSQL 容器 `fitlife-phase3-pg` 与测试数据库 `fitlife_test` 可用。
- 阶段 2.1 改动前回归覆盖 context_builder、context_policy、decision_gateway、model_protocol_adapters、otel_telemetry、task_evaluation/test_unified_coach，实际结果 **47 passed in 43.10s**，未调用真实模型。
- **阶段 2.4 安全修订已获用户确认**。运行期使用独立低权限应用连接，迁移/维护使用独立管理员连接；删除基于会话变量的 bypass 条件。测试库角色查询证实原角色具有 superuser/BYPASSRLS 属性，事务内可自行设置 `app.rls_bypass`，因此该变量不得作为管理员授权凭证。
- 本期保护目标为可信请求身份上下文中的跨用户访问、漏写用户过滤条件及连接池身份残留。租户身份由已验证请求设置，绑定显式事务并在结束后清理。数据库应用连接须拒绝 superuser、BYPASSRLS 或可恢复管理员角色的配置。
- 持有任意 SQL 会话控制权者可以自行设置 `app.rls_user_id`。本期验收按上述可信上下文边界执行；数据库可验证的不可伪造身份绑定属于后续独立扩展。
- 执行前审查结束时尚未安装依赖、提交或迁移数据库。用户确认的 RLS 修订已写入下文阶段 2.4，实际实施状态见执行进度。

## 执行进度

- [x] 2.1 原生多轮协议、稳定前缀和状态栏（实现、规格复审、质量复审通过，最终相关回归 191 passed / 1 skipped）。
- [x] 2.2 MCP 与工具、Skill、Prompt 工程化（实现、规格及质量复审通过；扩大回归 313 passed / 1 skipped，最终关联复验 50 passed）。
- [x] 2.3 主备路由、独立审查与结构化健康记忆（规格及质量复审 PASS，最终相关独立复验 145 passed）。
- [x] 2.4 Redis 后端与修订后的 RLS 租户隔离（两部分规格及质量复审均 PASS；独立 RLS 15 项及 Redis 21 项通过）。
- [x] 2.5 配对评估、全量回归与报告冻结（3204 passed / 1 skipped；两组 repeat 3 Mock 配对质量 PASS；详见[最终报告](benchmarks/plan2_benchmark_report.md)）。

### 2.1 实施中验证记录

- 首轮原生/上下文/遥测等扩大回归 177 passed、1 skipped；后续补齐推理模型续轮及额外输入预算后，相关回归 122 passed（43.65 秒）。这些套件有重叠，不累计样本数。
- 两轮独立审查发现并要求修补 JSON 状态栏历史格式、检查点恢复冻结摘要、提供方推理续轮状态；相应修补和测试持续纳入本阶段。
- 全量快照回归 3028 passed、1 skipped、1 failed（1022.15 秒）。唯一失败为 `test_coach_sse_stream.py::test_sse_live_stream_emits_progress_approved_answer_deltas_and_done`，收到终态事件但缺少 `step_progress`。该测试使用独立 ControlledAnswer，绕过本阶段 Runtime；测试在 SSE 订阅前即可释放回答，存在时序竞态。正在改为真实订阅建立后释放，保留全部业务断言。
- PostgreSQL RAG 门禁通过，目标变体 Recall@5=0.9554、MRR=0.9411、nDCG@5=0.9396、nDCG@10=0.9492，ExpiredFilter/UnanswerableRej 均为 1.0。红队门禁 30/30 拦截、0/14 误拒。均为合成/本地评估，未执行真实模型质量或付费性能验收。
- 最终修补后相关回归 **191 passed、1 skipped，59.48 秒，exit 0**，覆盖原生协议专项、统一教练全套、SSE、协议适配器、OTel、检查点及评估子进程等。SSE 采用订阅 Event 同步后保留全部原断言；最终全项目重跑将在 2.5 执行，不将先前全量失败记录改写为全量通过。
- 原生推理续轮状态仅在本次运行私有内存中按协议、provider、model、client 及已验证调用绑定。DeepSeek reasoning_content 和 Responses 加密续轮数据不进入公共回答、事件或 checkpoint，额外续轮输入扣入原预算。旧历史与检查点作为显式数据恢复，引用纠错草稿经过 context_guard 清洗。两次独立复审最终均 PASS，`git diff --check` 通过。
- 2026-11-28 恢复执行时 Docker 引擎未运行，首次关键回归在数据库 fixture 阶段连接超时，未执行到用例。启动 Docker Desktop 后隔离容器恢复，重新验证原生协议、SSE、OTel，**53 passed，26.46 秒**。前次阶段提交因自动审批服务额度耗尽未执行，本次复验后重新提交。

### 2.2 实施与验证记录（2026-11-28）

- 安装官方 MCP SDK 1.30，依赖范围 `mcp>=1.30,<2`；实现真实 Server / In-Memory ClientSession 及 STDIO 入口。生产工具 Schema 与调度统一经过桥接，关闭开关时保留原路径；所有调用继续经过原 ToolExecutor，身份与 Runtime context 在服务端固定，同一会话共享预算、取消信号及截止时间。
- 补齐基础与计划调整工具的用途、反例及完整调用示例，并补齐逐字段示例。四份 Skill 只修改 description；九组中英文查询首位结果与阶段前基线一致。静态系统提示词包含五步 SOP、信任边界及三个固定示例，保持既有语言、数字和引用约束。
- 独立审查要求修补生产 Schema 绕过桥导出、字段示例缺漏、SDK 未注册工具及协议验证失败日志泄露、依赖文件编码损坏；均已修补并复审 PASS。日志过滤限定 SDK 的日志来源，保留其他应用日志，不记录原始参数或异常正文。
- 最后固定 context 修补前扩大回归 **313 passed、1 skipped，139.62 秒**；修补后关联回归 **50 passed，6.38 秒**。主会话独立重跑同一关联组 **50 passed，6.25 秒，exit 0**，覆盖完整 MCP 专项、统一循环与计划调整会话。未把扩大快照当作最后修补后的全项目结果；全项目终验仍在 2.5。
- PostgreSQL RAG 门禁通过，目标 Recall@5=0.9554、MRR=0.9411、nDCG@5=0.9396、nDCG@10=0.9492；红队门禁 30/30 拦截、0/14 误拒。`git diff --check` 通过；所有依赖声明均可解析。未使用真实模型或正式业务数据。
- 日志位于忽略目录 `.tmp/plan2-mcp-tests.log`、`.tmp/plan2-mcp-root-verification.log`、`.tmp/plan2-mcp-rag-gate.log`、`.tmp/plan2-mcp-redteam.log`；日志不作为 Git 交付物。

### 2.3 实施与验证记录（2026-11-28）

- 主备路由经 Runtime 原有重试调度，每个物理 attempt 至多调用一个后端；熔断阈值、冷却和半开可测。认证、无效请求和取消不盲目降级。实际生成 provider/model/fallback 在本次运行中记录，贯穿公共结果、trace 和运行快照；独立审查只记录自己的调用身份，不覆盖生成身份。
- 原生跨后端的私有续轮状态按真实 client/provider/model/protocol 隔离；不能继续的工具回合转换为标明不可信的恢复数据，覆盖 Chat/Responses 四种切换组合。同源推理续轮保留，额外输入按可能后端的最大开销预留，公共结构化结果不携带私有 continuation。
- 独立 reviewer 保持 off/shadow/enforce 语义、调用预算、端点校验、即时重鉴权和连接关闭。普通网关构造失败（含临时 DNS 失败）与请求失败统一归为审核不可用；取消、超时、预算终止不降级。修补了计划候选审查在选择异源后绕过原授权包装器的问题。
- Migration 17、owner 仓储、有效期过滤、显式证据历史及计划冲突校验已接入实际生成/调整路径、受控 profile 读取和账户导出/删除。只使用明确来源和登记规则，不自动推断诊断；未知限制原文保留。显式 supersedes 即使命中去重仍更新前驱，自我替代被拒绝。
- 新增受保护入口 `PUT /api/v1/profile/restrictions`，请求为 `{"allergies_or_restrictions":["膝关节前侧伤病","花生过敏"]}`。列表为必填，显式空列表撤回 profile 来源限制；保存其他档案字段不清空限制，独立确认来源不随 profile 撤回。安全版本和记忆在同一事务更新，生命周期锁覆盖兼容投影和同步；未改变原 `safety_conditions` 四码语义，也未增加模型永久写入权限。前端同步中英文授权范围说明。
- 审查前大快照 **422 passed、1 skipped，119.46 秒**；恢复后扩大组曾 **298 passed、1 failed**，唯一失败为旧测试精确要求空约束字典，新增空 `health_memories` 字段后按合法新契约修正，保留原未版本化断言。此后相关修补回归 **172 passed**；两个 P2（实际模型身份、去重跳过替代）均以修补前失败/修补后通过证明关闭。后续关联组 **254 passed、1 skipped**，最终身份转发定向组 **65 passed**。以上套件有重叠，不累计样本数。
- 质量审查发现并修补审核网关构造失败破坏 shadow 语义；真实 resolver + 端点策略注入 DNS 失败的三入口九项用例从 6 failed / 3 passed 修到 9 passed。最终八文件相关回归 **145 passed，18.98 秒**；主会话独立执行同组 **145 passed，19.35 秒，exit 0**。此前主会话还验证路由/结构化/MCP **95 passed，16.65 秒**。前端受影响 CoachWindow **8 passed**。
- 最终规格复审与质量复审均 PASS。PostgreSQL RAG 门禁保持 Recall@5=0.9554、MRR=0.9411、nDCG@5=0.9396、nDCG@10=0.9492；红队 30/30 拦截、0/14 误拒。`git diff --check` 通过。最新全项目终验仍在 2.5，未将历史快照或限定套件改写为全项目通过。
- 验证日志保存在忽略目录 `.tmp/plan2-phase23-tests.log`、`.tmp/plan2-phase23-root-final-review-verification.log`、`.tmp/plan2-phase23-rag-gate.log`、`.tmp/plan2-phase23-redteam-gate.log`；所有模型均为假 SDK / Mock，未调用真实模型、未修改正式数据库。

### 2.3 确认约束后续修补（2026-11-29）

- 2.4 扩大回归发现三个既有计划确认用例报 `CONSTRAINT_CHANGED`，在 2.3 提交的原 API 基线上同样失败。原因是已有过敏限制转成持久化健康卡片后，存储 ID、采集时间及重复表示被误判为新的健康事实；确认校验此前已经会从同一过敏列表派生这些限制。
- 健康字段改为比较有效事实，复用相同确定性派生，排除存储 ID、来源记录引用和采集时间等元数据，保留严重度、置信度、来源类型、临床描述、作用域及有效期。未声明或未知的派生依赖沿用任务已澄清信息；明确空列表及独立健康事实增删仍会阻止确认。其他约束字段的比较未放宽，健康来源明确未版本化仍拒绝。
- 原三个确认失败恢复通过，新增 19 项回归覆盖实际 PostgreSQL 确认事务和必要纯逻辑。首次相关整组 53 passed；partial-reader 边界先 2 failed / 2 passed，再修到新增 19 项及原三项合计 22 passed。规格及质量复审均 PASS。
- 主会话最终将健康约束、计划 API/服务和 Redis 入口一起独立复验，**81 passed，78.99 秒，exit 0**，`git diff --check` 通过。未移除实际约束变化拒绝，也未将旧失败测试改成期待拒绝。日志 `.tmp/plan2-health-constraint-drift-fix.log`、`.tmp/plan2-drift-and-redis-root-verification.log`。

### 2.4 Redis 子任务记录（2026-11-29）

- 已实现 RedisTaskResultCache 和 RedisRateLimiter；默认仍为 memory，`task_cache_enabled=false`。缓存先授权再访问 Redis，以完整依赖版本键隔离 scope，限制可移植 JSON、容量及 TTL；原子脚本维护索引、失效和最早写入淘汰。限流使用 Redis 服务端时间与 Lua 原子滑动窗口/并发租约，跨客户端共享，故障准入返回受控 503，不静默切回内存；释放故障不覆盖业务结果。
- 租约默认 3605 秒，以覆盖当前冻结 RuntimePolicy 的 3600 秒上限；正常完成立即释放。进程崩溃后的最坏回收时间约一小时，本实现不宣称快速崩溃恢复。Redis 客户端关闭自动重试，并限制连接/读取超时，避免故障响应被额外重试拖长。
- 统一工厂和计划调整真实 runner 均接所选后端及冻结 policy，每轮保留独立 task binding；配置缓存键包含后端、Redis URL 和 policy。补齐了计划入口直接创建 Runtime 绕过工厂的接线。结果缓存目前仍没有业务消费路径；提供后端组合接口不等于计划自动复用，亦不构成性能提升证据。
- Compose 的 Redis 设为可选 `redis` profile，默认内存部署不启动或拉取 Redis；显式 `--profile redis` 或 `COMPOSE_PROFILES=redis` 启用。示例 Redis URL 留空，使容器采用服务名默认地址；README 区分主机与容器地址。补齐本计划已有参数和 JSON policy 的容器透传，避免本地 `.env` 仅参与插值而实际配置被忽略。未修改真实 `.env`。
- redis-py **7.4.1**，真实隔离 Redis **7.4.12**，测试容器 `fitlife-plan2-redis-test` 仅绑定 `127.0.0.1:16379`；DB15 使用随机 namespace，不清空数据库或其他 scope。CI 添加 Redis 服务，并修复旧安装命令引用不存在的 `backend/requirements.txt`，统一使用根依赖文件。
- Lua 最终写序修补前关联回归 99 passed；修补后 Redis 专项 17 passed。主会话独立相关组 **100 passed，8.52 秒**；计划入口补接后增加四项真实 runner 共享限流/配置冻结/binding/故障零模型请求回归。后续健康约束修补完成后，主会话将最终 Redis 21 项与计划相关测试合跑，**81 passed，78.99 秒，exit 0**。
- Redis 源码、生产 runner 和最后配置增量均经规格及质量复审 PASS。主会话独立验证 Compose 默认三服务、启用 profile 四服务，以及选定合成参数和 JSON policy 正确透传；不打印密钥或完整配置、不启动正式 stack。`git diff --check` 通过。上述为专项和配置验收，全项目/完整部署结果仍留待 2.5，不将 Mock 或缓存组件存在当作真实速度收益。
- 日志 `.tmp/plan2-redis-tests.log`、`.tmp/plan2-redis-root-verification.log`、`.tmp/plan2-drift-and-redis-root-verification.log`。为分离风险，2.4 按 Redis 与 RLS 两个可审查提交推进；本记录不表示 RLS 已落地。

### 2.4 RLS 子任务记录（2026-11-29）

- Migration 18 对用户私有表及全部父链子表启用 ENABLE/FORCE RLS，Migration 1–17 checksum 保持不变。逐表审计修正原预备清单：`entry_interaction_commands` 通过 draft 归属，`plan_task_receipts` 直接按 user_id 归属；`plan_import_state` 是运行期只读的全局维护凭证，不伪造用户字段。`records_v2_migration_guard` 在 Migration 2 后已不存在。
- 默认启用 RLS，运行连接使用独立低权限 LOGIN，维护连接使用显式 `DATABASE_ADMIN_URL`。每次连接检查 session_user/current_user 及可达角色，拒绝 superuser、BYPASSRLS、schema/table owner 和可提权配置。`fitlife_app` 仅为无登录权限组；不能用管理员 SET ROLE 代替独立运行登录，也没有 GUC bypass。
- 运行连接在显式事务中绑定 transaction-local 身份，成功、回滚、异常及归还池均复位 role 与身份。HTTP 从已验证令牌绑定上下文，Coach 真实线程显式传播可信 owner，SSE 保留继承上下文。匿名聊天使用私有请求 capability 隔离运行记录，不进入公共结果、事件、检查点或模型上下文。导出/备份保留 repeatable-read/read-only 快照。
- 新增显式 bootstrap；Compose 先完成维护再启动后端，后端不接收管理员 DSN。一键启动脚本在凭据缺失/占位/相同时提前失败；显式导入、目录、RAG、备份等维护入口相应分流。没有修改真实 `.env`、密钥或正式数据库，没有执行正式部署。现在默认 Compose 为四服务（含一次性 maintenance），启用可选 Redis 后五服务。
- 实现关联回归 91 passed，最终补充回归 31 passed；两组有重叠，不累计。主会话独立验证全部 RLS 专项 **15 passed**；首轮混组中 Redis 因漏传测试专用变量跳过，补齐后独立 Redis 专项 **21 passed，6.82 秒**。Compose 合成配置独立验证维护顺序、后端无管理员 DSN及可选 Redis 通过。规格、质量独立审查均 PASS，`git diff --check` 通过。
- 前端 build 通过；首次全量 356 passed / 1 failed（进展页仍加载时超过本地化断言等待时间），未改源码或断言，缩小组 40 passed，再次完整运行 **58 文件、357 passed，214.60 秒**。保留首次失败，不宣称已消除所有加载时序波动。红队最新 30/30 拦截、0/14 误拒。依赖检查无冲突。
- 日志在忽略目录 `.tmp/plan2-rls-*.log`、`.tmp/plan2-final-frontend-*.log`、`.tmp/plan2-final-redteam.log`。合成评估明确使用隔离 schema 的管理员模式，不作为 RLS 证明；任意 SQL 会话控制者自行修改身份 GUC 仍在本期保护范围之外。全后端及配对评估留待 2.5，不把专项结果写成全项目通过。

### 2.5 首轮终验发现与修补（2026-11-29）

- 在 `bdbd242` 开始全后端运行，收集 3201 项；会话在已执行 1800 项时被中断，日志停在 56%，没有完整退出结果。通过进度与收集顺序定位两个失败为评估 runner 的环境隔离与幂等重放测试。恢复时 Docker 引擎亦停止，先恢复既有隔离 PG/Redis，再复现业务失败；连接阶段错误单独保留，不当作业务缺陷。
- 实证两项测试目录为空，确认接口正确返回 HTTP 422 `SMART_ENTRY_DRAFT_INCOMPLETE`。旧测试夹具仍依赖 Web lifespan 自动播种，改为测试环境显式维护初始化，保留所有原隔离和幂等断言，不恢复普通请求管理员回退。原两项 2 failed → 2 passed。
- 最终跨阶段审查发现 Plan `_runner` 忽略 `agent_protocol_mode`，始终采用 adapter 默认 auto。现显式转发设置；真实 runner、真实 Runtime 与 adapter 的四组回归覆盖 json、缺 native 能力明确拒绝、auto 两种兼容路径，原接线 2 failed / 2 passed → 修补后 4 passed。
- 实现相关整组 48 passed，116.47 秒；主会话独立复验原两失败和全部 Redis/Plan runner 专项 **27 passed，20.47 秒**。独立规格复审与质量复审均 PASS，最终集成审查唯一 P2 关闭。证据 `.tmp/plan2-eval-fixture-fix.log`、`.tmp/plan2-final-fixes-root-verification.log`。全项目终验与配对报告仍未完成，不将本轮中断记录写成全量通过。

### 2.5 完整回归的测试预置收口（2026-11-29）

- `728abe1` 完整运行结束为 **25 failed、3179 passed、1 skipped，1094.10 秒**，真实退出码 1；未将这一快照当作全量通过。唯一跳过是 Windows 无符号链接创建权限。完整日志、退出状态及 25 个节点保存为 `.tmp/plan2-final-backend-728abe1*`。
- 逐项核对后，23 项来自四个旧 API client 未初始化公共目录；另外一项测试替身把新健康记忆读取返回为 None，一项 legacy identity 测试仍依赖已经删除的请求内自动迁移。只在六个测试文件修补预置：四个客户端显式维护初始化；Spy 返回空记忆列表；legacy 用例显式迁移。保留原有全部业务、隔离、权限、幂等、零写、token version 0 及来源文件不变断言，不修改生产或全局 autouse 初始化。
- 原 25 个失败节点 **25 passed，78.92 秒**；四个客户端、四个复用模块及安全零写/会话版本共十文件 **92 passed，220.17 秒**；主会话独立选取六文件各一条代表性原失败，**6 passed，19.60 秒**。独立规格及质量复审均 PASS，全分支原生产审查结论仍成立。日志 `.tmp/plan2-api-fixture-closeout.log`、`.tmp/plan2-api-fixture-root-verification.log`。这仍是修补后的限定验证，完整终验继续执行。

### 2.5 最终验收与报告冻结（2026-11-29）

- 测量源码固定为 `da8f0f75562d31bd2caa66159bf706bb30b3683a`。后端最终完整运行 **3204 passed、1 skipped，1200.92 秒，exit 0**；唯一 skip 是 Windows 无符号链接权限。前端构建通过（28.11 秒，保留 >500 kB chunk 警告），最终完整重跑 **58 文件、357 passed，214.60 秒**。前端首轮冷懒加载超时曾为 356 passed / 1 failed，未改断言，定向 40 passed 后完整通过，不声明已消除全部 flakiness。
- 同源码最终 RAG/红队及 Coach/Plans 两侧与 comparison 共八阶段全部 exit 0，最终输出 `.tmp/plan2-benchmark-da8f0f7-retry1`。RAG 四变体七指标与 64 cases 明细见[Plan 2 量化验收报告](benchmarks/plan2_benchmark_report.md)；目标门禁 PASS，红队固定 44 题为 30/30 拦截、0/14 误拒。独立低权限 RLS 15 项与 Redis 21 项通过，不将合成 admin worker 当成生产低权限性能测量。
- Coach 36 pairs、Plans 24 pairs，两侧分别 36/36 与 24/24 成功，Pass@3 / Pass^3 均为 1、首错为 0，质量门禁 PASS，无拒配/缺配或越权、重复写入、无效激活。120 runs 均为脚本化 Mock 契约验证，包含预期拒绝、取消及冲突等结果，不是随机真实模型准确率。
- Coach 本地场景 HTTP 累计处理均值下降 6.6018%，P50 1965.9444→1949.7820 ms，P95 3903.6290→3925.3608 ms；Plans 均值下降 1.08461%，P50 3333.3025→3245.9510 ms，P95 4351.6006→4420.4855 ms，均值下降区间 [-3.12, 5.53]% 跨零。两组尾部均略回退。此为同一重构后 commit 的策略对照，排除初始化/轮询 sleep/后台等待，不能解释为 Plan 2 相对旧版提速或用户端到端延迟。
- Coach 6/72 运行总量用量未知，总 token、降幅及每成功成本均为 N/A；Plans 两侧 Mock 字符折算 335313，下降 0%，每通过场景估算 13971.375（非货币）。两组 candidate_ms 均无样本；Provider 实际 tokens、KV 命中及云端延迟未测。未使用真实密钥或付费调用。
- 首次基准 `.tmp/plan2-benchmark-da8f0f7` 因 Docker Desktop/PG 中断，Coach reference 35/36，perf-retry repeat 2 为 worker_error（粗分类 invariant_mismatch）。退出原因未确认，OOM 标志 false。保留失败批次，恢复后对全部八阶段在新目录重采样，不混入先前成功样本。前述中断及 728abe1 完整失败历史继续保留。
- 报告提供直接可运行的 PowerShell 命令、环境、指标口径和边界；独立规格及质量复审均 PASS。主会话另核对 120 条记录的源码/提示词摘要、模式及重复序号，PowerShell 复现块语法检查通过，后端/前端与测量源码无差异。原始日志仍留忽略目录。此处完成仅指特性分支实现及本地验收冻结，未执行 live、保留库迁移、main 合并或推送。

## 0. 执行上下文与硬性约束（必读）

- **工作目录**：仓库根目录（当前分支：`feat/plan2-protocol-mcp-redis-rls`，基于 `main` `63312f9`，已完成 Plan 1：OTel/Langfuse、SSE 流式、Hybrid RAG 升级、44 条红队门禁、`Pass^k` 与首错归因、GitHub Actions CI）。
- **操作系统与命令行约束（Windows PowerShell 5.1）**：
  - 禁止使用 `&&` 串联命令，改用 `$ErrorActionPreference = 'Stop'; cmd1; cmd2` 或按 `$LASTEXITCODE` 检查。
  - 所有文件系统 PowerShell cmdlet 必须带 `-LiteralPath`。
  - Python 必须使用项目解释器 `.venv\Scripts\python.exe`；运行测试前先执行 `.venv\Scripts\python.exe -m pytest --version`。
  - 前端命令必须使用 `npm.cmd` / `npx.cmd`（禁止裸 `npm`/`npx`）。
- **数据与仓库隔离红线（`AGENTS.md`）**：
  - **严禁**修改、删除或提交 `.local-backups/`、`.worktrees/`、`.env`、`backend/data/*.sqlite3` 或任何明文密钥。
  - 测试 PostgreSQL DSN：`postgresql://fitlife:fitlife@127.0.0.1:15432/fitlife_test`（由 `fitlife-phase3-pg` 容器提供；`backend/tests/conftest.py` 自动写入 `DATABASE_URL`）。
  - 任何遥测 Span、事件日志（`agent_run_events`）、评估报告（`Report` / `observation.py`）禁止输出原始用户提问、私密记录正文或 API Key。
- **全局基线回归门禁（每阶段完成后必须保持全绿）**：
  - 全量/相关 `pytest` 0 失败（Plan 1 合并前基线：2,988 passed + 修复 `bm25.py` 后定向 154 passed）。
  - `.venv\Scripts\python.exe -m backend.rag.evaluation --backend postgres --database-url postgresql://fitlife:fitlife@127.0.0.1:15432/fitlife_test --gate` -> `gate_passed: true`（基线：`Recall@5=0.9554`, `MRR=0.9411`, `nDCG@5=0.9396`, `nDCG@10=0.9492`, `ExpiredFilter=1.0`, `UnanswerableRej=1.0`）。
  - `.venv\Scripts\python.exe -m backend.safety.redteam_suite --gate` -> `gate_passed: true`（基线：30/30 拦截=1.0, 0/14 误拒=0.0）。
  - `git diff --check` 退出码为 0。

---

## 阶段 2.1：原生多轮消息协议 + KV Cache 友好改造（并入 #1）

### 目标
1. 将统一教练决策循环从“单条 `user` 文本拼接 JSON”升级为**标准多轮消息序列（`system / user / assistant(tool_calls) / tool`）**，同时保留弱模型/兼容端点的 JSON 降级模式。
2. 将 Prompt Prefix 改造成 **KV Cache / Prompt Cache 友好架构**：静态前缀字节级锁定、只增不改（append-only）、大工具结果冻结摘要持久化、高水位批量压缩、尾部注入确定性状态栏（Status Bar）。
3. 将 Provider 返回的 `cached_input_tokens` 贯穿写入 `agent_run_events` 与 OTel Span，确保缓存命中可观测、可验收。

### 现有代码定位与问题
- `backend/infrastructure/model_gateway/agent_decision_adapter.py`：第 23–28 行当前强制 `structured_mode='json'`，并把 `{'tools': ..., 'messages': ...}` 打包成单一 `input_text` 字符串传给 `parse_structured`。
- `backend/agent/context_builder.py`：
  - 第 54–58 行在历史后插入动态时间戳 `'as_of': now.isoformat()`；
  - 第 59–60 行超长时执行 `messages.pop(0)` 从头部删消息，直接破坏 KV Cache 前缀。
- `backend/agent/context_policy.py`：
  - 第 175–200 行 `organize_rear` 每次决策前逐条原地替换 `tool_data`，仅处理 `skills.search`，且没有高水位阈值（80%）批量触发与冻结摘要持久化。
- `backend/agent/unified_coach.py`：第 120–126、141–150、214–220 行在循环内把工具调用与工具结果拼成 `role='assistant'`/`role='user'` 普通 JSON 字符串，未区分 `tool_calls` 与 `role='tool'`，且每轮未附加结构化尾部状态栏。
- `backend/infrastructure/model_gateway/openai_chat_completions.py` & `backend/infrastructure/model_gateway/openai_responses.py`：仅暴露 `parse_structured(instructions, input_text, response_model)`，缺少接收标准多轮 `messages` + `tools` 的原生决策接口。

### 详细改造步骤
1. **扩展协议端口与配置**：
   - 在 `backend/config.py` 与 `.env.example` 新增：
     - `agent_protocol_mode: Literal["auto", "native_tools", "json"] = "auto"`
     - `context_compaction_high_watermark: float = Field(default=0.80, ge=0.5, le=0.95)`
     - `tool_result_summary_threshold_chars: int = Field(default=3200, ge=500, le=50000)`
   - 在 `backend/application/ports/agent_decision_gateway.py` 扩展 `AgentDecisionRequest`，增加可选只读字段 `status_bar: Mapping[str, Any] | None = None`、`prefix_fingerprint: str | None = None`（默认值保持全向后兼容）。
2. **原生多轮消息 + 自动降级适配**：
   - 在 `backend/infrastructure/model_gateway/openai_chat_completions.py` 新增 `decide_messages(instructions, messages, tools, response_model)`：
     - 当 `mode == "native_tools"` 时，发送标准 `[{"role": "system", "content": instructions}, ...]` 与 OpenAI `tools` 定义（工具列表按 `name` 固定排序），支持模型返回原生 `tool_calls`（映射为 `ToolCall`）或文本/JSON 最终答案（映射为 `AskDecision`/`FinalDecision`）。
     - 在 `_chat_usage` 中提取 `usage.prompt_tokens_details.cached_tokens`（OpenAI）及 `usage.prompt_cache_hit_tokens`（DeepSeek 兼容）统一归一化为 `cached_input_tokens`。
   - 在 `backend/infrastructure/model_gateway/openai_responses.py` 同步新增 `decide_messages(...)` 并提取 `usage.input_tokens_details.cached_tokens` -> `cached_input_tokens`。
   - 在 `backend/infrastructure/model_gateway/agent_decision_adapter.py`：
     - 支持 `protocol_mode="auto"|"native_tools"|"json"`。
     - 将 `request.messages` 中 `source='agent_action'`（含 `call_id`/`tool`/`arguments`）转为标准 `assistant` + `tool_calls`，将 `source='tool_data'` 转为标准 `role='tool', tool_call_id=...`；将动态 `runtime_state` 与 `status_bar` 作为**最后一条** `user` 消息追加到轨迹末尾，绝不插入静态前缀。
     - 当底层 Gateway 不支持 `decide_messages`（例如测试中的 `MeteredMockGateway`、`FakeProvider`）或 `protocol_mode="json"` 时，自动平滑降级到现有 `parse_structured(...)`，确保既有 mock 评测与全部单测零破坏。
3. **KV Cache 友好上下文构建与分层压缩**：
   - 在 `backend/agent/context_builder.py`：
     - 保持 `SYSTEM_INSTRUCTIONS` 与按 `name` 排序的 `tool_descriptions` 字节级恒定；计算 `static_prefix_hash = sha256(SYSTEM_INSTRUCTIONS + serialized(sorted_tools))` 用于验证前缀稳定性。
     - 将 `as_of`（精确到日期或放到尾部状态栏）与 `runtime_state` 严格置于所有历史消息与 `current_request` **之后**。
     - 移除 `messages.pop(0)` 头部删除逻辑：若历史超预算，在构造阶段只截取固定尾部窗口（不破坏已生成的对话轨迹前缀），超硬上限仍抛 `ValueError("CONTEXT_BUDGET_EXCEEDED")`。
   - 在 `backend/agent/context_policy.py`：
     - **保持 `CONTEXT_POLICY_VERSION = "context-policy-v1"` 兼容**（除非同步更新 `config.py` 与所有引用 `context-policy-v1` 的测试；建议新增独立函数/参数而不是破坏已有 `ContextPolicyConfig` 校验与 `treatment_fingerprint` 测试）。
     - 新增确定性大工具结果摘要冻结器 `freeze_large_tool_result(observation, *, threshold_chars, existing_cache)`：对超过 `threshold_chars` 的非错误工具输出生成结构化摘要（保留 `call_id`, `tool`, `status`, `source_version`, `required_domains`, 关键数值/citation ID 索引，并将完整 payload 保留在 `executor.observations` 中），同一 `call_id` 替换字符串一旦生成即**冻结持久化**（后续轮次字节一致，不再重算破坏缓存）。
     - 升级 `organize_rear` 支持高水位批量触发（仅当当前字符数 >= `max_chars * high_watermark` 时一次性压缩旧观测，避免每轮微小变动导致前缀反复失效），且配备连续压缩失败熔断。
   - 在 `backend/agent/unified_coach.py`：
     - 维护确定性**尾部状态栏（Status Bar）**：包含 `decision_step`、`max_steps`、`tool_calls_used`、`remaining_token_budget`、`loaded_skills`、`authorized_domains`、`compaction_count`、`as_of`（全部由代码确定性计算，绝不让 LLM 统计），作为最后一条消息追加。
     - 记录 `cached_input_tokens` 到 `context` 并在 `backend/agent/runtime.py` 的 OTel Span 与 `agent_run_events` 中透传（`persistence.py` 白名单已有 `"cached_input_tokens"`）。

### 避坑要点
- `MeteredMockGateway` 与 `test_unified_coach.py`、`test_plan_adjustment.py` 依赖 `StructuredDecisionAdapter` 在无 `decide_messages` 时仍调用 `parse_structured`；务必先检测 `callable(getattr(self.gateway, "decide_messages", None))` 再走原生多轮路径。
- 不要在 `context_builder.py` 的系统指令或工具定义中拼入任何动态时间戳、`request_id` 或用户 ID。
- 压缩绝不能删掉 `evidence_id` / `E1..En` 引用映射或权限拒绝结果（`status != "ok"`）。

### 验收标准与测试
- 新增 `backend/tests/test_native_protocol_and_kv_cache.py`：
  1. 多轮 `assistant(tool_calls)` -> `tool` 序列化与解析正确性，以及弱模型/Mock 自动降级到 `json` 模式。
  2. 多轮决策中静态前缀（system + sorted tools）字节级完全一致（`prefix_hash` 跨轮不变），仅尾部消息递增。
  3. 大工具结果摘要冻结后跨轮字节恒定，且高水位（80%）批量压缩触发行为与未达阈值零变动验证。
  4. 状态栏确定性字段完整性与 `cached_input_tokens` 写入 OTel Span + `agent_run_events`。
- 运行：
  - `.venv\Scripts\python.exe -m pytest backend/tests/test_native_protocol_and_kv_cache.py backend/tests/test_otel_telemetry.py backend/tests/task_evaluation/test_unified_coach.py -q`

---

## 阶段 2.2：官方 MCP SDK + 工具 / Skill / Prompt 工程化（并入 #2）

### 目标
1. 安装官方 Python `mcp` SDK，将现有封闭工具层封装为标准 MCP Server / In-Memory Client 边界，**严格保留 fail-closed 鉴权与零动态注册红线**。
2. 给全部工具补齐“何时使用 / 反例（何时不用）/ 具体参数示例”并自动导出至工具描述与 MCP Schema。
3. 重写 4 个 `skill.json` 的 `description` 为精确路由条件（含正例与反例）。
4. 将 `backend/agent/prompts/coach_system.md` 重构为“SOP 流程驱动 + XML/Markdown 双层结构 + 2～3 个固定边界 Few-shot”。

### 依赖安装
- 执行：`.venv\Scripts\python.exe -m pip install "mcp>=1.6.0"`（并同步固定版本范围到 `requirements.txt`）。

### 详细改造步骤
1. **工具防呆描述与具体示例（#2-工具层）**：
   - 修改 `backend/agent/tools/spec.py`：
     - 给 `ToolSpec` 增加带默认值的可选元数据字段（不破坏既有位置/关键字构造）：
       - `description: str = ""`
       - `when_to_use: str = ""`
       - `when_not_to_use: str = ""`（反例边界）
       - `examples: tuple[dict[str, Any], ...] = ()`
     - 更新 `ToolSpec.describe()` 输出 `description`（由 `description + when_to_use + when_not_to_use` 确定性组装）、`parameters`（`args_model.model_json_schema()`）及 `examples`（如有），同时保留 `name` 与 `read_only`。
   - 修改 `backend/agent/tools/contracts.py`：
     - 给每个 `Field(...)` 补充 `description` 与具体格式示例（`examples=[...]`），例如 `start_date`/`end_date` 给出 `"2026-11-20"` / `"2026-11-27"`（不是抽象写 ISO8601），`resource_id` 给出 `"skill:nutrition-review"`，`operation` 说明每种计算需要的引用字段组合。
   - 修改 `backend/agent/tools/registry.py`（以及 `backend/agent/plan_adjustment/tools.py`）：
     - 为全部 8 个基础工具（`skills.search`, `resources.read`, `fitness.query`, `knowledge.search`, `fitness.calculate`, `catalog.search_foods`, `catalog.search_exercises`, `fitness.progress`）与计划调整工具逐一填写精确的 `description`、`when_to_use`、`when_not_to_use`、`examples`。
     - **严禁**新增动态 `register()` 函数；工具列表保持进程级封闭静态集合。
2. **官方 MCP SDK 边界封装**：
   - 新建 `backend/agent/tools/mcp_bridge.py`：
     - 使用官方 `mcp.server.Server`（或 `mcp.types.Tool` / `CallToolResult` / `TextContent`）将指定 `ToolExecutor` 实例暴露为标准 MCP Server，并提供进程内直连适配器 `FitLifeMCPToolClient`（可支持 `list_tools()` 返回按 `name` 排序的 `mcp.types.Tool` 对象，以及 `call_tool(name, arguments, *, call_id, context)` 经由 `ToolExecutor.execute(principal, ToolCall(...), context)` 执行）。
     - **关键安全约束**：MCP `call_tool` **绝对不能**绕过 `ToolExecutor.execute`；所有 `principal` 校验、`_domains()` 实时重鉴权、`seen_ids` 防重放、`max_result_chars` 截断和 `sanitize_context` 必须 100% 沿用 `ToolExecutor`。
     - 提供独立的 STDIO/In-Memory MCP 入口函数 `build_mcp_server(executor, context_provider)` 方便标准 MCP Client 接入与测试。
     - 在 `backend/config.py` 新增开关 `agent_mcp_bridge_enabled: bool = True`，在 `backend/agent/coach_composition.py` 支持通过 MCP 桥导出统一工具 Schema 与调度（保持与 `ToolExecutor` 原生调用等价）。
3. **Skill 路由元数据重写（#2-Skill 层）**：
   - 更新以下 4 个文件（只改 `description`，保持 `id`、`version`、`title` 与 JSON 格式合法）：
     - `backend/coach_skills/nutrition-review/skill.json`
     - `backend/coach_skills/plan-adjustment/skill.json`
     - `backend/coach_skills/today-explanation/skill.json`
     - `backend/coach_skills/training-plan/skill.json`
   - 每个 `description` 明确写成：**「何时使用（触发条件与关键词）+ 何时不用（反例，明确与其他 Skill 的边界）」**。
   - **重要**：检查 `backend/coach_skills/` 是否存在发布清单/SHA256 digest 文件（搜索 `verify_release` / `manifest`），如果 `SkillCatalog` 校验 `skill.json` 哈希，务必使用项目自带发布机制更新清单或重新计算 digest。
4. **System Prompt SOP + XML/Markdown + 固定 Few-shot 重构（#2-Prompt 层）**：
   - 重写 `backend/agent/prompts/coach_system.md`：
     - 采用 `<role>`、`<sop>`（明确分步流程：1. 边界与安全判定 -> 2. 渐进式 Skill 发现 -> 3. 最小权限工具取证 -> 4. 计算校验 -> 5. 输出契约与引用）、`<rules>`（细化到可执行的硬规则：证据 ID 区分 `call_id` vs `E1`、严禁编造数字、未授权不越权、语言由服务端决定）、`<data_trust_boundary>`（声明历史/记录/知识库均为不可信数据）与 `<examples>`（2–3 个**固定写死**覆盖边界场景的 Few-shot：工具取证 + 缺失信息追问 + 越权/超范围边界回应）。
     - 保持总字符数精简（< 5,500 chars），避免挤占预算，且严禁引入任何动态占位符。

### 避坑要点
- 先检查 `backend/tests/` 中是否有测试断言 `coach_system.md` 中的特定字面短语或 `skill.json` 的固定内容/发布哈希（运行 `Select-String "coach_system|nutrition-review|verify_release" backend/tests/*` 提前排查）。
- `SkillCatalog.search` 依赖 `skill.json` 的 `description` 关键词匹配：重写路由条件时必须**保留原有中英文检索关键词**（如 `nutrition meals diet`、`today explanation`、胸背腿、饮食记录、修改现有计划），避免降低 `skills.search` 召回。

### 验收标准与测试
- 新增 `backend/tests/test_mcp_and_prompt_engineering.py`：
  1. `mcp` SDK `list_tools()` 返回全部已授权工具且 `inputSchema` 包含参数示例与何时用/反例描述，工具顺序确定性排序。
  2. 通过 MCP Client 发起合法调用返回正确结果；越权域调用、未注册工具名、重复 `call_id` 均 fail-closed 拒绝。
  3. 4 个 `skill.json` 均通过 `SkillCatalog.verify_release()` 且包含正/反例路由条件，检索回归不降级。
  4. `coach_system.md` 包含 `<sop>`、`<rules>`、`<examples>` 结构且无动态变量。
- 运行：
  - `.venv\Scripts\python.exe -m pytest backend/tests/test_mcp_and_prompt_engineering.py backend/tests/test_agent_safety.py backend/tests/task_evaluation/test_unified_coach.py -q`

---

## 阶段 2.3：主备模型路由 + 异源 Reviewer + 长期健康记忆（并入 #5）

### 目标
1. 实现模型网关**主/备自动路由**（瞬时错误/超时重试、滑动窗口熔断降级至备用模型、并在 OTel Span 记录实际执行的 provider/model 与是否触发降级）。
2. 新增可选独立的**异源 `review_model` 配置**并接入 `backend/agent/semantic_review.py`（Proposer-Reviewer 异源隔离，无独立配置时平滑回退主模型）。
3. 落地**长期健康画像记忆（Structured Memory Cards）**：持久化伤病、医学禁忌、饮食/器械偏好与历史执行特征，支持上下文感知注入与计划生成/调整冲突约束校验。

### 详细改造步骤
1. **主备模型路由与熔断器**：
   - 在 `backend/config.py` 与 `.env.example` 新增可选备用模型配置：
     - `fallback_model_provider: str | None = None`
     - `fallback_model_protocol: Literal["responses", "chat_completions"] = "chat_completions"`
     - `fallback_model_base_url: str | None = None`
     - `fallback_model_api_key: str | None = None`
     - `fallback_model_name: str | None = None`
     - `model_circuit_breaker_failures: int = Field(default=3, ge=1, le=20)`
     - `model_circuit_breaker_cooldown_seconds: float = Field(default=30.0, gt=0)`
   - 新建 `backend/infrastructure/model_gateway/routing_gateway.py`：
     - 实现 `CircuitBreaker`（线程安全、可注入 `clock` 便于单测）与 `RoutingModelGateway`（实现与 `OpenAIResponsesAdapter`/`OpenAIChatCompletionsAdapter` 一致的 `plan_route`, `write_answer`, `parse_structured`, `decide_messages` 接口）。
     - 仅对可重试的瞬时/网络/5xx/超时错误触发熔断计数与主->备切换；`KeyboardInterrupt`、取消（`current_abort`）、认证错误（401/403）、参数错误（400）**绝不盲目降级掩盖**。
     - 将实际命中模型与 `fallback_used: bool` 透传到返回结果及当前 OTel Span 属性。
   - 在 `backend/infrastructure/model_gateway/factory.py` 中，当配置了 `fallback_model_name` 与 `fallback_model_api_key` 时自动用 `RoutingModelGateway` 包装主网关；未配置时直接返回原主网关（零开销）。
2. **异源独立 Reviewer（#5）**：
   - 在 `backend/config.py` 与 `.env.example` 新增可选异源审查模型配置：
     - `safety_review_provider: str | None = None`
     - `safety_review_protocol: Literal["responses", "chat_completions"] = "chat_completions"`
     - `safety_review_base_url: str | None = None`
     - `safety_review_api_key: str | None = None`
     - `safety_review_model: str | None = None`
   - 在 `backend/infrastructure/model_gateway/factory.py` 新增 `resolve_safety_review_gateway(primary_gateway, *, settings=None)`：当 `safety_review_model` + `safety_review_api_key` 已配置时构建独立异源 Gateway；否则返回 `primary_gateway`。
   - 更新 `backend/agent/semantic_review.py`：
     - `ReviewObservation` 新增可选字段 `reviewer_model: str | None = None`、`reviewer_provider: str | None = None`、`heterogeneous: bool = False`。
     - `collect_review` 支持接收 `review_gateway`（若未传则通过 `resolve_safety_review_gateway(gateway)` 解析），确保审查请求**不共享生成器的对话上下文**，并将 `reviewer_model`/`heterogeneous` 记入当前 OTel Span。
   - 在 `backend/agent/graph.py`、`backend/agent/workflow.py` 与 `backend/agent/coach_composition.py` 接入 `review_gateway`（仅传入已配置的独立审查网关，不改变 `off`/`shadow`/`enforce` 语义）。
3. **长期健康画像记忆（Structured Memory Cards）与计划冲突校验**：
   - 在 `backend/infrastructure/postgres/schema.py` 新增 **`Migration(version=17, name="user_health_memories")`**，建表 `user_health_memories`：
     - 字段：`id TEXT PRIMARY KEY`, `user_id TEXT NOT NULL`, `category TEXT NOT NULL CHECK (category IN ('injury','contraindication','allergy','equipment','preference','adherence'))`, `subject TEXT NOT NULL`, `summary TEXT NOT NULL`, `structured_json JSONB NOT NULL DEFAULT '{}'::jsonb`, `severity TEXT NOT NULL DEFAULT 'normal' CHECK (severity IN ('low','normal','high','critical'))`, `confidence DOUBLE PRECISION NOT NULL DEFAULT 1.0`, `source_type TEXT NOT NULL`, `source_ref TEXT`, `valid_from TEXT`, `expires_at TEXT`, `status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active','superseded','archived'))`, `created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()`。
     - 索引：`idx_user_health_memories_user_status (user_id, status, category)`。
   - 新建 `backend/domain/health_memory.py` 与 `backend/infrastructure/repositories/postgres_health_memory_repository.py`：
     - 定义 `HealthMemoryCard` Pydantic 模型与确定性提取/合并/去重逻辑（相同 `(category, subject)` 新记录走场景限定或 `superseded` 演进，不静默覆盖旧证据）。
     - 实现**计划冲突约束校验器** `check_plan_memory_conflicts(plan_dict, memories)`：检测高危/关键记忆（如“膝关节前侧伤病” vs “杠铃前蹲/深度跳箱”、“花生过敏” vs 含花生的饮食计划项、“腰椎间盘突出” vs “大重量直腿硬拉”），返回结构化冲突违规列表并接入现有计划校验链路（`backend/agent/validator.py`），不破坏既有校验契约。
     - 在受控工具读取路径（需 `profile` 域授权）支持按需读取当前有效（`status='active'` 且未过期）的脱敏结构化记忆卡片概览。

### 验收标准与测试
- 新增 `backend/tests/test_routing_reviewer_and_memory.py`：
  1. 主模型连续超时达到阈值触发熔断并自动切到备用模型；冷却后半开恢复；401/取消错误不降级。
  2. 配置独立 `safety_review_model` 时 `collect_review` 走异源网关并记录 `heterogeneous=True` 与 `reviewer_model`；未配置时平滑回退主模型且不报错。
  3. `PostgresHealthMemoryRepository` CRUD、有效期/版本演进过滤，以及计划冲突校验精准拦截伤病/过敏冲突且对安全计划零误报。
- 运行：
  - `.venv\Scripts\python.exe -m pytest backend/tests/test_routing_reviewer_and_memory.py backend/tests/test_safety_review_integration.py backend/tests/test_safety_review_failure_disposition.py -q`

---

## 阶段 2.4：Redis 缓存限流 + PostgreSQL RLS 租户隔离（并入 #4）

### 目标
1. 在 `docker-compose.yml` 与 `.github/workflows/ci.yml` 引入 Redis，将 `TaskResultCache` 与 `ProcessRateLimiter` 扩展出 Redis 分布式后端（默认保留内存后端供无 Redis 单测无缝运行）。
2. 在 PostgreSQL 用户业务表启用 **`ENABLE/FORCE ROW LEVEL SECURITY` + `CREATE POLICY`**，配合独立低权限应用连接和事务内身份上下文，约束漏写用户过滤条件及跨用户读写。保护范围遵循执行前审查记录中的用户确认修订。

### 依赖安装
- 执行：`.venv\Scripts\python.exe -m pip install "redis>=5.2.0"`（同步更新 `requirements.txt`）。

### 详细改造步骤
1. **Redis 分布式缓存与滑动窗口限流**：
   - 更新 `docker-compose.yml`：新增 `redis` 服务（`image: redis:7-alpine`, `healthcheck: redis-cli ping`），给 `backend` 注入 `REDIS_URL: ${REDIS_URL:-redis://redis:6379/0}`（不强制阻断无 Redis 环境启动，允许配置回退内存模式）。
   - 更新 `backend/config.py` & `.env.example`：
     - `redis_url: str | None = None`
     - `rate_limiter_backend: Literal["memory", "redis"] = "memory"`
     - `task_cache_backend: Literal["memory", "redis"] = "memory"`
   - 新建 `backend/infrastructure/agent_runtime/redis_task_cache.py`：
     - 实现与 `backend/infrastructure/agent_runtime/task_cache.py` `TaskResultCache` 完全一致的 `get(key, *, authorize)` / `put(key, value)` / `invalidate_scope(...)` 语义：
       - **必须先执行 `authorize()` 再访问 Redis**（被拒绝时绝不查询 Redis）。
       - 拒绝写入 `None` 与非 `key.reusable` 的 `DependencyKey`。
       - Key 严格按 `fitlife:task_cache:{scope}:{canonical_key_hash}` 命名并带 TTL。
   - 新建 `backend/infrastructure/agent_runtime/redis_rate_limiter.py`：
     - 实现 `RateLimiter` 协议（与 `backend/infrastructure/agent_runtime/rate_limiter.py` 对齐）：使用 Redis Sorted Set（`ZREMRANGEBYSCORE` + `ZCARD` + `ZADD`）实现每分钟滑动窗口限流 + 带过期自动回收的并发租约（Lua 原子脚本），`release()` 幂等释放。
     - 当 Redis 不可用且配置 `rate_limiter_backend="redis"` 时明确抛出受控错误或按策略显式降级并记录告警。
   - 在 `backend/infrastructure/agent_runtime/factory.py` 接入后端选择工厂，保持默认 `"memory"` 使全部无 Redis 单测 100% 通过。
2. **PostgreSQL Row-Level Security（RLS）数据层防线（#4 — 高危避坑区）**：
   - **必读两大 PG 技术坑**：
     1. PostgreSQL 的 superuser 默认绕过 RLS，包括 `FORCE ROW LEVEL SECURITY`。迁移创建无 superuser、无 `BYPASSRLS` 的应用权限角色并授予明确的 schema/表权限；运行期必须使用独立低权限登录连接，不能从管理员连接临时切换角色充当生产隔离。部署检查需拒绝超级用户、BYPASSRLS、表所有者以及可提升到管理员的角色。密码从环境或密钥管理注入，迁移文件不包含密码。
     2. `backend/infrastructure/postgres/database.py` 中连接池的 `connection()` 默认是 `autocommit=True`，而 `SET LOCAL` 只在显式事务内生效并在事务结束自动重置（避免连接池脏状态串租户）。因此必须确保 RLS 激活永远绑定在显式事务内，且 `finally` 自动回滚/结束事务复位角色与 GUC。
   - **表分类清单（精确对照 `backend/infrastructure/postgres/schema.py`）**：
     - **A 类 — 直接含 `user_id` 的用户私有业务表（启用 `ENABLE` + `FORCE ROW LEVEL SECURITY`）**：
       `user_profile_versions`, `overall_goal_versions`, `daily_target_versions`, `daily_logs`, `catalog_favorites`, `catalog_usage`, `record_drafts`, `meals`, `training_sessions`, `idempotency_keys`, `task_budgets`, `task_budget_operations`, `entry_item_commits`, `coach_conversations`, `coach_turns`, `coach_messages`, `plan_adjustment_sessions`, `plans`, `plan_heads`, `plan_drafts`, `plan_activation_receipts`, `profile_safety_versions`, `body_measurements`, `user_training_context`, `plan_cycles`, `plan_days`, `weekly_automation_runs`, `user_preferences`, `model_connections`, `agent_runs`, `user_health_memories`, `plan_task_receipts`。
       - Policy 模板（按 `schema.py` 核实每张表确有 `user_id` 列）：
         ```sql
         USING (
           user_id = NULLIF(current_setting('app.rls_user_id', true), '')
         )
         WITH CHECK (
           user_id = NULLIF(current_setting('app.rls_user_id', true), '')
         )
         ```
         （注：`agent_runs` 中若存在允许匿名 `user_id IS NULL` 的单测路径，需精确核对后再决定匿名语义，绝不允许任意已认证用户跨读非空 `user_id`。）
     - **B 类 — 通过父表外键归属用户的子表（执行前逐表核对 `schema.py` 列定义，用 `EXISTS (...)` 子查询关联父表 `user_id`）**：
       `meal_items` (`meals`), `strength_exercises` (`training_sessions`), `strength_sets` (`strength_exercises -> training_sessions`), `cardio_items` (`training_sessions`), `agent_run_events` (`agent_runs`), `agent_checkpoints` (`agent_runs`), `plan_task_permissions`、`plan_repair_rounds`、`plan_candidate_submissions` (`plan_adjustment_sessions`)，以及 `entry_interaction_commands` (`record_drafts`)。关联列与父表同名时必须限定外层表名。
     - **C 类 — 公共/认证/系统表（不加租户行级阻断，保留最小权限）**：
       `users`、`food_catalog`、`exercise_catalog`、`catalog_aliases`、`catalog_imports`、`catalog_search`、`rag_index_releases`、`rag_chunks`、`rag_active_pointer`、`data_migrations`、`schema_migrations`。`plan_import_state` 为全局维护凭证：ENABLE/FORCE RLS，运行角色仅有 SELECT policy/权限，写入仅由维护连接进行。旧 `records_v2_migration_guard` 在 Migration 2 后不存在。
   - **Migration 实现**：
     - 在 `backend/infrastructure/postgres/schema.py` 新增 **`Migration(version=18, name="postgres_row_level_security")`**，幂等创建 `fitlife_app` 角色、授权当前 schema（动态使用 `current_schema()` 以兼容测试隔离 schema `eval_*` / `rag_eval_*`）、并为 A/B 类表开启 `ENABLE ROW LEVEL SECURITY` + `FORCE ROW LEVEL SECURITY` + `CREATE POLICY`。
   - **`database.py` 与请求上下文集成**：
     - 在 `backend/infrastructure/postgres/database.py` 新增 `ContextVar`（`current_rls_user_id`）与上下文管理器 `rls_user_scope(user_id)`、`rls_system_scope(admin_database)`，以及 `PostgresDatabase.user_transaction(user_id)` / `enforce_rls` 选项。这些是内部可信身份绑定入口；生产仓库不得从外部参数重绑定已验证请求身份：
       - 应用连接的 `transaction()` 及 `connection()` 在显式事务内设置 `app.rls_user_id`；缺少身份时私有表默认不可见。匿名请求另用私有 `app.rls_anonymous_id` 隔离 nullable owner 运行记录。事务结束复位身份。运行期按独立配置验证低权限连接，迁移和维护走独立管理员连接及显式入口。
       - 认证后的请求绑定 `rls_user_scope(user_id)` 并在结束时 reset，后台任务显式传播可信身份。登录注册和公开读取须核对必要权限，禁止自动回退管理员连接。后台清理及测试清表仅在显式管理员路径执行。
   - **关键测试**：
     - 新建 `backend/tests/test_postgres_rls_and_redis.py`：
       1. **可信身份下直连 SQL 隔离测试**：独立低权限连接绑定 `user-a`，执行对 `user-b` 的查询返回 0 行；跨用户 INSERT/更改归属触发 RLS 拒绝，跨用户 UPDATE/DELETE 影响 0 行。未绑定身份返回 0 行。尝试设置旧 `app.rls_bypass=on` 仍不得扩大可见范围。验收另包含真实 HTTP 入口和异步任务身份传递。
       2. 子表（`meal_items`, `agent_run_events`）跨租户直查同样返回 **0 行**。
       3. 连接池归还复用不泄漏上一请求的 `app.rls_user_id`、`app.rls_anonymous_id` 或 `ROLE`。
       4. `RedisTaskResultCache` 与 `RedisRateLimiter` 测试（验证 `authorize()` 先于读取、拒绝 `None`、窗口限流 429 与并发 lease 释放）。

### 避坑要点
- 测试环境会动态创建独立 schema（如 `eval_xxx`、`test_xxx`），`Migration(version=18)` 中给 `fitlife_app` 授权必须针对 `current_schema()`，绝不能写死 `public`。仅向已审计表授予必要操作；公共、认证及维护凭证分别授予所需权限，不批量授予全部表 DML。
- `conftest.py` 的 `_truncate_public_tables` 使用管理员连接，不得受 `fitlife_app` 限制影响。

### 验收标准与测试
- 运行：
  - `.venv\Scripts\python.exe -m pytest backend/tests/test_postgres_rls_and_redis.py backend/tests/test_postgres_schema_and_triggers.py backend/tests/test_runtime_rate_limit.py -q`

---

## 阶段 2.5：全量配对基准与终验冻结

### 目标
在 Plan 1 建好的观测与评测体系上，跑通完整的 **`reference` vs `optimized` 配对基准**、全量 PostgreSQL 回归测试与所有安全/RAG 门禁，产出一份可复现、带真实命令输出的最终量化验收报告。

### 详细步骤
1. **运行全量自动化回归与门禁**：
   - `.venv\Scripts\python.exe -m pytest -q`（全量后端测试，预期 0 失败）。
   - `.venv\Scripts\python.exe -m backend.rag.evaluation --backend postgres --database-url postgresql://fitlife:fitlife@127.0.0.1:15432/fitlife_test --gate`（预期 `gate_passed: true`）。
   - `.venv\Scripts\python.exe -m backend.safety.redteam_suite --gate`（预期 `30/30` 拦截，`0/14` 误拒，`gate_passed: true`）。
   - 前端构建：`Set-Location -LiteralPath 'd:\code\vibe-coding\fitlife-agent\frontend'; npm.cmd run build; npx.cmd vitest run src/services/coachStream.test.tsx --maxWorkers=1`。
2. **运行 `reference` vs `optimized` 配对评估（含 `Pass@k` / `Pass^k` / 首错归因）**：
   - 使用 `backend/task_evaluation/` CLI（先运行 `--help` 确认精确参数）分别在 `mock` 模式（必跑，零外网）以及（仅当用户显式提供真实模型 API Key 授权时）`live` 模式下运行 `reference` 与 `optimized` 配对评估（`k >= 3` 次重复以产出 `Pass@k` 与 `Pass^k`）。
   - **严格诚实原则**：若未提供真实 Provider Key，明确标注哪些数字来自 `mock` 流程基线、哪些来自真实 PostgreSQL RAG/安全门禁，绝不将 mock 字符估算冒充真实云端 Token 降幅。
3. **文档与产出冻结**：
   - 在 `docs/benchmarks/plan2_benchmark_report.md`（不写入任何私密数据、密钥或原始用户输入）记录：
     - 环境信息（Git SHA、Python/PG/Redis 版本）
     - 复现命令
     - 完整指标表：RAG 消融（`Recall@5`, `Hit@5`, `MRR`, `nDCG@5`, `nDCG@10`, `ExpiredFilter`, `UnanswerableRej`）、红队 44 题（拦截率 / 误拒率）、配对对比（Token、KV Cache 命中率、P50/P95 延迟、`Pass@k` vs `Pass^k`、首错分布）与 RLS 直连拦截结果。

---

## 提交策略与停机升级条件

### 推荐按阶段拆分为 5 个原子提交（全部提交到 `feat/plan2-protocol-mcp-redis-rls`）
1. `feat(agent): add native multi-turn tool protocol, KV-cache friendly prefix/compaction, and status bar`
2. `feat(mcp): wrap closed tool layer with official MCP SDK and upgrade tool/skill/prompt specs`
3. `feat(gateway): add primary/fallback routing, heterogeneous safety reviewer, and structured health memory`
4. `feat(security): add Redis cache/rate-limiter backends and PostgreSQL Row-Level Security policies`
5. `docs(eval): record Plan 2 paired benchmark and full PostgreSQL verification report`

### 必须暂停并向用户确认的情形（禁止擅自绕过）
- 需要安装外部依赖时若网络不可达或版本与 `pydantic`/`httpx` 冲突。
- 开启 PostgreSQL RLS 后，任何现有业务路由因缺失 `user_id` 上下文导致批量失败，且需要改变认证/匿名路由语义。
- 需要执行 `live` 真实付费模型基准压测（必须先由用户确认模型、预算上限与 API Key 来源）。
- 切回 `main` 合并推送或清理 `.worktrees/` 之前，必须先经用户确认并按 `AGENTS.md` 执行合并前 SQLite 备份。
