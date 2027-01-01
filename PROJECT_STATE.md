# PROJECT_STATE · YB-Distill (`v1.1.2` 正式发布基线)

- **项目名称**：`YB-Distill`（元宝视频知识蒸馏工坊）
- **出品方**：`D² Lab` (`328608614+D2-Lab7@users.noreply.github.com`)
- **当前正式发布基线**：`v1.1.2`（公开仓库 `D2-Lab7/YB-Distill`，`visibility: PUBLIC`，`main` 分支，`Latest` Release）
- **正式便携包（`v1.1.2`）**：`dist/YB-Distill-v1.1.2-win64-portable.zip`
  - **体积**：`356.71 MB`（`374,037,245 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`c8579168017177dfff4148ca71e6065aff3b065efb74eb95b887336f3b5e093e`
  - **增强内存扫描**：零 `.pyc/.pyo/__pycache__`、零 `user_data/` 残留、零宿主机绝对路径/用户名、零密钥残留（`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`, `third_party_build_refs=53`）
- **正式标准安装包（`v1.1.2`；Inno Setup 6.7.4）**：`dist/YB-Distill-v1.1.2-win64-setup.exe`
  - **体积**：`312.50 MB`（`327,683,473 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`6423c925f3397c670c2596c88aeaefaebacd9f35c958c397c5b60498e3b526c9`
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
| `./user_data/` | `config.yaml`、`state.db`、`backups/`、`.local_profile/`（`douyin` / `webview2` / `youtube_browser` / 可选 YouTube `cookies.txt`）、`media_archive/`、`cache/`、`tmp/` | 否（`.gitignore` 硬锁） |
| `./Corpus_Library/` | 默认 `./user_data/Corpus_Library/`（可指向外部云盘），存放轻量 Markdown、关键帧/阅读图、`_fusion_state.yaml` 与 `_stale_state.yaml` | 否 |

---

## 2. `v1.1.2` 核心交付摘要（正式发布态）

1. **`cookies.txt` 五级精准诊断与坏文件防覆盖（`browser_auth.py` / `desktop_bridge.py` / `web/app.py`）**：HTTP 上传（改用浏览器原生 `FormData` 保留原始字节，防 `file.text()` 静默替换非法 UTF-8）与桌面原生文件框统一收敛至 `validate_youtube_cookies_bytes()` / `import_verified_youtube_cookies_bytes()`，依次按 `COOKIES_EMPTY_FILE`、`COOKIES_TOO_LARGE`、`COOKIES_JSON_FORMAT`、`COOKIES_INVALID_NETSCAPE`（严格 `MozillaCookieJar` + `YoutubeDLCookieJar` 解析、兼容 `expires=0` 与 `#HttpOnly_`、拒绝域名/名称首尾空白）、`COOKIES_NO_YOUTUBE_DOMAIN`、`COOKIES_MISSING_LOGIN_SESSION`（复用 7 项共享登录态 Cookie 集合，严格 `expires > now` 且限定 `youtube.com` 域）分级 Fail-Loud 返回结构化 `error_code`/`code` 与中英双语人话指引，校验失败绝不覆盖既有有效 `cookies.txt`。校验通过后剔除无关第三方域记录最小化保存，并经 `save_verified_cookies()` 原子刷新 `cookie_health="valid"` / `verification_required=False`。异常链全部 `from None` 阻断明文泄露，`security.py` 补齐独立 `SID` 与 7 列 Netscape 行脱敏；HTTP 统一捕获 `(OSError, RuntimeError)` 返回双语 `COOKIES_IMPORT_FAILED`。
2. **YouTube 双通道登录引导闭环（取消 `<details>` 折叠隐藏）**：重构 `#youtubeModal` 并列展示方式一（弹窗直接登录）与方式二（从日常已登录浏览器导出），适配 `1400×920` 与 `1366×768` 等小屏及 `6px` 细滚动保护，主界面零横向溢出。方式一打开弹窗或同步失败时自动显示 Passkey / `g.co/sc` 动态防卡死分流条与「关闭登录窗」按钮；方式二提供 `Get cookies.txt LOCALLY` 官方 Chrome 应用店直达（`open_external_url` 显式区分 `suppressed_by_env` 与打开失败）与带回退降级的「复制插件网址」按钮，以及「导出后顺手关掉 YouTube 标签页（勿点退出账号）」保鲜技巧。
3. **跨入口冻结上下文与操作互斥加固**：`/api/auth/youtube/status` 新增 `paused_youtube_execution_gen`；挂起横幅、批次战报与全局状态入口均冻结权威 `job_id` + `execution_gen`（缺失代次禁止自动续跑，防串单与跨代次误续跑）；导入、同步、清除与开关窗全程通过 `state._ytAuthBusy` + `state._ytModalOpenGen` 互斥隔离，杜绝旧回调关新窗；存在 YouTube `paused_auth` 挂起批次时方式二主按钮自动升级为「导入 cookies.txt 并继续采集」，成功后自动关窗续跑。
4. **全仓零 Emoji 门禁与随包/门面文档对齐**：清除 `.github/ISSUE_TEMPLATE/bug_report.yml` 残留图形字符并将 `test_ui_zero_unicode_emojis()` 扩展至全仓文本文件；`scripts/verify_installer_cleanroom.ps1` 增加严格低版本筛选、缺失旧版拒判 `ALL_PASS` 与零破坏 `-IsolatedSandboxSuffix` 隔离沙盒 `AppId` 孪生验收模式；同步刷新离线使用手册 `#manualDrawer` Q4、随包 `首次使用必读（1分钟上手）.txt`、双语 README、`docs/ARCHITECTURE.md` 与 `CHANGELOG.md`（`2027-01-01`）。

