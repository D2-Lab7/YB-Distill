# RFC · YB-Distill v1.1.0 独立桌面程序化与批量容错任务引擎重构（Rev 2.2 · APPROVED_FOR_BUILD）

- **文档编号**：`RFC-V110-DESKTOP-AND-ENGINE`
- **版本修订**：`Rev 2.2`（基线：`v1.0.2`，commit `598fa15ad32387e5eaf1ca9709e6a2b405263218`）
- **目标仓库**：`<workspace>/corpus-factory-oss`（`D2-Lab7/YB-Distill`）
- **对照参考仓（严格只读）**：`<reference-workspace>/corpus-factory`（`v1.2`，实盘 `9,707` 条记录；非 Git 仓库，全程严禁写入）
- **阶段定位**：重车道标准 6 阶段流程之 **Stage 2 定稿签收 → Stage 3A 后端引擎构建**
- **状态**：`Rev 2.2 · APPROVED_FOR_BUILD`（主理人已拍板固化全部 11 项终审裁定，终止纯文档轮次，正式准入 Stage 3A）
- **修订日期**：2026-12-30

> **本文档红线与安全约定**：所有契约、签名、依赖、体积与回滚结论均以双仓真实源码及附录 A 三组隔离真机探针记录为准。文中绝不含任何真实或伪造凭证、Cookie 明文、私有路径或未脱敏 PII；凡涉及运行时票据/令牌/密钥的协议占位一律使用 `<boot_ticket>`、`<session_token>`、`<wake_key>` 等尖括号占位符。

---

## 目录

