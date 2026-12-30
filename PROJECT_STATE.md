# PROJECT_STATE · YB-Distill (`v1.0.2` 发布基线 / `v1.1.0` Stage 5 R4 阻塞项已修净 · 待主理人拍板解冻)

- **项目名称**：`YB-Distill`（元宝视频知识蒸馏工坊）
- **出品方**：`D² Lab` (`328608614+D2-Lab7@users.noreply.github.com`)
- **发布基线**：`v1.0.2`（`main` 分支 `598fa15`，公开仓库 `D2-Lab7/YB-Distill`，`visibility: PUBLIC`，`Latest` Release 已发布）
- **当前开发分支**：`feat/v1.1.0`（本地隔离分支，基于 `v1.0.2` / `598fa15`；**Codex Stage 5 Round 4 所列全部阻塞项（4 P1 + 6 P2 + 1 P3）已完成本地收口并通过全量 `389 passed` 与真机 CP936 双击热测；未自动触发 Codex Round 5；便携 ZIP 保持发布冻结：尚未构建 `v1.1.0` `.zip`、尚未 `git push`、尚未操作 Release**）
- **架构定稿文档**：`./docs/RFC_V110_DESKTOP_AND_ENGINE.md`（**`Rev 2.2 · APPROVED_FOR_BUILD`**，已固化全部 11 项终审裁定）
- **正式便携包**：`dist/YB-Distill-v1.0.2-win64-portable.zip`
  - **体积**：`355.35 MB`（`372,616,497 bytes`）
  - **SHA-256**：`9265cd25c327b83664dbcc66cbcc138be74a9625f313792fd69b7d1d94707dba`
  - **内存扫描**：`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`（`third_party_build_refs=53`，已随包打包 `docs/` 离线文档与截图）
- **本地热测入口**：仓库根目录 `本地热测启动.bat` / `run_dev.bat`（仅在 `app_id + instance_id + listening PID` 三要素一致时平滑重启 `18765`，否则自动顺延 `18766..18795` 防误杀外部进程）
- **许可证**：`MIT License` + `Anti-Anthropic / No-Claude-Training Exclusion Clause`（见根目录 `LICENSE` 与 `ai.txt`）
- **文档与规范**：`./README.md`、`./README_EN.md`、`./CHANGELOG.md`、`./THIRD_PARTY_NOTICES.md`、`./docs/ARCHITECTURE.md`、`./docs/UI_DESIGN_SYSTEM.md`（唯一令牌源 `./app/static/tokens.css`）
- **构建锁清单**：`./scripts/portable_build_lock.json`

---

## 1. 三层物理隔离目录基线

| 目录 | 职责 | Git 跟踪 |
| --- | --- | --- |
| `./app/` | 后端源码（`corpus_factory/`）、离线双语前端（`./app/static/`，含 `i18n.js`）、图标与视觉资产、`./app/bin/` 优先二进制槽 | 是（不含二进制 exe/dll） |
| `./user_data/` | `config.yaml`、`state.db`、`.local_profile/`（含抖音隔离会话与可选 YouTube `cookies.txt`）、`media_archive/`、`cache/`、`tmp/checkpoints/`、`tmp/suspended_task.json` | 否（`.gitignore` 硬锁） |
| `./Corpus_Library/` | 默认 `./user_data/Corpus_Library/`（可指向外部云盘），存放轻量 Markdown、关键帧 / 阅读图、`_fusion_state.yaml` 与 `_stale_state.yaml` | 否 |

---

## 2. 本轮 `v1.0.0` 双盲收口与终审闭环摘要

### 2.1 六项底层 P0 修复
1. **11 套完整规则注入 + 防脑补/时效锚定**：Mode A（单条/创作者/汇总）与 Mode B（全部 4 类动作）统一经 `render_rule_markdown()` 注入完整规则正文；全量中英文规则统一追加「原片未提供 / Not provided in source」防脑补约束与 `[YYYY-MM]` 发布年月锚定。
2. **Mode B 单条精拆精确绑定与 `_singles` 同步**：要求显式 `work_uid` 并取消隐式回退；返回 `bound_work_uid` 与精确目标路径/YAML 模板；`scan_domain_sync_status` 与 `/api/distill/overview` 严格按 UID 匹配，杜绝同 `item_id` 跨作品误标。
3. **API 输出截断 Fail-Loud 拦截与费用保留**：默认 `max_tokens=4096`（全量汇总 `6144`），`length`/`max_tokens`/`content_filter`（含空正文）与未闭合代码块统一抛出 `OutputTruncatedError`（HTTP 422），不写成品、不推水位线，并将已扣费用持久化至 checkpoint 及 `truncation_cost_ledger.jsonl` 并回传 `actual_cost_usd`。
4. **>35 条动态分批与单条超预算强制校验**：传入真实 `total_chars` 与 `contact_sheet_count`；强制同时遵守 `batch_size` (1–10)、`24000` 字符与 `8` 张拼图预算；超长单条文本按字符边界分段，单条拼图超限 Fail-Loud 拒绝。
5. **YouTube 批量字幕直通与历史补抓配额修正**：YouTube 批量/单条采集有字幕且非 `visual_demo`/`retain_raw` 时跳过视频下载与 Whisper，直出 `subtitle_direct`；`max_items` 配额仅计入本次新增/未完成作品，已完成作品与已完成断点种子不占配额。
6. **急停后续跑重置、代码块缩进与热测防误杀**：全量采集/补下/蒸馏/汇总入口统一重置 `stop_event`；阅读器 `renderMarkdownToHtml` 完整保留围栏代码块缩进与空行；`本地热测启动.bat` / `run_dev.bat` 严格执行 `app_id + instance_id + listening PID` 三要素核验。

