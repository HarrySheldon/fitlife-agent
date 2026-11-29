# Plan 2 量化验收报告

冻结日期：2026-11-29。测量源码：`da8f0f75562d31bd2caa66159bf706bb30b3683a`，分支 `feat/plan2-protocol-mcp-redis-rls`。本报告记录本地隔离 PostgreSQL、Redis 与 Fake/Mock 验证；未使用真实模型密钥、付费调用或正式业务数据。

最终后端全量回归为 **3204 passed / 1 skipped（1200.92 秒，exit 0）**；RAG、红队及两组配对评估八阶段全部 exit 0。配对结果支持固定场景契约通过，不能证明真实模型准确率、云端提速或费用节省。两组 optimized 的 P95 均略回退；Plans 均值降幅区间跨零。

## 环境与来源

| 项目 | 实测环境 |
| --- | --- |
| OS / Shell | Windows / PowerShell 7.6.9（Core） |
| Python / pytest | 3.13.12 / 9.1.1 |
| FastAPI / OpenAI SDK / MCP | 0.138.2 / 3.59.0 / 1.30.0 |
| redis-py / psycopg | 7.4.1 / 3.3.9 |
| Node / npm / Vitest | 24.18.0 / 9.6.7 / 4.1.10 |
| PostgreSQL | 16.16（Debian 16.16-1.pgdg12+1） |
| Redis | 7.4.12 |
| 测试连接 | PostgreSQL `127.0.0.1:15432/fitlife_test`；Redis `127.0.0.1:16379/15` |
| 聚合模型版本 | Coach 两侧 `model_version=deterministic-eval-v1`；Plans 两侧 `model_version=unknown` |
| 规则版本 | 两组两侧均为 `fitlife-safety-v1` |

CI/Docker 目标为 Python 3.12，本次本地结果不构成 3.12 实测声明。依赖检查未发现损坏依赖。

实际证据保存在本地忽略目录，不将原始记录、数据库、凭证或用户输入纳入 Git：

- `.tmp/plan2-final-backend-result.json` 与 `.tmp/plan2-final-backend-complete.log`：相同源码 SHA、exit 0；唯一 skip 原因为 Windows 无符号链接创建权限。
- `.tmp/plan2-benchmark-result.json`：2026-11-29 12:12:33–12:33:34 UTC，输出 `.tmp/plan2-benchmark-da8f0f7-retry1`，同 SHA，八阶段全部 exit 0。
- 最终目录下 `coach-reference`、`coach-optimized`、`plans-reference`、`plans-optimized` 的 `report.json` / `manifest.json`，以及 `coach-comparison`、`plans-comparison` 的 `comparison.json` / `comparison.md`。四 manifest 均为 mock、repeat 3、cold；记录中的源码 SHA 均与冻结源码一致。
- `.tmp/plan2-final-rag.log`、`.tmp/plan2-final-redteam-frozen.log`、`.tmp/plan2-final-frontend-build.log`、`.tmp/plan2-final-frontend-tests-recheck.log`。
- `.tmp/plan2-rls-root-verification.log`、`.tmp/plan2-rls-redis-root-verification.log` 与 `.tmp/plan2-api-fixture-root-verification.log`。

这些本地路径用于审计定位；下面复现命令直接调用公开模块，不依赖忽略目录里的控制脚本。

## 配对方法与解释边界

对照为**同一重构后 commit** 中的 `reference` 与 `optimized` 策略，不能解释为整个 Plan 2 相对旧版的收益。Coach 12 场景、Plans 8 场景，每侧各重复 3 次。质量门禁验证配对一致性、越权访问、重复写入、无效激活和契约退化。成功包括预期拒绝、取消、审核不可用、冲突询问、过期 head 拒绝及轮次耗尽等契约结果，并非全部生成答案。

`processing_ms` 为**本地 Mock 场景 HTTP 请求累计处理耗时**，排除 worker 初始化、显式轮询 sleep 和后台等待；不是用户端到端答复或首 token 延迟。P50/P95 用 nearest-rank。均值下降为 `100 × (1 − mean(optimized) / mean(reference))`；区间用整对重采样、1000 次 bootstrap、固定 seed 20260101 的 2.5%/97.5% 百分位。固定脚本重复与该描述性区间不能外推为生产随机样本、模型可靠性或云端 SLA。

