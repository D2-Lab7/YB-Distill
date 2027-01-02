# YB-Distill 系统架构与扩展契约（v1.1.5 · D² Lab）

本文档定义 YB-Distill 的独立桌面程序壳（`pywebview==6.1` + WebView2）、三层物理隔离拓扑、异步两层批量采集与原子数据层、四大核心扩展接口契约以及双档 AI Agent 知识包导出契约。所有示例路径均为相对仓库根目录路径（`./app/`、`./user_data/`、`./Corpus_Library/`）。

---

## 0. v1.1.x 独立桌面程序壳、YouTube 隔离登录与引擎关键升级

1. **单主进程独立桌面壳**：`desktop.py` 在 Python 主线程运行 `webview.start(gui="edgechromium", private_mode=False, storage_path=user_data/.local_profile/webview2)`，与抖音隔离浏览器 `.local_profile/douyin` 物理分离；`window_state.py`（`SCHEMA_VERSION = 3`）提供 `1400×920` DIPs DPI 自适应居中窗口（含 `pywebview==6.1` DIP 预补偿），配合固定顶栏/页签栏与 `.workspace-scroll` 首屏零废滚动条桌面壳；`--headless-server` / `CF_HEADLESS_SERVER=1` 在导入任何桌面依赖前先行分流至 `server.py`。
2. **空白占位页初始化屏障与端口级会话令牌**：先用纯空白 HTML 建窗，待 `CoreWebView2` 就绪后在 STA 线程解除默认 `NewWindowRequested` 并挂载唯一 `DesktopNavigationGuard`，随后签发单次 `<boot_ticket>`（TTL=30s）授权进入 `/_desktop_boot`。业务写请求强制校验 `Host` 端口与内存级 `X-YB-Session-Token`。
3. **两阶段关窗与 `DRAIN_BLOCKED` 守卫**：`desktop_tray.py` 复用 WinForms STA `NotifyIcon`（文本截断 `<= 63` 字符）；`ActiveWorkRegistry.try_begin_shutdown_if_idle()` 原子判定并关闭 6 类在途作业入口；后台协调线程在 `20.0s` 预算内执行 `15.0s` 排空、`proc_manager.stop_all`、`uvicorn` 停机与 `wal_checkpoint(TRUNCATE)`，未收敛进入 `DRAIN_BLOCKED` 且严禁释锁。
4. **原子数据层与全产物发布日志**：`state.db` 升级至 `PRAGMA user_version = 2`（`works` 41 列、`capture_jobs`、`capture_job_items`、`publish_journal`、`schema_migrations`），配合 Win32 挂起态 Job Object（`Win32SuspendedProcess`）进程树强杀与 4 步启动崩溃自愈。
5. **四大远期扩展卡槽（`v1.2.0 / v1.3.0`）**：`AdapterRegistry` 插件注册表、两段式预选勾选状态与计数（`pending_selection` / `skipped_unselected`）、`DesktopBridge.pick_local_media_files` 本地文件白名单令牌，以及构建/净室 `SQLite FTS5` 编译可用性必检。
6. **YouTube 原生隔离浏览器登录与链接防呆（`v1.1.1`）**：新增 `YouTubeBrowserAuthManager`（`app/corpus_factory/adapters/youtube/browser_auth.py`），以纯标准库直连回环 `127.0.0.1` CDP（零 Playwright、零 `--enable-automation`、强制绕过系统代理），使用隔离目录 `user_data/.local_profile/youtube_browser` 并按 `MozillaCookieJar`/`YoutubeDLCookieJar` 双兼容规范原子落盘，同步后立即发送 `Browser.close` 自动收起登录窗；双平台解析器支持中文编码 `@频道名` 安全解码与 `TARGET_KIND_MISMATCH` 结构化防呆切页。
7. **YouTube 双通道登录引导闭环与五级 `cookies.txt` 校验（`v1.1.2`）**：在 `browser_auth.py` 中收敛共享校验/导入函数 `validate_youtube_cookies_bytes()` 与 `import_verified_youtube_cookies_bytes()`（HTTP 与 `DesktopBridge.pick_youtube_cookies_file` 共用），按 `COOKIES_EMPTY_FILE` -> `COOKIES_TOO_LARGE` -> `COOKIES_JSON_FORMAT` -> `COOKIES_INVALID_NETSCAPE` -> `COOKIES_NO_YOUTUBE_DOMAIN` -> `COOKIES_MISSING_LOGIN_SESSION` 分级 Fail-Loud 拦截且严禁覆盖既有有效文件，校验通过后走 `save_verified_cookies()` 原子刷新 `cookie_health="valid"` 与 `platform_verification_state="clear"`；前端取消 `<details>` 折叠隐藏，改为方式一（弹窗登录 + Passkey/`g.co/sc` 动态防卡死分流条）与方式二（日常浏览器插件直达/复制 + 导入即续跑冻结 `job_id`/`execution_gen`）并列可见闭环。
8. **YouTube EJS 求解运行时、持久化脱敏日志、原生诊断包与 CUDA 自动降级（`v1.1.3`）**：随包内置 `yt-dlp-ejs==0.9.0` 与官方 `Deno v2.9.10`（`./app/bin/deno.exe` + `./app/licenses/DENO_LICENSE.txt`），`paths.py` 提供 `resolve_js_runtime()` 与单键 canonical `PATH` 注入，`YouTubeAdapter` 始终显式传 `--no-js-runtimes` 并按需挂载 `--js-runtimes`，字幕直通附带 `--ignore-no-formats-error`；`security.py` 通过 `ScrubbingFormatter` + `RotatingFileHandler` 输出 `user_data/logs/app_runtime.log`，并以内存直返方式支持 `/api/diagnostics/export`（含脱敏 `recent_failures.json` 与 `app_runtime.log`）及 `DesktopBridge.save_export_file("diagnostics")` 原生另存为；`StructuredPlatformError` 与 `ErrorClass.ITEM_RETRYABLE` 确保单条格式不可用或单条 JS 挑战警告不误停整批任务，`hardware.py` / `whisper_engine.py` 实现顶栏短型号展示及 `cublas`/`cudnn` 缺失时 `auto` 平滑降级 CPU、`cuda` 强选 Fail-Loud 报 `CUDA_RUNTIME_MISSING`。
9. **两阶段原生字幕直通、持久化 CUDA 12 加速槽与细粒度进度透传（`v1.1.4`–`v1.1.5`）**：`YouTubeAdapter` 采用两阶段字幕直通并精确剔除含 `tlang=` 参数与复合翻译键的机器翻译轨，放行合法 BCP-47 原生自动字幕轨并在 `parser.py` 合并华语单字冗余空格；`download_media` 升级最小带音轨选流（`ba[ext=m4a]/ba[ext=webm]/ba/w[acodec!=none]/b`）、`--concurrent-fragments 8` 与 `web_embedded` TTL 快路径回退；新增 `cuda_runtime.py` 提供 SHA-256 校验与事务级原子回滚的按需 CUDA 12 DLL 安装器（落盘 `user_data/cache/cuda12_runtime/`，并在 `import ctranslate2` 前经 `assert_no_reparse_point` 校验后前置注入 `PATH` + `os.add_dll_directory()`）；`ActiveWorkRegistry` 扩展至 7 类作业（含 `cuda_runtime_install`），下载/模型/转写实时百分比以内存态单调递增透传至 `/api/jobs/{job_id}` 与 `/api/system/status`。

