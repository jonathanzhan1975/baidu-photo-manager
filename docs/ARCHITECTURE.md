# 百度网盘照片与短视频集中管理台 — 系统架构与技术方案

- **当前版本**：`v0.4.0`
- **更新日期**：2026-12-05

---

## 1. 总体分层架构

系统基于 Python 3.12 + FastAPI + SQLite WAL + 零构建原生前端，采用严格单向依赖的四层架构（由 `architecture` 门禁 AST 扫描强制约束）：

```mermaid
flowchart TD
    UI["本地 Web 管理台 (6个标签页: 总览扫描/目录热力/媒体库/去重/导出/云端归集)"]
    WEB["web 层 (app.py 装配根 + routes.py REST接口)"]
    APP["application 层 (ScanService / CatalogService / ThumbnailService / ArchiveService)"]
    ADAPTER["adapters 层 (BaiduCookieClient / BaiduOpenApiClient / SqliteRepository / LocalCredentialStore / DiskThumbnailCache)"]
    DOMAIN["domain 层 (models / protocols / parser / classifier / dedup / rate_limit / archive)"]
    DB[("SQLite WAL 本地索引库 (8张表)")]
    CLOUD["百度网盘服务端"]

    UI <--> WEB
    WEB --> APP
    WEB --> DOMAIN
    APP --> DOMAIN
    ADAPTER --> DOMAIN
    WEB -. 仅app.py装配 .-> ADAPTER
    ADAPTER <--> DB
    ADAPTER <--> CLOUD
```

### 层间依赖铁律
- **`domain`**：零第三方库、零 IO（禁止引入 `sqlite3` / `httpx` / `fastapi` 等），保证核心规则 100% 确定性单测。
- **`application`**：仅依赖 `domain` 与抽象 `Protocol`，禁止直接耦合具体 HTTP 客户端或数据库实现。
- **`adapters`**：实现百度网页端 Cookie 协议、SQLite WAL 持久化、本地凭据脱敏存储与缩略图磁盘缓存。
- **`web`**：`routes.py` 严禁直接访问数据库或外部 HTTP；仅 `app.py` 作为装配根组装服务与管理后台扫描/归集工作线程。

---

## 2. 百度网盘实盘协议适配现状

通过 `live-smoke` 实盘探测与回归验证，当前已适配以下线上真实接口契约：

| 端点 | 方法 | 用途与关键实盘适配细节 |
| :--- | :--- | :--- |
| `/api/quota` | `GET` | 查询空间总容量与可用空间；针对网页端省略 `vip_type` 的情况补充 `total > 2 TB` VIP 判定 |
| `/api/categorylist` | `GET` | 分类快扫（`category=3` 图片、`1` 视频）；**线上忽略 `start`，已改为 1-based `page` 分页**，缺失 `has_more` 时按 `len(files) >= requested_num` 推断翻页 |
| `/api/list` | `GET` | 目录树递归与缩略图刷新回退；同样采用 1-based `page` 分页 |
| `/api/filemetas` | `GET` | 强制 `dlink=0` 读取元数据；当线上省略 `thumbs` 时，[ThumbnailService](../src/baidu_photo_manager/application/thumbnail_service.py) 自动回退 `list_dir(parent_dir)` 获取刷新链接 |
| `/api/gettemplatevariable` | `GET` | 提取当前网页会话 `bdstoken`（阶段三目录创建与复制所需 CSRF Token） |
| `/api/create` | `POST` | 阶段三仅用于创建归档目录（安全门禁强制锁定 `isdir="1"`，实盘需传 `rtype="0"` 防止生成时间戳重复目录，`errno in {0, -8, 40}` 视为就绪） |
| `/api/filemanager` | `POST` | 阶段三仅用于云端复制（安全门禁强制锁定 `opera="copy"`、`ondup="skip"`，结合 `ArchiveService` 单事务建任务、连续 3 批全败自动熔断及含失败终态区分） |
| `/share/taskquery` | `POST` | 查询参数传 `taskid` 轮询异步复制状态；兼容实盘 `"from"`/`"error_code"` 及 `task_errno=-30`（缺码失败不放行；先验证明细归属本批后才对其余项判成功） |

> **安全边界**：静态与负向自证门禁持续拦截任何 `delete`、`move`、`rename` 与非目录 `create` 调用。

---

## 3. 本地 SQLite WAL 数据库设计（8 张表）

位于 `data/index.db`（开启 `WAL`、`synchronous=NORMAL`、`temp_store=MEMORY`、`busy_timeout=5000`）：

1. **`cloud_files`**：全盘文件元数据、`media_kind`、`source_tag`、`inferred_ym`、`paired_photo_fs_id` 与物化目录策略 `dir_action`。
2. **`app_meta`**：应用迁移状态（如 `default_deferred_dirs_seeded = '1'` 确保 `/我的资源` 默认屏蔽仅初次自动执行）。
3. **`scan_jobs`**：扫描任务状态与模式（含 `defer_my_resources` 开关）。
4. **`scan_checkpoints`**：分类游标与目录树逐目录断点状态（`pending / done / failed`）。
5. **`dir_rules`**：目录级策略表（`include / exclude / unset`）。
6. **`photo_decisions`**：单文件及去重组决策表（`pending / keep / ignore / duplicate_skip` 与 `primary_fs_id`）。
7. **`archive_jobs`**：阶段三方案 A 云端复制归集任务状态、碰撞改名数及进度计数。
8. **`archive_items`**：逐文件归集断点队列（`src_path`、`dest_dir`、`target_name`、`status`、`retries`）。

### 关键覆盖索引与 15 万级实测性能
- `idx_files_dir_agg (is_dir, parent_dir, media_kind, size, source_tag, dir_action)`
- `idx_files_dedup_v3 (is_dir, md5, size, dir_action, media_kind, fs_id)`
- `idx_files_filter (is_dir, media_kind, server_mtime DESC, fs_id, size, filename)`
- `idx_files_ym (is_dir, media_kind, inferred_ym)`
- `idx_archive_items_status (job_id, status)`

在 150,000 条模拟数据下，全量认证门禁实测表现：批量入库 `~4.05 s`（`~37,000 条/秒`）、目录热力透视 P95 `~60 ms`、MD5 去重聚合 P95 `~184 ms`、多条件分页筛选 P95 `~67 ms`、DB 文件约 `83.24 MB`。

---

## 4. 启动与运维

- [start.ps1](../start.ps1)：默认绑定 `127.0.0.1:18765`，若端口被占用自动在 `+0..+100` 范围内探测顺延可用端口，避免与本机既有服务冲突；支持通过 `-DataDir` 隔离多个账号的数据目录。
- 本地运行数据与凭据统一隔离保存在 `data/`（已加入 `.gitignore`，不入 Git）。
