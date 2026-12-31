# PROJECT_STATE · YB-Distill (`v1.1.1` 正式发布基线)

- **项目名称**：`YB-Distill`（元宝视频知识蒸馏工坊）
- **出品方**：`D² Lab` (`328608614+D2-Lab7@users.noreply.github.com`)
- **当前正式发布基线**：`v1.1.1`（公开仓库 `D2-Lab7/YB-Distill`，`visibility: PUBLIC`，`main` 分支，`Latest` Release）
- **正式便携包（`v1.1.1`）**：`dist/YB-Distill-v1.1.1-win64-portable.zip`
  - **体积**：`356.70 MB`（`374,029,522 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`4a57f5c8b355305feb4567a457f707485118ce9a50bf02b43400d1e7c1b00173`
  - **增强内存扫描**：`5,543` 个条目，零 `.pyc/.pyo/__pycache__`、零 `user_data/` 残留、零宿主机绝对路径/用户名、零密钥残留（`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`, `third_party_build_refs=53`）
- **正式标准安装包（`v1.1.1`；Inno Setup 6.7.4）**：`dist/YB-Distill-v1.1.1-win64-setup.exe`
  - **体积**：`312.50 MB`（`327,676,106 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`c9d1d0e8eccb1c08f4cc605b95c19f1d314018da34483af76eb679ed1ce0f6f8`
  - **编译链**：官方签名版 `Inno Setup 6.7.4`（免提权便携提取至 `.tools/InnoSetup6/ISCC.exe`，`PrivilegesRequired=lowest`，`AppId={{8D27B110-D207-4B7A-9E11-D2LAB7YBDIST}`）
- **本地启动入口**：仓库根目录 `本地热测启动.bat` / `run_dev.bat`（默认独立桌面窗口；支持 `--restart` 三要素核验平滑重启与 `--headless-server`）
- **许可证**：`MIT License` + `Anti-Anthropic / No-Claude-Training Exclusion Clause`（见根目录 `LICENSE`、`ai.txt` 与 `THIRD_PARTY_NOTICES.md`）
- **核心文档**：`./README.md`、`./README_EN.md`、`./CHANGELOG.md`、`./THIRD_PARTY_NOTICES.md`、`./docs/ARCHITECTURE.md`、`./docs/UI_DESIGN_SYSTEM.md`（唯一令牌源 `./app/static/tokens.css`）、`./docs/RFC_V110_DESKTOP_AND_ENGINE.md`
- **构建锁清单**：`./scripts/portable_build_lock.json`（`schema_version: 2`，Python `3.12.16`，`56` 个锁定依赖包，3 桌面桥接 DLL 与 FFmpeg/FFprobe 哈希锁定）

---

## 1. 三层物理隔离目录基线

| 目录 | 职责 | Git 跟踪 |
| --- | --- | --- |
| `./app/` | 后端源码（`corpus_factory/`）、离线双语前端（`./app/static/`，含 `i18n.js`）、图标与视觉资产、`./app/bin/` 优先二进制槽 | 是（不含二进制 exe/dll） |
| `./user_data/` | `config.yaml`、`state.db`、`backups/`、`.local_profile/`（`douyin` / `webview2` / 可选 YouTube `cookies.txt`）、`media_archive/`、`cache/`、`tmp/` | 否（`.gitignore` 硬锁） |
| `./Corpus_Library/` | 默认 `./user_data/Corpus_Library/`（可指向外部云盘），存放轻量 Markdown、关键帧/阅读图、`_fusion_state.yaml` 与 `_stale_state.yaml` | 否 |

---

## 2. `v1.1.1` 核心交付摘要（正式发布态）