0. [Rev 2.1 审计闭环追踪矩阵](#0-rev-21-审计闭环追踪矩阵)
1. [前置双仓只读调研对比](#1-前置双仓只读调研对比)
2. [模块 A：独立桌面程序架构（pywebview==6.1 + WebView2）](#2-模块-a独立桌面程序架构pywebview61--webview2)
3. [模块 B：工业级两层批量采集与容错调度引擎](#3-模块-b工业级两层批量采集与容错调度引擎)
   - [3.7 远期版本（v1.2.0 / v1.3.0）零成本扩展卡槽契约](#37-远期版本v120--v130零成本扩展卡槽契约)
4. [模块 C：标准 6 阶段路线图、C01–C26 混沌矩阵与限域切片](#4-模块-c标准-6-阶段路线图c01c26-混沌矩阵与限域切片)
5. [风险台账、兼容性与回滚预案](#5-风险台账兼容性与回滚预案)
- [附录 A：Stage 2 三组隔离技术探针真机实测记录](#附录-astage-2-三组隔离技术探针真机实测记录)

---

## 0. Rev 2.1 审计闭环追踪矩阵

### 0.1 Codex 首轮 28 项与第 2 轮复审 23 项剩余逐条闭环表

| 编号 | 等级 | R2 状态 | Rev 2.1 闭环契约摘要 | 对应章节 |
| --- | --- | --- | --- | --- |
| `P0-01` | 致命 | PARTIAL→闭环 | 明确四条初始化/迁移分支（未来高版本拒开、全新空库直建 41 列禁 `ALTER`、旧库唯一在线备份升级、已升级库校验）；全部结构/索引/映射/FK/`integrity_check` **前移至 `COMMIT` 前执行**；`COMMIT` 后失败禁称 `ROLLBACK`，转 `DB_RECOVERY_REQUIRED` 按可信备份恢复 | §3.1.2 |
| `P0-02` | 致命 | CLOSED | 纯 `ctypes` `Win32SuspendedProcess` 保留 `hProcess`/`hThread` 三阶段生命周期，结构大小 `144` bytes 已核实 | §3.4.2、附录 A.2 |
| `P0-03` | 致命 | PARTIAL→闭环 | Python 主线程调用 `webview.start()`；`try_begin_shutdown_if_idle()` 同一锁内原子判定空闲并停接单；优雅退出总预算升至 `20.0s` 包容 `15.0s` 排空；新增 **`DRAIN_BLOCKED`** 状态（超时严禁释锁或销毁消息泵，提供继续等待/只读返回/用户确认 `os._exit(2)`） | §2.1.1、§2.3.1–§2.3.2 |
| `P1-01` | 高危 | PARTIAL→闭环 | `suspended_task.json` 兼容投影携带 `"schema_role": "v110_db_projection"` 隔离新旧格式；补齐 `redownload_media` 从 `works` 反查字段（孤立作品标 `cancelled` + 告警）、`single_capture` 建单条、`creator_harvest` 从 `discovered_works`/`completed_item_ids`/`needs_refresh_ids` 完整重建 Item 队列 | §3.5.2 |
| `P1-02` | 高危 | PARTIAL→闭环 | 获取 `.data_dir.lock` 前先探活旧 `v1.0.x` 在线实例（`ExitCode=11 LEGACY_INSTANCE_ACTIVE`）；`BEGIN IMMEDIATE` 内复核备份前快照一致；补全业务回退清单（库快照、Markdown、`keyframes/`、`images/`、`media_archive/`、`_fusion_state.yaml`/`_stale_state.yaml`）与引用复核 | §2.3.4、§3.1.2 |
| `P1-03` | 高危 | CLOSED | 透传连接 `*_in_tx(con)` 同连接短事务原子提交，长耗时操作位于事务外 | §3.1.3 |
| `P1-04` | 高危 | PARTIAL→闭环 | DDL 补 `page_inserted_count`；写死两恒等式（`raw=valid+rejected`, `valid=inserted+duplicate`）；先去重再分配连续 `seq_index`，插入使用**无 `DO NOTHING` 的严格 `INSERT`**，确保双重冲突必抛 `IntegrityError` 回滚整页 | §3.1.1、§3.2.2 |
| `P1-05` | 高危 | PARTIAL→闭环 | 移动/删除冲突守卫覆盖全部非终态（含 `pausing` 与 `pending_selection`）；恢复领取 `pending` Item 前复核五维 `work_uid`、目标 `domain` 与磁盘 `.md` 存在/非空（缺失则重抓自愈） | §3.2.2 |
| `P1-06` | 高危 | PARTIAL→闭环 | `publish_journal` 增全产物 `manifest_json`（Markdown、CSV、媒体、关键帧/图文目录及 `existed_before`、新旧备份与哈希）及 `tx_payload_json`；`visual_sampler.py` 纳入 3A；恢复 `publishing` 仅在**全部产物 100% 匹配新哈希**时才单事务完整补提交（含 Item/Job/cursor，先于僵尸收敛），否则全量回滚旧版 | §3.1.1、§3.1.3、§3.5.1 |
| `P1-07` | 高危 | PARTIAL→闭环 | DDL 补 `archived` / `archived_at`；新增 `POST /api/jobs/{job_id}/archive` 与 `POST /api/jobs/{job_id}/rebuild_remaining`（从不可变 `failed_fatal` / `completed_with_issues` 新建子批次复制剩余 `pending`/`failed_fatal`/`failed_retryable`/`interrupted` 并继承未完游标） | §3.1.1、§3.2.1、§3.2.4 |
| `P1-08` | 高危 | PARTIAL→闭环 | 补齐 `web/app.py` 全部新旧入口取消责任表；新增接单幂等键 `client_request_id`（`UNIQUE`）与 `execution_gen` CAS；并行采集+蒸馏时全局急停显式同步通知二者并保留兼容 `proc_manager.stop_event` | §3.2.3、§3.5.3 |
| `P1-09` | 高危 | PARTIAL→闭环 | `cursor_json` 保存前页末尾 5 条 `boundary_anchor_ids`；漂移未命中时重叠窗口倍增回退（`3→6→12→24→重扫`）；以 DB `capture_job_items` 作权威无界已见集合重建 tracker；抖音 `incomplete_*` 允许先消费已落库项，终态落 `completed_with_issues`（`discovery_complete=0`）并支持 `rebuild_remaining(resume_discovery=true)` | §3.2.2 |
| `P1-10` | 高危 | PARTIAL→闭环 | `YT_BOT_OR_LOGIN` 仅更新 `platform_verification_state` 不碰 `cookie_health`；仅明确 `YT_COOKIES_EXPIRED` 在 `youtube_auth_lock` 内原子比对 `cookies_sha256` 一致后才写 `expired`；全部字幕调用点（含 `resolve_single`）统一经 `_normalize_subtitle_fetch_result()` 解包 | §3.3.1–§3.3.2 |
| `P1-11` | 高危 | PARTIAL→闭环 | 视频与图文统一：`< 15 min` 遇 `401/403/410` 或 HTML 验证页也触发 1 次即时刷链 + 身份核验（`409`）；多 CDN 混合失败收集全部错误列表，任一候选命中过期/HTML 且未成功则优先走即时刷新分支 | §3.2.2、§3.3.2 |
| `P1-12` | 高危 | PARTIAL→闭环 | 强杀后**保持 `hJob` 打开**，轮询 `QueryInformationJobObject(JobObjectBasicAccountingInformation)` 至 `ActiveProcesses == 0` 且 `WaitForSingleObject` 返回 `WAIT_OBJECT_0`、读泵达 EOF 且无异常后才关闭 `hJob` 与全部句柄；明确 `WAIT_TIMEOUT`/`WAIT_FAILED` 及 `ResumeThread` 失败 5 句柄全清理 | §3.4.2–§3.4.3 |
| `P1-13` | 高危 | PARTIAL→闭环 | 进程内超时明确定义为“观察截止 + 协作取消请求”；`llm_provider.py`（纳入 3A）支持 `cancel_event` 关闭底层 `httpx.Client` 中止 120s 阻塞，抖音 `httpx` `read=10s`；Whisper 长片按 300s 窗口 + `GetThreadTimes` 进展增量避免首段前/无声长片误杀 | §3.4.1、§3.4.4 |
| `P2-01` | 中危 | CLOSED | 统一 `instance_id`、`.data_dir.lock`、预绑定 socket（`18765..18794`）与三态就绪 | §2.3.4 |
| `P2-02` | 中危 | CLOSED | `gui`/`private_mode`/`storage_path` 均传 `webview.start()`；四步预检；无头前置分流 | §2.2、附录 A.1 |
| `P2-03` | 中危 | PARTIAL→闭环 | C14/C25 补齐 WebView2 Profile 目录占用冲突、异常退出重开与保留校验 | §4.2 |
| `P2-04` | 中危 | PARTIAL→闭环 | 极小工作区下最小尺寸最终钳位 `<= mon_w` / `<= mon_h`（无下界大于上界矛盾），保证标题栏与 `>= 75%` 可操作区 | §2.1.4 |
| `P2-05` | 中危 | PARTIAL→闭环 | 鉴权表补 `GET /`；无 `Origin` 只读 GET/图片可凭 `yb_session` Cookie、写请求必带严格端口 `Host` + `X-YB-Session-Token`；`<boot_ticket>` 延至守卫安装后签发，TTL=`30s` | §2.5 |
| `P2-06` | 中危 | PARTIAL→闭环 | **空白占位页初始化屏障**：先以空白 `html` 建窗，待 `CoreWebView2` 就绪后在 STA 线程解除 `pywebview 6.1` 默认 `NewWindowRequested`（`edgechromium.py:270`）并挂唯一 `DesktopNavigationGuard`，再签发票据加载 `/_desktop_boot` | §2.4.2 |
| `P2-07` | 中危 | PARTIAL→闭环 | 非已完成作品遇 `skipped_permanent` 同步落 `works(status='skipped_permanent', content_status='skipped_permanent')`（已完成旧稿保持 `completed`）；`_collect_domain_creators_for_distill()` 与 `mode_a.py` 明确排除出 `unready_dates` | §3.1.4 |
| `P2-08` | 中危 | PARTIAL→闭环 | 体积统一修正为 `373,750,291 bytes`（`373.75 MB` / `356.44 MiB`）；注明四段版本检查为本项目主动强化；注明首启 Profile 字节数与 Authenticode 完整信任链在 Stage 3B/Gate 4 补录 | §2.2、§4.4、附录 A.1 |
| `P2-09` | 中危 | PARTIAL→闭环 | 写清 3 条既有 197 项测试零改动兼容契约（保留 `proc_manager.stop_event`、旧 `POST /api/tasks/stop` 清理投影语义、`_normalize_subtitle_fetch_result` 兼容列表替身） | §3.5.3 |
| `P3-01` | 建议 | CLOSED | 事务内 $O(1)$ 增量计数 + 5 检查点全量聚合复核（建议 Stage 3A 补万条基准） | §3.1.3 |
| `P3-02` | 建议 | PARTIAL→闭环 | 统一 5 套自洽总预算（冷启动 `25s`、优雅退出 `20s`、急停 `18s`、唤醒 `10s`、启动自愈 `15s`），全部包容 `15s` 排空预算 | §3.4.4 |
| `P3-03` | 建议 | PARTIAL→闭环 | 明确 `app/corpus_factory/__init__.py::__version__` 与 `pyproject.toml` 发布前一致性断言及构建脚本参数覆盖规则 | §4.4 |

### 0.2 Gemini 独立盲审 6 项复核状态

| # | 状态 | Rev 2.1 闭环摘要 | 对应章节 |
| --- | --- | --- | --- |
| G-1 | **CLOSED** | 新增统一 `ActiveWorkRegistry`，原子登记全部 6 类运行态（含 `web/app.py:3608` 的 `distill_single`、`4913/4981/5306` 的 `distill_batched` 与 `5426` 的 `distill_fusion`），消除 `active_distill_locks` 漏覆盖 | §2.3.1 |
| G-2 | **CLOSED** | `save_export_file` 先 STA 线程秒弹 `SaveFileDialog`（取消零开销），确认后后台生成写同盘 `.tmp` 原子替换 | §2.4.1 |
| G-3 | **CLOSED** | `force_full_rescan` 重抓失败严禁降级覆盖 `works` 表既有 `completed` 旧稿 | §3.2.2 |
| G-4 | **CLOSED** | YouTube 裸 `@handle` / `/channel/` / `/c/` / `/user/` 发现前统一规范化至 `/videos` | §3.2.2 |
| G-5 | **CLOSED** | 拆离 `YT_AGE_RESTRICTED` 与 `YT_PREMIERE_UPCOMING`（不杀停免登批量、不染黄灯） | §3.3.2 |
| G-6 | **CLOSED** | C# 启动器冷启动非阻塞原生提示窗（200ms Timer，就绪即关，无头禁用） | §2.1.2 |

### 0.3 Rev 2.2 主理人 11 项终审裁定闭环表（APPROVED_FOR_BUILD）

| # | 关联编号 | 终审拍板确定性契约（Rev 2.2 已固化） | 对应章节 |
| --- | --- | --- | --- |
| 1 | `P0-01` | 打开 `state.db` 后在任何写入 PRAGMA 前先只读验 `PRAGMA user_version`（`>2` 零字节改动拒开）；提交后复核异常分离空库（隔离 `state.db.failed_<ts>*` 无备份）与旧库（`.db_recovery_pending.json` 幂等可重入原子还原） | §3.1.2、§4.2 |
| 2 | `P1-02` | 获取 `.data_dir.lock` 前 `server_instance.json` 存活 Python/YB-Distill PID 一律判 `ExitCode=11 (LEGACY_INSTANCE_ACTIVE)`；分支 C `BEGIN IMMEDIATE` 内核对行数、`max(updated_at)` 与全表规范化状态摘要哈希 | §2.3.4、§3.1.2、§4.2 |
| 3 | `P1-06` | 在移动任何正式目标至 `.bak.<journal_id>` **之前**先持久化旧目标哈希、`existed_before`、新产物预期哈希与 `tx_payload_json` 并置 `publish_journal(phase='publishing')`；启动自愈先于僵尸收敛按全匹配补提交或幂等全量回滚 | §3.1.1、§3.1.3、§3.5.1、§4.2 |
| 4 | `P1-09` | 任何 `discovery_complete == 0` 恢复必先探扫第 1 页头部直至命中库内已有 `work_uid` 再接续 `boundary_anchor_ids` 与倍增窗口；`IncrementalStopTracker` 独立拆分并持久化 `seen_ids` / `eligible_ids` / `new_eligible_ids` | §3.2.2、§4.2 |
| 5 | `P1-01` | 旧 `single_capture` 短链 `item_id == ""` 先迁为 Job 级 `paused_auth`（0 条 Item，`target_url` 留原短链）；孤立 `redownload_media` 迁为 `cancelled` 审计批次（`error_code='LEGACY_ORPHAN_WORK_MISSING'`，`domain` 取原值或 `'_legacy_orphan'`） | §3.5.2、§4.2 |
| 6 | `P1-05` | 跳过既有完成项或恢复领取 `pending` Item 前核验 `domain` 存在性、五维 `work_uid`、磁盘 `.md` 存在非空且 frontmatter `work_uid`（若有）一致；缺失/为空自愈重抓，专题已删或异 UID 冲突显式标 `failed_fatal` 停止 | §3.2.2、§4.2 |
| 7 | `P1-08` | 对齐真实融合路由 `POST /api/distill/fuse` 并补入 `POST /api/tasks/resume`；恢复/重试/建子批原子递增 `execution_gen`，发布与状态流转强制 `WHERE job_id=? AND execution_gen=?`；`client_request_id` 同参返原 Job，异参返 `409 CLIENT_REQUEST_ID_CONFLICT` | §3.2.3–§3.2.4、§4.2 |
| 8 | `P1-10` | `youtube_auth_lock` 为零磁盘 IO 叶子锁：读 `cookies.txt` 与算 `sha256` 一律锁外完成，锁内仅纯内存 CAS `(cookies_generation, cookies_sha256, cookie_health, platform_verification_state)`；上传/删除/桌面导入/健康更新共用同一协议 | §1.3、§3.3.2、§4.2 |
| 9 | `P1-12` | `ResumeThread(hThread)` 成功后立即 `CloseHandle(hThread)`；停止或绑定失败清理遇 `WAIT_TIMEOUT`/`WAIT_FAILED` 保留 `hJob`/`hProcess` 登记入未收敛句柄追踪表并返 `stopped=False, still_alive=True`，严禁提前关句柄或强删锁文件 | §3.4.2、§4.2 |
| 10 | `P1-13` | Whisper 长片活跃度结合进程级 CPU 时间增量（`GetProcessTimes`，覆盖 CTranslate2/CUDA 原生线程）与 segment / 300s 音频窗口推进；取消或超时后丢弃迟到结果，等工作线程 `finally` 退出后再释槽 | §3.4.1、§4.2 |
| 11 | `P2-08 / P2-09 / P3-02` | 补齐旧测试 4 处 `proc_manager.stop_event` 兼容复位与 `POST /api/tasks/stop` 持久清投影；明确仅优雅退出/急停适用 15s 排空预算；Stage 3A `C11` 测 Python 探活与四分支迁移，C# 启动器归入 Stage 3B `C17/C26`；P2-08 首启字节数与 Authenticode 报告留作 Stage 3B/Gate 4 补录 | §0.1、§3.4.4、§3.5.3、§4.2 |

---

## 1. 前置双仓只读调研对比

### 1.1 原自用仓 `corpus-factory` (`v1.2`) 吸收的 6 项实战精华

基于 `PROJECT_STATE.md`、`corpus_factory/db.py`、`corpus_factory/browser_lock.py`、`corpus_factory/engine/pipeline.py`、`corpus_factory/engine/media.py` 的只读核验（实盘 `9,707` 条记录），提取以下 6 项经验证的抗造机制：

| # | 实战精华 | 参考源码位置 | v1.1.0 吸收与升级方式 |
| --- | --- | --- | --- |
| 1 | **两段式列表先落库后消费** | `engine/pipeline.py::_process_creator`（L600–L765） | Stage 1 按页回调同连接事务落库，Stage 2 按五维 `work_uid` 队列消费并复核目标状态与文件 |
| 2 | **多 CDN 换源与直链过期自愈** | `engine/media.py::download_video_with_cdn_fallback` | 保留 `build_fallback_stream_groups(..., max_switches=2)`、`trust_env=False` 直连 IPv4；统一短时过期与混合失败即时刷新并整组替换 |
| 3 | **音轨损坏视觉 OCR 抢救** | `engine/pipeline.py::_execute_single_work`（L1257–L1318） | `-vn -i` 隔离坏视频帧；无备用源时降级 `no_speech` 触发视觉 OCR 抢救；语音成功抽帧坏流保留语音稿 |
| 4 | **临时文件失败即清** | `engine/media.py::safe_delete_files`（L565–L572） | 单条 `finally` 在工作线程退出且句柄释放后删临时文件，叠加 Job Object 释放后退避重试 |
| 5 | **连续失败熔断（断路器）** | `engine/pipeline.py`（`max_consecutive_failures=3`） | 仅 `TRANSIENT_RETRYABLE` 计入连续 3 条不同作品熔断；成功清零；跳过类不计不清 |
| 6 | **失败补抓与 Profile 互斥锁** | `browser_lock.py::BrowserProfileLock` | 扩展为批次/专题/单条失败补抓池（新建子批次保历史不可变）；隔离 `.local_profile/douyin` 与 WebView2 Profile |

### 1.2 原自用仓在公网多平台分发下的 4 项结构性局限

1. 扁平单表缺批次维度，无法记录战报或支持暂停插队再续跑。
2. 错误未做四级分类，单条受限/首映/下架易误杀整批或污染登录态。
3. 缺崩溃僵尸态自愈与多产物原子发布日志。
4. 缺挂起态 Job Object 进程树强杀与业务进展停滞检测。

### 1.3 开源仓 `corpus-factory-oss` (`v1.0.2`) 真实耦合点与锁边界

| 模块 / 文件 | v1.0.2 现状（经源码核实） | v1.1.0 改造切入点 |
| --- | --- | --- |
| `scripts/build_portable.ps1`（L185–L780） | 编译 C# 启动器与 `yt_dlp_shim.cs`；裁剪基础 Python | 改拉 `desktop.py`（无头前置分流），加冷启动提示窗、WebView2 预检、转发器 EOF 排空与 `FTS5` 验收 |
| `app/corpus_factory/server.py` | 直接 `webbrowser.open` + `uvicorn.run` | `--headless-server` 预检前分流、旧版在线探测、`.data_dir.lock`、预绑定 socket |
| `start_yb_distill.bat`（L29） | 直接调用 `corpus_factory.server %*` | 纳入 Slice 3B，保留无头兼容入口语义或显式支持 `--desktop` / `--headless-server` |
| `app/corpus_factory/db.py` | `_init_schema()` 用 `executescript()`；`is_completed()` 仅三维 | 四分支原子初始化/迁移、`*_in_tx(con)`、两层任务表、`publish_journal` |
| `app/corpus_factory/web/app.py` | 采集同步阻塞；L3320 吞字幕异常；L1252 硬编码二元平台；`3608`/`4913`/`5426` 共用 `proc_manager.stop_event` | `ActiveWorkRegistry`、`CaptureJobEngine` 异步化、全入口取消责任表、会话令牌中间件与 `desktop_hooks` |
| `app/corpus_factory/distill/llm_provider.py`（L131） | `httpx.Timeout(read=120.0)` 无请求级取消中断 | 纳入 Slice 3A，支持 `cancel_event` 与关闭在途 `httpx.Client` 立即中断阻塞读 |
| `app/corpus_factory/media/visual_sampler.py`（L216–L268） | 直接替换关键帧目录并立即删备份 | 纳入 Slice 3A，输出严格写入 `staged_dir`，由 `publish_journal` 统一原子发布/回滚 |
| `app/corpus_factory/library/reader.py` | 直接覆写 Markdown 与 `index.csv` | 改为同盘 `.staged.<journal_id>.tmp` 输出并纳入 `publish_journal` 原子发布 |
| `app/corpus_factory/adapters/youtube/` | 整包 `-J`；非零退出返 `[]`；`generate_204` 假探活 | 频道规范 `/videos`、分页 NDJSON、显式 `SubtitleFetchResult`、三态健康解耦 |
| `app/corpus_factory/adapters/douyin/adapter.py` | 视频/图文过期异常分支不统一、多 CDN 混合丢过期类型 | `urls_fetched_at`、统一短时过期与混合失败即时刷新、整组替换、身份 `409` |
| `app/corpus_factory/media/whisper_engine.py` & `ocr_engine.py` | Whisper 列表推导式无心跳；OCR 无取消回调 | Whisper 逐 segment 心跳+分窗/`GetThreadTimes`；OCR 逐帧取消 |
| `app/corpus_factory/proc_guard.py` | `proc.communicate` + `psutil`；无 Job Object | `Win32SuspendedProcess` + `QueryInformationJobObject` 权威归零、三路输出分离 |
| `app/corpus_factory/security.py` | `validate_same_origin` 未验端口；脱敏缺票据字段 | 严格端口匹配、`<boot_ticket>`/`yb_session`/会话头脱敏、预绑定 socket |
| `app/corpus_factory/task_scheduler.py` | 多任务 `suspended_task.json` | 无损重建队列至 `capture_jobs` + `"schema_role": "v110_db_projection"` 隔离 |

**全局锁全序（严禁反转）**：`active_job_lock -> batch_jobs_lock -> active_work_registry_lock -> work_lock -> SQLite`（叶子锁 `TaskRuntimeState._lock`、`SuspendedTaskStore._lock`、`youtube_auth_lock`、`close_state_lock` 锁内**零磁盘 IO / 零 DB**；`youtube_auth_lock` 仅在内存中对 `(cookies_generation, cookies_sha256, cookie_health, platform_verification_state)` 执行原子比对与更新，文件读写与哈希计算一律在锁外完成；`DouyinAdapter` 的 `BrowserProfileLock` 与 WebView2 物理隔离）。

---

## 2. 模块 A：独立桌面程序架构（`pywebview==6.1` + WebView2）

### 2.1 进程/线程拓扑、启动器与 DPI 策略

#### 2.1.1 单主进程双轨拓扑（修正 Python 主线程约束，闭环 P0-03）

```text
[YB-Distill.exe (C# WinExe 薄启动器, .NET Framework 4.8)]
   ├─ 1. 参数/环境变量分流：--headless-server 或 CF_HEADLESS_SERVER=1 -> 跳过全部桌面预检，直拉 server.py
   ├─ 2. 压缩包临时目录拦截 (ExitCode=2) & user_data/ 写权限探针 (ExitCode=2)
   ├─ 3. WebView2 Runtime 注册表四段版本主动强化校验 (>= 86.0.622.0, ExitCode=10)
   ├─ 4. 单实例与旧版检测（统一基于规范化 user_data_dir 的 instance_id）：
   │      • 已有 v1.1.0 实例在线 -> AllowSetForegroundWindow(pid) + POST /api/desktop/activate
   │        （授权受限时调用 FlashWindowEx 任务栏闪烁）-> ExitCode=0
   │      • 已有 v1.0.x 旧版实例在线 -> ExitCode=11 (LEGACY_INSTANCE_ACTIVE) 提示先退出旧版
   └─ 5. 显示轻量非阻塞原生启动提示窗（仅 GUI 模式，200ms Timer 轮询）
         拉起 app\python\pythonw.exe -B -m corpus_factory.desktop (无黑框)
         等待 server_instance.json (window_ready=true) 与 /api/health 就绪（共享 25.0s 总预算）
         关闭启动提示窗 -> 启动器自身退出 0
              │
              ▼
[pythonw.exe -B -m corpus_factory.desktop (单主进程)]
   ├─ Python 主线程（pywebview 6.1 硬要求：必须由主线程调用 webview.start() 并持有全部 OS 锁）
   │    ├─ ctypes SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)
   │    ├─ shell32.SetCurrentProcessExplicitAppUserModelID("D2Lab.YBDistill.Desktop.1")
   │    ├─ 探测旧 v1.0.x 在线实例 (ExitCode=11) -> 获取 .data_dir.lock + OS Named Mutex
   │    ├─ 预绑定 127.0.0.1 socket（18765..18794）并启动后台 uvicorn 线程
   │    ├─ 以受控空白占位 html 调用 webview.create_window(..., js_api=DesktopBridge)
   │    └─ 主线程阻塞运行 webview.start(func=..., gui="edgechromium", private_mode=False,
   │                                   storage_path=user_data\.local_profile\webview2)
   │         └─ 返回后确认处于非 DRAIN_BLOCKED 态，由主线程统一释放 Mutex 与 .data_dir.lock
   ├─ pywebview 6.1 内部专用 .NET STA 窗体线程（探针 1 实测：.NET TID=3, ApartmentState=STA）
   │    ├─ BrowserForm、WindowStateStore (physical_px)、DesktopTrayController (NotifyIcon <= 63 chars)
   │    ├─ 初始化屏障：CoreWebView2 就绪 -> 解除默认 NewWindowRequested -> 挂载唯一导航守卫
   │    │   -> 此时再向内存签发 <boot_ticket> (TTL=30s) 并执行首个业务导航 /_desktop_boot
   │    └─ 关闭协议状态机（首次 closing 一律 return False）
   ├─ 后台服务线程 (uvicorn.Server, non-daemon, install_signal_handlers=False)
   │    └─ sockets=[bound_sock] -> FastAPI create_app(require_session_token=True, bound_port=port, ...)
   ├─ 后台协调与工作线程 (ActiveWorkRegistry + CaptureJobEngine 单槽位 + 蒸馏/融合线程池)
   │    └─ 受控子进程：Win32SuspendedProcess + Job Object (KILL_ON_JOB_CLOSE)
   └─ 独立外部进程：Playwright 抖音隔离浏览器 (.local_profile\douyin, chromium_sandbox=True)
```

- **WebView2 Profile 隔离**：显式传 `private_mode=False`、`storage_path=user_data\.local_profile\webview2` 给 `webview.start()`（同步设 `WEBVIEW2_USER_DATA_FOLDER`），启动前检查 Profile 占用锁，严禁与 `.local_profile/douyin` 共享。

#### 2.1.2 `YB-Distill.exe` 启动器职责、冷启动提示窗与退出码

- **冷启动原生提示窗（闭环 G-6）**：非无头模式下弹出轻量无边框圆角提示窗（元宝图标 + 中英提示 + 不确定进度条），使用 `System.Windows.Forms.Timer`（`200ms` 非阻塞轮询）监听 `window_ready == true` 或唤醒完成后关闭退出；`CF_HEADLESS_LAUNCHER=1` 下禁用。

| 退出码 | 触发条件 | 行为 |
| --- | --- | --- |
| `0` | 桌面主进程 `server_ready + window_ready` 就绪，或唤醒已有实例成功 | 关闭提示窗，写日志后退出 |
| `2` | 压缩包临时目录运行，或 `user_data/` 不可写 | 原生中英提示框（无头模式写 stderr） |
| `3` | 缺失 `app\python\pythonw.exe`/`python.exe` 或关键 DLL 哈希不符 | 引导完整解压并排查杀软隔离 |
| `4` / `5` / `6` | 启动异常 / 提前退出 / 超 `25.0s` 总预算 | 附 `launcher.log` 与未完成阶段弹窗 |
| `10` | 缺失 WebView2 Runtime 或版本 `< 86.0.622.0` | 弹引导框可选打开微软官网下载页 |
| `11` | 数据目录被 `--headless-server`、其他会话或 **`v1.0.x` 旧服务**占用 | 明确输出 `LEGACY_INSTANCE_ACTIVE` 或占用 PID/模式，严禁并发写库 |

#### 2.1.3 Windows 任务栏独立图标与归组

建窗前调用 `SetCurrentProcessExplicitAppUserModelID("D2Lab.YBDistill.Desktop.1")`；STA `Shown` 事件中设 `form.Icon`、`WM_SETICON` 与 `SHGetPropertyStoreForWindow` 属性（无 `exe` 时回退 `本地热测启动.bat`）。

#### 2.1.4 DPI 感知、统一坐标单位与极小工作区钳位（闭环 P2-04）

1. 建窗前调用 `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2)`（失败回退 `SetProcessDpiAwareness(2)`）。
2. `user_data/window_state.json`（`schema_version: 2`）统一 `"coord_unit": "physical_px"`，保存 `x/y/width/height/maximized/dpi_scale/monitor_device/saved_at`。
3. **严格无矛盾的极小工作区自适应**：对目标显示器可用工作区 `(mon_w, mon_h)`：
   - `eff_min_w = min(1024, mon_w)`、`eff_min_h = min(680, mon_h)`（即使极小 RDP 屏如 `600×400` 也不会出现最小值大于工作区）；
   - `width = max(eff_min_w, min(scaled_w, mon_w))`、`height = max(eff_min_h, min(scaled_h, mon_h))`；
   - 跨 DPI 先按 `target_dpi_scale / saved_dpi_scale` 等比换算再钳位。
4. **全窗口可用区校验**：整个窗口与至少一个活跃显示器 `rcWork` 交集面积 **`>= 75%`**，且标题栏热区交集 `overlap_w >= min(160, width)`、`overlap_h >= min(32, height)`；不满足则居中重置至主屏 `rcWork`（首次尺寸 `min(1380, int(mon_w * 0.90))` × `min(860, int(mon_h * 0.90))`）。
5. 监听 `WM_DPICHANGED`、`SystemEvents.DisplaySettingsChanged` 与 `Shown` 动态复核；最小化禁覆写坐标，最大化仅保存 `RestoreBounds`。

### 2.2 WebView2 四步预检与 Fail-Loud

1. **步骤 1（注册表四段版本检查）**：检查 `{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}` 三个注册表键的 `pv` 值，按四段整数元组严格要求 **`>= (86, 0, 622, 0)`**（说明：这是**本项目的主动强化校验**，严于 `pywebview 6.1` 内部 `_is_new_version()` 的简化比较；本机实测 `159.0.4402.78`）。支持测试环境变量 `CF_FORCE_WEBVIEW2_MISSING=1` 模拟 `ExitCode=10`。
2. **步骤 2（原生组件完整性）**：校验 `Python.Runtime.dll`、`ClrLoader.dll` 与 `win-x64/native/WebView2Loader.dll` 存在且匹配锁清单 SHA-256。
3. **步骤 3（.NET / CLR 加载）**：验证 `clr_loader.get_netfx()` 与 `System.Windows.Forms` 可初始化（探针 1 实测 `.NET Framework 4.0.30319.42000`）。
4. **步骤 4（CoreWebView2 与 Profile 核验）**：等待 `loaded` 事件后验证 `CoreWebView2 != None` 与 `Environment.UserDataFolder == user_data\.local_profile\webview2`。任一步骤失败即 Fail-Loud（`ExitCode=10` 或 `3`）。

### 2.3 两阶段桌面关闭协议、`ActiveWorkRegistry` 与 `DRAIN_BLOCKED`

#### 2.3.1 统一活动作业注册表（闭环 G-1 与原子门禁）

在 `app.state` 新增单一受锁对象 `ActiveWorkRegistry`（锁：`active_work_registry_lock`），**所有在途执行项**在真正开始工作前必须调用 `registry.try_register(op_id, op_kind, domain, cancel_event, thread_ref)`：
- **显式覆盖 6 类 `op_kind`**：`capture_job`、`single_capture`、`redownload_media`、`distill_single`（`web/app.py:3608`）、`distill_batched`（`web/app.py:4913/4981/5306`）、`distill_fusion`（`web/app.py:5426`）；
- **退出必注销**：在各执行线程 `finally` 中仅当线程本身完全收尾后注销 `op_id`；已暂停（`paused_*`）或 `interrupted` 的采集作业在工作线程退出时即注销，**不阻塞关窗**；
- **原子停接单门禁**：
  ```python
  def try_begin_shutdown_if_idle(self) -> tuple[bool, list[dict[str, Any]]]:
      with self._lock:
          active = [op.snapshot() for op in self._ops.values()]
          if active:
              return False, active
          self._accepting_new_work = False   # 同一锁内原子关闸，杜绝判空闲后漏入新任务！
          return True, []
  ```
  `has_active_work()` 与关窗空闲判定一律走 `ActiveWorkRegistry` 原子快照，彻底消除依赖 `active_distill_locks` 漏掉 `run_single` / `fuse` 的缺陷。

#### 2.3.2 统一两阶段关闭状态机（含 `DRAIN_BLOCKED`，彻底闭环 P0-03）

关闭状态机枚举：`RUNNING -> PROMPTING_CLOSE -> SHUTTING_DOWN -> (DRAIN_BLOCKED | READY_TO_DESTROY) -> CLOSED`（受 `close_state_lock` 保护）：

| 阶段 | 执行线程 | 严格行为契约 |
| --- | --- | --- |
| **第 1 次 `closing`** | WinForms STA | 仅当 `_final_close_approved == True`（仅在阶段 4 设置）放行 `return True`；其余一切情况**一律 `return False`** 取消原生关闭。 |
| **原子分流** | WinForms STA | 若已在 `PROMPTING_CLOSE` / `SHUTTING_DOWN` / `DRAIN_BLOCKED`，忽略重入；否则调用 `try_begin_shutdown_if_idle()`：<br>• **空闲**：同一锁内已置 `_accepting_new_work = False`，原子切入 `SHUTTING_DOWN`，保存 `window_state.json`，隐藏窗体并更新托盘提示，启动独立**后台协调线程**。<br>• **有活动任务**：切入 `PROMPTING_CLOSE`，经 `form.BeginInvoke` 弹三选一对话框（中英随 `state.lang`）：①「最小化到系统托盘后台继续运行」→ 回 `RUNNING` 并 `form.Hide()`；②「停止当前任务并彻底退出」→ 同一锁内置 `_accepting_new_work = False`、切入 `SHUTTING_DOWN` 并启动协调线程；③「取消」→ 回 `RUNNING`。 |
| **阶段 3：后台协调清理**（共享 **`20.0s`** 总预算） | 独立非 STA 后台协调线程 | 1. 新请求/导出/弹窗一律返回 `503 SHUTTING_DOWN`；<br>2. 通知 `ActiveWorkRegistry` 内全部在途任务（采集+蒸馏+融合）触发各自 `cancel_event` 并关闭在途 `httpx.Client`，等待协作排空（上限 **`15.0s`**）；<br>3. `proc_manager.stop_all(remaining)` 终止受管 Job Object 子进程树并确认 `ActiveProcesses == 0`；<br>4. 若曾开抖音验证浏览器，调用 `stop_manual_verification(min(3.0, remaining))`；<br>5. 仅当**第 2–4 步全部确认收敛**（`still_alive_ops == []` 且 `lingering_pids == []`）时，才执行：置 `uvicorn_server.should_exit = True` 等待退出 → SQLite `PRAGMA wal_checkpoint(TRUNCATE)` → 删本人 `server_instance.json` 与 `instance_wake.key` → 置 `READY_TO_DESTROY` → `BeginInvoke` 至 STA 进入阶段 4。<br>• **超时未收敛（`DRAIN_BLOCKED` 守卫）**：**绝对禁止**进入 `READY_TO_DESTROY`、**严禁**释放 `active_job_lock` / Mutex / `.data_dir.lock` 或删除锁文件与临时文件！原子切入 `DRAIN_BLOCKED`，恢复主窗或弹出告警对话框展示卡住的 `op_kind/last_stage` 与三选项：①「继续等待 15s 排空」；②「回到只读告警界面」；③「强制立即退出（仅终止受管子进程树后 `os._exit(2)`，由 OS 内核回收全部线程与锁）」。 |
| **阶段 4：STA 最终销毁** | WinForms STA | 销毁 `NotifyIcon`（`Visible = False; Dispose()`）与 `ContextMenuStrip` → 置 `_final_close_approved = True` → 调用 `form.Close()`。 |
| **阶段 5：锁释放与退出** | Python 主线程（`webview.start()` 返回后） | 确认阶段为 `READY_TO_DESTROY` 后释放 Named Mutex 与 `.data_dir.lock`，写退出日志并以 `0` 退出。 |

**防死锁铁律**：WinForms STA 线程严禁对后台线程执行阻塞式 `join()`；后台 `BeginInvoke`/`Invoke` 必检 `IsHandleCreated and not IsDisposed` 并捕获 `ObjectDisposedException` / `InvalidOperationException`。

#### 2.3.3 系统托盘选型与线程安全（`app/corpus_factory/desktop_tray.py`）

复用 WinForms STA 线程的 `NotifyIcon` + `ContextMenuStrip`（**免装 `pystray`**）。探针 1 实测 `.NET Framework 4.8` 限制 `NotifyIcon.Text < 64` 字符，统一截断 **`TRAY_TEXT_MAX_LEN = 63`**。菜单在 `Opening` 动态构建（打开主界面、禁用状态行、退出 YB-Distill 走 2.3.2 协议）。

#### 2.3.4 统一单实例、旧版写冻结、跨会话锁与预绑定 Socket（闭环 P1-02、P2-01）

1. **统一 `instance_id`**：启动器、`desktop.py` 与 `server.py --headless-server` 全基于 `user_data_dir.resolve().lower()` 计算 `sha256(...)[:16]`。
2. **旧版在线实例写冻结探测（闭环 P1-02）**：取得 `.data_dir.lock` 前，先读取 `server_instance.json`；**只要 `server_instance.json` 存在且记录的 `pid` 进程存活（经核验为 Python / YB-Distill 进程），即便 HTTP 尚未就绪或 `/api/health` 返回版本 `< 1.1.0` / 缺新字段**，一律判定旧实例在线并立即拒绝启动，返回 `ExitCode=11 (LEGACY_INSTANCE_ACTIVE)` 提示先关闭旧版本。仅当确认进程不存在或已确认属非 Python/YB-Distill 复用 PID 时才视为陈旧文件清理继续启动。
3. **双重排他锁**：OS Named Mutex `Local\YBDistill_<instance_id>` + 跨会话文件锁 `user_data/tmp/.data_dir.lock`（`msvcrt.locking(LK_NBLCK)` 全程持有，崩溃由内核释放）。未取得锁严禁打开 SQLite 或迁移。
4. **预绑定 Socket 与三态就绪**：`bind_available_socket(preferred, host="127.0.0.1", max_tries=30)`（`18765..18794`）持有绑定后的 socket 传入 `uvicorn`；原子发布 `server_instance.json`（含 `server_ready`、`window_ready`）与 `instance_wake.key`。唤醒时若 `AllowSetForegroundWindow` 失败则调 `FlashWindowEx` 任务栏闪烁并记 `foreground_restricted`（不误报崩溃）。

### 2.4 原生桌面能力桥接与外链隔离（`app/corpus_factory/desktop_bridge.py`）

#### 2.4.1 `window.pywebview.api` 白名单接口签名

全部方法强制：① 校验调用源 Origin == `http://127.0.0.1:{bound_port}`；② `SHUTTING_DOWN`/`DRAIN_BLOCKED` 拒弹新框；③ STA 线程 `Invoke` 弹框并处理释放；④ 遵守 `CF_NO_OS_OPEN=1`；⑤ 禁向 JS 返回密钥或 Cookie 明文。

| 方法签名 | 参数 / 返回值与核心行为 |
| --- | --- |
| `get_capabilities() -> dict` | `{desktop, webview2_version, tray, native_dialogs, platform, job_isolation_mode, fts5_enabled}` |
| `get_session_token() -> str` | 仅受信任本地页 `pywebviewready` 后可取内存 `<session_token>`（禁落盘/存 `localStorage`） |
| `pick_directory(purpose, initial_dir="") -> dict` | `purpose ∈ {"corpus_library", "media_archive", "model_cache"}`；原生 `FolderBrowserDialog` |
| `pick_youtube_cookies_file() -> dict` | 原生 `OpenFileDialog(*.txt)`；Python 端核验 Netscape `≤2MB` 原子写盘并刷新 `cookie_health`；禁回传内容 |
| `save_export_file(kind, params) -> dict` | **先弹框后生成（G-2）**：STA 线程秒弹 `SaveFileDialog`（取消秒返零开销）→ 确认后后台生成写同目录 `.tmp`（`fsync`）→ 原子 `os.replace` → 加入 `_revealed_allowlist` |
| `reveal_in_explorer(target_kind, ref) -> dict` | `target_kind ∈ {"allowlist", "corpus_library", "media_archive"}`；全链路重解析点/符号链接校验（`realpath` 复核边界）后调 `explorer.exe /select,<resolved>` |
| `open_external_url(url) -> dict` | 仅放行 `http/https` 且非回环、无控制字符；拒绝 `file:/javascript:/data:/ms-*` |
| `pick_local_media_files(options=None) -> dict` | **卡槽 3（见 §3.7）**：原生多选本地音视频/文稿，返回扩展名白名单与存在性核验后的只读会话 token |

#### 2.4.2 空白占位页初始化屏障与唯一导航拦截（闭环 P2-06）

由于 `pywebview 6.1` 源码 `webview/platforms/edgechromium.py` L270 会先注册默认 `NewWindowRequested` 并在 L300 立即开始加载传入 URL，本架构强制采用**受控空白占位页初始化屏障**：
1. `webview.create_window(..., html="<!doctype html><html><body></body></html>")` 先以纯本地空白页初始化，绝不传入业务 URL；
2. 监听 `CoreWebView2InitializationCompleted`（或 `loaded` 事件于空白页上触发）→ 在 STA 线程解除 `pywebview` 默认 `NewWindowRequested` 委托并挂载唯一 `DesktopNavigationGuard`（同时接管 `NavigationStarting` 与 `NewWindowRequested`）；
3. **屏障开启后**，才向服务端内存签发一次性 `<boot_ticket>`（`TTL=30s`），并执行 `core_webview2.Navigate(f"http://127.0.0.1:{bound_port}/_desktop_boot?ticket=<boot_ticket>")`。
4. 守卫仅放行 `origin == f"http://127.0.0.1:{bound_port}"`（含同源重定向）；外部 `http/https` 单次转发 `open_external_url`（`e.Cancel = True` / `e.Handled = True`）；其余 scheme 全拒并记审计日志。

### 2.5 严格端口级会话令牌鉴权与双轨测试（闭环 P2-05）

`<boot_ticket>` 在初始化屏障开启时签发（`TTL=30s`，一次性原子作废，消除与 25s 启动预算冲突）。`/_desktop_boot` 响应强制加 `Set-Cookie: yb_session=<session_token>; HttpOnly; SameSite=Strict; Path=/`、`Cache-Control: no-store, max-age=0`、`Referrer-Policy: no-referrer`，`302` 跳转至 `GET /`。

| 路径类别 | 校验规则（`require_session_token=True`） | 失败响应 |
| --- | --- | --- |
| `GET /api/health`、`GET /static/*`、`GET /favicon.ico` | 免令牌（仅非敏感状态元数据） | — |
| `GET /_desktop_boot` | 校验单次未过期 `<boot_ticket>` | `403 BOOT_TICKET_INVALID` |
| `GET /`（主页面） | 允许携带有效 `yb_session` Cookie 直接渲染（无 Cookie 时返回轻量桌面等待页引导重跳，绝不返回业务数据） | `401`（业务 API） |
| `POST /api/desktop/activate`、`POST /api/desktop/shutdown` | 端口级 `validate_same_origin(bound_port=...)` + `X-YB-Wake-Token` | `403 WAKE_TOKEN_INVALID` |
| 业务 `GET /api/*`（含 `/api/library/asset` 图片资源） | `yb_session` Cookie **或** `X-YB-Session-Token`（**明确例外**：无 `Origin` 的原生 `<img>` 与只读 GET 允许仅凭 `yb_session` Cookie） | `401 SESSION_TOKEN_INVALID` |
| 业务写请求 `POST/PUT/PATCH/DELETE /api/*` | 严格端口 `Host` + 若含 `Origin`/`Referer` 则端口必等 `bound_port` + **强制请求头 `X-YB-Session-Token`** | `401 / 403` |

- 桌面前端严格等待 `pywebviewready` 事件拿到 `<session_token>` 后才发起业务请求；`btnExportDocx` 桌面模式走 `save_export_file("docx", ...)`；`scrub_sensitive_text()` 覆盖 `ticket`、`boot_ticket`、`yb_session`、`X-YB-Session-Token`、`X-YB-Wake-Token`、`instance_wake.key`。
- 无头轨道：`create_app()` 默认 `require_session_token=False`，`server.py --headless-server` 维持开发/CI 兼容。

---

## 3. 模块 B：工业级两层批量采集与容错调度引擎

### 3.1 两层数据模型、四分支原子迁移与全产物发布日志

#### 3.1.1 完整 DDL（`SCHEMA_V2_SQL`，`PRAGMA user_version = 2`）

```sql
-- 1. 迁移审计表
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    backup_path TEXT NOT NULL DEFAULT '',
    applied_at TEXT NOT NULL
);

-- 2. 批次级表：capture_jobs
CREATE TABLE IF NOT EXISTS capture_jobs (
    job_id TEXT PRIMARY KEY,
    client_request_id TEXT UNIQUE,              -- 接单幂等键（闭环 P1-08，NULL 可多行）
    job_kind TEXT NOT NULL CHECK (job_kind IN ('creator_harvest', 'single_capture', 'redownload_media', 'retry_failed_pool')),
    legacy_task_id TEXT UNIQUE,                 -- 旧 suspended_task.json 幂等迁移键（NULL 可多行）
    platform TEXT NOT NULL CHECK (length(platform) > 0),
    domain TEXT NOT NULL CHECK (length(domain) > 0),
    target_kind TEXT NOT NULL CHECK (target_kind IN ('creator', 'playlist', 'single', 'redownload', 'retry_batch')),
    target_url TEXT NOT NULL DEFAULT '',
    creator_slug TEXT NOT NULL DEFAULT '_singles',
    creator_name TEXT NOT NULL DEFAULT '',
    options_json TEXT NOT NULL DEFAULT '{}',    -- 含 auto_consume (v1.1.0 默认 true，预留卡槽 2)
    status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN (
        'queued', 'discovering', 'pending_selection', 'running', 'pausing',
        'paused_user', 'paused_auth', 'paused_circuit_breaker', 'interrupted',
        'completed', 'completed_with_issues', 'failed_fatal', 'cancelled'
    )),
    archived INTEGER NOT NULL DEFAULT 0 CHECK (archived IN (0, 1)),      -- 归档标记（闭环 P1-07）
    archived_at TEXT NOT NULL DEFAULT '',
    discovery_complete INTEGER NOT NULL DEFAULT 0 CHECK (discovery_complete IN (0, 1)),
    discovery_stop_reason TEXT NOT NULL DEFAULT '',
    cursor_json TEXT NOT NULL DEFAULT '{}',     -- 含 boundary_anchor_ids (末尾 5 条)、overlap_window、早停状态
    page_raw_count INTEGER NOT NULL DEFAULT 0 CHECK (page_raw_count >= 0),
    page_valid_count INTEGER NOT NULL DEFAULT 0 CHECK (page_valid_count >= 0),
    page_inserted_count INTEGER NOT NULL DEFAULT 0 CHECK (page_inserted_count >= 0), -- 闭环 P1-04
    page_duplicate_count INTEGER NOT NULL DEFAULT 0 CHECK (page_duplicate_count >= 0),
    page_rejected_count INTEGER NOT NULL DEFAULT 0 CHECK (page_rejected_count >= 0),
    total_discovered INTEGER NOT NULL DEFAULT 0 CHECK (total_discovered >= 0),
    pending_count INTEGER NOT NULL DEFAULT 0 CHECK (pending_count >= 0),
    running_count INTEGER NOT NULL DEFAULT 0 CHECK (running_count >= 0),
    succeeded_count INTEGER NOT NULL DEFAULT 0 CHECK (succeeded_count >= 0),
    skipped_existing_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_existing_count >= 0),
    skipped_permanent_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_permanent_count >= 0),
    skipped_unselected_count INTEGER NOT NULL DEFAULT 0 CHECK (skipped_unselected_count >= 0), -- 卡槽 2
    failed_retryable_count INTEGER NOT NULL DEFAULT 0 CHECK (failed_retryable_count >= 0),
    failed_fatal_count INTEGER NOT NULL DEFAULT 0 CHECK (failed_fatal_count >= 0),
    paused_auth_count INTEGER NOT NULL DEFAULT 0 CHECK (paused_auth_count >= 0),
    interrupted_count INTEGER NOT NULL DEFAULT 0 CHECK (interrupted_count >= 0),
    cancelled_count INTEGER NOT NULL DEFAULT 0 CHECK (cancelled_count >= 0),
    consecutive_transient_failures INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_transient_failures >= 0),
    max_consecutive_failures INTEGER NOT NULL DEFAULT 3 CHECK (max_consecutive_failures >= 1),
    execution_gen INTEGER NOT NULL DEFAULT 0 CHECK (execution_gen >= 0),
    pause_reason TEXT NOT NULL DEFAULT '',
    error_class TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_summary TEXT NOT NULL DEFAULT '',
    parent_job_id TEXT NOT NULL DEFAULT '',
    resumed_count INTEGER NOT NULL DEFAULT 0 CHECK (resumed_count >= 0),
    created_at TEXT NOT NULL,
    started_at TEXT NOT NULL DEFAULT '',
    paused_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_jobs_status_updated ON capture_jobs(status, archived, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_domain_creator ON capture_jobs(domain, platform, creator_slug);

-- 3. 条目级表：capture_job_items
CREATE TABLE IF NOT EXISTS capture_job_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    seq_index INTEGER NOT NULL CHECK (seq_index >= 1),
    work_uid TEXT NOT NULL CHECK (length(work_uid) > 0),
    platform TEXT NOT NULL CHECK (length(platform) > 0),
    domain TEXT NOT NULL CHECK (length(domain) > 0),
    creator_slug TEXT NOT NULL CHECK (length(creator_slug) > 0),
    harvest_scope TEXT NOT NULL CHECK (harvest_scope IN ('creator', 'single')),
    item_id TEXT NOT NULL CHECK (length(item_id) > 0),
    canonical_url TEXT NOT NULL CHECK (length(canonical_url) > 0),
    title TEXT NOT NULL DEFAULT '',
    work_type TEXT NOT NULL DEFAULT 'video' CHECK (work_type IN ('video', 'image', 'audio', 'document')),
    selected INTEGER NOT NULL DEFAULT 1 CHECK (selected IN (0, 1)),
    metadata_json TEXT NOT NULL DEFAULT '{}',
    urls_fetched_at TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN (
        'pending', 'running', 'succeeded', 'skipped_existing', 'skipped_permanent',
        'skipped_unselected', 'failed_retryable', 'failed_fatal', 'paused_auth',
        'interrupted', 'cancelled'
    )),
    attempt_count INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
    max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1),
    needs_url_refresh INTEGER NOT NULL DEFAULT 0 CHECK (needs_url_refresh IN (0, 1)),
    error_class TEXT NOT NULL DEFAULT '',
    error_code TEXT NOT NULL DEFAULT '',
    error_message TEXT NOT NULL DEFAULT '',
    delivery_mode TEXT NOT NULL DEFAULT '',
    last_stage TEXT NOT NULL DEFAULT '',
    started_at TEXT NOT NULL DEFAULT '',
    finished_at TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    UNIQUE(job_id, seq_index),
    UNIQUE(job_id, work_uid),
    FOREIGN KEY(job_id) REFERENCES capture_jobs(job_id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_job_items_queue ON capture_job_items(job_id, status, selected, seq_index);
CREATE INDEX IF NOT EXISTS idx_job_items_work_uid ON capture_job_items(work_uid);
CREATE INDEX IF NOT EXISTS idx_job_items_status ON capture_job_items(status, domain);

-- 4. 全产物原子发布日志表：publish_journal（闭环 P1-06，Rev 2.2）
CREATE TABLE IF NOT EXISTS publish_journal (
    journal_id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL DEFAULT '',
    work_uid TEXT NOT NULL,
    phase TEXT NOT NULL CHECK (phase IN ('staged', 'publishing', 'committed', 'rolled_back')),
    -- 完整产物清单：覆盖 raw_markdown / index_csv / media_archive / keyframes_dir / images_dir
    -- 每项强制含 {kind, target_path, staged_path, backup_path, existed_before,
    --            old_sha256 | old_file_hashes, expected_sha256 | file_hashes}
    manifest_json TEXT NOT NULL CHECK (length(manifest_json) > 2),
    -- 完整最终数据库提交载荷：含 works + capture_job_items + capture_jobs + cursor + execution_gen
    tx_payload_json TEXT NOT NULL DEFAULT '{}',
    error_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_publish_journal_phase ON publish_journal(phase, updated_at);
```

**`works` 表**：旧库升级后共 **41 列**（新增 `last_job_id`, `error_class`, `error_code`, `attempt_count`, `last_attempt_at`, `delivery_mode`），索引 `idx_works_status_domain ON works(domain, status, updated_at DESC)`。

#### 3.1.2 四分支原子初始化/迁移协议（闭环 P0-01、P1-02，Rev 2.2）

前提：已确认无 `v1.0.x` 在线旧实例（见 §2.3.4，含 PID 存活且 HTTP 未就绪场景）并已持有 `.data_dir.lock`；若存在幂等恢复标记 `user_data/tmp/.db_recovery_pending.json`，则先完成重入恢复再进入正常四分支判定。打开专用连接 `sqlite3.connect(db_path, timeout=30.0, isolation_level=None)` 后，**在修改任何日志模式或执行任何写入 PRAGMA 之前，必须先只读读取 `PRAGMA user_version`**：若 `user_version > 2`，立即关闭连接并 Fail-Loud 抛 `UnsupportedSchemaVersionError`（零字节改动）；仅确认 `user_version <= 2` 后，才设置 `WAL`、`synchronous=NORMAL`、`busy_timeout=15000`、`foreign_keys=ON` 并读取 `works` 表存在性，严格进入以下 4 分支之一：

| 分支 | 触发条件 | 原子执行流程 |
| --- | --- | --- |
| **A：未来高版本拒开** | `user_version > 2`（设置 WAL 前只读检查） | 立即关闭并 Fail-Loud 抛 `UnsupportedSchemaVersionError`，**保证 `state.db` 零字节改动**（且不生成 `-wal/-shm`） |
| **B：全新空库初始化** | `user_version == 0` 且 `works` 不存在 | 单事务 `BEGIN IMMEDIATE` 逐条 `execute()` 直接建完整 41 列 `works` + 4 张新表 + 全部索引 + `schema_migrations(2, 'v110_fresh_init')` + `PRAGMA user_version = 2` → **提交前校验** → `COMMIT`（绝不对空库执行 `ALTER TABLE`） |
| **C：旧库无损升级** | `user_version < 2` 且 `works` 存在 | 1. 记快照 `(src_row_count, src_max_updated_at, src_state_digest)`（`src_state_digest` 为按 `work_uid` 排序覆盖 `(work_uid, status, content_status, updated_at)` 的规范化 SHA-256 摘要）；<br>2. SQLite Online Backup API 备份至唯一 `user_data/backups/state_pre_v110_<ts>_<pid>_<rand4>.db`，独立连接校验 `size > 0`、`integrity_check=="ok"`、行数与摘要一致；<br>3. `BEGIN IMMEDIATE` 内复核 `user_version < 2` 且三项快照（行数、`max(updated_at)` 与全表状态摘要哈希）均未变（防止同秒内 `pending -> completed` 变更被漏检，不一致中止重备）；<br>4. 逐条 `execute()` 扩 6 列、建 4 表与索引、`failed -> failed_retryable`、回填 `delivery_mode`（未知记 `legacy_unknown`）、写 `schema_migrations` 与 `PRAGMA user_version = 2`；<br>5. **提交前校验** → `COMMIT` |
| **D：已升级库复核** | `user_version == 2` | 校验 5 表、41 列 `works`、关键索引及 `PRAGMA quick_check == "ok"`；残缺抛 `DB_SCHEMA_CORRUPT` |

- **提交前校验（失败立即 `ROLLBACK` 100% 原子还原）**：在 `COMMIT` **之前**同一事务连接上完成：`user_version == 2`、5 表与 41 列存在、索引存在、旧 `status='failed'` 归零、`PRAGMA foreign_key_check == []`、`PRAGMA integrity_check == "ok"`。
- **提交后独立连接复核（`COMMIT` 后不可再 `ROLLBACK`，严格区分空库/旧库两分支）**：在新连接复核 `user_version == 2` 与 `quick_check == "ok"`；若极端刷盘异常导致失败：
  - **全新空库（分支 B，无历史备份）**：关闭全部连接后直接将 `state.db` 连同 `-wal`、`-shm` 隔离重命名为 `state.db.failed_<ts>*`，并抛 `DB_RECOVERY_REQUIRED`（**严禁引用不存在的历史备份**）；
  - **旧库升级（分支 C，有已验备份）**：先原子落盘幂等恢复标记 `user_data/tmp/.db_recovery_pending.json`（含损坏现场时间戳、可信备份路径与预期 SHA-256），关闭全部连接后将损坏的 `state.db` + `-wal` + `-shm` 整体移走隔离至 `state.db.failed_<ts>*`，再从已验 `state_pre_v110_*.db` 校验 SHA-256 后原子拷贝还原为 `state.db`，复核 `quick_check == "ok"` 后清除 `.db_recovery_pending.json` 标记（**支持恢复中途崩溃再次启动时幂等重入**）。
- **升级运行数日后业务回退清单（P1-02）**：严禁旧备份静默覆写新库；必须先导出/保留升级后完整快照集合——① `state.db` 快照、② 新增 `raw/*.md` 与 `index.csv`、③ 新增 `keyframes/`、④ 新增 `images/`、⑤ 新增 `media_archive/`、⑥ `_fusion_state.yaml` 与 `_stale_state.yaml`——经用户确认后执行引用一致性核验再恢复。

#### 3.1.3 同连接事务与全产物原子发布协议（闭环 P1-03、P1-06、P3-01，Rev 2.2）

- **透传连接铁律**：`db.py` 提供 `*_in_tx(con, ...)` 系列方法；写事务内严禁调用自开连接旧方法，长耗时操作严禁持写锁。
- **全产物两阶段发布（先落 `publishing` 账本再动正式文件）**：
  1. 将本次全部待发布产物（`raw_markdown`、`index_csv`、`media_archive`、`keyframes_dir`、`images_dir`——`visual_sampler.py` 输出严格落入 `staged_dir`）写入同盘 `.staged.<journal_id>.tmp` 并 `fsync`，计算每项暂存产物新 `expected_sha256` / 目录文件哈希表 `file_hashes`；
  2. **在移动任何现有正式目标之前**，先读取并计算全部现有正式目标的 `existed_before`、`old_sha256` / `old_file_hashes` 与 `backup_path`（`.bak.<journal_id>`），连同 `tx_payload_json`（含 `works` + `capture_job_items` + `capture_jobs` + `cursor` + 预期 `execution_gen`）原子写入并提交为 `publish_journal(phase='publishing')`（可选先经 `staged` 记录，但只要开始动正式目标之前必已完成 `phase='publishing'` 落库）；
  3. 逐项将现有正式目标移动至 `.bak.<journal_id>`（原不存在则跳过移动），再逐项 `os.replace` 替换暂存产物至正式目标路径；
  4. 短事务强制校验 `WHERE job_id=? AND execution_gen=?`（若所属批次为任务写入），一次性提交 `tx_payload_json` 全部数据库变更（`works` + `capture_job_items(succeeded)` + `capture_jobs` 增量/断路器 + `cursor`）并置 `publish_journal(phase='committed')`；最后清理 `.bak.<journal_id>`。若第 4 步 `execution_gen` CAS 失败，立即按 `manifest_json` 还原全部旧文件并标 `rolled_back`，拒绝迟到线程污染正式产物与数据库。
- **增量计数与 5 检查点全量聚合**：事务内 $O(1)$ 增量更新；分页提交/暂停/恢复/终态/启动自愈 5 检查点执行 `GROUP BY status` 全量复核：
  $$\text{total\_discovered} = \sum \text{pending}+\text{running}+\text{succeeded}+\text{skipped\_existing}+\text{skipped\_permanent}+\text{skipped\_unselected}+\text{failed\_retryable}+\text{failed\_fatal}+\text{paused\_auth}+\text{interrupted}+\text{cancelled}$$
  （注：Stage 3A 建议补跑万条级分页基准复核聚合耗时。）

#### 3.1.4 四维状态映射与永久跳过排除契约（闭环 P2-07）

| `works.status` | `content_status` | `Item.status` | `delivery_mode` | 蒸馏资格与水位线 |
| --- | --- | --- | --- | --- |
| `completed` | `ready`（或原判） | `succeeded` | `subtitle_direct` / `image_carousel_only` / `visual_frames_only` / `whisper_text_only` / `media_retained` / `legacy_unknown` | 参与蒸馏与水位线推进 |
| `completed`（既有） | 保持原值 | `skipped_existing` | 保持原值 | 按原有完成态参与 |
| `skipped_permanent`（非已完成作品） | **`skipped_permanent`** | `skipped_permanent` | `''` | **明确持久化排除**：`_collect_domain_creators_for_distill()` 与 `mode_a.py` 依据 `status=='skipped_permanent'` 排除出 `unready_dates`，**绝不阻塞水位线** |
| `completed`（既有旧稿重抓遇受限） | 保持原值 | `skipped_permanent` | 保持原值 | **严禁降级旧稿（G-3）**，按原有 `completed` 参与 |
| `failed_retryable` | `failed` | `failed_retryable` | `''` | 阻塞该日期后水位线（待补抓） |
| `failed_fatal` | `failed` | `failed_fatal` | `''` | 显式失败需排障；`force_full_rescan` 不降级旧稿 |
| `waiting_verification` | `waiting_verification` | `paused_auth` | `''` | 挂起待验证续跑 |
| `pending` | `pending` | `pending` / `interrupted` / `cancelled` | `''` | 未完成 |
| 不变 | 不变 | `skipped_unselected` | 不变 | 卡槽 2（`v1.2.0` 未勾选条目），不触发失败或 `completed_with_issues` |

> `WorkStatus` 扩展支持 `"failed_retryable"`、`"failed_fatal"`、`"skipped_permanent"`（查询别名 `status='failed'` 兼容匹配两类失败）。

### 3.2 唯一权威状态转移表、两段式游标与全入口取消隔离

#### 3.2.1 唯一权威转移字典（与 DDL/Mermaid 100% 同步）

```python
JOB_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "queued": frozenset({"discovering", "running", "interrupted", "cancelled"}),
    "discovering": frozenset({
        "pending_selection", "running", "pausing", "paused_auth",
        "failed_fatal", "interrupted", "completed", "completed_with_issues", "cancelled",
    }),
    "pending_selection": frozenset({"running", "interrupted", "cancelled"}),
    "running": frozenset({
        "pausing", "paused_auth", "paused_circuit_breaker",
        "failed_fatal", "interrupted", "completed", "completed_with_issues", "cancelled",
    }),
    "pausing": frozenset({
        "paused_user", "paused_auth", "cancelled",
        "completed", "completed_with_issues", "failed_fatal", "interrupted",
    }),
    "paused_user": frozenset({"discovering", "pending_selection", "running", "cancelled"}),
    "paused_auth": frozenset({"discovering", "pending_selection", "running", "cancelled"}),
    "paused_circuit_breaker": frozenset({"running", "cancelled"}),
    "interrupted": frozenset({"discovering", "pending_selection", "running", "cancelled"}),
    # 终态严格不可变：补抓/续扫一律创建带 parent_job_id 的子批次
    "completed": frozenset(),
    "completed_with_issues": frozenset(),
    "failed_fatal": frozenset(),
    "cancelled": frozenset(),
}

ITEM_ALLOWED_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"running", "skipped_existing", "skipped_unselected", "cancelled"}),
    "running": frozenset({
        "succeeded", "skipped_existing", "skipped_permanent",
        "failed_retryable", "failed_fatal", "paused_auth",
        "pending", "interrupted", "cancelled",
    }),
    "paused_auth": frozenset({"pending", "cancelled"}),
    "interrupted": frozenset({"pending", "cancelled"}),
    "succeeded": frozenset(),
    "skipped_existing": frozenset(),
    "skipped_permanent": frozenset(),
    "skipped_unselected": frozenset(),
    "failed_retryable": frozenset(),
    "failed_fatal": frozenset(),
    "cancelled": frozenset(),
}
```

**终态与歧义硬规则**：
1. 终态判定优先级（队列无 `pending/running/paused_auth/interrupted` 且 `discovery_complete == 1`）：`failed_fatal > 0` → `failed_fatal`；否则 `failed_retryable > 0 or skipped_permanent > 0` → `completed_with_issues`（仅含 `skipped_permanent` 亦归此）；否则 → `completed`（`skipped_unselected` 视作干净跳过，不触发问题态）。
2. `cancel` 严格优先于 `pause`（CAS `WHERE job_id=? AND execution_gen=? AND status=?`）。
3. 末条触发连续 3 次瞬时失败且队列已空 → 直接收敛 `completed_with_issues`。
4. 崩溃自愈将残留 `queued/discovering/running/pausing` 一并转 `interrupted`。
5. `failed_fatal` 或 `discovery_complete == 0` 批次保持原历史不可变，通过 `POST /api/jobs/{job_id}/rebuild_remaining` 新建子批次接续剩余 `pending`/`failed_fatal`/`failed_retryable`/`interrupted` 或续扫游标（闭环 P1-07）。

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> discovering
    queued --> running
    queued --> interrupted
    queued --> cancelled
    discovering --> pending_selection
    discovering --> running
    discovering --> pausing
    discovering --> paused_auth
    discovering --> failed_fatal
    discovering --> interrupted
    discovering --> completed
    discovering --> completed_with_issues
    discovering --> cancelled
    pending_selection --> running
    pending_selection --> interrupted
    pending_selection --> cancelled
    running --> pausing
    running --> paused_auth
    running --> paused_circuit_breaker
    running --> failed_fatal
    running --> interrupted
    running --> completed
    running --> completed_with_issues
    running --> cancelled
    pausing --> paused_user
    pausing --> paused_auth
    pausing --> cancelled
    pausing --> completed
    pausing --> completed_with_issues
    pausing --> failed_fatal
    pausing --> interrupted
    paused_user --> discovering
    paused_user --> pending_selection
    paused_user --> running
    paused_user --> cancelled
    paused_auth --> discovering
    paused_auth --> pending_selection
    paused_auth --> running
    paused_auth --> cancelled
    paused_circuit_breaker --> running
    paused_circuit_breaker --> cancelled
    interrupted --> discovering
    interrupted --> pending_selection
    interrupted --> running
    interrupted --> cancelled
```

#### 3.2.2 Stage 1 发现落库、分页漂移回退与双重冲突防线（闭环 P1-04、P1-05、P1-09、P1-11、G-3、G-4）

1. **YouTube 规范化（G-4）**：`normalize_youtube_channel_feed_url()` 将裸 `/@handle`、`/channel/<id>`、`/c/<name>`、`/user/<name>` 强制规范化至 `<base>/videos`。
2. **五项页统计与严格 `INSERT` 防双重冲突（P1-04）**：
   - 页恒等式：`page_raw_count = page_valid_count + page_rejected_count` 且 `page_valid_count = page_inserted_count + page_duplicate_count`。
   - 事务内先批量查本批已有 `work_uid` 集合与当前 `MAX(seq_index)`；剔除重复 `work_uid`（计 `page_duplicate_count`）后，仅为全新 `work_uid` 分配连续递增 `seq_index` 并执行**不带 `ON CONFLICT DO NOTHING` 的严格 `INSERT INTO capture_job_items`**——确保任何 `seq_index` 冲突、UID 竞态或字段违约均抛 `IntegrityError` 回滚整页且不推游标。
3. **断点续扫必先探头、分页漂移锚点与三集合独立持久化（P1-09，Rev 2.2）**：
   - **必先探头原则**：任何 `discovery_complete == 0` 的批次恢复时，**固定先探扫第 1 页头部直至命中库内该批次/专题已有 `work_uid`**（确保暂停期间博主新发或新置顶的作品完整收齐，彻底消除“部分旧锚点命中仍漏头部新作品”的确定性反例），再按保存的 `boundary_anchor_ids`（前页末尾 5 条）与 **`3 → 6 → 12 → 24 → 从第 1 条全量重扫`** 重叠窗口倍增回退接续尾部（依赖 DB `work_uid` 去重）；
   - **三集合严格分离**：`IncrementalStopTracker` 严格拆分并独立持久化/重建 **`seen_ids`**、**`eligible_ids`**、**`new_eligible_ids`** 三个集合，严禁混用单一 `work_uid` 集合代替。
4. **短页与抖音 `incomplete_*` 归宿**：YouTube 仅 `exit_code == 0`、无截断无损坏行且条数 `< page_size` 才置 `discovery_complete=1`；抖音遇 `incomplete_stall`/`incomplete_max_rounds` 允许先消费已落库条目，终态落 `completed_with_issues`（`discovery_complete=0, error_code='DY_DISCOVERY_INCOMPLETE'`），支持 `rebuild_remaining(resume_discovery=true)` 续扫。
5. **五维 `work_uid` 领取/跳过前复核与冲突守卫（P1-05、G-3，Rev 2.2）**：
   - 移动/删除专题或作品冲突守卫覆盖全部非终态：`queued, discovering, pending_selection, running, pausing, paused_user, paused_auth, paused_circuit_breaker, interrupted`（命中返回 `409 ACTIVE_JOB_CONFLICT`）；
   - 跳过既有完成项或恢复领取 `pending` Item 前，必须核验：① 目标 `domain` 仍存在、② `works` 五维 `work_uid` 匹配、③ 磁盘 `.md` 存在非空、④ frontmatter 内 `work_uid`（若有）与当前条一致。若磁盘 `.md` 缺失/为空则不跳过、转受控重抓自愈；**若目标专题已删或 `.md` frontmatter `work_uid` 冲突，则显式将该条标错停止（`failed_fatal`），严禁往已删专题写文件或静默覆写异 UID 文稿**；
   - `force_full_rescan` 重抓既有 `completed` 作品失败时，仅标 Item 失败，严禁降级 `works`。
6. **抖音直链新鲜度、短时过期与混合失败（P1-11）**：
   - 视频与图文统一规则：消费前 `(now - urls_fetched_at) > 900s` 或 `needs_url_refresh == 1` 先刷链；**即使 `< 15 min` 遇到 `401/403/410` 或 HTML 验证页也立即执行 1 次刷链**；多 CDN 混合失败收集全部候选错误列表，只要任一候选命中 `401/403/410`/HTML 且全组失败，优先按过期分支触发即时刷新。刷链严格核验 `platform + item_id`（错配返 `409`），整组替换候选链接，刷新后仍失效才报 `AUTH_OR_VERIFICATION_REQUIRED`。

#### 3.2.3 全入口取消责任表与接单幂等（闭环 P1-08，Rev 2.2）

| 入口路由 / 操作 | 取消信号来源 | 影响范围 | 幂等 / 并发守卫 |
| --- | --- | --- | --- |
| `POST /api/jobs/capture` | 专属 `JobRunToken.cancel_event` | 仅该 `job_id` | `client_request_id`（`UNIQUE`：同参返原 Job，含并发冲突回查；**异参返 `409 CLIENT_REQUEST_ID_CONFLICT`**） |
| `POST /api/creators/harvest` / `singles/capture` / `items/{item_id}/redownload_media` | 委托引擎专属 `JobRunToken` | 仅该作业 | 同上；旧同步调用默认等待完成（补下原片兼容复位旧 `proc_manager.stop_event`），传 `async_mode=true` 返 `202` |
| `POST /api/jobs/{id}/pause` / `resume` / `cancel` / `retry_failed` / `rebuild_remaining` | 仅目标 `job_id` 的 `cancel_event` | 仅目标作业（不动其他挂起或蒸馏） | 事务内校验旧状态并原子递增 `execution_gen`；运行态流转与 `publish_journal` 最终发布强制 **`WHERE job_id=? AND execution_gen=?`** 拒绝迟到线程回写 |
| `POST /api/tasks/resume`（兼容旧恢复入口） | 委托恢复对应 `paused_auth` 作业并签发新 `execution_gen` | 仅目标挂起任务 | 恢复前复位残留旧 `proc_manager.stop_event`；损坏上下文清理返 `400 SUSPENDED_CONTEXT_INVALID` + `idle` |
| `POST /api/distill/run_single` / `run_batched` / `POST /api/distill/fuse` | 每操作独立 `cancel_event`（登记于 `ActiveWorkRegistry`） | 仅该蒸馏/融合操作 | 重置旧 `proc_manager.stop_event` **绝不**影响在途采集 `JobRunToken` |
| `POST /api/tasks/stop`（兼容旧急停） | 遍历 `ActiveWorkRegistry` 触发**全部活跃项** `cancel_event` + 置位旧 `proc_manager.stop_event` | 停全部活跃采集与蒸馏；持久清理旧投影 `suspended_task.json`（重启不复活） | 满足 `test_v1_0_2_bugfixes.py:52–72` 契约 |
| `DELETE /api/tasks/suspended` / `POST /api/tasks/suspended/clear` | 不触碰运行中批次 | 仅清理指定或全部 `paused_auth` 投影及对应挂起记录 | 兼容复位旧 `proc_manager.stop_event` 并置 `idle`；明确 `task_id` 防误删 |

#### 3.2.4 异步任务与归档 API 清单

- `POST /api/jobs/capture` → `202 {ok, job}`（`client_request_id` 幂等：同参返原 Job，异参返 `409 CLIENT_REQUEST_ID_CONFLICT`）；
- `GET /api/jobs?status=&domain=&include_archived=false&limit=50` → 批次摘要；
- `GET /api/jobs/{job_id}` → 战报 KPI + 分页 `items`；
- `POST /api/jobs/{job_id}/pause` / `resume` / `cancel`（支持 `?archive=true`）/ `retry_failed`；
- `POST /api/jobs/{job_id}/archive` → 终态归档（非终态返回 `409`）；
- `POST /api/jobs/{job_id}/rebuild_remaining` → 从不可变 `failed_fatal` / `completed_with_issues` 新建子批次（参数 `scope ∈ {"failed_retryable", "unfinished_all", "include_upcoming"}`, `resume_discovery: bool = false`）；
- `POST /api/items/{work_uid}/retry` → 单条补抓子批次。

### 3.3 四级错误分类器、字幕结果结构体与凭证/验证解耦（闭环 P1-10、G-5）

#### 3.3.1 显式 `SubtitleFetchResult` 与兼容适配器

`YouTubeAdapter.fetch_subtitles_via_ytdlp()` 返回 `SubtitleFetchResult(status, segments, error_code, raw_excerpt)`（`status ∈ {"ok", "no_tracks", "auth_required", "permanent_unavailable", "network_failed", "parse_failed"}`）。全部调用点（含 `resolve_single()` 与批量消费）统一经 `_normalize_subtitle_fetch_result(res)` 解包——**兼顾旧测试替身直接返回 `list[SubtitleSegment]`**（满足 `test_v1_0_final_closures.py:288–310`）。

#### 3.3.2 严格优先级与三态健康分离

优先级：`SYSTEM_FATAL` → 明确单条受限（`YT_MEMBERS_ONLY` / `YT_AGE_RESTRICTED` / `YT_PREMIERE_UPCOMING` / `YT_UNAVAILABLE_DELETED` / `DY_ITEM_*`） → `AUTH_OR_VERIFICATION_REQUIRED` → `TRANSIENT_RETRYABLE`。仅吃当前单次操作输出。

| 分类 | `error_code` | 关键规则与健康态隔离 |
| --- | --- | --- |
| `SYSTEM_FATAL` | `DISK_SPACE_LOW` / `BINARY_MISSING` / `AV_ACCESS_DENIED` / `DB_READONLY` / `ASR_ENGINE_FATAL` | 0 重试；Item & Job `failed_fatal` |
| `PERMANENT_UNAVAILABLE` | `YT_MEMBERS_ONLY` / `YT_AGE_RESTRICTED` (G-5) / `YT_PREMIERE_UPCOMING` (G-5) / `YT_UNAVAILABLE_DELETED` / `YT_GEO_COPYRIGHT` / `DY_ITEM_*` | 0 重试；Item `skipped_permanent`；同步写非已完成 `works.status='skipped_permanent'`；不计断路器、**不染黄灯**、不阻塞蒸馏水位线；首映标 `deferred_upcoming: true` 支持 `include_upcoming` 复查 |
| `AUTH_OR_VERIFICATION_REQUIRED` | **`YT_BOT_OR_LOGIN`**（人机/未登录验证） | Item & Job `paused_auth`；**仅更新 `platform_verification_state`**，**绝不修改 `cookie_health`** |
| `AUTH_OR_VERIFICATION_REQUIRED` | **`YT_COOKIES_EXPIRED`**（明确凭证失效证据） | Item & Job `paused_auth`；读 `cookies.txt` 与算 `sha256` 一律在 `youtube_auth_lock` **锁外**完成，锁内仅对 `(cookies_generation, cookies_sha256, cookie_health, platform_verification_state)` 做纯内存原子比对与更新（上传/删除/桌面导入/健康更新共用同一版本协议） |
| `AUTH_OR_VERIFICATION_REQUIRED` | `DY_CAPTCHA_OR_LOGIN` / `DY_LINK_EXPIRED_403` | 统一短时/混合刷新 1 次失败后才挂起 `paused_auth` |
| `TRANSIENT_RETRYABLE` | `PROC_HARD_TIMEOUT` / `PROC_STALL_TIMEOUT` / `NET_TIMEOUT` / `HTTP_429_5XX` / `MEDIA_CORRUPT_FINAL` | 单条退避重试最多 2 次；仍败 `failed_retryable`；连续 3 条不同作品熔断 |

### 3.4 Win32 挂起进程 Job Object、句柄归零证明与协作取消边界

#### 3.4.1 超时与进展信号表（区分硬强杀 vs 协作观察截止）

| 子阶段 | 执行域 | 超时契约 | 停滞信号 |
| --- | --- | --- | --- |
| YouTube 单页发现 / 字幕 / 媒体下载 | A 类（Job Object 硬强杀） | 硬 `90s` / `60s` / `420s` | 停滞 `45s` / `30s` / `45s`（忽略 stderr 警告） |
| `yt-dlp -J` / `ffprobe` | A 类（Job Object 硬强杀） | 硬 `60s` / `30s` | 不按静默误杀（仅硬超时） |
| `ffmpeg` 音轨 / 抽帧 | A 类（Job Object 硬强杀） | 硬 `180s` / `240s` | 停滞 `60s`（输出文件字节/帧数） |
| 抖音 `httpx` 下载 | B 类（协作取消观察截止） | `connect=10s, read=10s`, 总观察 `420s` | 停滞 `45s`（取消即关 `client`） |
| 蒸馏/融合 `llm_provider` | B 类（协作取消观察截止） | 单次 `read=120s` | 取消时直接关闭在途 `httpx.Client` 中止阻塞并丢弃迟到结果；严格等工作线程 `finally` 退出后释放槽位 |
| `faster-whisper` 语音转写 | B 类（协作取消观察截止） | 观察 `max(180s, min(1800s, 3×dur))` | **进程内原生计算进展判据（P1-13，Rev 2.2）**：结合进程级 CPU 时间增量（`GetProcessTimes`，覆盖 CTranslate2/CUDA 原生工作线程）与 segment / 300s 音频窗口推进判定长片活跃度；取消或超时触发后丢弃迟到结果，严格等工作线程 `finally` 退出后再释放 `ActiveWorkRegistry` 与执行槽位 |
| `RapidOCR` 画面识字 | B 类（协作取消观察截止） | 观察 `120s` | 逐帧心跳（`30s`）+ 取消回调 |

#### 3.4.2 `Win32SuspendedProcess` 与句柄未关前权威清零（闭环 P0-02、P1-12，Rev 2.2）

1. **三阶段挂起启动**：双管道（写端继承、读端非继承）→ `CreateProcessW(..., CREATE_SUSPENDED | CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP)` 获取 `hProcess`/`hThread` 并即刻关父端写句柄 → `AssignProcessToJobObject(hJob, hProcess)`（失败即 `TerminateProcess` + `WaitForSingleObject(3000)`；若返回 `WAIT_TIMEOUT`/`WAIT_FAILED`，保留 `hJob`/`hProcess` 登记入未收敛句柄追踪表并返 `stopped=False, still_alive=True`，仅确认 `WAIT_OBJECT_0` 后才关全 5 句柄；宿主明确禁嵌套 Job 时降级 `degraded_psutil_taskkill` 并如实上报）→ `ResumeThread(hThread)`（返回 `0xFFFFFFFF` 立即 `TerminateJobObject` + `TerminateProcess` + 等待；**成功后立即 `CloseHandle(hThread)`**）。
2. **权威归零停止序列（严禁提前关闭 `hJob`）**：
   - 调用 `TerminateJobObject(hJob, 1)`；
   - **保持 `hJob` 打开**，每 `50ms` 轮询 `QueryInformationJobObject(hJob, JobObjectBasicAccountingInformation)` 直至 `ActiveProcesses == 0`（受 `stop_deadline` 约束）；
   - 调用 `WaitForSingleObject(hProcess, remaining_ms)` 并显式区分：`WAIT_OBJECT_0`（正常退出）、`WAIT_TIMEOUT` 与 `WAIT_FAILED`（记录 `GetLastError`，**将 `hJob`/`hProcess` 保留登记入未收敛句柄追踪表并返回 `stopped=False, still_alive=True`，严禁提前关句柄失联或强删锁定的临时文件**）；
   - Join `stdout`/`stderr` 两条读泵确认到达 EOF 且无 IO 异常；
   - **全部收敛后**才依次 `CloseHandle(hJob)`、`CloseHandle(hProcess)`、`CloseHandle(out_r)`、`CloseHandle(err_r)`（`hThread` 已在 `ResumeThread` 成功后关闭），随后退避删除临时目录。返回结构化 `StopResult(stopped, still_alive, active_processes_remaining, eof_ok, io_errors, lingering_pids)`。

#### 3.4.3 三路输出分离与 C# 转发器排空

结构化 `stdout` 独立完整缓冲（`>4 MB` 溢写 `.stdout_spill.tmp`）；诊断 `stderr` 封顶 `2 MB` 环缓；业务进展单独计字节/帧/行。`build_portable.ps1` 的 `yt_dlp_shim.cs`（Slice 3B）取消 3s 盲退改为等待子进程退出并完整排空流至 EOF（`C24` 拆分 `C24-A`/`C24-B`）。

#### 3.4.4 五套自洽统一总超时预算（闭环 P3-02，Rev 2.2）

| 场景 | 总截止时间 | 说明 |
| --- | --- | --- |
| 桌面冷启动 | `25.0s` | 启动 → 目录锁/迁移 → 服务 → `window_ready`（包容启动自愈 `15.0s`，共享绝对截止） |
| 优雅关窗退出 | **`20.0s`** | 完整包容 **`15.0s` 进程内排空** + `5.0s` 收尾（超时转 `DRAIN_BLOCKED`，严禁解锁） |
| 急停 / 强制停止 | **`18.0s`** | 完整包容 **`15.0s` 进程内排空** + `3.0s` 强杀/清场 |
| 单实例唤醒 | `10.0s` | 探测锁 → `AllowSetForegroundWindow` → `activate`（**不含排空预算**） |
| 启动崩溃自愈 | **`15.0s`** | `publish_journal` 收敛 → 僵尸批收敛 → 旧任务迁移 → 孤儿清扫（含于冷启动 `25.0s` 内） |

### 3.5 启动崩溃自愈、旧挂起任务重建与测试兼容契约

#### 3.5.1 启动崩溃自愈严格顺序（闭环 P1-06，Rev 2.2）

1. **第一步（先于僵尸收敛！）处理 `publish_journal`**：
   - `phase='staged'`：仅允许在未开始移动正式目标前存在；删除 `.staged` 临时文件，标记 `rolled_back`；
   - `phase='publishing'`（已在首次移动 `.bak` 前落盘旧目标哈希、`existed_before`、新产物预期哈希与 `tx_payload_json`）：逐项校验 `manifest_json` 中**全部目标产物（Markdown + CSV + 媒体 + 关键帧/图文目录）100% 匹配新版本预期哈希**：
     - **全量匹配** → 单一 `BEGIN IMMEDIATE` 事务一次性提交 `tx_payload_json` 中全部变更（`works` + `capture_job_items(succeeded)` + `capture_jobs` 增量/复核 + `cursor` + `publish_journal(committed)`），之后删 `.bak`；绝不会被后续僵尸收敛改写为 `interrupted`；
     - **任一缺失或哈希不符（含备份部分完成、替换部分完成、回滚中途崩溃重入）** → **严禁标 `committed`**，按 `manifest_json` 的 `backup_path`、`existed_before` 与旧哈希幂等还原全部旧版文件（原来不存在的删除新文件）并标 `rolled_back`。
2. **第二步：僵尸批收敛**：`capture_jobs` 中 `queued/discovering/running/pausing` 转 `interrupted`；`capture_job_items` 中 `running` 转 `interrupted`（抖音置 `needs_url_refresh=1`）；`works` 中 `running` 回退 `pending`；执行 5 检查点全量计数核对。
3. **第三步：旧 `suspended_task.json` 迁移**（见 3.5.2）。
4. **第四步：孤儿临时文件清扫**：仅清理白名单（`harvest_*`, `single_*`, `kf_*`, `cf_yt_sub_*`, `*.part`, `*.ytdl`, `*.wav`, `*.tmp`），绝对保护 `checkpoints/`、`server_instance.json`、`instance_wake.key`、`.data_dir.lock`、`.db_recovery_pending.json`、`window_state.json`、`youtube_auth_health.json`、`suspended_task*.json`。

#### 3.5.2 旧 `suspended_task.json` 完整重建与投影隔离（闭环 P1-01，Rev 2.2）

- **投影身份隔离**：`v1.1.0` 写入兼容文件 `suspended_task.json` 时必含 `"schema_role": "v110_db_projection"` 与 `"source_db_version": 2`。启动扫描见到该标记即跳过旧版导入（改为以 DB `paused_auth` 批次为权威源单向刷新投影；**若旧 `POST /api/tasks/stop` 已持久清理投影则不复活已清投影**），无该标记才执行一次旧版无损迁移。
- **三类旧任务完整重建规则**（按 `legacy_task_id` 幂等去重，全部提交后才重命名归档 `suspended_task.migrated.json`；损坏文件隔离重命名 `suspended_task.corrupt_<ts>.json` 并告警）：
  1. `redownload_media`：按 `payload.work_uid` / `item_id` 查 `works` 反查补齐 `domain`、`creator_slug`、`harvest_scope`、`canonical_url`；**若在 `works` 中查无原作品，迁移为 `cancelled` 审计批次（`error_code='LEGACY_ORPHAN_WORK_MISSING'`，`domain` 取原 payload 非空值或审计哨兵 `'_legacy_orphan'`，0 条 Item）并正常归档旧文件**；
  2. `single_capture`：解析 `payload.url`；若已取得真实 `item_id` 则建 1 条 `capture_jobs(paused_auth)` + 1 条 `capture_job_items(paused_auth)`；**若因抖音短链跳滑块导致 `item_id == ""`，先迁移为 Job 级 `paused_auth`（0 条 Item，`target_url` 保留原短链），待恢复解析出真实 `item_id` 后再插入 Item**；
  3. `creator_harvest`：从旧 `cursor.discovered_works`、`completed_item_ids`、`needs_refresh_ids` **完整逐条重建 `capture_job_items` 队列**（已完成标 `skipped_existing`，待刷新标 `needs_url_refresh=1`，挂起未完标 `paused_auth`/`pending`），并执行恒等式复核。

#### 3.5.3 旧 197 项测试零改动兼容契约（闭环 P2-09，Rev 2.2）

1. **兼容 `test_v1_0_final_closures.py:324–331`**：保留 `proc_manager.stop_event` 作为兼容全局急停信号；`distill/run_single` 重置它绝不影响采集批次专属 `JobRunToken.cancel_event`。
2. **兼容 `test_v1_0_2_bugfixes.py:52–72`**：旧 `POST /api/tasks/stop` 停全部活跃任务并**持久清理旧投影** `suspended_task.json` 与对应投影项（返回 `suspended_cleared=True`, `suspended_tasks=[]`，重启不复活）；新 `/api/jobs/{id}/pause|cancel` 则严格隔离仅作用目标批次。
3. **兼容 4 处旧 `stop_event` 复位与损坏上下文恢复（`test_v1_0_2_bugfixes.py:126–219`, `test_v1_0_final_closures.py:643–661`）**：`DELETE /api/tasks/suspended`、`POST /api/tasks/suspended/clear`、`POST /api/tasks/resume` 与 `POST /api/items/{item_id}/redownload_media`（补下原片）均兼容复位旧 `proc_manager.stop_event`；损坏挂起上下文在 `resume` 时清理并返回 `400 SUSPENDED_CONTEXT_INVALID` 且任务态回 `idle`。
4. **兼容 `test_v1_0_final_closures.py:288–310`**：`_normalize_subtitle_fetch_result()` 允许测试替身直接返回 `list[SubtitleSegment]`。
5. **兼容 `_run_ytdlp_json` 替身 & 同步包装**：保留既有同步返回码（`200/202/400/499`）；净室脚本更新明确双模式。

### 3.6 前台可观测性与 README 补齐

保持批次战报 5 KPI 徽章、明细抽屉、筛选胶囊、专题级一键补抓（含可选 `include_upcoming`）、交付形态标签（含 `legacy_unknown`）与 `README.md`/`README_EN.md` 5 项硬约束补齐（④ 防编造、⑤ `[YYYY-MM]` 年份锚定）。

### 3.7 远期版本（`v1.2.0 / v1.3.0`）零成本扩展卡槽契约

| 卡槽 | 目标版本 | 精确预埋契约 |
| --- | --- | --- |
| **1. `AdapterRegistry` 插件注册表** | `v1.2.0` | 基于当前 `adapters/__init__.py::build_adapter_registry() -> dict[str, PlatformAdapter]` 升级返回兼容 `Mapping` 协议的 `AdapterRegistry` 类（`register`, `get`, `detect`, `list_capabilities`）及 `PlatformCapabilities` 数据类；移除 `web/app.py:1252` 硬编码 `platform not in ("douyin", "youtube")`，DDL/状态机/调度器严禁写死二元平台分支。 |
| **2. 两段式预选勾选卡槽** | `v1.2.0` | `capture_jobs.status` 预留 `pending_selection`，`capture_job_items` 预留 `selected` 列与 **`skipped_unselected`** 终态（计入 `capture_jobs.skipped_unselected_count` 恒等式，确认选集时将 `selected=0` 条目原子转为 `skipped_unselected`，绝不卡死终态或触发问题态）。`v1.1.0` 默认 `auto_consume=True` 直通（零迁移预埋数据/状态底座）；`v1.2.0` 仅补选集确认 API 与前端 UI。 |
| **3. 本地音视频多选与拖放白名单** | `v1.2.0` | `DesktopBridge` 预留 `pick_local_media_files(options=None)` 与原生拖放白名单钩子（扩展名/存在性/拒重解析点/会话只读 token）。 |
| **4. `SQLite FTS5` 编译可用性必检** | `v1.3.0` | `build_portable.ps1` 与 `verify_portable_cleanroom.ps1` 新增包内 Python `-B` 的 `ENABLE_FTS5 == 1` 与 `temp._fts5_probe` 必检。 |

---

## 4. 模块 C：标准 6 阶段路线图、`C01–C26` 混沌矩阵与限域切片

### 4.1 重车道标准 6 阶段路线图

Stage 1（完成）→ Stage 2（**Rev 2.2 · APPROVED_FOR_BUILD 定稿签收**）→ **Stage 3A（当前：Codex 串行后端，全绿方可交接）** → Stage 3B（Antigravity 串行桌面壳/打包/净室）→ Stage 4（四层门禁）→ Stage 5（双盲终审）→ Stage 6（升 `v1.1.0` 发布）。

### 4.2 确定性混沌与故障注入验收矩阵（`C01–C26`，含 `C24-A`/`C24-B` 拆分）

| ID | 复合故障注入场景 | 硬性验收断言 | 归属测试文件 |
| --- | --- | --- | --- |
| `C01` | 18 条混合 YouTube 列表 | 字幕直通零下载；永久跳过不计断路器不染黄灯；挂死强杀标 `failed_retryable` 续跑；恒等式成立 | `test_v110_engine_chaos.py` |
| `C02` | 连续 3 条断网/503/超时（有剩余） | 每条退避 2 次；第 3 条切 `paused_circuit_breaker`；第 4 条 `pending`；恢复归零 | `test_v110_engine_chaos.py` |
| `C03` | 跳过夹杂与末条触发 3 连败边界 | 跳过不清零；成功清零；**第 3 次失败恰好为最后一条时直接收敛 `completed_with_issues`** | `test_v110_engine_chaos.py` |
| `C04` | 会员专享含 `"Sign in"` | 必判 `YT_MEMBERS_ONLY`，绝不误判认证 | `test_v110_engine_chaos.py` |
| `C05` | bot 验证、无 Cookie、真凭证失效与竞态 | **区分三者**：bot 仅改验证态不污染 `cookie_health`；检测期间替换/删除 Cookie 与健康更新并发下 `youtube_auth_lock` 锁外算 sha256 锁内内存 CAS，零误标 `expired` | `test_v110_engine_chaos.py` |
| `C06` | `Win32SuspendedProcess` 异常全覆盖 | 三层树强杀 0 存活；**补齐 `ResumeThread` 成功即关 `hThread` / 失败全 5 句柄关闭、绑定失败 `WAIT_TIMEOUT`/`WAIT_FAILED` 保留追踪句柄、父提前退出孙持锁、绑定失败零残留** | `test_v110_engine_chaos.py` |
| `C07` | 下载返回头后停发字节 | 在 `stall_timeout` 内准确抛 `PROC_STALL_TIMEOUT` | `test_v110_engine_chaos.py` |
| `C08` | 暂停长批 → 插队 → 恢复（含文件缺失/错UID/专题已删） | 释放锁；**恢复领取/跳过前核验专题存在性、五维 UID 与 `.md` frontmatter `work_uid`**：缺失/为空自愈重抓，专题已删或异 UID 冲突显式标 `failed_fatal` 停止；抖音超 15min 刷链 | `test_v110_engine_chaos.py` |
| `C09` | 补抓失败池与 `failed_fatal` 重建 | 默认仅 `failed_retryable`；**`rebuild_remaining` 可从不可变 `failed_fatal` 建子批接续剩余项并支持 `archive`** | `test_v110_engine_chaos.py` |
| `C10` | `SYSTEM_FATAL` | 0 重试，Item & Job 立即 `failed_fatal` | `test_v110_engine_chaos.py` |
| `C11` | `v1.0.2` 带 WAL 旧库升级与未来/旧版门禁 | 唯一备份 `integrity_check=ok`；**Stage 3A 覆盖 Python 层旧实例探活（存活 Python/YB-Distill PID 且 HTTP 未就绪或 `<1.1.0` 报 `LEGACY_INSTANCE_ACTIVE` / `ExitCode=11`）与四分支迁移（空库直建、同秒变更全表摘要重备、未来 `user_version>2` 零字节改动拒开）**；C# 启动器编译实测归入 Stage 3B `C17/C26` | `test_v110_migration_recovery.py` |
| `C12` | 抖音刷链错配、短时过期与混合 CDN | `409` 错配拦截；**`<15min` 遇 403/HTML 即时刷 1 次；多 CDN 混合失败优先过期刷新** | `test_v110_engine_chaos.py` |
| `C13` | 越界窗、端口鉴权、空白屏障、导出、外链 | **覆盖首次导航屏障、重定向、重复触发、重解析点、图片 Cookie 例外、写缺令牌 401/错端口 403、取消导出零生成** | `test_v110_desktop_shell.py` |
| `C14` | 桌面关闭全任务保护与 `DRAIN_BLOCKED` | **分别覆盖仅 `distill_single`、仅 `distill_fusion`、超时未排空进入 `DRAIN_BLOCKED` 不释锁**、Profile 占用冲突与异常重开 | `test_v110_desktop_shell.py` |
| `C15` | 每条 DDL 故障、空库、提交后失败与重入恢复 | 逐条回滚 35 列；空库直建 41 列；**空库提交后失败无备份直接隔离 `state.db.failed_<ts>*`；旧库提交后失败落 `.db_recovery_pending.json` 隔离并重入原子还原** | `test_v110_migration_recovery.py` |
| `C16` | 多条旧挂起重建、归档前崩溃与投影隔离 | 三类任务完整重建队列（含**短链无 `item_id` 迁为 0-Item `paused_auth`、孤立 `redownload_media` 标 `cancelled` + `LEGACY_ORPHAN_WORK_MISSING`**）；归档前崩溃零重复；`v110_db_projection` 不触发重迁 | `test_v110_migration_recovery.py` |
| `C17` | 双启动、桌面/headless 与旧新版本竞争 | `.data_dir.lock` + 旧版探活（含未提供 health / 晚启动）与真实 C# 启动器退出码保证唯一写入者 | `test_v110_desktop_shell.py` |
| `C18` | 同连接更新 `works` 与 5 检查点计数 | 无自锁无半提交，恒等式差额 0 | `test_v110_engine_chaos.py` |
| `C19` | UID 与 `seq_index` 双重冲突、空 URL、重抓失败 | **双重冲突严格回滚不吞错**；五项页恒等式；`force_full_rescan` 失败不降级旧稿 | `test_v110_engine_chaos.py` |
| `C20` | 多产物逐个替换前后崩溃（含移 `.bak` 前后、关键帧/图文） | 先落 `publishing` 账本再移旧文件；仅全产物哈希匹配才完整补提交（先于僵尸收敛）；混合版本与回滚中断重入一律全量回滚旧版 | `test_v110_migration_recovery.py` |
| `C21` | 并发、幂等键、蒸馏并行急停、旧代次迟到 | `client_request_id` 同参返原 Job / 异参返 `409`；对齐 `POST /api/distill/fuse` 与 `POST /api/tasks/resume`；并行急停双停；旧 `execution_gen` 迟到发布/回写被拒；`cancel > pause` | `test_v110_engine_chaos.py` |
| `C22` | YouTube 规范化、短页、损坏行与**分页漂移** | **固化部分旧锚点命中仍漏头部新作品反例：恢复必先探扫第 1 页头部命中已有 `work_uid` 再接续尾部倍增窗口**；三集合独立持久化重建；18+/首映不染黄灯 | `test_v110_engine_chaos.py` |
| `C23` | Whisper 无声/首段前阻塞与排空上限 | **`GetProcessTimes` 进程级 CPU 时间增量覆盖原生工作线程** + 分窗不误杀正常长片；取消/超时丢弃迟到结果；HTTP 关闭后仍阻塞与超 `15s` 排空保持阻塞不释槽不删文件 | `test_v110_engine_chaos.py` |
| `C24-A` | （**Slice 3A**）受控进程树、嵌套 Job、`>4MB` JSON | **保持 `hJob` 打开验证 `ActiveProcesses==0`**、EOF/读泵异常传播、`WAIT_TIMEOUT`/`WAIT_FAILED` 保留句柄并返 `stopped=False, still_alive=True` | `test_v110_engine_chaos.py` |
| `C24-B` | （**Slice 3B**）真实便携 `yt-dlp.exe` 转发器集成 | C# 转发器完整排空 `>4MB` 输出至 EOF、无截断无僵尸进程 | `test_v110_desktop_shell.py` |
| `C25` | 多屏 DPI、极小 RDP 屏、63 字符、Profile 冲突 | `600×400` 无上下界倒挂；Profile 占用 Fail-Loud；托盘不抛异常；STA 无死锁 | `test_v110_desktop_shell.py` |
| `C26` | 真实 `v1.0.2` ZIP → `v1.1.0` 升级与业务回退清单 | 旧版在线拦截；升级后全部引用完好；业务回退保留新增媒体/关键帧清单；双模式 + `FTS5` 全过 | `verify_portable_cleanroom.ps1` |

### 4.3 严格零重叠的 Stage 3 `ScopeFiles` 白名单（26 + 26 = 52 文件）

#### Slice 3A — 后端引擎、原子数据层与混沌测试（`ask_codex_build.ps1`，26 文件）
- `app/corpus_factory/db.py`
- `app/corpus_factory/models.py`
- `app/corpus_factory/paths.py`
- `app/corpus_factory/proc_guard.py`
- `app/corpus_factory/security.py`
- `app/corpus_factory/task_scheduler.py`
- `app/corpus_factory/engine/__init__.py`（新增）
- `app/corpus_factory/engine/error_classifier.py`（新增）
- `app/corpus_factory/engine/job_engine.py`（新增）
- `app/corpus_factory/engine/recovery.py`（新增）
- `app/corpus_factory/adapters/__init__.py`
- `app/corpus_factory/adapters/base.py`
- `app/corpus_factory/adapters/youtube/parser.py`
- `app/corpus_factory/adapters/youtube/adapter.py`
- `app/corpus_factory/adapters/douyin/adapter.py`
- `app/corpus_factory/library/reader.py`
- `app/corpus_factory/distill/mode_a.py`
- `app/corpus_factory/distill/llm_provider.py`（**增补**：支持 `cancel_event` 与关闭在途 `httpx.Client`）
- `app/corpus_factory/media/ffmpeg_tools.py`
- `app/corpus_factory/media/ocr_engine.py`
- `app/corpus_factory/media/router.py`
- `app/corpus_factory/media/visual_sampler.py`（**增补**：输出隔离至 `staged_dir` 接入 `publish_journal`）
- `app/corpus_factory/media/whisper_engine.py`
- `app/corpus_factory/web/app.py`
- `tests/test_v110_engine_chaos.py`（新增）
- `tests/test_v110_migration_recovery.py`（新增）
> 说明：旧 197 项测试文件（含 `test_v1_0_2_bugfixes.py`、`test_v1_0_final_closures.py`）按 §3.5.3 兼容契约**默认零改动**。

#### Slice 3B — 独立桌面壳、前端交互、打包脚本与文档（Antigravity，26 文件）
- `app/corpus_factory/__init__.py`（唯一版本号权威源）
- `app/corpus_factory/desktop.py`（新增）
- `app/corpus_factory/desktop_bridge.py`（新增）
- `app/corpus_factory/desktop_tray.py`（新增）
- `app/corpus_factory/window_state.py`（新增）
- `app/corpus_factory/server.py`
- `app/static/index.html`
- `app/static/app.js`
- `app/static/i18n.js`
- `app/static/styles.css`
- `requirements.txt`
- `pyproject.toml`
- `run_dev.bat`
- `本地热测启动.bat`
- `start_yb_distill.bat`（**增补**：明确保留兼容无头入口语义或支持 `--desktop`）
- `scripts/build_portable.ps1`（含 `yt_dlp_shim.cs` EOF 排空与 `FTS5` 验收）
- `scripts/portable_build_lock.json`
- `scripts/verify_portable_cleanroom.ps1`
- `README.md`、`README_EN.md`、`docs/ARCHITECTURE.md`、`CHANGELOG.md`、`THIRD_PARTY_NOTICES.md`、`PROJECT_STATE.md`
- `tests/test_v110_desktop_shell.py`（新增，含 `C24-B`）
- `tests/test_ui_playwright.py`

### 4.4 便携包依赖、版本单一源与体积核算（闭环 P2-08、P3-03）

- **版本单一权威源与发布前校验**：`app/corpus_factory/__init__.py::__version__` 为唯一来源；`build_portable.ps1` 构建期读取它派生 C# `AssemblyVersion`、ZIP 名、Manifest 与净室默认路径，**拒绝通过参数覆盖与 `__version__` 不一致的版本号**；发布前强制断言 `pyproject.toml` 的 `project.version == __version__`，锁包数量动态读取 `portable_build_lock.json`（49→56 包）。
- **依赖锁定清单（排除已在锁中的 `typing_extensions==4.16.0`）**：

| 净新增包 | 锁定版本 | 标签 | 压缩字节 | 许可 |
| --- | --- | --- | ---: | --- |
| `pywebview` | `6.1` | `py3-none-any` | `511,255` | BSD-3-Clause |
| `pythonnet` | `3.2.1` | `cp311..cp315-none-any` | `222,572` | MIT |
| `cffi` | `2.1.1` | `cp312-cp312-win_amd64` | `185,919` | MIT-0 |
| `bottle` | `0.13.5` | `py2.py3-none-any` | `104,846` | MIT |
| `pycparser` | `3.12` | `py3-none-any` | `62,600` | BSD-3-Clause |
| `clr_loader` | `0.3.1` | `py3-none-any` | `55,730` | MIT |
| `proxy_tools` | `0.1.0` | `sdist` (`tar.gz`) | `2,978` | MIT |
| **净新增合计** | **7 个新包** | — | **`1,145,900` (`1.09 MiB`)** | — |

- **实测增量与预计总包（统一十进制 MB 与二进制 MiB）**：
  - 净新增解压体积：`3,569,198 bytes`（`3.57 MB` / `3.40 MiB`）；
  - 净新增 `ZIP_DEFLATED` 增量：`1,133,794 bytes`（`1.13 MB` / `1.08 MiB`）；
  - 叠加 `v1.0.2` 正式包（`372,616,497 bytes`）：预计 **`373,750,291 bytes`**（**`373.75 MB` / `356.44 MiB`**，远低于 `500 MB` 上限）。
- **待 Stage 3B / Gate 4 补录项**：真实首次启动 WebView2 Profile 磁盘字节量、完整 Authenticode 信任链校验报告与 `C24-B` 真实转发器实测日志。

---

## 5. 风险台账、兼容性与回滚预案

| 风险点 | 等级 | 缓解与回滚方案 |
| --- | --- | --- |
| `proxy_tools==0.1.0` 仅提供 sdist | 低 | 构建期预建 wheel 或直接提取模块，杜绝离线安装报错 |
| 未签名桥接 DLL 被个别杀软误删 | 中 | 静态解压无壳 + `.sha256` 校验 + 缺失 `ExitCode=3` 引导加白 |
| 宿主拒绝嵌套 Job Object | 中 | 绑定失败必杀挂起进程零残留，显式降级 `degraded_psutil_taskkill` 并如实上报 |
| 进程内推理/蒸馏超时未排空 | 高 | `DRAIN_BLOCKED` 守卫严禁提前解锁，仅在用户确认后终止子进程树并 `os._exit(2)` |
| SQLite 旧库升级或提交后磁盘异常 | 高 | 旧版在线拦截 + 唯一在线备份 + 提交前全量校验回滚 + 提交后 `DB_RECOVERY_REQUIRED` 可信备份恢复 |

---

## 附录 A：Stage 2 三组隔离技术探针真机实测记录

> 探针原运行目录 `%TEMP%\yb_v110_stage2_poc_2cfe765fa9`（本机 Python `3.12.16` 64-bit, `MSC v.1944`, SQLite `3.54.1`，全程 `-B`）已按 Stage 2 边界纪律采集完毕并彻底清理（0 残余目录/进程）。以下数据中，7 包字节数、11 个原生二进制大小/SHA-256、`pywebview` 签名、`sizeof=144` 及纯内存 SQLite/FTS5 均已由 Codex 第 2 轮独立复核一致；实时窗口烟测、磁盘 WAL 大小与进程耗时为 Stage 2 探针执行快照记录，完整可重放自动化证据将在 Stage 3A/3B 与 Gate 4 正式测试套件中固化。

### A.1 探针 1：`pywebview==6.1` 依赖、签名、参数签名与裁剪便携 Python `-B` 实测

- **注册表 WebView2**：`HKLM\SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}` → `pv = 159.0.4402.78`。
- **CLR 与 .NET**：`clr_loader` 加载 `NetFx`（`4.0.30319.42000`）；`NotifyIcon.Text` 63 字符 OK、64 字符抛 `ArgumentOutOfRangeException`。
- **真实参数签名**：`create_window` 不含 `gui`/`private_mode`/`storage_path`；`start` 默认 `private_mode=True` 且要求 Python 主线程调用。
- **真实 WebView2 烟测（`python.exe -B` 与 `pythonw.exe -B` 均 `EXIT=0`, `ok=true`）**：等 `loaded` 后校验 `CoreWebView2` 与 `UserDataFolder` 一致且退出保留（195/193 项；字节数待 Stage 3B 补录）；Python 主线程 / `func` 线程 / `.NET STA` 线程（`TID=3`, `InvokeRequired=True`）三者分离；模拟便携目录 `.pyc/.pyo = 0`。
- **11 个原生二进制实测（SHA-256 与 PE 证书状态）**：

| 相对路径（`site-packages/`） | 大小 (bytes) | Authenticode / PE 证书 | SHA-256 |
| --- | ---: | --- | --- |
| `_cffi_backend.cp312-win_amd64.pyd` | `181,248` | `NotSigned` | `9af5e4f68a41f26b726f2e9424f9d58a4f5666189f6a48be95f406b257102aec` |
| `clr_loader/ffi/dlls/amd64/ClrLoader.dll` | `10,752` | `NotSigned` | `07f62bcb1b70320f221ffb2cfc5ce6133815195f3e7cdb8d833222506188c2ac` |
| `clr_loader/ffi/dlls/x86/ClrLoader.dll` | `10,752` | `NotSigned` | `3128381d133f4ff746add70100cfef713ce2d78f2b12c02ec24ec453c5dfab0d` |
| `pythonnet/runtime/Python.Runtime.dll` | `451,584` | `NotSigned` | `2ebd4492e28442ef1f1af587afe5b3a090c2ebfa220758ded4f1450f2a27f13a` |
| `webview/lib/Microsoft.Web.WebView2.Core.dll` | `603,712` | `Valid` (Microsoft) | `cb8c852fcc4ef55d630b64d171dc11538bb25258041ed22cf31735982a2e09e3` |
| `webview/lib/Microsoft.Web.WebView2.WinForms.dll` | `38,976` | `Valid` (Microsoft) | `e62056bee28ab094071144b47371009a6fbc162f9aea184719f2e86ed515f7f8` |
| `webview/lib/WebBrowserInterop.x64.dll` | `7,168` | `NotSigned` | `f6a646470f0e1058224a52e8e2e217501dca46939b30bfc9a5dd4dcdd43f088d` |
| `webview/lib/WebBrowserInterop.x86.dll` | `7,168` | `NotSigned` | `4e527297fbea7c5a0419f3a6af307c2681787beb0bf0ef3fea849a7fd85a08dc` |
| `webview/lib/runtimes/win-arm64/native/WebView2Loader.dll` | `139,840` | `Valid` (Microsoft) | `277e84cd9474ef6302ff3bc91706ccac9bc709cd226de4dbd7dad28571b2bc05` |
| `webview/lib/runtimes/win-x64/native/WebView2Loader.dll` | `165,960` | `Valid` (Microsoft) | `271b57e3ec03c436a15d80cafeb9fd1618a43793233d8b05c9446f8de0a51be4` |
| `webview/lib/runtimes/win-x86/native/WebView2Loader.dll` | `116,312` | `Valid` (Microsoft) | `7f362fd98cc243ad620f2d0a4a6c223df80f960c4e19a2d9972f4af7938565cf` |

### A.2 探针 2：纯 `ctypes` `CreateProcessW` 挂起绑 Job Object 三层进程树实测

- `sizeof(JOBOBJECT_EXTENDED_LIMIT_INFORMATION) = 144`；宿主 `host_already_in_job = true`。
- **2A（三层树强杀）**：`[20956, 23192, 32340]`，杀前 `WinError 32`，杀后 0 存活、第 1 次 `unlink` 成功（`1.4 ms`）。
- **2B（显式嵌套 Job）**：`worker_was_in_outer_job = true`，`[36400, 32344, 34180]`，杀后 0 存活、第 1 次 `unlink` 成功（`2.21 ms`）。
- **2C（绑定失败清理）**：`pid = 5364`（`GetLastError = 6`），立即 `TerminateProcess` + `WaitForSingleObject` 后 `alive_after_cleanup = false`。
- 注：`ResumeThread` 失败、父提前退出孙持锁及大输出排空已正式纳入 Stage 3A `C06`/`C24-A` 自动化测试。

### A.3 探针 3：SQLite 单连接逐条 `execute()` 事务回滚与 `FTS5` 实测

- WAL 未 checkpoint 快照（`state.db-wal = 57,712 bytes`）→ Online Backup（`24,576 bytes`, `integrity_check = "ok"`）。
- `isolation_level=None` + `BEGIN IMMEDIATE` + 逐条 `execute()` 9 步均 `in_transaction=True`，故障 `ROLLBACK` 后 35 列 / 1 表 / `user_version=0` / `integrity="ok"`；完整提交后 41 列 / `user_version=2` / `foreign_key_check=[]`。
- `ENABLE_FTS5 = 1`，`temp._fts5_probe` 中英文 `MATCH` 各命中 `1` 条。