### `v1.1.1` / `v1.1.0` 已发布基线摘要

- **`v1.1.1`**：YouTube 原生隔离浏览器弹窗登录（纯标准库回环 `127.0.0.1` CDP、零 Playwright）、`StateDB.readonly_connection()` 只读查询、中文频道 URL 解码与 `TARGET_KIND_MISMATCH` 智能切页、交付形态与未完成条目展示清理、安装器兼容 `youtube_browser` 目录与重解析点防越界。
- **`v1.1.0`**：独立 Windows 桌面应用（`pywebview==6.1` + WebView2）、`1400×920` DPI 居中窗口与零废滚动条桌面壳、空白占位页初始化屏障与单次 `<boot_ticket>`、两阶段关窗与 `DRAIN_BLOCKED` 守卫、异步两层批量采集与容错引擎（`user_version = 2`）、Inno Setup 6 标准向导安装包与双包正式发布。

---

## 3. `v1.1.2` 正式发布验证与审计汇总

| 门禁项 | 实测结果 |
| --- | --- |
| `v1.1.2` 静态门禁（`tokens.css` `0 diff`、`node --check`、版本 `1.1.2`、56 锁定包零新增、全仓零 Emoji、隐私扫描） | `PASS` |
| `v1.1.2` 宿主机全量 `pytest -q`（含 `test_v112_youtube_dual_auth_ux.py`、Playwright 双通道端到端与 `FormData` 坏 UTF-8 字节拦截） | **`453 passed` (`196.14s`, `PYTEST_RC=0`, `PYC_COUNT=0`)** |
| `v1.1.2` Codex 独立只读审计（Standard 1x，`high`） | 检出 **3 P1 / 6 P2 / 2 P3** -> 全部当轮修净并补齐确定性回归测试，全量 `pytest` 453 项全绿（`codex_v112_rc_audit.md`） |
| `v1.1.2` 便携包构建与增强内存扫描（`build_portable.ps1`） | `374,037,245 bytes`（`356.71 MB`），`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`, `third_party_build_refs=53` |
| `v1.1.2` 标准安装包构建（`build_installer.ps1`） | `327,683,473 bytes`（`312.50 MB`），Inno Setup 6.7.4，`BUILD_INSTALLER_OK`（56 包、3 桥接 DLL、FFmpeg/FFprobe、FTS5） |
| Gate 4 桌面模式净室 + C26 真 `v1.0.2 -> v1.1.2` 升级 | **`ALL_PASS`**（报告 `20270101T101923Z`，`window_ready=true`，401 防护，单实例唤醒，`ExitCode=11` 旧版拦截，`uv=2`、`integrity_check=ok`、备份 `quick_check=ok`） |
| Gate 4 无头模式净室 + C26 真 `v1.0.2 -> v1.1.2` 升级 | **`ALL_PASS`**（报告 `20270101T102019Z`，`/api/health` 200，CPU 降级，单实例唤醒，`ExitCode=11` 旧版拦截，`uv=2`、`integrity_check=ok`、备份 `quick_check=ok`） |
| Gate 5 标准安装包六步全生命周期与真 `v1.1.1 -> v1.1.2` 跨版升级净室 | **`ALL_PASS`**（隔离沙盒 `AppId` 孪生模式 `GATE5TEST112`，报告 `2027-01-01T10:27:59Z`：Step 1–6 全通过，正式包 PE/SHA-256/`ProductVersion` `1.1.2`/`1.1.1` 已独立实核；宿主机真实生产安装 `v1.1.1` 原封未动，沙盒注册表零残留） |
| 临时沙盒、注册表与测试进程清理 | 零残留沙盒键、零残留目录、零残留测试进程、零 `.pyc` |
| 原自用对照仓只读隔离 | 未触碰（仅只读读取时间戳） |