1. **YouTube 原生隔离浏览器弹窗登录（`app/corpus_factory/adapters/youtube/browser_auth.py`）**：纯标准库直连回环 `127.0.0.1` CDP（零 Playwright、零 `--enable-automation`、零 `Runtime.enable` / `Page.enable`、强制绕过系统代理并校验回环端口，零新增 pip 依赖，`portable_build_lock.json` 保持 56 包）。自动继承 `youtube_proxy`，隔离 Profile 位于 `user_data/.local_profile/youtube_browser`；同步提取 Cookie 后按 `MozillaCookieJar` / `YoutubeDLCookieJar` 双兼容规范（会话 Cookie 过期列空串 `""`）原子落盘并立即发送 `Browser.close` 自动收起窗口防后台轮换；接入桌面两阶段关窗、`server.py` 停机与一键清除凭证。
2. **安全脱敏、只读查询与并发一致加固**：`security.py` 增补回环 WebSocket / 调试端口与 YouTube 会话 Cookie 脱敏；`StateDB.readonly_connection()` 采用 `?mode=ro` + `PRAGMA query_only=ON`；`save_verified_cookies()` 强化备份失败阻断、`_cas()` 校验与回滚 Fail-Loud；`clear_auth()` / `_wipe_profile_dir()` 与 `sync()` 通过操作锁与 `_session_gen` 串行隔离，避免并发误报与目录残留。
3. **中文频道 URL 解码与 `TARGET_KIND_MISMATCH` 智能切页**：双平台解析器安全解码百分号编码路径并保持规范 URL 幂等（保留可读中文 `creator_slug`）；单条/主页接口严格校验 `job_kind` / `target_kind` 并返回结构化 `TARGET_KIND_MISMATCH`，前端提供一键切页带入并消除假进度条。
4. **前端 4 处体验闭环**：重构 `#youtubeModal`（推荐弹窗登录默认展开、`cookies.txt` 折叠至 `<details>`，待验证挂起任务自动升级「同步并继续采集」）；批次战报与黄条新增平台直达按钮，弹窗冻结目标批次 `execution_gen` 并原子校验 `expected_status`；修复继续按钮 `PointerEvent` 误传；未完成条目交付形态统一显示 `—` 并隐藏无效操作按钮；同步补齐双平台免登直采预期提示。
5. **安装器与双形态正式发布闭环**：`scripts/installer.iss` 新增 `user_data/.local_profile/youtube_browser` 运行态锁与句柄残余检测，`/KEEPUSERDATA=1` / `/WIPEUSERDATA=1` 卸载与 `FILE_ATTRIBUTE_REPARSE_POINT` 目录联接防越界保护全面兼容新目录；同步刷齐双语 README、`ARCHITECTURE.md`、`CHANGELOG.md`（`2026-12-31`）与随包 `首次使用必读（1分钟上手）.txt`，完成双包构建、Gate 4/5 净室与 GitHub `v1.1.1` Latest Release 发布。

### `v1.1.0` 已发布基线摘要

