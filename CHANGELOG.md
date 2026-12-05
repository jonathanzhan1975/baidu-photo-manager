# Changelog

All notable changes to `baidu-photo-manager` are documented in this file.

## [0.4.0] - 2026-12-05

### Added
- **开源版本发布（「百度网盘私人照片视频分类神器」）**：
  - 全面重写 [README.md](README.md)，清晰界定工具核心定位：**并非下载器，而是将百度网盘中分散在海量杂乱目录的私人照片与短视频筛选、去重、无损分类复制到网盘内的统一归档目录，再交由百度网盘官方客户端离线/满速下载**。
  - [start.ps1](start.ps1) 新增 `-DataDir` 可选参数（默认 `"$PSScriptRoot\data"`），支持通过独立数据目录轻松隔离多账号索引库与本地凭据。

### Changed
- **全仓库隐私脱敏与开源规范化**：清理文档、测试夹具与代码注释中的个人空间数字、示例目录名及本机绝对路径链接，统一升级至 `v0.4.0`。

## [0.3.2] - 2026-12-05

### Fixed
- **异步回执与终态准确性加固（`adapters/baidu_cookie.py`、`domain/models.py`、`application/archiver.py`）**：
  - 修复 `_poll_task` 与 `copy_files`：`status="failed"` 若缺失 `task_errno` 不再默认按 `0` 放行；当 `task_errno` 为 `12` / `-30` 时，先校验返回清单确实命中本批来源路径后才对未列出项计成功，防止异常回执造成“假成功”。
  - 新增 `ArchiveJobStatus.COMPLETED_WITH_ERRORS`：当归集队列跑完但仍存在 `failed_items > 0` 时明确提示「含失败项，请重试」，前端状态栏同步展示有效成功覆盖率，仅 `failed_items == 0` 才标记 `completed`。
- **缩略图代理隔离与魔数校验（`adapters/baidu_cookie.py`、`application/thumbnail_service.py`）**：
  - 缩略图下载拆出无账号 Cookie 的独立 `httpx.Client`，仅允许 `https://` 且白名单域名，手动校验最多 3 跳重定向并限制单图体积上限 `5 MB`。
  - `_detect_mime` 严格校验 JPEG / PNG / GIF / WEBP 魔数，拒绝将非图片响应写入磁盘缓存。
- **原子任务创建与错误脱敏（`adapters/sqlite_repo.py`、`adapters/baidu_cookie.py`、`web/routes.py`）**：
  - 新增 `create_archive_job_with_items` 单事务同时写入任务头与明细，并在结束前核对 `count_archive_items`，杜绝半截空任务误标完成。
  - `_get_json` / `_post_json` 与 `thumbnail_proxy` 统一截断异常文本，避免 `bdstoken` 或签名 URL 出现在 `last_error` 与接口响应中。
- **前端渲染与事件委托安全加固（`web/static/app.js`、`web/app.py`）**：
  - 引入 `escHtml` 转义动态路径/文件名/提示文本，并将目录操作与去重设主本按钮改为 `data-*` 属性 + 事件委托（修复目录名含单引号导致按钮失效的问题）；FastAPI 应用版本号同步绑定 `baidu_photo_manager.__version__`。

## [0.3.1] - 2026-12-05

### Fixed
- **阶段三实盘写接口协议适配（`adapters/baidu_cookie.py`）**：
  - 修复 `_poll_task`：将 `taskid` 正确放入 `/share/taskquery` 的 URL 查询参数（而非 POST 表单 body），解决全盘批处理误报 `errno=2` 失败的问题，并将异步轮询上限提升至 `30s`（60 次 × 0.5s）。
  - 修复 `copy_files` 实盘回执解析：兼容 `/share/taskquery` 返回的 `"from"` 路径键与 `"error_code"` 字段；当 `ondup="skip"` 混合批次返回 `task_errno=-30`（且 `list` 仅包含被跳过/失败项）时，准确识别未报错的同批文件为 `done`、`-8` 项为 `skipped_existing`。
  - 修复 `create_dir`：请求体补充 `"rtype": "0"`，杜绝重复建目录时百度自动生成带时间戳后缀的空目录（如 `_20261205_...`）。
  - 为 `_get_json` 与 `_post_json` 增加 HTTP `5xx` 轻量退避重试（最多重试 2 次）。
- **连续失败批次熔断保护（`application/archiver.py`）**：
  - `ArchiveService` 新增 `max_consecutive_failed_batches=3` 保护：连续 3 个批次 100% 全部失败（0 成功且 0 跳过）时自动将任务切为 `paused` 并记录错误原因，防止接口异常时盲跑耗尽队列。

### Documentation
- 同步更新 `docs/REQUIREMENTS.md`、`docs/ARCHITECTURE.md`、`docs/TEST_PLAN.md`、`README.md` 与 `CHANGELOG.md` 至 `v0.3.1`。

## [0.3.0] - 2026-12-03

### Added
- **阶段三（方案 A）：云端无损复制归集 → 官方客户端满速下载**
  - **纯领域归集规划器**（`domain/archive.py`）：支持按年/月（`YYYY/YYYY-MM`）、按年（`YYYY`）、保留原目录结构三种布局；禁止目标设为根目录 `/`，自动过滤目标目录内文件防递归自复制，对同目标目录同名文件确定性追加 `__{fs_id}` 防覆盖。
  - **云端目录创建与无损复制适配器**（`adapters/baidu_cookie.py`）：通过 `/api/gettemplatevariable` 获取 `bdstoken`，使用 `/api/create (isdir=1)` 创建目标目录、`/api/filemanager (opera=copy, ondup=skip)` 批量复制，并支持 `/share/taskquery` 异步任务轮询与部分失败项识别。
  - **SQLite 断点持久化与 `ArchiveService`**（`adapters/sqlite_repo.py`、`application/archiver.py`）：新增 `archive_jobs` 与 `archive_items` 表；支持只读演练预览（`preview_plan`）、网盘剩余空间 1.05x 预检、限流退避与 `errno=-6` 断点暂停/续传、以及单项失败重试（`retry_failed`）。
  - **Web 管理台新增「云端归集下载」标签页与 REST 接口**：`POST /api/archive/preview`、`POST /api/archive/start`（含一键试跑 10 个文件与全量归集）、`POST /api/archive/pause`、`POST /api/archive/resume`、`POST /api/archive/retry-failed`、`GET /api/archive/status`。
