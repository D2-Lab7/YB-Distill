# PROJECT_STATE · YB-Distill (`v1.1.5` 正式发布基线)

- **项目名称**：`YB-Distill`（元宝视频知识蒸馏工坊）
- **出品方**：`D² Lab` (`328608614+D2-Lab7@users.noreply.github.com`)
- **当前正式发布基线**：`v1.1.5`（公开仓库 `D2-Lab7/YB-Distill`，`visibility: PUBLIC`，`main` 分支，`Latest` Release）
- **正式便携包（`v1.1.5`）**：`dist/YB-Distill-v1.1.5-win64-portable.zip`
  - **体积**：`397.91 MB`（`417,234,387 bytes`，低于 `400 MB`）
  - **SHA-256**：`a50554dd7bc2ffbb21f4d2d9766e7579672ff62faa9a7ee13cfd5e470a60a1f1`
  - **增强内存扫描**：零 `.pyc/.pyo/__pycache__`、零 `user_data/` 残留、零宿主机绝对路径/用户名、零密钥残留（`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`, `third_party_build_refs=54`）
- **正式标准安装包（`v1.1.5`；Inno Setup 6.7.4）**：`dist/YB-Distill-v1.1.5-win64-setup.exe`
  - **体积**：`347.91 MB`（`364,807,205 bytes`，低于 `400 MB`）
  - **SHA-256**：`976cb9e63115dfbc607b425ba9983359e2c84feb36854e4039f13e9b8b2776eb`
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

## 2. `v1.1.5` 核心交付摘要（正式发布态）

1. **YouTube 原生自动字幕精准放行与中文单字空格清洗**：`_select_single_auto_sub_lang()` 过滤有效字幕格式并严格拦截含 `tlang=` 参数与复合翻译键的翻译轨（`v1.1.4 P1-01` 法语防误译用例全过），同时按严格 BCP-47 标签放行无 `tlang=` 原生母语轨；`normalize_cjk_caption_spacing()` 合并相邻汉字间冗余单空格并保留英文、数字与全角边界及时间轴。
2. **持久化 `user_data/cache/cuda12_runtime/bin` 一键显卡加速**：新增 `cuda_runtime.py` 与 `/api/system/cuda-runtime/{status,install}`，从清华 PEP 691 Simple JSON / 阿里镜像（回退官方 `pypi.org`）按需下载 `nvidia-cublas-cu12`（`>= 12.0.0`）与 `nvidia-cudnn-cu12`（`>= 9.10.0`）官方 `win_amd64` wheel，强制核验 SHA-256 后事务级原子提取 `.dll` 与许可文件至 `user_data/cache/cuda12_runtime/`（覆盖升级永久保留）；导入 `ctranslate2` 前经重解析点校验前置注入 `PATH` + `os.add_dll_directory()`，纳入 `ActiveWorkRegistry`（7 类作业）并移除对外绝对路径字段；顶栏与设置页直观引导一键启用及纯 CPU `small` 建议。
3. **`yt-dlp` 最小流选流、并发分片与 `web_embedded` 快路径**：`audio_only` 升级为 `ba[ext=m4a]/ba[ext=webm]/ba/w[acodec!=none]/b`，搭配 `--newline --concurrent-fragments 8 --socket-timeout 15 --retries 3 --fragment-retries 3`；无 Cookie 免登回退 TTL 内优先直连 `web_embedded` 单客户端，失败单次回退完整 5 客户端列表（4m43s 音频下载由 `69.73s` 降至 `22.34s`）。
4. **下载 / 模型 / 转写实时百分比进度条与清除残留扫描文案**：忽略 `< 256 KB` 的 `m3u8` 清单防进度提前跳变 `100%`，监控模型首次下载字节增长并逐段刷新 `faster-whisper` 转写百分比与显卡标签，以内存级高频单调进度驱动平滑批量/单条进度条，扫描结束后立即清除残留扫描文案。

### `v1.1.4` / `v1.1.3` / `v1.1.2` / `v1.1.1` / `v1.1.0` 已发布基线摘要

- **`v1.1.4`**：YouTube 两阶段精准单轨字幕提取、失效/轮换 Cookie 隔离副本防篡改与免登回退、错误摘要 `ERROR:` 优先与敏感参数脱敏、音视频分流与纯音轨 `visual_only` 自动升级视频流、Whisper 首次下载预算与阶段透传。