### 2.2 产品与双语闭环
- **双档 Agent 知识包**：`compact`（精简规则包）与 `full`（完整资料包），按最新全量基线 + 所有严格更新的增量汇总合并导出（按日期、`HHMMSS`、微秒/`created_at` 与 `mtime_ns` 排序），附紧凑来源作品索引表与实时 doc/char/token 预估，全程强制目录边界校验（`_safe_read_text`）。
- **陈旧派生标记 (`_stale_state.yaml`)**：移动或删除已参与提炼/汇总的作品自动标陈旧；损坏 YAML 视为 `summary_stale=True, corrupt=True`；仅在完整重提且失效来源已移除后清除创作者标记，仅在全部创作者洁净后的全量汇总清除总库标记。
- **采集→蒸馏一键接力 & 新建专题规则骨架**：单条采集结果条及记录行支持一键跳转携带 `work_uid`；新建专题默认预填中英通用高质量 5 项规则骨架。
- **双语与安全收口**：欢迎引导内嵌 `中文 / EN` 切换并按浏览器语言自动初选；快照与增量日志解析器全链路兼容中英文二级标题；设置页 API Key 改 `type="password"` + 单色 SVG 显隐开关；清理 `CHANGELOG.md`、对齐 `docs/ARCHITECTURE.md` 为 11 套专题、补齐双语 README 源码运行与隐私边界说明，并重拍 4 张像素与 SHA-256 完全不同的门面实拍图。

---

## 3. 四层验证与单轮 Codex 终审记录

| 门禁 | 实测结果 |
| --- | --- |
| 语法与差异检查（`node --check`、42 个 `app/` Python AST） | `PASS`（零 `1.0.1` 残留） |
| Gate 1–3 全量 `pytest -q`（含零 Emoji、令牌与禁词守卫、双语词典对称、`v1.0.2` 5 项挂起死锁/放弃/恢复/分流/无 `--no-sandbox` 回归、Playwright Edge `pageerror == 0` & `console.error == 0`） | **`197 passed in 69.59s`** |
| `v1.0.2` 专项修复核验 | 急停原子清理 `suspended_task.json`；`DELETE /api/tasks/suspended` 与 `POST /api/tasks/suspended/clear` 持久生效；`resume` 自动清 `stop_event` 并自愈损坏/假挂起上下文；YouTube 分流管理弹窗零误弹抖音；Windows 启用 `chromium_sandbox=True` 且零 `--no-sandbox` |
| `v1.0.1` 欢迎弹窗实测几何值（`zh` / `en` × `1280×800` / `1920×1080`） | `btn_w: 41.4px / 50px`、`h2_w: 506px`、`p_w: 506px`、`img: 200×200px`、零重叠、零横向溢出 |
| Codex 单轮只读终审（`codex_final_v1_0_0_signoff.md`） | 原始裁定 `FAIL`（0 致命 / 5 高危 H01–H05 / 6 中危 M01–M06 / 3 建议）；**已按单轮熔断原则在本地一次性修净全部 H01–H05、M01–M06 及建议 1–3**，新增专项回归测试并复跑全绿 |
| Gate 4 裸机净室验收（`verify_portable_cleanroom.ps1`） | **`ALL PASS`**（空 PATH + 无 CUDA 平滑降级 CPU、`11` 个初始专题、`/static/i18n.js` 200、内置 `ffmpeg`/`ffprobe`/`yt-dlp` 正常、单实例防多开、覆盖 `app/` 零损失升级） |
| 原自用仓库隔离校验 | 严格 `0 diff` / 未改动（`LastWriteTime: 2026-12-28 19:15:03`） |