---

## 4. 长期踩坑红线（`<= 50` 行）

1. **单一版本权威源**：仅修改 `app/corpus_factory/__init__.py::__version__` 时必须同步 `pyproject.toml`、`app/static/index.html`（4 处 `?v=`）、`scripts/portable_build_lock.json`、`scripts/installer.iss` 与 `THIRD_PARTY_NOTICES.md`，禁止在构建参数覆盖版本号。
2. **零字节码与仓库隐私红线**：全程开启 `PYTHONDONTWRITEBYTECODE=1`（`python -B`），禁止 `.pyc/.pyo/__pycache__` 入仓或入包；非 `tests/` 路径严禁新建文件名含 `cookies` 的文件；公开仓文档（含 `PROJECT_STATE.md`）严禁写入 Windows 盘符绝对路径、本机用户名、密钥或私有项目代号，`test_repo_generic_privacy_and_drive_path_scan` 会硬拦截。
3. **设计令牌与全仓零 Emoji 红线**：`app/static/tokens.css` 为唯一色号/圆角令牌源，其余前端与 `web/` 文件严禁硬编码色值或裸 `border-radius`；`test_ui_zero_unicode_emojis()` 已覆盖全仓文本文件，严禁任何 Unicode Emoji；`i18n.js` 中英词典保持 100% 对称。
4. **WebView2 屏障与 DPI 换算红线**：桌面端必须先加载空白占位 HTML，待 `CoreWebView2` 就绪后在 STA 线程解除默认 `NewWindowRequested` 并挂载 `DesktopNavigationGuard`，再签发单次 `<boot_ticket>` 导航；`window_state.py` 需保留 `pywebview==6.1` `BrowserForm.__init__` DIP 预补偿，禁止回退为硬编码物理像素。
5. **两阶段关窗与 `DRAIN_BLOCKED` 守卫**：关闭窗口必须经 `ActiveWorkRegistry.try_begin_shutdown_if_idle()` 原子覆盖全部 6 类在途作业；未排空前严禁释放数据目录锁或删除 `server_instance.json`；关机前使用独立 autocommit 连接执行 `PRAGMA wal_checkpoint(TRUNCATE)`。
6. **Fail-Loud 迁移与进程树强杀**：数据库迁移先只读检测 `user_version > 2` 零字节拒开再设 WAL；`StateDB.update_job_in_tx` 进入终态会自动重算 `capture_job_items` 汇总计数；外部子进程必须经 Win32 挂起态 Job Object 进程树级管理并在句柄未关前核验归零。
7. **公开仓库与依赖锁红线**：严禁对公开 `main` 执行 `--force` 推送；严禁将 `dist/`、`user_data/`、`.venv/` 纳入 Git；构建前必须校验 `portable_build_lock.json` 56 包、3 桌面桥接 DLL、FFmpeg/FFprobe SHA-256 及 `SQLite FTS5` 可用性；C26 必须用真实旧版 ZIP 验收，Gate 5 缺失旧版安装包禁止返回 `ALL_PASS`。
8. **宿主机生产安装保护与对照仓隔离**：宿主机已安装正式 `YB-Distill` 时，Gate 5 必须使用 `-IsolatedSandboxSuffix` 零破坏模式，严禁覆盖或删除生产注册表键；原自用参考仓严格只读，严禁在其目录内运行命令或写入文件。
9. **PowerShell 5.1 与 Windows `MAX_PATH` 坑**：向 Python 传复杂多行脚本一律走 stdin 管道（`@' ... '@ | python -B -`）；在仓库内跑 `pytest` 时务必附加短 `--basetemp=dist\_build_tmp\pt`，避免默认长路径触发 Windows 260 字符 `MAX_PATH` 限制。
