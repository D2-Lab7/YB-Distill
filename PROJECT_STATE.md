# PROJECT_STATE · YB-Distill (`v1.1.0` 正式发布态)

- **项目名称**：`YB-Distill`（元宝视频知识蒸馏工坊）
- **出品方**：`D² Lab` (`328608614+D2-Lab7@users.noreply.github.com`)
- **发布基线**：`v1.1.0`（公开仓库 `D2-Lab7/YB-Distill`，`visibility: PUBLIC`，`main` 分支合入并发布 `Latest` Release）
- **正式便携包**：`dist/YB-Distill-v1.1.0-win64-portable.zip`
  - **体积**：`356.68 MB`（`374,004,095 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`a2333bd82db4921d8b31763e5aa222f8e78d6e2cf55304e118fafd27ce1e544c`
  - **增强内存扫描**：`5,542` 个条目，零 `.pyc/.pyo/__pycache__`、零 `user_data/` 残留、零宿主机绝对路径/用户名、零密钥与历史代号残留
- **正式标准安装包（Inno Setup 6.7.4）**：`dist/YB-Distill-v1.1.0-win64-setup.exe`
  - **体积**：`312.47 MB`（`327,651,589 bytes`，低于 `500 MB` 硬上限）
  - **SHA-256**：`d515a132a4f63f5f57fe81cf200302591165aa1ba797a679752969d618283128`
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

## 2. `v1.1.0` 核心交付摘要

1. **独立 Windows 桌面应用（`pywebview==6.1` + WebView2）**：`desktop.py`、`desktop_bridge.py`、`desktop_tray.py`、`window_state.py`。空白占位页初始化屏障 + 单次 `<boot_ticket>` + 内存级 `X-YB-Session-Token`；两阶段关窗状态机覆盖 6 类在途作业与 `DRAIN_BLOCKED` 守卫；WinForms STA 托盘（`<= 63` 字符）与原生选目录 / 「另存为」导出；`--headless-server` 预检前分流兼容自动化与调试。
2. **黄金 `1400×920` DPI 居中窗口与零废滚动条桌面壳**：`window_state.py` 升级 `SCHEMA_VERSION = 3` 自动淘汰旧版偏小窗口并做 `pywebview==6.1` DIP 预补偿；固定顶栏/页签栏 + 独立 `.workspace-scroll` 滚动区与 6px 极简桌面滚动条，`tokens.css` 严格 `0 diff`。
3. **工业级两层批量采集与容错调度引擎**：`Job / Item` 13 态 45 边状态机、四级错误分类（会员专享/年龄受限/未开播首映/已下架单条跳过不拖死整批）、断路器保护、Win32 挂起态 Job Object 进程树级硬超时强杀、4 步崩溃自愈与多卷原子 `publish_journal` 发布日志。
4. **批次战报与失败池一键补抓**：5 项 KPI 批次战报卡、逐条跳过/失败人话原因明细、状态筛选胶囊、单条重试、专题级「一键补抓失败项」（含可选复查首映）、暂停插队单条精拆与四类交付形态标签。
5. **原子数据层与 `v1.0.x -> v1.1.0` 无损迁移**：`state.db` 升至 `PRAGMA user_version = 2`（`works` 41 列、`capture_jobs`、`capture_job_items`、`publish_journal`、`schema_migrations`），启动前自动拦截旧版存活（`ExitCode=11`）并落盘 `backups/state_pre_v110_*.db`。
6. **门面资源、随包说明与依赖声明对齐**：重拍 4 张 `1400×900` 新版界面实拍图（SHA-256 互不相同），同步 `首次使用必读（1分钟上手）.txt`、双语 README、`ARCHITECTURE.md`、`CHANGELOG.md`（`2026-12-31`）及 `THIRD_PARTY_NOTICES.md` 全部 56 个锁定包清单。

---

## 3. Stage 6 终版验证与 Gate 4 / C26 实测总表

| 门禁项 | 实测结果 |
| --- | --- |
| 静态与规范门禁（`git diff --check`、`tokens.css` `0 diff`、`node --check`、PS AST、Emoji/版本一致性、56 包清单） | `PASS`（ExitCode `0`） |
| 宿主机全量 `pytest -q`（含零 Emoji、令牌守卫、双语词典、Playwright 无控制台错与无废滚动条） | `397 passed` + 修复本文件 1 处盘符路径后 `test_repo_generic_privacy_and_drive_path_scan` `1 passed`（总计 `398 / 398 PASS`） |
| `.pyc / .pyo` 字节码零污染 | `app/` 与 `tests/` 下 `0` 个 |
| 门面实拍图（`1400×900` Edge 无头实拍，逐张 `high` 目视核验） | 4 张全部更新且 SHA-256 互异、零遮挡、零 Emoji |
| 便携包构建与增强内存扫描（`build_portable.ps1`） | `374,004,095 bytes`（`356.68 MB`），`ZIP_CLEAN_ZERO_PYC_ZERO_PATHS_ZERO_SECRETS` |
| Gate 4 桌面模式净室 + C26 真 `v1.0.2 -> v1.1.0` 升级 | **`ALL_PASS`**（报告 `20261230T213442Z`，`window_ready=true`，401 令牌防护，单实例唤醒，`ExitCode=11` 旧版拦截，`uv=2`、`integrity_check=ok`、备份 `quick_check=ok`、10 项业务文件哈希 100% 一致） |
| Gate 4 无头模式净室 + C26 真 `v1.0.2 -> v1.1.0` 升级 | **`ALL_PASS`**（报告 `20261230T213540Z`，`/api/health` 200，CPU 降级，单实例唤醒，`ExitCode=11` 旧版拦截，`uv=2`、`integrity_check=ok`、备份 `quick_check=ok`、10 项业务文件哈希 100% 一致） |
| Gate 5 标准安装包五步全生命周期净室（`verify_installer_cleanroom.ps1`） | **`ALL_PASS`**（报告 `2026-12-30T22:28:46Z`：Step 1 静默安装+注册表+零快捷方式+零 `.pyc`；Step 2 冷启动 `window_ready=true`+`FTS5=True`+在线防覆盖拦截 `ExitCode=7`；Step 3 覆盖升级保 `user_data` 与 `state.db`；Step 4 `/KEEPUSERDATA=1` 卸载保留数据；Step 5 重装接续+NTFS 目录联接防越界误删+`/WIPEUSERDATA=1` 彻底清除与宿主机零残留） |
| `%TEMP%` 沙盒与测试进程清理 | 零残留目录、零残留测试进程 |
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