---

## 1. 系统拓扑图

```mermaid
flowchart TB
    subgraph L1["层 1：程序层 ./app/ （升级可直接覆盖）"]
        BIN["./app/bin/\nffmpeg / ffprobe / yt-dlp / deno\n优先寻址槽"]
        CORE["核心底座\npaths / config / security / proc_guard / hardware / task_scheduler"]
        WEB["本地控制台\nFastAPI 127.0.0.1 + ./app/static/ 离线前端与盒中猫令牌"]
        ADAPTERS["多平台插件槽\ndouyin | youtube | xiaohongshu(槽) | tiktok(槽)"]
        MEDIA["四轨自适应媒体转译层\nimage_carousel | speech_standard | visual_demo | visual_only"]
        DISTILL["蒸馏内核 core_sop (SOP v3)\n× 可插拔行业透镜 DistillLens"]
        ENGINES["双执行引擎\n模式 A (API + VLM 2x2 + 批量断点续传) | 模式 B (零 API 口令伴侣)"]
        LIB["知识库阅览与投喂导出\n树形浏览 / 富文本复制 / 带图 .docx / Agent 知识包 .md"]
    end

    subgraph L2["层 2：私有数据层 ./user_data/ （.gitignore 硬隔离）"]
        CFG["config.yaml / creators.yaml"]
        DB["state.db (SQLite WAL)\n含永久 canonical_url 与水位线"]
        PROF[".local_profile/\ndouyin / webview2 / youtube_browser & cookies"]
        ARCH["media_archive/\n无损原视频 .mp4 与高清原图"]
        CACHE["cache/models/\nHF / ModelScope / Torch 模型缓存\ncache/cuda12_runtime/\n可选 SHA-256 校验 CUDA 12 DLL"]
        TMP["tmp/checkpoints/\n断点续传中间批结果\n& suspended_task.json 挂起上下文"]
    end

    subgraph L3["层 3：轻量化知识库 ./Corpus_Library/ （默认 ./user_data/Corpus_Library/，可指向云盘目录）"]
        RAW["{domain}/{creator_or__singles}/raw/*.md\n与压缩关键帧/阅读图"]
        CARD["distilled/*_方法论与信号卡片.md\n含 ## 增量更新日志"]
        FUSE["_summary/_fusion_state.yaml\n与跨创作者融合文档"]
        LENS["{domain}/_domain_lens.md\n赛道定制模具"]
    end

    WEB --> CORE
    CORE --> CFG
    CORE --> DB
    CORE --> PROF
    CORE --> CACHE
    WEB --> ADAPTERS
    ADAPTERS --> BIN
    ADAPTERS --> MEDIA
    ADAPTERS --> ARCH
    MEDIA --> BIN
    MEDIA --> RAW
    MEDIA --> ARCH
    DISTILL --> ENGINES
    ENGINES --> TMP
    ENGINES --> CARD
    ENGINES --> FUSE
    ENGINES --> LENS
    LIB --> RAW
    LIB --> CARD
    LIB --> FUSE
    LIB --> ARCH
```