- **安全门禁升级**（`tests/safety-inventory.json`、`scripts/test_safety_inventory.py`）：白名单仅放行 `create_dir(isdir="1")` 与 `filemanager(opera="copy")`，继续静态严禁并负向自证拦截 `delete`、`move`、`rename` 及非目录 `create`。

### Documentation
- 新建并同步基线文档：[docs/REQUIREMENTS.md](docs/REQUIREMENTS.md)、[docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)、[docs/TEST_PLAN.md](docs/TEST_PLAN.md)（全部对齐至 `v0.3.0`，完整记录 `REQ-01 ~ REQ-11` 需求演进、实盘接口适配与 6+1 门禁状态）。
- 更新 [README.md](README.md) 使用流程与文档索引，并建立规范 Git 提交与 `v0.3.0` 版本标签。

## [0.2.1] - 2026-12-03

### Fixed
- **去重操作视觉反馈与状态区分**：
  - 点击「一键自动优选主本并跳过副本」时新增处理中禁用状态、完成提示条（展示已处理组数、保留主本数与跳过副本数）及错误提示；
  - 去重列表明确区分「已保留主本」（绿色）、「已跳过副本」（红色）与「推荐主本（待应用）」，并在去重汇总中显示已完成去重标记的副本进度。
- **去重范围与媒体库口径统一**：
  - `get_dedup_summary`、`get_dedup_groups`、`apply_auto_dedup_decisions` 限定仅针对 `media_kind IN ('photo', 'video', 'archive_suspect')` 计算，升级索引为 `idx_files_dedup_v3`。

## [0.2.0] - 2026-12-03

### Added
- **目录树扫描跳过已排除目录**：`ScanService._run_tree_channel` 在入队子目录与请求 `/api/list` 前实时校验 `dir_rules`，已标 `exclude` 的目录及其子目录直接跳过，节省百度接口请求配额。
- **默认暂缓扫描 `/我的资源`（两阶段扫描策略）**：
  - `ScanService.start_scan` 默认开启 `defer_my_resources=True`，在分类快扫与目录树扫描阶段均暂不拉取/入库 `/我的资源` 下的海量文件，优先完成个人相机/微信/手机备份目录的盘点。
  - 新增 `POST /api/scan/my-resources` 接口与前端 **「二期补扫 /我的资源」** 按钮，待其余目录整理完毕后再一键补扫 `/我的资源`，同时保留用户在 `/我的资源` 下已设定的子目录排除规则（如网课/资料目录）。
  - `SqliteRepository` 首次启动时自动执行一次性幂等迁移，在 `app_meta` 记录种子标记，将 `/我的资源` 设为默认排除，立即净化既有索引库。
- **多层级聚合目录热力透视与隐藏已排除目录**：
  - `GET /api/directories` 新增 `depth`（`0`=精确叶子目录、`1`=顶层目录、`2`=二级聚合目录、`3`=三级聚合目录）与 `hide_excluded` 参数。
  - 前端目录热力透视默认展示「二级聚合目录」并默认勾选「隐藏已排除目录」，支持整套网课/资料（如 `/我的资源/示例网课合集`）一键排除且隐藏已排除行。
- **照片与短视频库默认筛选优化**：前端默认勾选「仅看最终有效保留项」。

### Changed
- **零下载 MD5 去重彻底隔离已排除目录**：`get_dedup_summary`、`get_dedup_groups`、`apply_auto_dedup_decisions` 均增加 `dir_action != 'exclude'` 过滤条件，并升级覆盖索引为 `idx_files_dedup_v2 (is_dir, md5, size, dir_action, fs_id)` 维持 15 万级数据查询性能预算。
- 同步更新 `test_scanner_fault.py` 与 `test_api_ui_e2e.py` 门禁测试覆盖上述 4 项行为。

## [0.1.1] - 2026-12-03

### Fixed
- **实盘百度网页端协议适配**：
  - `BaiduCookieClient.list_category` 与 `list_dir` 改用 1-based `page` 分页参数（线上接口忽略 `start`），`parser.py` 在省略 `has_more` 时依据 `len(files) >= requested_num` 推断翻页。
  - `parse_quota` 补充基于 `total > 2 TB` 的 SVIP 识别。
  - `ThumbnailService` 在 `/api/filemetas` 不返回 `thumbs` 时自动回退 `list_dir(parent_dir)` 刷新缩略图链接。
- **启动端口冲突自适应**：`start.ps1` 默认端口调整为 `18765`，若被占用自动顺延检测可用端口。

## [0.1.0] - 2026-12-03

### Added
- 初始版本交付（阶段一 + 阶段二）：
  - 四层清晰架构（`domain` / `adapters` / `application` / `web`）与 CheckMate 风格 6+1 门禁验收体系。
  - Cookie 模式只读全盘双通道扫描引擎、SQLite WAL 本地索引库、手机照片/视频/Live Photo 识别、MD5+Size 去重、缩略图本地缓存代理、UTF-8 BOM CSV/JSON 导出与本地 Web 管理台。
