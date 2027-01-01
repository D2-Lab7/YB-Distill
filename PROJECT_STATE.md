# PROJECT_STATE · YB-Distill (`v1.1.3` 正式发布基线)

- **项目名称**：`YB-Distill`（元宝视频知识蒸馏工坊）
- **出品方**：`D² Lab` (`328608614+D2-Lab7@users.noreply.github.com`)
- **当前正式发布基线**：`v1.1.3`（公开仓库 `D2-Lab7/YB-Distill`，`visibility: PUBLIC`，`main` 分支，`Latest` Release）
- **正式便携包（`v1.1.3`）**：`dist/YB-Distill-v1.1.3-win64-portable.zip`
  - **体积**：`397.88 MB`（`417,206,930 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`ff9f853c9d50f2f18876ef8c5fa40ade900751c49672e0ddb20c8600825732d7`
  - **增强内存扫描**：零 `.pyc/.pyo/__pycache__`、零 `user_data/` 残留、零宿主机绝对路径/用户名、零密钥残留（`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`, `third_party_build_refs=54`）
- **正式标准安装包（`v1.1.3`；Inno Setup 6.7.4）**：`dist/YB-Distill-v1.1.3-win64-setup.exe`
  - **体积**：`347.88 MB`（`364,780,350 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`c9d0ff2caf667af3d603dec399e9b690eaff6c2bf74e575f1f2207c56cde18de`
  - **编译链**：官方签名版 `Inno Setup 6.7.4`（免提权便携提取至 `.tools/InnoSetup6/ISCC.exe`，`PrivilegesRequired=lowest`，`AppId={{8D27B110-D207-4B7A-9E11-D2LAB7YBDIST}`）
- **本地启动入口**：仓库根目录 `本地热测启动.bat` / `run_dev.bat`（默认独立桌面窗口；支持 `--restart` 三要素核验平滑重启与 `--headless-server`）
- **许可证**：`MIT License` + `Anti-Anthropic / No-Claude-Training Exclusion Clause`（见根目录 `LICENSE`、`ai.txt` 与 `THIRD_PARTY_NOTICES.md`；随包附带 `app/licenses/DENO_LICENSE.txt`）
- **核心文档**：`./README.md`、`./README_EN.md`、`./CHANGELOG.md`、`./THIRD_PARTY_NOTICES.md`、`./docs/ARCHITECTURE.md`、`./docs/UI_DESIGN_SYSTEM.md`（唯一令牌源 `./app/static/tokens.css`）、`./docs/RFC_V110_DESKTOP_AND_ENGINE.md`
- **构建锁清单**：`./scripts/portable_build_lock.json`（`schema_version: 2`，Python `3.12.16`，`57` 个锁定依赖包，含 `yt-dlp-ejs==0.9.0`、3 桌面桥接 DLL、FFmpeg/FFprobe、`deno.exe` `2.9.10` 及 `DENO_LICENSE.txt` 哈希锁定）

---

## 1. 三层物理隔离目录基线

| 目录 | 职责 | Git 跟踪 |
| --- | --- | --- |
| `./app/` | 后端源码（`corpus_factory/`）、离线双语前端（`./app/static/`，含 `i18n.js`）、图标与视觉资产、`./app/bin/` 优先二进制槽 | 是（不含二进制 exe/dll） |
| `./user_data/` | `config.yaml`、`state.db`、`backups/`、`.local_profile/`（`douyin` / `webview2` / `youtube_browser` / 可选 YouTube `cookies.txt`）、`media_archive/`、`cache/`、`tmp/` | 否（`.gitignore` 硬锁） |
| `./Corpus_Library/` | 默认 `./user_data/Corpus_Library/`（可指向外部云盘），存放轻量 Markdown、关键帧/阅读图、`_fusion_state.yaml` 与 `_stale_state.yaml` | 否 |

---

## 2. `v1.1.3` 核心交付摘要（正式发布态）