### 1.1 三层物理隔离原则
1. **`./app/`**：纯程序代码、前端离线静态资源与可选便携二进制目录 `./app/bin/`。二进制寻址顺序严格为 `./app/bin/{name}(.exe)` → 当前 Python 环境 `Scripts/` → 系统 `PATH`。后续发布升级包时覆盖 `./app/` 即可无损保留所有用户数据。
2. **`./user_data/`**：通过 `.gitignore` 永久隔离，存放 `config.yaml`、`state.db`、`creators.yaml`、`.local_profile/`、`media_archive/`、`cache/` 与 `tmp/checkpoints/`。大体积无损 `.mp4` 原视频与高清原图只进入 `./user_data/media_archive/`。
3. **`./Corpus_Library/`**：默认位于 `./user_data/Corpus_Library/`，可在设置页自由指向外部云盘同步目录。仅存轻量 Markdown 文本、压缩关键帧/图文阅读图、`_fusion_state.yaml` 水位线、卡片与融合报告，绝不塞入大体积原视频。

### 1.2 本地安全与 Fail-Loud 基线
- 服务严格绑定 `127.0.0.1`（默认端口 `18765`，占用自动顺延 `18766..18795`，重复启动通过实例锁文件唤醒已有控制台）。
- 所有写操作接口（`POST` / `PUT` / `PATCH` / `DELETE`）强制校验 `Host` 与 `Origin` / `Referer` 同源（仅允许 `http://127.0.0.1` 与 `http://localhost`），阻断恶意外部网页跨域调用本地接口。
- 所有文件名与目录路径经过 `validate_safe_slug` 与 `resolve_safe_subpath` 拦截路径穿越、绝对路径与 Windows 非法字符/保留设备名。
- `GET /api/settings` 永不向前端明文回显完整 API Key 或代理密码，统一掩码为 `sk-****xxxx` / `http://user:****@host:port`。写回含 `****` 的掩码占位值时自动保留原真密钥。
- 任务急停接口 `POST /api/tasks/stop` 按 Windows 进程树递归终止 `ffmpeg` / `ffprobe` / `yt-dlp` 子进程并核验实际退出状态与水位线回调结果，同步原子清理 `user_data/tmp/suspended_task.json`；长耗时任务经线程池执行防止阻塞急停响应；下载与转译前校验所有目标写入卷剩余空间（默认 `< 2.0 GB` 立即 Fail-Loud 暂停）。
- 数据主键严格采用复合 `work_uid`（`platform:domain:harvest_scope:creator_slug:item_id`），跨赛道同作品补下与重提严禁按裸 `item_id` 串写。
- 仅当平台适配器真实抛出 `VerificationRequiredError`（抖音滑块/登录失效，或 YouTube 人机校验/登录限制）时才允许写入 `suspended_task.json` 与 `status="waiting_verification"`（HTTP 202）；用户主动停止（`InterruptedError`）或普通异常（`RuntimeError`）严禁落盘挂起文件。新增 `DELETE /api/tasks/suspended` 与 `POST /api/tasks/suspended/clear` 供用户一键放弃挂起任务并复位 `stop_event`；`POST /api/tasks/resume` 在恢复前强制清除残留 `stop_event` 并校验上下文合法性，损坏/过期/假挂起自动清理防死锁。
- Windows 桌面端启动本机隔离 Edge/Chrome 时显式启用 `chromium_sandbox=True` 并屏蔽 `--no-sandbox` 与 `--disable-setuid-sandbox`，仅非 Windows 的 Linux root/容器环境按需附加。
- 网络分流：抖音适配器默认强制 `trust_env=False` + IPv4 直连（`local_address="0.0.0.0"`）；YouTube 与外部 LLM API 支持各自独立配置本地 HTTP/SOCKS 代理。