- **`v1.1.3`**：YouTube EJS 挑战求解（内置 `deno.exe v2.9.10` + `yt-dlp-ejs==0.9.0`）、持久化脱敏日志（`app_runtime.log`）、脱敏诊断包桌面原生另存为 + 内存直返、顶栏显卡短型号与 `auto` 缺 CUDA 动态库自动降级 CPU。

- **`v1.1.2`**：YouTube 双通道登录引导闭环（方式一弹窗登录 + Passkey/`g.co/sc` 动态分流条，方式二浏览器插件直达 + 五级 `cookies.txt` 校验 + 冻结上下文自动续跑）、全仓零 Emoji 门禁与 Gate 5 隔离沙盒验收。

- **`v1.1.1`**：YouTube 原生隔离浏览器弹窗登录（纯标准库回环 `127.0.0.1` CDP、零 Playwright）、`StateDB.readonly_connection()` 只读查询、中文频道 URL 解码与 `TARGET_KIND_MISMATCH` 智能切页、交付形态与未完成条目展示清理、安装器兼容 `youtube_browser` 目录与重解析点防越界。
- **`v1.1.0`**：独立 Windows 桌面应用（`pywebview==6.1` + WebView2）、`1400×920` DPI 居中窗口与零废滚动条桌面壳、空白占位页初始化屏障与单次 `<boot_ticket>`、两阶段关窗与 `DRAIN_BLOCKED` 守卫、异步两层批量采集与容错引擎（`user_version = 2`）、Inno Setup 6 标准向导安装包与双包正式发布。

---

## 3. `v1.1.5` 正式发布验证与审计汇总

| 门禁项 | 实测结果 |
| --- | --- |
| `v1.1.5` 静态门禁（`tokens.css` `0 diff`、`node --check`、版本 `1.1.5`、57 锁定包 + Deno `2.9.10`、全仓零 Emoji、`i18n` 对称、隐私扫描） | `PASS` |
| `v1.1.5` 打包版实网性能验收（剥离 `PATH` 识别 `CUDA · RTX 4060 Ti` + 字幕直通 `G0KyXGaFbXY` + `@Topbook` 3/3 批量） | **`ALL_PASS`**（CUDA 首装 `90.34s` / 13 DLL；`G0KyXGaFbXY` 字幕直通 `51.44s` / `15,216` 字零空格乱象；`@Topbook` 3/3 `198.11s` 全成功零失败零 `1 KB m3u8` 跳变；热缓存纯 GPU `large-v3-turbo` 推理 4m43s 视频约 `11–13s`、6m49s 视频约 `6.4s`） |
| `v1.1.5` 宿主机全量 `pytest -q`（含 `test_v115_perf_cuda_progress.py` 与 Playwright 断言） | **`481 passed` (`211.94s`, `rc=0`, `PYC_COUNT=0`)** |
| `v1.1.5` Codex 独立只读审计（Standard 1x，`high`） | 检出 **0 P0 / 3 P1 / 7 P2 / 3 P3** -> 全部 P1/P2 与 P3-01/P3-03 当轮修净并补齐回归测试（`codex_v115_rc_audit.md`） |
| `v1.1.5` 便携包构建与增强内存扫描（`build_portable.ps1`） | `417,234,387 bytes`（`397.91 MB`），`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS`, `third_party_build_refs=54` |
| `v1.1.5` 标准安装包构建（`build_installer.ps1`） | `364,807,205 bytes`（`347.91 MB`），Inno Setup 6.7.4，`BUILD_INSTALLER_OK` |
| Gate 4 桌面模式净室 + EJS/Deno + C26 真 `v1.0.2 -> v1.1.5` 升级 | **`ALL_PASS`**（报告 `20270102T154048Z`） |
| Gate 4 无头模式净室 + EJS/Deno + C26 真 `v1.0.2 -> v1.1.5` 升级 | **`ALL_PASS`**（报告 `20270102T154138Z`） |
| Gate 5 标准安装包六步全生命周期与真 `v1.1.4 -> v1.1.5` 跨版升级净室 | **`ALL_PASS`**（隔离沙盒 `AppId` `GATE5TEST115`：Step 1–6 全通过，零残留沙盒键） |
| 临时沙盒、注册表与测试进程清理 | 零残留沙盒键、零残留目录、零残留测试进程、零 `.pyc` |
| 原自用对照仓只读隔离 | 未触碰 |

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