---

## 4. `v1.1.0` Stage 3A（后端引擎、原子数据层与混沌测试）完成态

### 4.1 交付摘要（严格 28 文件：`RFC` + Slice 3A 26 文件 + `PROJECT_STATE.md`）
- **RFC 定稿**：`./docs/RFC_V110_DESKTOP_AND_ENGINE.md` 更新为 `Rev 2.2 · APPROVED_FOR_BUILD`（固化全部 11 项终审裁定，并对第 5–6 行路径完成脱敏以通过仓库隐私扫描）。
- **子步 3A-1（数据、安全与进程树底座）**：`./app/corpus_factory/models.py`、`paths.py`、`security.py`、`db.py`、`proc_guard.py`、`./tests/test_v110_migration_recovery.py`
  - 四分支原子迁移（先只读检查 `PRAGMA user_version > 2` 零字节拒开再设 WAL；空库直建 41 列禁 `ALTER`；旧库在线备份 + `BEGIN IMMEDIATE` 全表摘要防同秒竞态；提交后失败分离空库隔离与旧库 `.db_recovery_pending.json` 可重入还原）；
  - `DataDirFileLock`、`probe_legacy_active_instance()`（`ExitCode=11 LEGACY_INSTANCE_ACTIVE`）、`bind_available_socket()`、端口级 `validate_same_origin(..., bound_port=...)`、`SessionTokenManager`、票据/Cookie 脱敏、重解析点校验；
  - `Win32SuspendedProcess`（`JOBOBJECT_EXTENDED_LIMIT_INFORMATION sizeof=144`、`ResumeThread` 成功即关 `hThread`、保持 `hJob` 打开核验 `ActiveProcesses==0`、`WAIT_TIMEOUT`/`WAIT_FAILED` 保留句柄并返 `stopped=False, still_alive=True`、`>4MB` stdout 溢写）。
- **子步 3A-2（引擎核心、适配器与媒体/蒸馏协作取消）**：`./app/corpus_factory/engine/`（`__init__.py`、`error_classifier.py`、`recovery.py`、`job_engine.py`）、`adapters/`（`__init__.py`、`base.py`、`youtube/parser.py`、`youtube/adapter.py`、`douyin/adapter.py`）、`library/reader.py`、`media/`（`visual_sampler.py`、`ffmpeg_tools.py`、`ocr_engine.py`、`whisper_engine.py`、`router.py`）、`distill/`（`llm_provider.py`、`mode_a.py`）
  - 四级错误分类器与 `YouTubeAuthStateStore`（`youtube_auth_lock` 叶子锁零磁盘 IO，锁外算 sha256、锁内纯内存 CAS）；
  - 4 步启动崩溃自愈（先于僵尸收敛处理 `publish_journal`，移 `.bak` 前先落盘 `publishing` 旧新哈希与 `existed_before`；旧 `suspended_task.json` 无损重建兼容短链 0-Item 挂起与孤立补下审计批次）；
  - `CaptureJobEngine`（13 态 45 边 Job 状态机、断路器、断点续扫先探第 1 页头部、三集合独立持久化、五维 `work_uid` 与 `.md` frontmatter 复核、`execution_gen` CAS、`client_request_id` 幂等）；
  - `AdapterRegistry`（卡槽 1）、`SubtitleFetchResult` 兼容包装、抖音短时/混合 CDN 统一刷链、Whisper `GetProcessTimes` 进程级 CPU 活跃度与迟到结果丢弃、`llm_provider` 关闭在途 `httpx.Client` 取消。
- **子步 3A-3（调度投影、FastAPI 整合与混沌测试）**：`./app/corpus_factory/task_scheduler.py`、`./app/corpus_factory/web/app.py`、`./tests/test_v110_migration_recovery.py`（65 项）、`./tests/test_v110_engine_chaos.py`（71 项）
  - `SuspendedTaskStore` 增加 `v110_db_projection` 标识、DB 权威源单向刷新与旧急停持久清理（重启不复活）；
  - `ActiveWorkRegistry` 完整登记全部 6 类 `op_kind`（含 `POST /api/distill/run_single`、`POST /api/distill/run_batched`、真实路由 `POST /api/distill/fuse`）；
  - 对齐旧 `POST /api/tasks/resume`、`DELETE /api/tasks/suspended`、`POST /api/tasks/suspended/clear`、`POST /api/items/{item_id}/redownload_media` 的 `proc_manager.stop_event` 兼容复位与损坏上下文清理契约。

### 4.2 Stage 3A 准出质量门禁实测结果