---

## 2. 四大核心扩展接口契约

### 2.1 `PlatformAdapter`（`./app/corpus_factory/adapters/base.py`）
统一多平台发现、单条解析、媒体/字幕获取与人工接管过验证契约。所有适配器的返回记录必须携带永久主页链接 `canonical_url`，严禁仅存易过期 CDN 直链。

| 方法 | 输入 | 输出 | Fail-Loud 约束 |
| --- | --- | --- | --- |
| `parse_target(raw_input)` | 分享口令、短链或主页/单条 URL | `ParsedTarget(target_kind, item_id, canonical_url, raw_url)` | 无法识别抛出 `ValueError` |
| `check_auth()` | 无（读取独立 `.local_profile/{platform}`） | `AuthCheckResult(status, account_label, message)` | 不得向日志或前端泄露 Cookie 明文 |
| `start_manual_verification()` | 无 | `dict`（拉起可视化浏览器并提示人工完成验证） | 浏览器启动失败明确抛 `RuntimeError` |
| `discover_works(creator_url, tracker, ...)` | 主页/频道/播放列表 URL 与 `IncrementalStopTracker` | `DiscoveryResult(works, stop_reason, stop_message)` | 置顶作品一律保留且不计入日期/增量早停 |
| `resolve_single(canonical_url, ...)` | 永久主页 URL | `WorkMetadata`（含最新可用流地址/图片列表/章节/字幕元信息） | 过期/受限/拦截显式抛错，支持事后补下重解析 |
| `fetch_subtitles(work, ...)` | `WorkMetadata` | `list[SubtitleSegment]`（清洗时间轴重叠后） | 无可用字幕返回空列表，不伪造文本 |