1. **YouTube EJS 挑战求解与内置 JS 运行时（`deno.exe v2.9.10` + `yt-dlp-ejs==0.9.0`）**：前置含中文与空格路径真机基准对比 `QuickJS-ng v0.19.0`（纯求解 `6.332s`，超 3s 阈值）与 `Deno v2.9.10`（纯求解 `0.747s`，零警告零截断、结果逐字符一致），最终锁定 `Deno v2.9.10` 并随包交付 `app/licenses/DENO_LICENSE.txt`。`paths.py` 提供 `resolve_js_runtime()` 与单键 canonical `PATH` 注入；`YouTubeAdapter` 始终显式传 `--no-js-runtimes` 并按需挂载 `--js-runtimes`，字幕直通附带 `--ignore-no-formats-error`。
2. **修复三处吞错链、持久化脱敏日志与单条错误防误熔断**：`security.py` 新增不破坏 `%s` 模板及 `LogRecord` 的 `ScrubbingFormatter` 与 `RotatingFileHandler`（`user_data/logs/app_runtime.log`，`5 MB x 3`），对象层递归脱敏确保 JSON/YAML 结构合法；新增 `StructuredPlatformError` 与 `ErrorClass.ITEM_RETRYABLE`（`YT_FORMAT_UNAVAILABLE` 与单条 `n challenge` 警告不误停同批次后续 `pending` 视频，且清零瞬态连续计数）；`job_engine.py` 在 `subtitle_fetch` / `media_download` / `asr_transcribe` / `visual_extract` 阶段同步回写 `capture_job_items.last_stage` 并写脱敏异常栈；前端战报明细与最近记录优先渲染中英本地化说明与简短脱敏摘要。
3. **脱敏诊断包原生另存为 + 内存直返零残留 + 诊断内容增强**：`DesktopBridge.save_export_file("diagnostics")` 接入 Windows `SaveFileDialog`（取消静默不弹成功 Toast，不依赖语料库目录在线），HTTP `/api/diagnostics/export` 改为内存 `Response` 直返（零 `tmp` 泄漏，允许恢复态带鉴权导出），启动恢复清理遗留 `diagnostics_redacted_*.zip`，诊断包纳入脱敏 `app_runtime.log` 与只读 `recent_failures.json`。
4. **顶栏显卡短型号直观展示与 `auto` 模式缺 CUDA 动态库自动降级 CPU**：`hardware.py` 与 `whisper_engine.py` 统一覆盖 `cublas(Lt)64_12`、`cudnn_*64_[89]`、`cudart64_12`、`nvrtc64_12` 分库缺失探测与运行时异常捕获，支持 `CUDA_PATH` 可信目录与 `cuda_compute_type` 一致性，`auto` 模式平滑降级 `cpu (int8)` 并记录短期降级状态，强制 `cuda` 模式 Fail-Loud 报 `CUDA_RUNTIME_MISSING`；顶栏 `#chipGpu` 限宽防折行，`tokens.css` 严格 `0 diff`。

### `v1.1.2` / `v1.1.1` / `v1.1.0` 已发布基线摘要

- **`v1.1.2`**：YouTube 双通道登录引导闭环（方式一弹窗登录 + Passkey/`g.co/sc` 动态分流条，方式二浏览器插件直达 + 五级 `cookies.txt` 校验 + 冻结上下文自动续跑）、全仓零 Emoji 门禁与 Gate 5 隔离沙盒验收。

- **`v1.1.1`**：YouTube 原生隔离浏览器弹窗登录（纯标准库回环 `127.0.0.1` CDP、零 Playwright）、`StateDB.readonly_connection()` 只读查询、中文频道 URL 解码与 `TARGET_KIND_MISMATCH` 智能切页、交付形态与未完成条目展示清理、安装器兼容 `youtube_browser` 目录与重解析点防越界。
- **`v1.1.0`**：独立 Windows 桌面应用（`pywebview==6.1` + WebView2）、`1400×920` DPI 居中窗口与零废滚动条桌面壳、空白占位页初始化屏障与单次 `<boot_ticket>`、两阶段关窗与 `DRAIN_BLOCKED` 守卫、异步两层批量采集与容错引擎（`user_version = 2`）、Inno Setup 6 标准向导安装包与双包正式发布。

---

## 3. `v1.1.3` 正式发布验证与审计汇总

| 门禁项 | 实测结果 |
| --- | --- |
| `v1.1.3` 静态门禁（`tokens.css` `0 diff`、`node --check`、版本 `1.1.3`、57 锁定包 + Deno `2.9.10`、全仓零 Emoji、隐私扫描、PS AST） | `PASS` |
| `v1.1.3` 宿主机全量 `pytest -q`（含 `test_v113_ejs_logging_diag_cuda.py` 与 Playwright 端到端断言） | **`463 passed` (`184.03s`, `FINAL_PYTEST_RC=0`, `PYC_COUNT=0`)** |
| `v1.1.3` Codex 独立只读审计（Standard 1x，`high`） | 检出 **0 P0 / 4 P1 / 11 P2 / 4 P3** -> 全部 P1/P2/关键 P3 当轮修净并补齐确定性回归测试，全量 `pytest` 463 项全绿（`codex_v113_rc_audit.md`） |
| `v1.1.3` 便携包构建与增强内存扫描（`build_portable.ps1`） | `417,206,930 bytes`（`397.88 MB`），`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`, `third_party_build_refs=54` |
| `v1.1.3` 标准安装包构建（`build_installer.ps1`） | `364,780,350 bytes`（`347.88 MB`），Inno Setup 6.7.4，`BUILD_INSTALLER_OK`（57 包、3 桥接 DLL、FFmpeg/FFprobe、`deno.exe`、`DENO_LICENSE.txt`、FTS5） |
| Gate 4 桌面模式净室 + EJS/Deno + C26 真 `v1.0.2 -> v1.1.3` 升级 | **`ALL_PASS`**（报告 `20270101T134542Z`，`deno-2.9.10`、`yt_dlp_ejs=0.9.0`、`jsc_provider_available=true`、`uv=2`、`integrity_check=ok`） |
| Gate 4 无头模式净室 + EJS/Deno + C26 真 `v1.0.2 -> v1.1.3` 升级 | **`ALL_PASS`**（报告 `20270101T134628Z`，`deno-2.9.10`、`yt_dlp_ejs=0.9.0`、`jsc_provider_available=true`、`uv=2`、`integrity_check=ok`） |
| Gate 5 标准安装包六步全生命周期与真 `v1.1.2 -> v1.1.3` 跨版升级净室 | **`ALL_PASS`**（隔离沙盒 `AppId` 孪生模式 `GATE5TEST113`，报告 `2027-01-01T13:51:17Z`：Step 1–6 全通过，宿主机真实生产安装 `v1.1.2` 原封未动，沙盒注册表零残留） |
| 临时沙盒、注册表与测试进程清理 | 零残留沙盒键、零残留目录、零残留测试进程、零 `.pyc` |
| 原自用对照仓只读隔离 | 未触碰（仅只读核验时间戳） |