1. **独立 Windows 桌面应用（`pywebview==6.1` + WebView2）**：`desktop.py`、`desktop_bridge.py`、`desktop_tray.py`、`window_state.py`。空白占位页初始化屏障 + 单次 `<boot_ticket>` + 内存级 `X-YB-Session-Token`；两阶段关窗状态机覆盖 6 类在途作业与 `DRAIN_BLOCKED` 守卫；WinForms STA 托盘（`<= 63` 字符）与原生选目录 / 「另存为」导出；`--headless-server` 预检前分流兼容自动化与调试。
2. **黄金 `1400×920` DPI 居中窗口与零废滚动条桌面壳**：`window_state.py` 升级 `SCHEMA_VERSION = 3` 自动淘汰旧版偏小窗口并做 `pywebview==6.1` DIP 预补偿；固定顶栏/页签栏 + 独立 `.workspace-scroll` 滚动区与 6px 极简桌面滚动条，`tokens.css` 严格 `0 diff`。
3. **工业级两层批量采集与容错调度引擎**：`Job / Item` 13 态 45 边状态机、四级错误分类（会员专享/年龄受限/未开播首映/已下架单条跳过不拖死整批）、断路器保护、Win32 挂起态 Job Object 进程树级硬超时强杀、4 步崩溃自愈与多卷原子 `publish_journal` 发布日志。
4. **批次战报与失败池一键补抓**：5 项 KPI 批次战报卡、逐条跳过/失败人话原因明细、状态筛选胶囊、单条重试、专题级「一键补抓失败项」（含可选复查首映）、暂停插队单条精拆与四类交付形态标签。
5. **原子数据层与 `v1.0.x -> v1.1.0` 无损迁移**：`state.db` 升至 `PRAGMA user_version = 2`（`works` 41 列、`capture_jobs`、`capture_job_items`、`publish_journal`、`schema_migrations`），启动前自动拦截旧版存活（`ExitCode=11`）并落盘 `backups/state_pre_v110_*.db`。
6. **门面资源、随包说明与依赖声明对齐**：重拍 4 张 `1400×900` 新版界面实拍图（SHA-256 互不相同），同步 `首次使用必读（1分钟上手）.txt`、双语 README、`ARCHITECTURE.md`、`CHANGELOG.md`（`2026-12-31`）及 `THIRD_PARTY_NOTICES.md` 全部 56 个锁定包清单。

---

## 3. `v1.1.1` 正式发布验证与审计汇总

| 门禁项 | 实测结果 |
| --- | --- |
| `v1.1.1` 静态门禁（`tokens.css` `0 diff`、`node --check`、UTF-8 BOM、版本 `1.1.1`、56 锁定包零新增） | `PASS` |
| `v1.1.1` 宿主机全量 `pytest -q`（含 `test_v111_youtube_browser_and_ux.py`、`test_installer_contract.py` 与 Playwright UI 门禁） | **`425 passed` (`192.89s`, `PYTEST_RC=0`, `PYC_COUNT=0`)** |
| `v1.1.1` Codex 独立只读审计（Standard 1x，`medium`，2+1 三轮上限） | R1 FAIL (0/3/6/3) → R2 FAIL (0/2/4/2) → R3 收口 **`0 P0 / 0 P1 / 1 P2 / 0 P3`**（R3 唯一 P2 `_wipe_profile_dir` 复查根目录已补修复 + 回归测试） |
| `v1.1.1` 便携包构建与增强内存扫描（`build_portable.ps1`） | `374,029,522 bytes`（`356.70 MB`），`5,543` 条目，`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS` |
| `v1.1.1` 标准安装包构建（`build_installer.ps1`） | `327,676,106 bytes`（`312.50 MB`），Inno Setup 6.7.4，`BUILD_INSTALLER_OK`（PE 头与 `< 500 MB` 通过） |
| Gate 4 桌面模式净室 + C26 真 `v1.0.2 -> v1.1.1` 升级 | **`ALL_PASS`**（报告 `20261231T161813Z`，`window_ready=true`，401 令牌防护，单实例唤醒，`ExitCode=11` 旧版拦截，`uv=2`、`integrity_check=ok`、备份 `quick_check=ok`、10 项业务文件哈希 100% 一致） |
| Gate 4 无头模式净室 + C26 真 `v1.0.2 -> v1.1.1` 升级 | **`ALL_PASS`**（报告 `20261231T161908Z`，`/api/health` 200，CPU 降级，单实例唤醒，`ExitCode=11` 旧版拦截，`uv=2`、`integrity_check=ok`、备份 `quick_check=ok`、10 项业务文件哈希 100% 一致） |
| Gate 5 标准安装包六步全生命周期与真 `v1.1.0 -> v1.1.1` 跨版升级净室 | **`ALL_PASS`**（报告 `2026-12-31T16:24:06Z`：Step 1–5 静默安装/冷启动防覆盖 `ExitCode=7`/覆盖保数据/`/KEEPUSERDATA=1`/重装+目录联接防误删+`/WIPEUSERDATA=1` 全通过；Step 6 真 `v1.1.0 -> v1.1.1` 升级与 `youtube_browser` 重解析点防误删全通过，宿主机零残留） |
| 临时沙盒、注册表与测试进程清理 | 零残留目录、零残留注册表项、零残留测试进程 |
| 原自用对照仓只读隔离 | 未触碰（`PROJECT_STATE.md LastWriteTime: 2026/12/28 19:14:41`） |