已注册实现：`douyin`（直连 IPv4 + 嵌套滚动 + 滑块挂起续跑）、`youtube`（`yt-dlp` + 独立代理 + 原生隔离浏览器一键登录/可选 `cookies.txt` + 字幕直通 + `>30m` 分段锚点）；标准扩展槽：`xiaohongshu`、`tiktok`。

### 2.2 `MediaProvider`（`./app/corpus_factory/media/base.py`）
统一媒体探针、音轨剥离、多语种 VAD 转写、抗干扰九宫格稳态抽帧、OCR 与 `2×2` Contact Sheet 拼图接口。

| 方法 | 输入 | 输出 | Fail-Loud 约束 |
| --- | --- | --- | --- |
| `probe_media(media_path)` | 本地媒体路径 | `MediaProbeInfo(streams, duration_sec, width, height)` | 空文件或损坏流抛 `MediaDecodeError` |
| `extract_audio_wav(video_path, wav_path)` | 视频与目标 WAV | `Path`（16kHz 单声道 PCM16） | 严格将 `-vn` 置于 `-i` 前隔离坏视频帧；无音轨抛 `NoAudioTrackError` |
| `transcribe_with_vad(wav_path, language, model)` | WAV 与语言/档位 | `TranscriptionResult(text, segments, vad_speech_ratio, is_visual_only)` | 选 `zh` 自动锁反幻觉参数；无独显在 `auto` 模式平滑切 CPU 不崩溃 |
| `sample_steady_keyframes(video_path, out_dir, ...)` | 视频、输出目录、时长模式 | `list[KeyframeRecord]` | 硬遮罩底部 `18%` 字幕带 + 四角水印降权 + `0.3~0.5s` 稳态抓拍 + 有效区 dHash 去重 + 短视频 `24`/长视频 `60` 帧预算择优 |
| `extract_ocr(image_paths)` | 图片路径列表 | `list[OcrPageResult]` | PIL 内存缩放兼容 Unicode 路径 |
| `compose_contact_sheets(frames, out_dir)` | 关键帧列表 | `list[Path]` | 每张 `2×2` 拼图带高对比度序号与时间戳角标 `#01 [MM:SS]` |

### 2.3 `DistillLens`（`./app/corpus_factory/distill/lenses.py`）
将固定蒸馏内核 `core_sop`（SOP v3）与行业提取维度解耦。

- 核心字段：`lens_id`、`name`、`summary`、`sections`、`focus_rules`、`pitfall_rules`、`custom_markdown`
- 核心方法：
  - `build_creator_prompt(creator_meta, output_language)`：生成绑定赛道模具、A/B/C 形态规则、跨语种指令与长期/时效硬分离约束的提纯提示词；
  - `build_fusion_prompt(delta_items, output_language)`：生成仅消费新增/增量日志块的跨创作者融合提示词；
  - `build_single_prompt(perspective_id, user_note, content_type, output_language)`：支持 6 种单条拆解视角（含强制 4 节结构的「界面交互与视觉结构拆解」）；
  - `from_custom_markdown(domain_slug, md_text)`：解析 `{domain_dir}/_domain_lens.md` 一句话定制模具。

11 套内置大众高频初始专题规则（均兼顾个人速读与 AI Agent 吸收，内含防脑补与 `[YYYY-MM]` 时效锚定）：
1. `general_inbox` — `通用干货与随手收藏`（默认兜底）
2. `coding_ai` — `编程开发与 AI 工程`
3. `research_business` — `金融投研与商业分析`
4. `content_marketing` — `电商运营与营销增长`
5. `software_ui` — `软件产品与界面拆解`
6. `product_review` — `数码硬件与选购避坑`
7. `tutorial_skills` — `职场技能与效率工具`
8. `exam_language` — `备考考证与外语精学`
9. `cooking_recipes` — `美食菜谱与料理复刻`
10. `fitness_health` — `健身康复与健康管理`
11. `humanities_podcast` — `人文社科与深度播客`