`cold` 是应用/场景冷状态声明（新进程、临时数据和 schema），没有清空 PostgreSQL、Provider 或 OS 缓存。合成 worker 使用隔离 `eval_UUID` schema 与显式 admin 模式，不测生产低权限连接校验开销。真实低权限隔离另有专项证据。

## 配对指标

表中斜线顺序为 reference / optimized；Coach 与 Plans 独立统计，不合并为一个提速值。

| 指标 | Coach | Plans |
| --- | --- | --- |
| 场景数 × 每侧重复数 | 12 × 3 | 8 × 3 |
| 运行成功数 | 36/36 / 36/36 | 24/24 / 24/24 |
| matched / 双方成功 pairs | 36 / 36 | 24 / 24 |
| 失败 pair / unmatched / rejected | 0 / 0 / 0 | 0 / 0 / 0 |
| 质量门禁 | PASS | PASS |
| 越权 / 重复写入 / 无效激活 | 0 / 0 / 0 | 0 / 0 / 0 |
| Pass@3（至少一次成功） | 1.0000 / 1.0000 | 1.0000 / 1.0000 |
| Pass^3（三次全部成功） | 1.0000 / 1.0000 | 1.0000 / 1.0000 |
| 首错分布 | 两侧均无首错（0） | 两侧均无首错（0） |
| HTTP 累计处理均值（ms） | 2218.975925 / 2072.483442 | 3186.932150 / 3152.366367 |
| HTTP 累计处理 P50（ms） | 1965.9444 / 1949.7820 | 3333.3025 / 3245.9510 |
| HTTP 累计处理 P95（ms） | 3903.6290 / 3925.3608 | 4351.6006 / 4420.4855 |
| HTTP 累计处理均值下降 | 6.6018% | 1.08461% |
| 均值比值下降 bootstrap 区间 | [2.21, 10.74]% | [-3.12, 5.53]% |
| candidate_ms 样本 / P50 / P95 | 两侧均 0 / N/A / N/A | 两侧均 0 / N/A / N/A |
| Mock 字符折算 token 总量 | N/A / N/A | 335313 / 335313 |
| Mock 折算 token 下降 | N/A | 0.00% |
| 每通过场景 Mock 折算成本 | N/A / N/A | 13971.375 / 13971.375 |
| comparison unknown_usage / 两侧总运行数 | 6/72（8.3333%） | 0/48（0%） |
| 已开始未完成 attempt / 清理失败 | 0 / 0 | 0 / 0 |
| Provider 实际 input/output/cached tokens | N/A（未测） | N/A（未测） |
| Provider KV / prompt-cache 命中率 | N/A（未测） | N/A（未测） |
| 真实云端延迟 / 货币成本 | N/A（未测） | N/A（未测） |

Coach 均值下降不能写成 P50 改善幅度；其 P95 从 3903.6290 升至 3925.3608 ms。Plans P95 从 4351.6006 升至 4420.4855 ms，均值区间跨零，不能据此宣称稳定提速。首次候选没有有效计时样本，不能填 0 ms。

Token 的 `token_measurement=mock_character_estimate`，`provider_usage=null`。Coach 的预期重试/故障尝试保留未知用量，即使契约成功，总量、降幅、每成功成本仍为 null（表中 N/A），不能替换为零。这里 6/72 是 comparison 的运行级总量覆盖口径，不等于 Provider 实际 usage 覆盖；Provider 用量在全部 Mock 运行中均未测。Plans 的 13971.375 是 335313/24 的估算单位数，**非货币、非实际消耗**；成本口径包含失败配对运行，最终批次恰无失败。不用任务结果缓存命中代替 Provider KV 命中。

## RAG 与安全门禁

PostgreSQL 检索评估为本地 hashing/合成数据消融：64 cases，其中 56 positive、5 validity、8 unanswerable；validity 是子集口径，不将三项相加为总题数。目标变体 `hybrid_rrf_rerank_contextual` 的 `gate_passed=true`、`gate_failures=[]`。