---

## 4. 长期踩坑红线（`<= 50` 行）

1. **单一版本权威源**：仅修改 `app/corpus_factory/__init__.py::__version__` 时必须同步 `pyproject.toml`、`app/static/index.html`（4 处 `?v=`）、`scripts/portable_build_lock.json` 与 `THIRD_PARTY_NOTICES.md`，禁止在构建参数覆盖版本号。
2. **零字节码与仓库隐私红线**：全程开启 `PYTHONDONTWRITEBYTECODE=1`（`python -B`），禁止 `.pyc/.pyo/__pycache__` 入仓或入包；公开仓文档（含 `PROJECT_STATE.md`）严禁写入如 Windows 盘符绝对路径、本机用户名、密钥或私有项目代号，`test_repo_generic_privacy_and_drive_path_scan` 会硬拦截。
3. **设计令牌与零 Emoji 红线**：`app/static/tokens.css` 为唯一色号/圆角令牌源，其余前端与 `web/` 文件严禁硬编码色值或 `border-radius`；全仓代码、静态资源、文档与 Release Notes 严禁 Unicode Emoji；`i18n.js` 中英词典保持 100% 对称。
4. **WebView2 屏障与 DPI 换算红线**：桌面端必须先加载空白占位 HTML，待 `CoreWebView2` 就绪后在 STA 线程解除默认 `NewWindowRequested` 并挂载 `DesktopNavigationGuard`，再签发单次 `<boot_ticket>` 导航；`window_state.py` 需保留 `pywebview==6.1` `BrowserForm.__init__` DIP 预补偿，禁止回退为硬编码物理像素。
5. **两阶段关窗与 `DRAIN_BLOCKED` 守卫**：关闭窗口必须经 `ActiveWorkRegistry.try_begin_shutdown_if_idle()` 原子覆盖全部 6 类在途作业；未排空前严禁释放数据目录锁或删除 `server_instance.json`；关机前使用独立 autocommit 连接执行 `PRAGMA wal_checkpoint(TRUNCATE)`。
6. **Fail-Loud 迁移与进程树强杀**：数据库迁移先只读检测 `user_version > 2` 零字节拒开再设 WAL；`StateDB.update_job_in_tx` 进入终态会自动重算 `capture_job_items` 汇总计数（构造战报数据时须写入真实明细行）；外部子进程必须经 Win32 挂起态 Job Object 进程树级管理并在句柄未关前核验归零。
7. **公开仓库与依赖锁红线**：严禁对公开 `main` 执行 `--force` 推送；严禁将 `dist/`、`user_data/`、`.venv/` 纳入 Git；构建前必须校验 `portable_build_lock.json` 56 包、3 桌面桥接 DLL、FFmpeg/FFprobe SHA-256 及 `SQLite FTS5` 可用性；C26 必须用真实旧版 ZIP 验收，禁止静默退回合成库误报 `ALL_PASS`。
8. **对照仓严格隔离与防误杀**：原自用参考仓严格只读，严禁在其目录内运行命令或写入文件；重启/清理进程前必须核验 `ExecutablePath` 归属，严禁误杀本机其他独立便携版进程。
9. **PowerShell 5.1 传参坑**：向 Python 传复杂多行脚本或含引号代码一律走 stdin 管道或单引号参数，禁止在双引号内嵌套裸双引号导致拆参报错；`scripts/verify_portable_cleanroom.ps1` 的 FTS5 探测保持调用 `corpus_factory.db.verify_fts5_available()`。