| 门禁项 | 实测结果 |
| --- | --- |
| Slice 3A 26 文件 Python AST 解析 | `AST_OK: 26/26 files parsed with 0 errors` |
| `git diff --check` | `PASS`（ExitCode 0） |
| 全量 `pytest -q`（含宿主机 Playwright） | **`333 passed in 104.38s (0:01:44)`** |
| 原有 197 项回归测试 | **`197 / 197 PASS`**（旧测试文件 `0 diff`） |
| 新增迁移恢复 / 引擎混沌测试 | `65 passed` + `71 passed`（覆盖 `C01–C12`、`C15–C16`、`C18–C23`、`C24-A`） |
| `P3-01` 万条 Item 状态聚合耗时基准 | **`11.08 ms`**，恒等式差额 `0` |
| `.pyc / .pyo` 字节码零污染检查 | 基线 `55` → 当前 `55`（新增/改动 `0`） |
| 残余进程与临时目录检查 | 残留 `yt-dlp`/`ffmpeg`/`ffprobe` = `0`，残留 `yb_*` 临时目录 = `0` |
| 原自用对照仓隔离校验 | 复核基线完全一致（严格未改动源码与业务数据） |

### 4.3 Stage 3B 交接清单（桌面壳、前端、打包与净室）
- **后端已就绪可直接对接的接口与钩子**：
  - `./app/corpus_factory/web/app.py::create_app(..., require_session_token: bool = False, bound_port: int | None = None, desktop_hooks: Any | None = None)`（默认向后兼容）；
  - 端口级会话令牌中间件：`GET /_desktop_boot?ticket=<boot_ticket>`、无 Cookie 访问 `GET /` 返回等待页、`<img>`/只读 GET 允许 `yb_session` Cookie、写请求强制 `Host`/端口 + `X-YB-Session-Token`、`POST /api/desktop/activate` 与 `POST /api/desktop/shutdown`（校验 `X-YB-Wake-Token` 并回调 `desktop_hooks`）；
  - `app.state` 挂载对象：`active_work_registry`、`session_token_manager`、`job_engine`、`youtube_auth_store`、`startup_recovery_report`（`DB_RECOVERY_REQUIRED` 时拒绝写请求返回 `503`）；
  - 异步任务与归档 API：`POST /api/jobs/capture`、`GET /api/jobs`、`GET /api/jobs/{job_id}`、`POST /api/jobs/{job_id}/{pause|resume|cancel|archive|retry_failed|rebuild_remaining}`、`POST /api/items/{work_uid}/retry`；
  - `./app/corpus_factory/paths.py`：`DataDirFileLock`、`probe_legacy_active_instance()`（`LegacyInstanceActiveError`, `exit_code=11`）；
  - `./app/corpus_factory/security.py`：`bind_available_socket()`、`validate_same_origin(..., bound_port=...)`、`SessionTokenManager`、`assert_no_reparse_point()`。
- **尚未触碰的 26 个 Slice 3B 文件**：`./app/corpus_factory/__init__.py`、`desktop.py`、`desktop_bridge.py`、`desktop_tray.py`、`window_state.py`、`server.py`、`./app/static/{index.html,app.js,i18n.js,styles.css}`、`requirements.txt`、`pyproject.toml`、`run_dev.bat`、`本地热测启动.bat`、`start_yb_distill.bat`、`./scripts/{build_portable.ps1,portable_build_lock.json,verify_portable_cleanroom.ps1}`、`README.md`、`README_EN.md`、`docs/ARCHITECTURE.md`、`CHANGELOG.md`、`THIRD_PARTY_NOTICES.md`、`tests/test_v110_desktop_shell.py`、`tests/test_ui_playwright.py`（以及 `PROJECT_STATE.md` 后续终态刷新）。
- **待 Stage 3B / Gate 4 补录项**：`C17`、`C24-B`、`C25`、`P2-08` 首启 WebView2 Profile 磁盘字节数与 11 个原生二进制完整 Authenticode 状态表已在下方 §5 实测补录；`C26` 真实 `v1.0.2 -> v1.1.0` 便携包升级净室验收待主理人解除打包冻结后执行。

---

## 5. `v1.1.0` Stage 3B（独立桌面壳、批次战报前端、构建/净室脚本）与 Stage 4 全量验收完成态