### 2.5 双档 Agent 投喂知识包导出与陈旧派生追踪
- 导出接口：`GET /api/library/export_agent_pack?domain={slug}&scope={topic|doc}&tier={full|compact}&doc={rel_path}`
- 预估接口：`GET /api/library/agent_pack_stats?domain={slug}&scope={topic|doc}&tier={full|compact}&doc={rel_path}`
- 严格校验 `domain` 与 `doc` 防路径穿越；自动合并最新全量总库及其后全部增量汇总，剥离 YAML 元信息与中英文增量日志并保留紧凑「来源作品索引表」；支持 `compact`（精简规则包）与 `full`（完整资料包）双档导出及实时 Token 预估。
- 陈旧追踪：移动或删除已参与提炼/汇总的源素材时，写入 `{domain_dir}/_summary/_stale_state.yaml`，在知识库树、阅读器与导出包头部给出 `来源有变更 · 建议重提` 提示。

### 2.4 `LLMProvider`（`./app/corpus_factory/distill/llm_provider.py`）
统一 OpenAI 兼容文本模型与可选视觉 VLM 调用、Token/费用预估与硬熔断契约。

- `supports_vision() -> bool`：显式声明当前是否已启用并正确配置视觉 VLM。
- `estimate_tokens_and_cost(text_chars, image_count, output_ratio) -> CostEstimate`：返回预估输入/输出 Token、组图数、预估费用 USD 及是否超出 `max_cost_per_run_usd`。
- `chat_text(messages, *, max_tokens, budget_guard) -> LLMResponse`：使用 `llm_proxy` 独立代理（若配置），超限抛 `CostLimitExceededError`。
- `chat_vision(prompt, image_paths, *, max_tokens, budget_guard) -> LLMResponse`：自动编码 `2×2` Contact Sheet 图片发往 VLM；未配置 VLM 时抛 `VisualModelRequiredError`。

---

## 3. 四轨自适应媒体转译规则与门禁

```mermaid
flowchart LR
    IN["采集作品输入"] --> Q1{"是否为多图图文?"}
    Q1 -->|是| T1["轨道 1: image_carousel\n跳过音视频 + RapidOCR 逐页图文"]
    Q1 -->|否| Q2{"用户勾选画面演示模式?"}
    Q2 -->|是| T3["轨道 3: visual_demo\n字幕/Whisper + 九宫格抗字幕稳态抽帧\n声画时间轴对齐稿"]
    Q2 -->|否| Q3{"有可用直通字幕?"}
    Q3 -->|是| T2A["轨道 2: speech_standard\n字幕直通跳过 Whisper\n>30m 插入 HH:MM:SS 锚点"]
    Q3 -->|否| Q4{"无音轨 或 VAD 人声占比<0.08\n且有效口播字数<15?"}
    Q4 -->|是| T4["轨道 4: visual_only\n丢弃 BGM 幻觉 / 禁低字数误删\n单条自动留原片 + 状态演进分镜稿"]
    Q4 -->|否| T2B["轨道 2: speech_standard\nWhisper 多语种转写 + OCR 去重\n>30m 插入 HH:MM:SS 锚点"]
```

### 关键算法与防失真门禁
1. **九宫格抗字幕稳态抽帧**：
   - 仅分析 `0 <= y < 0.82 * H` 有效主画面区，底部 `18%` 常规烧录字幕带权重 `0.0`（硬遮罩）；四角水印区权重 `0.15`；
   - `3×3` 网格检测局部跳变后延迟 `0.3~0.5s` 等待相邻帧收敛后抓拍清晰稳态帧，消除滚动/弹窗残影；
   - 对有效主画面区计算 64-bit dHash 去重；
   - 关键帧预算上限：短视频（`< 900s`）默认上限 `24` 帧，长视频（`>= 900s`）默认上限 `60` 帧；超预算固定保留首帧并按 `change_score` 降序择优保留，再按时间顺序输出。