---

## 4. 长期踩坑红线（`<= 50` 行）

1. **单一版本权威源**：仅修改 `app/corpus_factory/__init__.py::__version__` 时必须同步 `pyproject.toml`、`app/static/index.html`（4 处 `?v=`）、`scripts/portable_build_lock.json`、`scripts/installer.iss` 与 `THIRD_PARTY_NOTICES.md`，禁止在构建参数覆盖版本号。
2. **零字节码与仓库隐私红线**：全程开启 `PYTHONDONTWRITEBYTECODE=1`（`python -B`），禁止 `.pyc/.pyo/__pycache__` 入仓或入包；非 `tests/` 路径严禁新建文件名含 `cookies` 的文件；公开仓文档（含 `PROJECT_STATE.md`）严禁写入 Windows 盘符绝对路径、本机用户名、密钥或私有项目代号，`test_repo_generic_privacy_and_drive_path_scan` 会硬拦截。
3. **设计令牌与全仓零 Emoji 红线**：`app/static/tokens.css` 为唯一色号/圆角令牌源，其余前端与 `web/` 文件严禁硬编码色值或裸 `border-radius`；`test_ui_zero_unicode_emojis()` 已覆盖全仓文本文件，严禁任何 Unicode Emoji；`i18n.js` 中英词典保持 100% 对称。
4. **WebView2 屏障与 DPI 换算红线**：桌面端必须先加载空白占位 HTML，待 `CoreWebView2` 就绪后在 STA 线程解除默认 `NewWindowRequested` 并挂载 `DesktopNavigationGuard`，再签发单次 `<boot_ticket>` 导航；`window_state.py` 需保留 `pywebview==6.1` `BrowserForm.__init__` DIP 预补偿，禁止回退为硬编码物理像素。
5. **两阶段关窗与 `DRAIN_BLOCKED` 守卫**：关闭窗口必须经 `ActiveWorkRegistry.try_begin_shutdown_if_idle()` 原子覆盖全部 6 类在途作业；未排空前严禁释放数据目录锁或删除 `server_instance.json`；关机前使用独立 autocommit 连接执行 `PRAGMA wal_checkpoint(TRUNCATE)`。
6. **Fail-Loud 迁移与进程树强杀**：数据库迁移先只读检测 `user_version > 2` 零字节拒开再设 WAL；`StateDB.update_job_in_tx` 进入终态会自动重算 `capture_job_items` 汇总计数；外部子进程必须经 Win32 挂起态 Job Object 进程树级管理并在句柄未关前核验归零。
7. **公开仓库与依赖锁红线**：严禁对公开 `main` 执行 `--force` 推送；严禁将 `dist/`、`user_data/`、`.venv/` 纳入 Git；构建前必须校验 `portable_build_lock.json` 57 包、3 桌面桥接 DLL、FFmpeg/FFprobe、`deno.exe`、`DENO_LICENSE.txt` SHA-256 及 `SQLite FTS5` 可用性；C26 必须用真实旧版 ZIP 验收，Gate 5 缺失旧版安装包禁止返回 `ALL_PASS`。
8. **宿主机生产安装保护与对照仓隔离**：宿主机已安装正式 `YB-Distill` 时，Gate 5 必须使用 `-IsolatedSandboxSuffix` 零破坏模式，严禁覆盖或删除生产注册表键；原自用参考仓严格只读，严禁在其目录内运行命令或写入文件。
9. **PowerShell 5.1 与 Windows `MAX_PATH` 坑**：向 Python 传复杂多行脚本一律走 stdin 管道（`@' ... '@ | python -B -`）；在仓库内跑 `pytest` 时务必附加短 `--basetemp=dist\_build_tmp\pt`，避免默认长路径触发 Windows 260 字符 `MAX_PATH` 限制。
