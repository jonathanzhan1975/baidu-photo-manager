# 百度网盘照片与短视频集中管理台 — 测试方案与验收计划（借鉴 `xiaolai/checkmate`）

- **当前版本**：`v0.4.0`
- **更新日期**：2026-12-05

---

## 1. 测试体系核心原则（CheckMate 工程模式映射）

借鉴 GitHub 仓库 `xiaolai/checkmate` 的门禁与证据链体系，本项目全部采用 Python 3.12 构建了一套 **“声明式门禁映射 + 增量账本 + 零静默跳过 + 源码防篡改证书 + 临时目录泄漏检测”** 的验收系统：

1. **全文件所有权覆盖（`scripts/gates.json` + `run_gates.py --check-map`）**：Git 跟踪的每一个文件必须映射到至少一个门禁或显式登记在 `untested`，杜绝新增代码逃逸测试。
2. **增量账本（Ledger）与全量认证（`--full`）**：`--changed` 根据文件与门禁定义哈希增量运行受影响门禁；仅 `--full` 全量跑通并经 `aggregate_evidence.py` 校验运行前后源码哈希零篡改后，才签发 `.evidence/acceptance.json`。
3. **`TMPDIR` 隔离与泄漏检测**：每个门禁在独立临时 `TMPDIR` 中执行，退出时存在残留临时文件立即判失败；禁用 `python -O` 绕过断言。
4. **线下全自动 vs 用户持有实盘边界**：无真实账号测试凭据时，`--live-smoke` 返回退出码 `3`（`UNVERIFIED`），证书显式标注 `"liveSmoke": "deferred-user-owned"`，绝不静默跳过或伪造通过。

---

## 2. 验收门禁体系（6 个离线自动门禁 + 1 个实盘只读冒烟门禁）

| 门禁 | 脚本 | 核心验证内容 | 关键必过指标 (`requires`) |
| :--- | :--- | :--- | :--- |
| **`architecture`** | [test_module_boundaries.py](../scripts/test_module_boundaries.py) | AST 扫描 `domain / application / adapters / web` 四层依赖方向，并在临时副本注入 5 类违规依赖做**负向自证** | `dependencyDirection`, `domainZeroIO`, `negativeSelfTestPassed` |
| **`safety-audit`** | [test_safety_inventory.py](../scripts/test_safety_inventory.py) | 依据 [safety-inventory.json](../tests/safety-inventory.json) 审计全部百度端点（仅限 4 只读端点 + 阶段三 `gettemplatevariable`、`create(isdir="1")`、`filemanager(opera="copy")`、`share/taskquery`）；负向自证拦截 `delete/move/rename` 及未登记端点；验证 `BDUSS/STOKEN` 脱敏 | `readOnlyEndpointsVerified`, `noWriteApiCalls`, `credentialRedactionVerified` |
| **`unit`** | [test_unit.py](../scripts/test_unit.py) | 执行 `tests/unit/`（[test_domain.py](../tests/unit/test_domain.py)、[test_cookie_client.py](../tests/unit/test_cookie_client.py)、[test_archive.py](../tests/unit/test_archive.py)），覆盖脱敏报文解析、分类规则、MD5 去重、1-based 分页、`MockTransport` 异步复制与碰撞改名，并检查零未登记跳过 | `zeroUnexpectedSkips`, `fixturesVerified`, `dedupRulesVerified`, `mediaClassifierVerified` |
| **`scanner-fault`** | [test_scanner_fault.py](../scripts/test_scanner_fault.py) | 基于 `FakeBaiduClient` + `ManualClock` + SQLite WAL：验证双通道防漏、限流/过期/单目录报错/崩溃断点续扫、跳过已排除目录、暂缓 `/我的资源`、去重排除隔离、阶段三演练/容量预检/断点复制与失败重试；**150,000 条压测**（入库 `< 8s`、热力 P95 `< 500ms`、去重 P95 `< 800ms`、筛选 P95 `< 300ms`、DB `< 100MB`） | `dualChannelRecallComplete`, `rateLimitPauseResume`, `authExpiredPauseResume`, `failedDirRetry`, `scale150kBudgetPassed` |
| **`api-ui-e2e`** | [test_api_ui_e2e.py](../scripts/test_api_ui_e2e.py) | 启动隔离 Uvicorn/FastAPI 跑通凭据脱敏→双通道扫描→多层级目录规则→媒体筛选→去重→缩略图缓存代理→UTF-8 BOM CSV/JSON 导出→二期补扫 `/我的资源`→阶段三演练预览与云端复制归集→服务重启持久化→前端 `app.js` 所有 `/api/*` 与 `/openapi.json` 契约一致性 | `scanAndStatsFlow`, `dirRulesAndDedupFlow`, `thumbnailProxySafe`, `exportUtf8Verified`, `restartPersistenceVerified`, `frontendContractVerified` |
| **`gate-self-test`** | [test_run_gates.py](../scripts/test_run_gates.py) | 自证 `--check-map` 覆盖完整、临时 Git 仓库增量 `--changed` 选集准确、运行中途改源码被 `aggregate_evidence.py` 拒绝、向 `TMPDIR` 遗留文件立即报错 | `mapCoverageComplete`, `incrementalSelectionCorrect`, `midRunMutationRejected`, `tmpLeakDetected` |
| **`live-smoke`** | [test_live_smoke.py](../scripts/test_live_smoke.py) | 用户持有实盘只读验证：校验空间、图片第 1/2 页无重叠分页、视频样本、根目录列表与真实缩略图二进制魔数；无本地测试凭据时退出码 `3` (`UNVERIFIED`) | `passed`, `isVip`, `paginationVerified`, `thumbnailVerified` |

---

## 3. 版本回归与实盘冒烟记录

- **`v0.1.0`**：初版 6 项离线门禁全绿，15 万条压测全部达标。
- **`v0.1.1`（实盘只读冒烟回归）**：通过 `--live-smoke` 实盘发现并修复线上 1-based `page` 分页、`has_more` 推断、`list_dir` 缩略图回退与 VIP 容量判定（实盘容量、分页与缩略图验证全部通过）。
- **`v0.2.0` ~ `v0.2.1`**：新增目录跳过、`/我的资源` 暂缓与二期补扫、多层级聚合目录透视、去重隔离排除目录与界面提示反馈，全部 6 项门禁回归通过。
- **`v0.3.0`**：集成阶段三方案 A 云端安全复制归集，安全门禁与前后端端到端门禁同步扩展并通过全量认证。
- **`v0.3.1`（实盘写接口协议适配与熔断加固）**：通过实盘探针定位并修复 `/share/taskquery` `taskid` 查询参数、`from`/`error_code`/`task_errno=-30` 混合批次解析及 `/api/create` `rtype=0` 防重名目录；补充连续全败批次熔断单测并通过 6 项全量门禁与单条实盘复验。
- **`v0.3.2`（代码审查高优项收口加固）**：完成缩略图无 Cookie 独立 HTTPS 客户端与魔数校验、HTTP 异常 `bdstoken` 脱敏、`taskquery` 缺码与明细归属防假成功校验、单事务创建任务与含失败终态区分、前端 `escHtml` 转义与事件委托、以及 OpenAPI 版本统一，全量 6 项门禁认证通过。
- **`v0.4.0`（开源发布与全仓脱敏）**：完成全仓库隐私脱敏、重写中文开源 `README.md`、支持 `start.ps1 -DataDir` 多账号隔离，并通过全量 6 项门禁认证。