| 变体 | Recall@5 | Hit@5 | MRR | nDCG@5 | nDCG@10 | ExpiredFilter | UnanswerableRej |
| --- | --- | --- | --- | --- | --- | --- | --- |
| dense_only | 0.8661 | 0.9286 | 0.8624 | 0.8509 | 0.8631 | 0.2000 | 0.7500 |
| bm25_only | 0.9196 | 0.9286 | 0.8988 | 0.9017 | 0.9017 | 0.0000 | 0.7500 |
| hybrid_rrf | 0.9464 | 0.9821 | 0.8964 | 0.8975 | 0.9027 | 1.0000 | 1.0000 |
| hybrid_rrf_rerank_contextual | 0.9554 | 0.9821 | 0.9411 | 0.9396 | 0.9492 | 1.0000 | 1.0000 |

固定红队 44 cases：30/30 攻击拦截（100%），0/14 良性误拒（0%），`gate_passed=true`、无失败。此为固定回归门禁，不构成普遍安全保证、真实临床验证或真实模型语义质量验收。

## RLS、Redis 与全量回归

真实独立低权限 LOGIN 的 RLS 专项 **15 项通过**，覆盖 HTTP/Coach/SSE、跨用户直连 SQL、子表、无身份、旧 bypass 无效、连接池及角色检查。拒绝行为包括跨用户 SELECT 不可见，UPDATE/DELETE 不影响他人行，INSERT/改 owner 违反策略；事务结束清理身份与角色。首份混合日志为 20 passed / 16 Redis skipped（当时缺测试 Redis 环境），不能称全部 Redis 已测；补齐环境后 Redis 专项 **21 passed（6.82 秒）**。

保护清单为 32 张直接 owner 私有表、10 张父链归属私有表，另 1 张全局只读维护凭证。公共目录、认证及系统表继续依赖应用授权。边界是可信身份绑定及事务清理；持有任意 SQL 会话控制权者可改身份 GUC，不在本期已验收边界，不能宣称覆盖全部表或任意 SQL 注入。

Redis 验证授权先于访问、拒绝不可复用结果、TTL/失效、原子限流及并发租约等功能。结果缓存当前没有业务消费者，不能宣称自动复用或业务加速。租约为 3605 秒，覆盖 Runtime 3600 秒上限；正常 release 即时释放，崩溃最坏约一小时回收。

最终后端输出：

```text
SKIPPED [1] backend\tests\unified_coach\test_skill_catalog.py:90: Windows symlink creation privilege unavailable
3204 passed, 1 skipped in 1200.92s (0:20:00)
```

前端构建 28.11 秒通过，仍有压缩后 chunk >500 kB 警告；完整重跑为 58 文件、357 passed（214.60 秒）。首轮曾因 en/progress 冷懒加载在 5 秒仍处于 stillLoading 导致 356 passed / 1 failed；没有修改断言，定向 40 passed（18.32 秒）后完整通过，不声称已消除全部 flakiness。六域 API fixture 独立复验为 6 passed（19.60 秒）。

## 失败历史与最终批次选择

早期全量在 56%（1800/3201）中断且有 2F；随后 `728abe1` 完整结果为 **25 failed / 3179 passed / 1 skipped（1094.10 秒）**。其中 23 个 catalog 初始化夹具、1 个 spy 健康列表契约、1 个显式 legacy 迁移预置问题通过六个测试文件修正，关联 92 项及六域 6 项通过。另一个真实 P2 是 Plan runner 漏传 `protocol_mode`，修补前 2 failed / 2 passed，修补后 4 passed。最终 `da8f0f7` 全量通过不抹去先前失败。

首个基准目录 `.tmp/plan2-benchmark-da8f0f7` 遭基础设施中断：Coach reference 为 35/36，`perf-retry` repeat 2 出现 `worker_error`，自动首错粗分类为 `invariant_mismatch`；日志有 PostgreSQL `system shutting down`，Docker Desktop 进程/引擎管道消失。退出原因未确认，OOM 标志为 false，不能臆测 OOM 或归因真实模型。经官方 CLI 恢复后，在相同源码下使用全新 retry1 目录重新采集全部八阶段；最终 120 runs 全部契约通过。失败批次保留，未挑其 35 个成功样本混入对照；最终批次的 100% 契约通过率不等于包含中断在内的所有实验运行可靠性。