### 5.1 交付摘要（严格 26 个 Slice 3B 文件 + 1 处旧锁断言 1 行同步，零打包 / 零外推）
- **独立桌面程序壳（`pywebview==6.1` + WebView2）**：`./app/corpus_factory/__init__.py`（唯一版本号权威源 `1.1.0`）、`desktop.py`、`desktop_bridge.py`、`desktop_tray.py`、`window_state.py`、`server.py`、`requirements.txt`、`pyproject.toml`。
  - `--headless-server` / `CF_HEADLESS_SERVER=1` 预检前分流兼容无头调试与 CI；
  - 空白占位页初始化屏障（P2-06）：先以纯空白 HTML 建窗，待 `window.events.loaded` 后严格在 STA 线程解除默认 `NewWindowRequested` 并挂载唯一 `DesktopNavigationGuard`，随后签发单次 `<boot_ticket>`（`TTL=30s`）授权进入 `/_desktop_boot`；
  - 两阶段关闭状态机（P0-03）：复用 WinForms STA `NotifyIcon`（硬截断 `<= 63` 字符），原子覆盖全部 6 类 `op_kind`，`DRAIN_BLOCKED` 超时不释锁、不删运行文件；关机前改用 autocommit 独立连接执行 `PRAGMA wal_checkpoint(TRUNCATE)`；
  - 原生桥接对话框：`get_capabilities`、`get_session_token`、`pick_directory`、`pick_youtube_cookies_file`、先弹框后生成的 `save_export_file`、带重解析点校验的 `reveal_in_explorer`、`open_external_url` 与卡槽 3 `pick_local_media_files`。
- **本地启动脚本（默认独立桌面窗口）**：`本地热测启动.bat`、`run_dev.bat`（支持 `--restart` 三要素 `app_id + instance_id + listening PID` 核验后空闲优雅停机，支持 `--headless-server`）、`start_yb_distill.bat`（支持 `--desktop` / `--headless-server`）。
- **前端批次战报与失败补抓闭环**：`./app/static/index.html`（`?v=1.1.0`）、`app.js`、`i18n.js`、`styles.css`（`tokens.css` 严格 `0 diff`，零硬编码色号、零 Unicode Emoji、双语词典 100% 对称）。
  - 对接 `/api/jobs/capture` 与 `/api/jobs/{job_id}` 异步轮询、5 项 KPI 批次战报摘要卡、条目明细与人话原因、暂停/继续/终止/归档/重建剩余项/补抓失败项；
  - 「最近采集记录」状态筛选胶囊（`全部`/`可重试失败`/`已跳过受限`）、单条重试、专题级一键补抓失败项（含可选复查首映）、交付形态徽章；
  - 顶栏 YouTube 三态健康度胶囊（`expired` / `required` 显示琥珀黄灯，不假绿灯）与顶部中断批次恢复横幅。
- **构建/净室脚本与双语门面文档（仅落盘与静态/提取编译校验，未打包 `.zip`）**：`./scripts/portable_build_lock.json`（`schema_version: 2`，56 包）、`build_portable.ps1`（单一版本源校验、`FTS5` 必检、`proxy_tools` 离线校验、`yt_dlp_shim.cs` 全量排空至 EOF、`launcher.cs` WebView2 四段校验 + 旧版拦截 + 单实例唤醒/闪烁兜底 + 200ms 非阻塞启动提示窗）、`verify_portable_cleanroom.ps1`（双模式 + `FTS5` + `C26` 回退清单与可选旧包冲突拦截）；更新 `README.md`、`README_EN.md`（补齐 5 项专题硬约束）、`docs/ARCHITECTURE.md`、`CHANGELOG.md`、`THIRD_PARTY_NOTICES.md`。
- **白名单外唯一 1 行外科修正登记**：`./tests/test_unit_codex_merged_r3_regressions.py:408` 将旧包锁断言 `assert len(lock_data["packages"]) == 49` 同步为 `56`（对应 RFC §4.4 锁包数量变更；Slice 3A 全部 26 个文件、`./app/static/tokens.css` 及其他全部旧测试文件严格 `0 diff`）。

### 5.2 Stage 4 全量验证门禁实测结果

| 门禁项 | 实测结果 |
| --- | --- |
| `node --check`（`i18n.js` / `app.js`） | `PASS`（ExitCode `0`） |
| 设计令牌 / 零 Emoji / 禁词 / 双语词典对称 | **`7 passed in 0.58s`** |
| `tests/test_v110_desktop_shell.py`（`C13` / `C14` 6 类任务+`DRAIN_BLOCKED` / `C17` 真实 `csc.exe` 启动器 / `C24-B` 真实 `csc.exe` >4.5MB EOF 排空 / `C25` 极小屏+63 字符托盘 / 50 条混合故障压测+暂停插队单条续跑+补抓 / 真实 `pywebview` WebView2 烟测 / PowerShell AST） | **`14 / 14 PASS`** |
| `tests/test_ui_playwright.py`（Edge 真浏览器，含新版战报、筛选、失效黄灯、双语与零溢出） | **`PASS`**（`pageerror == 0`, `console.error == 0`, `http_500s == []`） |
| 宿主机全量 `pytest -q` | **`347 passed in 136.58s (0:02:16)`**（ExitCode `0`） |
| `git diff --check` | `PASS`（ExitCode `0`） |
| `.pyc / .pyo` 字节码零污染检查 | 基线 `55` → 当前 `55`（净增 `0`） |
| 残余后台进程 / `%TEMP%\yb_*` 目录 | `0` / `0` |
| 发布冻结校验（`dist/*1.1.0*.zip`） | `0`（尚未构建 ZIP、未 `git push`、未操作 Release） |
| 原自用参考仓隔离校验（`PROJECT_STATE.md LastWriteTime`） | `2026-12-28 19:14:41`（绝对未触碰） |