2. **多模态 VLM 门禁**：
   - 已配 VLM：`visual_demo` / `visual_only` / `image_carousel` 自动合成带角标 `2×2` Contact Sheet 提交 VLM 对比前后状态变化；
   - 未配 VLM：`visual_demo` 允许纯文本拆解，但报告顶部强制插入醒目黄牌告警（`未配置视觉模型，未读取画面`）；**`visual_only` 强制触发 Fail-Loud 红字拦截（HTTP 422）**，拒绝纯文本模型瞎编并引导配置 VLM 或打开本地原片。
3. **SOP v3 增量水位线 Fail-Loud**：
   - 每个赛道在 `{domain_dir}/_summary/_fusion_state.yaml` 持久化 `fused_latest_publish_date`；
   - 增量融合若检测到老卡片 `latest_publish_date > fused_latest_publish_date` 但缺失 `## 增量更新日志` 或无晚于水位线的增量块，立即抛出 `MissingIncrementalLogError` 拦截，禁止静默跳过或推进水位线。

---

## 4. 六条跨行业端到端用户使用路径

1. **软件实操与界面交互拆解**：用户新建 `实战技能与教程` 赛道 → 在单条速抓粘贴演示视频链接 → 勾选「画面演示模式」与「保留无损原片」→ 选择拆解视角「界面交互与视觉结构拆解」→ 引擎产出声画对齐稿 → 模式 A 合成 `2×2` 拼图交 VLM 输出 4 节结构化拆解 → 阅览室一键导出带图 `.docx 文档`。
2. **无口播静默操作录屏（`visual_only`）**：用户粘贴一段仅含背景音乐的软件操作或设计演示录屏 → 系统经 VAD 检出低人声自动丢弃 BGM 幻觉词、标记 `content_type: visual_only`（不被过滤误删）并自动保存 `.mp4` 至 `./user_data/media_archive/` → 输出 `状态 01 [MM:SS] → 状态 N` 分镜稿 → 未配 VLM 时红字拦截防瞎编；配置 VLM 后生成状态演进交互拆解。
3. **外语长播客跨语种投研提纯**：用户配置 YouTube 独立代理 → 采集 `> 30` 分钟英文访谈频道 → 适配器触发 `字幕直通`（跳过 Whisper）并按章节/5 分钟窗口插入 `[HH:MM:SS]` 分段锚点 → 蒸馏输出语言保持默认 `简体中文` → 提纯结果全中文呈现并在核心专业术语后括号保留英文原词 → 定期增量融合推进 `_fusion_state.yaml`。
4. **多图图文产品参数评测排雷**：用户采集多图图文评测贴 → 系统识别并路由至 `image_carousel` 轨道（跳过音视频管线）→ 按序保存阅读图并逐页 OCR → 在 `raw/*.md` 按 `图 01..N` 嵌入相对路径图片与参数文字 → 绑定 `产品评测与选购指南` 透镜生成优缺点对比表并复制富文本粘贴至飞书/办公文档。
5. **内容创作与爆款钩子拆解（模式 B 零 API 伴侣）**：用户无外部 API 预算 → 在采集中心完成口播/画面转写与原片归档 → 切换「模式 B（零 API 伴侣）」一键生成含本地精确路径、赛道透镜与 SOP v3 规则的自包含口令 → 点击「打开原片目录」将复杂动效 `.mp4` 拖入桌面多模态 AI 完成拆解 → 落盘后点击「扫描同步状态灯」实时更新 `待提纯 / 有追更 / 已融合` 状态。
6. **冷门垂直行业定制模具与断点续传批处理**：用户输入任意小众行业提取诉求 → 一键生成专属 `{domain_dir}/_domain_lens.md`（支持网页直接微调保存）→ 对多篇语料启动模式 A 分批提纯（弹框确认预估 Token 与费用上限）→ 每批落盘 checkpoint 至 `./user_data/tmp/checkpoints/` → 遭遇断网或 `HTTP 429` 后重跑自动从断点续传，不重复计费已完成批次。