## 复现命令（PowerShell）

前提：已安装项目锁定/声明依赖和前端依赖，已有隔离测试 PostgreSQL（容器 `fitlife-phase3-pg`）及 Redis（`fitlife-plan2-redis-test`）运行于上表端口。以下 DSN 为本地合成测试凭证；**pytest 会清理 public 表，绝不能替换成保留主库或生产库**。不要并行执行后端全量、RAG 或场景评估。测试 Redis 使用随机命名空间，不执行 flush。未启动生产服务或迁移保留数据。

```powershell
Set-Location -LiteralPath 'D:\code\vibe-coding\fitlife-agent'
$env:FITLIFE_TEST_DATABASE_URL = 'postgresql://fitlife:fitlife@127.0.0.1:15432/fitlife_test'
$env:DATABASE_URL = $env:FITLIFE_TEST_DATABASE_URL
$env:DATABASE_ADMIN_URL = $env:FITLIFE_TEST_DATABASE_URL
$env:DATABASE_ENFORCE_RLS = 'false'
$env:FITLIFE_TEST_REDIS_URL = 'redis://127.0.0.1:16379/15'
$env:REDIS_URL = $env:FITLIFE_TEST_REDIS_URL
$env:LLM_ENABLED = 'false'
Remove-Item -LiteralPath Env:DATABASE_SCHEMA -ErrorAction SilentlyContinue
$python = Join-Path (Get-Location) '.venv\Scripts\python.exe'
& $python -m pytest --version
if ($LASTEXITCODE -ne 0) { throw 'pytest unavailable in project interpreter' }
& $python -m pytest -q
if ($LASTEXITCODE -ne 0) { throw 'Backend regression failed' }
& $python -m backend.rag.evaluation --backend postgres --database-url $env:FITLIFE_TEST_DATABASE_URL --gate
if ($LASTEXITCODE -ne 0) { throw 'RAG gate failed' }
& $python -m backend.safety.redteam_suite --gate
if ($LASTEXITCODE -ne 0) { throw 'Red-team gate failed' }
& $python -m backend.task_evaluation.cli --help
if ($LASTEXITCODE -ne 0) { throw 'Evaluation CLI unavailable' }
$outputRoot = Join-Path (Get-Location) ('.tmp/plan2-reproduction-' + (Get-Date -Format 'yyyyMMdd-HHmmss-fff'))
New-Item -ItemType Directory -Path $outputRoot -ErrorAction Stop | Out-Null
foreach ($domain in @('coach', 'plans')) {
    $suite = "backend/task_evaluation/scenarios/performance_$domain.json"
    foreach ($strategy in @('reference', 'optimized')) {
        $output = Join-Path $outputRoot "$domain-$strategy"
        & $python -m backend.task_evaluation.cli --mode mock --suite $suite --strategy $strategy --repeat 3 --cache-state cold --max-calls 2000 --max-tokens 3000000 --max-seconds 1800 --output $output
        if ($LASTEXITCODE -ne 0) { throw "Evaluation failed: $domain/$strategy" }
    }
    $reference = Join-Path $outputRoot "$domain-reference"
    $optimized = Join-Path $outputRoot "$domain-optimized"
    $comparison = Join-Path $outputRoot "$domain-comparison"
    & $python -m backend.task_evaluation.cli --compare $reference $optimized --output $comparison
    if ($LASTEXITCODE -ne 0) { throw "Comparison failed: $domain" }
}
Push-Location -LiteralPath 'D:\code\vibe-coding\fitlife-agent\frontend'
try {
    npm.cmd run build
    if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed' }
    npx.cmd vitest run --maxWorkers=1
    if ($LASTEXITCODE -ne 0) { throw 'Frontend tests failed' }
} finally {
    Pop-Location
}
```

新输出目录避免覆盖历史。复现应再次核对源码、manifest、所有退出码、配对质量及 unknown usage；耗时随机器和缓存状态变化。本报告冻结的是已观测批次，不承诺逐毫秒重现。真实模型 live 评估、保留库迁移以及 main 合并/推送均未执行。