### 5.3 `P2-08` 实测补录：首启 WebView2 Profile 体积与 11 个原生二进制签名表

- **首次启动 WebView2 Profile 真实磁盘占用**（隔离沙盒 `test_real_pywebview_webview2_window_smoke_and_profile_bytes` 实测）：**`158 files, 8,277,099 bytes`（约 `7.89 MiB` / `8.28 MB`）**。
- **11 个原生 `.dll/.pyd` 完整 `Get-AuthenticodeSignature` 与 SHA-256 核验表**（`corpus-factory-oss\.venv\Lib\site-packages` 实测）：

| 相对路径（`site-packages/`） | 大小 (bytes) | Authenticode 状态 | 签名主体 | SHA-256 |
| --- | ---: | --- | --- | --- |
| `_cffi_backend.cp312-win_amd64.pyd` | `181,248` | `NotSigned` | `-` | `9af5e4f68a41f26b726f2e9424f9d58a4f5666189f6a48be95f406b257102aec` |
| `clr_loader/ffi/dlls/amd64/ClrLoader.dll` | `10,752` | `NotSigned` | `-` | `07f62bcb1b70320f221ffb2cfc5ce6133815195f3e7cdb8d833222506188c2ac` |
| `clr_loader/ffi/dlls/x86/ClrLoader.dll` | `10,752` | `NotSigned` | `-` | `3128381d133f4ff746add70100cfef713ce2d78f2b12c02ec24ec453c5dfab0d` |
| `pythonnet/runtime/Python.Runtime.dll` | `451,584` | `NotSigned` | `-` | `2ebd4492e28442ef1f1af587afe5b3a090c2ebfa220758ded4f1450f2a27f13a` |
| `webview/lib/Microsoft.Web.WebView2.Core.dll` | `603,712` | `Valid` | `CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US` | `cb8c852fcc4ef55d630b64d171dc11538bb25258041ed22cf31735982a2e09e3` |
| `webview/lib/Microsoft.Web.WebView2.WinForms.dll` | `38,976` | `Valid` | `CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US` | `e62056bee28ab094071144b47371009a6fbc162f9aea184719f2e86ed515f7f8` |
| `webview/lib/WebBrowserInterop.x64.dll` | `7,168` | `NotSigned` | `-` | `f6a646470f0e1058224a52e8e2e217501dca46939b30bfc9a5dd4dcdd43f088d` |
| `webview/lib/WebBrowserInterop.x86.dll` | `7,168` | `NotSigned` | `-` | `4e527297fbea7c5a0419f3a6af307c2681787beb0bf0ef3fea849a7fd85a08dc` |
| `webview/lib/runtimes/win-arm64/native/WebView2Loader.dll` | `139,840` | `Valid` | `CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US` | `277e84cd9474ef6302ff3bc91706ccac9bc709cd226de4dbd7dad28571b2bc05` |
| `webview/lib/runtimes/win-x64/native/WebView2Loader.dll` | `165,960` | `Valid` | `CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US` | `271b57e3ec03c436a15d80cafeb9fd1618a43793233d8b05c9446f8de0a51be4` |
| `webview/lib/runtimes/win-x86/native/WebView2Loader.dll` | `116,312` | `Valid` | `CN=Microsoft Corporation, O=Microsoft Corporation, L=Redmond, S=Washington, C=US` | `7f362fd98cc243ad620f2d0a4a6c223df80f960c4e19a2d9972f4af7938565cf` |

---

## 6. `v1.1.0` Stage 5 审计与收口状态（四维严格分栏 · P3-2）

| 维度 | 状态口径与清单 |
| --- | --- |
| **① 源码已修复（本轮 R4 阻塞项收口，基于 `899c328`）** | **4 P1**：`H03`（`job_engine.py` `_drain_remaining` 必调 `on_complete`；`web/app.py` `_sync_task_bindings` 代次保护 + `task_kind` 判定单条 `completed_with_issues` 零成功失败为 `error`）、`H07`（`security.py` 规范化敏感键拦截 `api-key`/`passwd`/`sessionid` 等变体，业务配置改用 `scrub_option_credentials_only` 彻底解耦 OS 用户名脱敏，URL 伪装路径不予豁免）、`H04`（`desktop.py` `_abort_boot_and_exit` 将唤醒屏障、停服、关窗与实例文件清理全部前置到同步 `MessageBoxW` 之前）、`H05`（`proc_guard.py` `_close_handles` 逐句柄容错重试、`stop()` 在 `hProcess` 为空时仍重试关闭残留句柄、降级已退出进程跳过 `_kill_process_tree`、`stop_all` 可收敛已死进程的 IO 告警记录）；<br>**6 P2**：`M02`（`app.js` 跨 Job 迟到响应整包丢弃、`renderJobReport` 切 Job 先停旧轮询、`btnRecoveryJump` 先停旧轮询）、`M05`（`ProcessTreeManager._inflight_watermarks` 单实例在途防线程累积、`db.py` `transaction(timeout_sec=...)` 限时锁等待、`stop_tasks` 限时获取 `projection_lock` 且超预算禁清投影）、`M12`（`desktop.py` 写实例文件前校验 `boot_deadline`、`_maybe_publish_window_ready` 过期拒发就绪、移除 `max(0.05, ...)` 强行赠时、超时必停服务线程；`build_portable.ps1` `launcher.cs` 导出 `CF_BOOT_DEADLINE_EPOCH`）、`H02-R`（`cancel()` 成功后自动 `reconcile_unsettled_drain_job` 核销占位，新增 `retry_unsettled_drains()` 与 `/api/system/status` 暴露）、`M10`（`yt_dlp_shim.cs` 周期 `WaitPumpWithErrorCheck` 检测延迟 IO 错误后切至有限退出）、`C26-R`（`verify_portable_cleanroom.ps1` 新增 `Start-DesktopAndWait` 实现桌面/无头双模式真分流，分别记录 `base_launch_mode` 与 `c26_upgrade_mode`）；<br>**1 P3**：`P3-1`（`verify_portable_cleanroom.ps1` 精确匹配 `^backups/state_pre_v110_\d+_\d+_[0-9a-f]+\.db$` 并对照 `schema_migrations.backup_path` 执行 `quick_check` 与 SHA-256 记录）。 |
| **② 宿主机全量 pytest 与真机实测（本轮已通过）** | 全量 `pytest -q`：**`389 passed in 157.41s (0:02:37)`**（`0 failed, 0 errors`；新增覆盖 `H03` 三反例、`H07` 双反例、`H04/M12` 阻塞弹窗前清理+过期拒发、`H05` 部分句柄重试与降级免重杀、`H02-R` 核销、`M02` 跨 Job 切换、`M05` 单飞线程与投影锁预算、`M10` 延迟破管、`C26-R/P3-1` 脚本与备份校验）；<br>真机 CP936 `cmd.exe /d /c 本地热测启动.bat --no-pause`：**`BAT_EXIT=0`**，`window_ready=True` → `/api/desktop/shutdown` `ok=True` → `INST_REMOVED=True`；<br>静态与卫生门禁：`node --check`、74 文件 Python AST、2 脚本 PowerShell AST、`git diff --check`、`tokens.css` `0 diff`、`app/` 下 `.pyc/.pyo` = **`39`**、`dist/*1.1.0*.zip` = **`0`**、参考仓 `LastWriteTime: 2026-12-28 19:14:41`（未触碰）。 |
| **③ Codex 独立审计已闭环（历史定论）** | Round 4（`codex_v110_stage5_r4_targeted_audit.md`，针对 `899c328`）裁定：`0 P0`、`7/17 ✅ 闭环`（`H06`、`M04`、`M09`、`N01`、`N02`、`P3-2`、`P3-4`），检出 `4 P1 + 6 P2` 阻塞及 `P3-1` 建议；<br>**注**：本轮针对上述 Round 4 全部阻塞项的修复**尚未**经过 Codex Round 5 独立复验（按用户拍板与节律控制未自动启动，待主理人决定是否直接解冻构建并执行真实双模式 C26 净室验收）。 |
| **④ 待解冻真实构建与净室验收** | 尚未构建 `dist/YB-Distill-v1.1.0-win64-portable.zip`、尚未 `git push` 或操作 GitHub Release、尚未执行携带真实 `v1.0.2` ZIP 的桌面/无头双模式 C26 净室升级验收。 |

### 6.2 测试文件变更精确登记
- `tests/test_unit_codex_merged_r3_regressions.py:408`：既有 1 行锁包数适配（`49 -> 56`）；
- `tests/test_ui_playwright.py`：保留全部既有断言零删改，新增 `v1.1.0` 留空 `max_items`、`M02`（同 Job 慢第 1 页 + 跨 Job A→B 取消防劫持）、`M04` 缺 `task_id` 拒发、`M09` 桥接挂死限超时、`N02` `ready` 后次级 500 零回退失败，以及 `test_ui_playwright_desktop_shell_zero_scrollbars`（三视口 × 三主页签零滚动条、内容总高 `<= 710px`、`1120px` 对齐、备注框展开/收起、30 条长列表内部滚动且顶栏/页签栏固定不动）；
- `tests/test_v110_desktop_shell.py`、`tests/test_v110_engine_chaos.py`：覆盖 H01–H07、M01–M12、N01、C26-R、P3-1、P3-4、黄金默认窗口 DPI 换算/旧版 `schema_version` 升级与 `pywebview 6.1` DIP 预补偿及真实 `csc.exe` 编译校验。

---

## 7. `v1.1.0` 桌面窗口黄金初启尺寸、DPI 精确换算与零废滚动条精修（本地热测完成态 · 发布冻结）

- **DPI 逻辑尺寸换算与一步到位居中（`app/corpus_factory/window_state.py` & `desktop.py`）**：
  - `SCHEMA_VERSION` 升至 **`3`**（自动识别并淘汰旧版 `v1`/`v2`/无版本偏小窗口，触发 `reset_reason = "schema_upgrade"` 并居中重建落盘，此后完整记忆用户手动拖拽/位置/最大化）；
  - 基准逻辑尺寸升级为 **`1400 × 920` DIPs**（按主屏 `dpi_scale` 换算并以 `rcWork` 的 `0.88 / 0.90` 封顶居中），常规最小尺寸升级为 **`1180 × 740` DIPs**（兼容 `C25` `600×400` 极小屏不倒挂）；
  - 新增 `get_winforms_scale_factor()` 与 `compute_pywebview_create_args()` 对 `pywebview==6.1` `BrowserForm.__init__` 做 DIP 预补偿，并于屏障阶段校准精确物理像素 `MinimumSize`/`Bounds` 且修复 `_reclamp_to_current_monitor()` 硬编码旧 `schema_version=2`。
- **桌面固定壳与零废滚动条精修（`app/static/index.html`、`styles.css`、`app.js`）**：
  - `html, body` 锁死 `height: 100%; overflow: hidden;`，顶栏与页签栏 `flex: 0 0 auto` 固定置顶，下方 `.workspace-scroll` 独立承载纵向滚动（不使用 `scrollbar-gutter: stable`）；
  - 紧凑化卡片内边距/间距、`#singleNoteInput` 默认单行 `40px`（聚焦/自定义要求/多行自动展开）、`#copyPromptOutput` 默认 `rows="4"`、阅读器 `min-height: 520px`；
  - 补齐 6px 极简透明轨道 WebKit 桌面滚动条（隐藏三角箭头，严格复用 `tokens.css` 令牌变量，**`tokens.css` 严格 `0 diff`**、零硬编码色号、零 Unicode Emoji）。
- **验证与真机实测结果**：
  - `.pyc/.pyo` 清零：`app/` 与 `tests/` 残留字节码 `55 -> 0`；
  - `node --check`：`PASS`；`tokens.css` `0 diff`；`tests/test_ui_design_tokens.py`：`7 passed in 0.69s`；
  - 宿主机全量 `pytest -q`：**`398 passed in 166.69s (0:02:46)`**（`0 failed`）；
  - 本机热测平滑重启 `本地热测启动.bat --restart --no-pause`：**`BAT_EXIT=0`**，`window_ready=true`，`user_data/window_state.json` 已由旧 `v2 (860, 152, 1650×1133 @ 1.5x)` 自动升级为 **`v3 (870, 354, 2100×1380 @ 1.5x)`**，Win32 `GetWindowRect` 实测存活窗口 **`(870, 354, 2100, 1380)`（误差 `0px`）**；
  - 无滚动条实拍图：`E:\WORD_Data\Projects\Drive\corpus-factory-oss\screenshots\v110_desktop_shell_golden_no_scrollbar.png`（`1400×880` 视口，`docSH=docCH=880`、`wsSH=wsCH=788`、`71,369 bytes`）；
  - 安全与冻结复核：`git diff --check` ExitCode `0`、`dist/*1.1.0*.zip` = **`0`**、参考仓 `PROJECT_STATE.md LastWriteTime: 2026-12-28 19:14:41`（绝对未触碰）。
