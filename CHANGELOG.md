# 更新日志（Changelog）

本文件记录 **YB-Distill（元宝视频知识蒸馏工坊 · D² Lab 出品）** 的重要版本改动。

## [1.1.5] - 2027-01-02

### YouTube 原生自动字幕秒提修复 + 持久化 CUDA 12 一键加速 + 实时百分比进度条闭环
- **YouTube 原生自动字幕无 `tlang=` 精准放行与中文单字空格清洗（`adapters/youtube/adapter.py` / `parser.py`）**：
  - 修复 `_select_single_auto_sub_lang()` 过度拒绝问题：在 `automatic_captions` 中过滤有效字幕格式（`vtt`/`srv3`/`ttml`/`json3`），严格拦截任何含 `tlang=` 参数的跨语种机器翻译轨与复合翻译键（`v1.1.4 P1-01` 法语防误译用例全部通过），同时按严格 BCP-47 标签精确放行 `zh-Hans`/`zh-Hant`/`zh-TW`/`en-GB`/`pt-BR`/`es-419` 及 `*-orig` 原生母语轨；即使视频 `language` 为空且无 `*-orig` 后缀，也能优先提取原生自动字幕直通免下原片；
  - 新增 `normalize_cjk_caption_spacing()`，自动合并中日韩相邻汉字之间的冗余单空格（保留英文、数字与全角字符边界及时间轴），消除华语自动字幕字距乱象并显著节省 Token。
- **持久化 `user_data/cache/cuda12_runtime/bin` 一键显卡加速（`cuda_runtime.py` / `hardware.py` / `whisper_engine.py` / `web/app.py`）**：
  - 针对 Windows 下 `CTranslate2` 通过 Win32 `LoadLibrary()` 加载动态库的机制，在导入 `ctranslate2`/`faster_whisper` 之前（及在线安装完成后）对 `user_data/cache/cuda12_runtime/bin` 执行 `assert_no_reparse_point` 与清单校验，前置注入进程 `os.environ["PATH"]` 并调用 `os.add_dll_directory()`；
  - 新增 `GET /api/system/cuda-runtime/status` 与 `POST /api/system/cuda-runtime/install`：从清华 PEP 691 Simple JSON / 阿里镜像（回退官方 `pypi.org`）按需获取 `nvidia-cublas-cu12`（`>= 12.0.0`）与 `nvidia-cudnn-cu12`（`>= 9.10.0`）官方 `win_amd64` wheel，**强制校验 SHA-256 与上游元数据一致**，仅提取 `.dll` 与 NVIDIA 许可文本并采用事务级原子切换与异常回滚落盘 `user_data/cache/cuda12_runtime/`（后续覆盖升级永久保留，基础安装包保持 57 个锁定依赖且 `< 400 MB`）；
  - 安装任务纳入 `ActiveWorkRegistry`（扩展至 7 类作业），对外硬件状态字典移除绝对路径字段；顶栏 `#chipGpu` 在检测到 NVIDIA 显卡但未就绪运行库时提示 `CPU 模式（可开启显卡加速）` 并直跳设置页第 3 栏，就绪后即显示 `CUDA · RTX 4060 Ti` 等显卡短型号；纯 CPU 设备选择 `large-v3-turbo` 时温和提示可改用 `small` 提速。
- **`yt-dlp` 最小音频流选流、并发分片与 `web_embedded` 快路径（`adapters/youtube/adapter.py`）**：
  - `audio_only` 升级为 `ba[ext=m4a]/ba[ext=webm]/ba/w[acodec!=none]/b`，在 SABR 仅提供合并流时自动选中最小带音轨流（16 分钟视频下载体积由 542 MiB 降至约 19 MiB），叠加 `--newline --concurrent-fragments 8 --socket-timeout 15 --retries 3 --fragment-retries 3`；
  - 在无 Cookie 免登回退 TTL（`180s`）有效期内优先直连 `web_embedded` 单客户端，失败时自动单次回退至完整 `web_embedded,android_vr,ios,mweb,tv` 列表，大幅缩短多条批量请求等待耗时（实测 4m43s 视频下载由 `69.73s` 降至 `22.34s`）。
- **下载 / 模型 / 转写实时百分比进度条与清除残留扫描文案（`job_engine.py` / `whisper_engine.py` / `app.js` / `i18n.js`）**：
  - 实时解析 `yt-dlp --newline` 下载进度（忽略 `< 256 KB` 的 `m3u8` 清单文件防提前跳变至 `100%`）、监控 `user_data/cache/models` 首次下载字节增长，并按 `faster-whisper` 逐段 `segment.end / duration` 刷新实时百分比与显卡标签；
  - 内存级高频单调递增进度通过 `active_item_progress_pct` / `active_item_detail` 透传（SQLite 仅在阶段切换时写入），批次进度条按 `((已完成 + 当前百分比/100) / 总条数) * 100%` 平滑推进，并在主页扫描结束后立即清除残留的「正在扫描博主主页作品...」文案。
- **审计与实测结论**：经 Codex 独立只读审计（0 P0 / 3 P1 / 7 P2 / 3 P3），全部 P1/P2 及 P3-01/P3-03 当轮修净并补齐确定性回归测试；宿主机全量 `pytest` `481 passed`（`PYC_COUNT=0`）；打包版剥离外部 `PATH` 实测识别 `CUDA · RTX 4060 Ti`（`float16`），`G0KyXGaFbXY` 原生字幕直通 `51.44s`（`15,216` 字，零单字空格乱象），`@Topbook` 连续 3 条（含 16m07s 长视频，免登 `web_embedded` 无字幕轨走 GPU Whisper）`198.11s` 全胜落盘（`3/3`、`0` 失败、`0` 挂起），热缓存单条 GPU `large-v3-turbo` 推理 4m43s 视频约 `11–13s`、6m49s 视频约 `6.4s`；Gate 4 双模式与 Gate 5 六步全生命周期（含 `v1.1.4 -> v1.1.5` 真跨版升级）均 `ALL_PASS`。

## [1.1.4] - 2027-01-01

### YouTube 两阶段字幕直通 + 失效 Cookie 无感免登回退 + 音视频分流与纯画面升级 + Whisper 阶段与超时韧性
- **YouTube 两阶段精准单轨字幕提取（根治 `HTTP 429` 自动翻译风暴）**：
  - Pass 1 仅拉取人工高质量字幕（`--write-subs --write-info-json`），彻底消除同时传 `--write-auto-subs` 与宽通配符触发跨语种自动翻译轨 `HTTP 429` 并丢弃已落盘主 VTT 的问题；同调用若副语种报错（`rc=1`）仍保留并按优先级逐个解析已落盘的有效主 VTT；
  - Pass 2（仅当无人工字幕时）解析 `info.json` 严格剔除复合翻译键及含 `tlang=` 查询参数的翻译 URL，优先拉取唯一 1 条原生 `*-orig` 自动字幕（`info.json` 损坏按 Fail-Loud 返回 `parse_failed`）。
- **失效/轮换 `cookies.txt` 隔离副本防污染与 `web_embedded` 无感免登回退**：
  - 向 `yt-dlp` 仅传递临时隔离副本（创建失败按 `YT_COOKIE_SNAPSHOT_FAILED` Fail-Loud 拦截，严禁直传正式凭证文件），防止 `yt-dlp` 退出回写 Set-Cookie 篡改 SHA-256 而导致 `mark_expired()` 静默失效；
  - 健康状态判定仅扫描可信 `stderr`（绝不误扫频道列表或元数据 JSON 正文）；检出浏览器轮换失效（`cookies are no longer valid` / `rotated in the browser`）时立即诚实标记 `expired` 并跳过后续失效凭证发送，同时自动以无 Cookie + `youtube:player_client=web_embedded,android_vr,ios,mweb,tv` 回退重试 1 次，免登无感捕获公开视频（实网已验证在旧凭证失效与无凭证条件下均可稳定抓取字幕与媒体流）；
  - 独立检测 `rc=0` 软认证警告（含与 JS 运行时告警混合出现、分页空响应及媒体零产物场景），严禁误判为 `no_tracks` 而盲进 `download_media` 二次撞墙。
- **错误摘要 `ERROR:` 优先与敏感参数脱敏增强**：重构 `_build_priority_error_summary()` 将显式 `ERROR:`、认证警告、关键警告与普通警告独立分层去重并限制单行长度，保留头部真实报错原因；`security.py` 增补 URL `pot`/`sig`/`lsig`/`signature`/`auth` 查询参数与 JSON 复数 `"cookies"` 字段脱敏规则。
- **媒体选流分流与纯音轨 `visual_only` 自动升级视频流**：`download_media` 按需求切换 `audio_only=True`（`ba[ext=m4a]/ba/b`）与合并视频流（`bv*[ext=mp4]+ba[ext=m4a]/bv*+ba/b --merge-output-format mp4`），严格过滤 `.f137.mp4` 等中间分轨文件；当纯音轨经 Whisper 判定为低人声 `visual_only` 时，抛出 `VisualOnlyNeedsVideoError` 由任务引擎自动补下完整视频流提取关键画面帧并归档原片，杜绝空内容静默入库。
- **Whisper 首次下载超时预算、停滞保护与实时阶段透传**：无外部硬截止时为未缓存模型额外预留 `600s` 下载窗口并按目标模型缓存目录增长动态续期，下载期停滞保护不再受限于音频时长 `> 600s`，`auto` 运行时 CUDA 回退 CPU 后自动按 CPU 预算延展推理时间；`ActiveWorkRegistry`、`/api/system/status` 与 `/api/jobs/{job_id}` 排除 `dispatch:` 占位项并透传 `active_item_stage`/`active_model_id`，前端批量进度条与 `i18n.js` 完整对称展示 `subtitle_fetch`/`media_download`/`asr_transcribe`/`visual_extract`/`whisper_downloading`/`publishing` 等实时子阶段。

## [1.1.3] - 2027-01-01

### YouTube 流解密修复（内置 Deno 与 `yt-dlp-ejs`）+ 脱敏运行日志 + 原生诊断包另存为 + CUDA 动态库自动降级保护
- **内置 `yt-dlp-ejs==0.9.0` 与官方 `Deno v2.9.10`（`app/bin/deno.exe` + `app/licenses/DENO_LICENSE.txt`）**：在含中文与空格的 Windows 净室路径下对比实测 `QuickJS-ng v0.19.0`（纯求解 `6.332s`，超 3s 阈值）与 `Deno v2.9.10`（纯求解 `0.747s`，零警告零截断、结果逐字符一致），最终锁定 `Deno v2.9.10`（MIT 许可）并随包交付完整许可文本。`paths.py` 新增 `resolve_js_runtime()` 与单键 canonical `PATH` 注入 `build_subprocess_env_with_bin()`；`YouTubeAdapter.build_ytdlp_base_args()` 始终显式传入 `--no-js-runtimes`（防内置运行时缺失时静默启用宿主机运行时），命中内置运行时时追加 `--js-runtimes deno:<path>`；`fetch_subtitles_via_ytdlp()` 新增 `--ignore-no-formats-error` 实现有字幕视频直通防误杀。
- **修复三处吞错链、持久化脱敏运行日志与精细错误分类**：
  - 新增 `configure_runtime_file_logging()`（UTF-8 `RotatingFileHandler`，`5 MB x 3` -> `user_data/logs/app_runtime.log`）与不破坏 `%s` 格式模板和共享 `LogRecord` 的 `ScrubbingFormatter`（覆盖 traceback、JSON 引号键、完整 `Cookie`/`Set-Cookie` Header、`__Secure-[13]PSIDTS/CC`、`socks4/4a/5/5h` 代理密码、HTTP/WS CDP 地址与含空格 OS 用户名）；
  - 新增 `StructuredPlatformError`（携带 `error_code` / `error_class` / `raw_excerpt`），避免中文排障提示包装后二次错判；`job_engine.py` 在 `subtitle_fetch` / `media_download` / `asr_transcribe` / `visual_extract` 阶段同步回写 `capture_job_items.last_stage` 并在异常捕获时调用脱敏 `logger.exception`；
  - `error_classifier.py` 新增 `ErrorClass.ITEM_RETRYABLE`、`YT_FORMAT_UNAVAILABLE`、`CUDA_RUNTIME_MISSING` 与分级 `YT_JS_CHALLENGE_FAILED`（仅在运行时/`yt-dlp-ejs` 整体缺失或全部 JSC Provider 不可用时判 `SYSTEM_FATAL`，单条视频 `n challenge` 警告或 `Requested format is not available` 仅标记单条失败并清零瞬态熔断连续计数，绝不误停同批次后续 `pending` 视频）；前端战报明细与最近采集记录均优先展示中英本地化说明与简短脱敏摘要，告别裸显 `UNCLASSIFIED_ERROR`。
- **脱敏诊断包接入桌面原生另存为 + 内存直返零临时文件残留 + 诊断内容增强**：`DesktopBridge.save_export_file("diagnostics")` 弹出 Windows 原生 `SaveFileDialog`（取消返回 `saved=False, cancelled=True` 且前端静默不误弹 Toast，不依赖语料库目录在线），HTTP `/api/diagnostics/export` 改为纯内存 `Response` 直返（零 `tmp` 临时 zip 泄漏，且允许恢复态带鉴权导出），启动恢复同步清理历史遗留 `diagnostics_redacted_*.zip`；诊断包新增脱敏 `app_runtime.log` 与只读 `recent_failures.json`（最近 20 条失败任务/条目，含 `last_stage`、`error_class`、`error_code`），并在 Python 对象层脱敏且自检所有 JSON/YAML 成员可解析。
- **顶栏显卡短型号直观展示与 `auto` 模式缺 CUDA 12 动态库自动回退 CPU**：`hardware.py` 新增 `format_gpu_short_name()`（如 `RTX 4060 Ti`）、`CUDA_PATH`/`cublas64_12.dll` 可信目录探测、`cuda_compute_type` 一致性校验与 `record_cuda_runtime_fallback()`（300s 短期状态记忆）；`whisper_engine.py` 复用统一的 `is_cuda_runtime_dll_error`（覆盖 `cublas(Lt)64_12`、`cudnn_ops/cnn/adv/graph/heuristic64_[89]`、`cudart64_12`、`nvrtc64_12`），`auto` 模式缺失运行库或运行时异常平滑降级至 `cpu (int8)` 完成转写，强制 `cuda` 模式按 Fail-Loud 返回 `CUDA_RUNTIME_MISSING`；顶栏 `#chipGpu` 限宽防折行防溢出，`tokens.css` 严格 `0 diff`。
- **锁定依赖与发布门禁升级**：`scripts/portable_build_lock.json` 由 56 包有序扩至 57 包（唯一新增 `yt-dlp-ejs==0.9.0`）并新增 `Deno v2.9.10` 二进制与 `DENO_LICENSE.txt` 双重 SHA-256 及版本锁定；`verify_portable_cleanroom.ps1` 新增强制 EJS / Deno / `[jsc] available` 净室探测（异步读取防阻塞）；`build_installer.ps1` 与 `THIRD_PARTY_NOTICES.md` 同步更新并补充对应 FFmpeg 提交源码链接。经 Codex 独立只读审计（检出 0 P0 / 4 P1 / 11 P2 / 4 P3，已当轮全部修净并补齐确定性回归测试），宿主机全量 `pytest` `463 passed`（0 `.pyc`），Gate 4 双模式与 Gate 5 沙盒 6 步（含 `v1.1.2 -> v1.1.3` 跨版升级）均 `ALL_PASS`。

## [1.1.2] - 2027-01-01

### YouTube 双通道登录引导闭环（通行密钥绕过 + 插件直达 + 导入防呆与自动续跑）
- **`cookies.txt` 五级精准诊断与坏文件防覆盖（`browser_auth.py` / `desktop_bridge.py` / `web/app.py`）**：HTTP 上传（JSON/multipart，兼容区分 0 字节文件段与缺失文件段）与桌面原生文件框统一收敛至共享入口 `validate_youtube_cookies_bytes()` / `import_verified_youtube_cookies_bytes()`，依次按 `COOKIES_EMPTY_FILE`、`COOKIES_TOO_LARGE`、`COOKIES_JSON_FORMAT`（误选 JSON 导出）、`COOKIES_INVALID_NETSCAPE`（非标准 7 列 Netscape 或二进制/非 UTF-8）、`COOKIES_NO_YOUTUBE_DOMAIN`（误在扩展商店等非 YouTube 标签页导出）、`COOKIES_MISSING_LOGIN_SESSION`（仅游客或已过期登录态，复用与 `browser_auth.py` 同源的 7 个登录态 Cookie 集合）分级 Fail-Loud 返回结构化 `error_code` / `code` 与中英双语人话指引，且校验失败绝不覆盖既有有效 `cookies.txt`。合法文件（兼容 `Get cookies.txt LOCALLY` 的 `0` 会话过期列与 `#HttpOnly_`）经 `save_verified_cookies()` 原子落盘并刷新 `cookie_health="valid"` / `verification_required=False`，日志与错误信息零 Cookie 明文泄露。
- **重构「YouTube 连接与登录管理」弹窗（取消 `<details>` 折叠隐藏）**：默认并列展示方式一（弹窗直接登录）与方式二（从日常已登录浏览器导出），顶部一句话总说明清晰界定免登直采与按需配置边界；弹窗主体适配 `1400×920` 与 `1366×768` 等小屏并保留 `6px` 细滚动保护，主界面零横向溢出。
- **方式一动态防卡死分流条**：打开隔离登录窗后或同步失败时自动提示 Google「通行密钥（Passkey）」/「`g.co/sc` 安全码」绕过指引，并附一键「关闭登录窗」（调用 `POST /api/youtube/browser/close`），引导用户无缝切至方式二。
- **方式二插件直达与导入自动续跑**：内置 `Get cookies.txt LOCALLY` 官方 Chrome 应用店直达按钮（经 `open_external_url` 安全打开，注明 Edge 点「获取」即可安装）及带降级回退的「复制插件网址」按钮，并直白写明「导出后顺手关掉 YouTube 标签页（勿点退出账号）」保鲜技巧。存在 YouTube `paused_auth` 挂起批次时，主按钮自动升级为「导入 cookies.txt 并继续采集」，复用冻结 `job_id` / `execution_gen` / `expected_status` 校验，导入成功后自动关弹窗并续跑。
- **随包与门面文档同步**：同步更新离线使用手册（`#manualDrawer` Q4）、随包 `首次使用必读（1分钟上手）.txt`、双语 `README` 与 `docs/ARCHITECTURE.md`；`tokens.css` 严格 `0 diff`，`scripts/portable_build_lock.json` 保持 56 个锁定包不变。

## [1.1.1] - 2026-12-31

### YouTube 原生隔离浏览器弹窗登录、链接防呆与体验闭环
- **YouTube 原生隔离浏览器弹窗登录（`YouTubeBrowserAuthManager`）**：纯标准库直连本机回环 `127.0.0.1` CDP（零 Playwright、零 `--enable-automation`、零 `Runtime.enable` / `Page.enable`、强制绕过系统代理并校验回环端口，零新增第三方 pip 依赖，`scripts/portable_build_lock.json` 保持 56 包不变）。支持一键拉起原生 `msedge.exe`（回退 `chrome.exe`）隔离目录 `user_data/.local_profile/youtube_browser` 并同步继承 `youtube_proxy`；点击同步后单次 `Storage.getCookies` 提取并按 `MozillaCookieJar` / `YoutubeDLCookieJar` 双兼容规范（会话 Cookie 过期列写空串 `""`）原子落盘，随后自动发送 `Browser.close` 并确认进程退出以防后台轮换 Cookie 失效。
- **全链路安全与状态一致性加固**：`security.py` 增补回环 WebSocket / 调试端口及 YouTube 登录态 Cookie 脱敏规则；`StateDB.readonly_connection()` 采用 `?mode=ro` + `PRAGMA query_only=ON` 供只读状态查询；`save_verified_cookies()` 强化备份失败阻断、`_cas()` 返回值校验与回滚 Fail-Loud；`clear_auth()` / `_wipe_profile_dir()` 与 `sync()` 通过操作锁和 `_session_gen` 串行隔离，避免并发误报与目录残留；`close()` 接入桌面两阶段关窗、`server.py` 停机与一键清除凭证。
- **中文频道 URL 解码与 `TARGET_KIND_MISMATCH` 智能切页**：双平台 URL 解析器对百分号编码路径安全解码并保持规范 URL 幂等（保留可读中文 `creator_slug`）；单条/主页接口对严格 `job_kind`/`target_kind` 参数独立校验，在链接合法但模式贴反时返回结构化 `TARGET_KIND_MISMATCH` 与推荐目标模式，前端提供一键切页带入并清除错误。
- **4 处真机体验打磨**：
  - 重构「YouTube 连接与登录管理」弹窗：代理测速 + 默认展开的浏览器弹窗登录主流程（含待验证挂起任务自动升级「同步并继续采集」），`cookies.txt` 手动导入与清除收敛至默认折叠的 `<details>` 高级备用区；
  - 批次战报与黄条新增平台直达按钮（`去登录 / 验证 YouTube`、`打开抖音扫码 / 验证窗口`），弹窗打开时冻结目标批次 `execution_gen`，`resume` 接口原子校验 `expected_status` / `expected_execution_gen` 防串单；修复点击继续按钮时误传 `PointerEvent` 的问题；
  - 移除参数校验失败与 `4xx` 请求残留的假进度条，运行中无精确总量阶段改用确定性不定进度条（`.progress-fill.indeterminate`）；
  - 未完成条目（`status !== 'completed'`）交付形态统一显示 `—`（不再误显示为 `仅文稿（历史记录）`），并在记录表中按状态隐藏无效的 `补下原片 / 重提画面 / 移动` 操作按钮，同步补齐输入框下方、欢迎弹窗与使用手册中的双平台免登直采预期说明。
- **审计闭环说明**：经 3 轮 Codex 独立只读审计（R1 → R2 → R3，已达 2+1 轮硬上限），R3 检出 `0 P0 / 0 P1 / 1 P2 / 0 P3`（`_wipe_profile_dir()` 捕获 `FileNotFoundError` 时需复查根目录是否仍存在），已补齐 3 行修复及确定性回归测试 `test_r3_p2_01_wipe_profile_fnf_child_keeps_retrying_and_returns_409`。
- **双形态正式包与安装器兼容**：产出 `YB-Distill-v1.1.1-win64-setup.exe`（标准向导安装版）与 `YB-Distill-v1.1.1-win64-portable.zip`（免安装绿色便携版）；`scripts/installer.iss` 运行态占用检测及 `/KEEPUSERDATA=1` / `/WIPEUSERDATA=1` 卸载逻辑已完整兼容 `user_data/.local_profile/youtube_browser` 目录与 `FILE_ATTRIBUTE_REPARSE_POINT` 重解析点防越界保护。

## [1.1.0] - 2026-12-31

### 独立桌面程序化与工业级批量容错引擎重构
- **独立 Windows 桌面窗口（`pywebview==6.1` + WebView2）**：新增 `desktop.py`、`desktop_bridge.py`、`desktop_tray.py`、`window_state.py`。启动默认拉起独立桌面程序窗口（不再打开系统浏览器标签页），启用 Per-Monitor V2 DPI 感知、`AppUserModelID` 任务栏独立归组与元宝图标；支持 `--headless-server` / `CF_HEADLESS_SERVER=1` 预检前分流兼容命令行与自动化测试。
- **黄金 `1400×920` DPI 自适应窗口与首屏零废滚动条桌面壳**：`window_state.py` 升级至 `SCHEMA_VERSION = 3`（自动淘汰旧版偏小窗口并按工作区 `rcWork` 居中重算，兼容 `pywebview==6.1` DIP 预补偿），固定顶栏与页签栏并由 `.workspace-scroll` 独立承载内容滚动，配套极简 6px 桌面滚动条与紧凑表单布局。
- **空白占位页初始化屏障与端口级会话令牌（P2-05 / P2-06）**：先以空白本地 HTML 建窗，待 `CoreWebView2` 就绪后在 STA 线程解除默认 `NewWindowRequested` 并挂载唯一 `DesktopNavigationGuard`（仅放行本地同源端口，外部 `http/https` 单次交系统默认浏览器，拦截 `file:/javascript:/data:` 等），再签发一次性 `<boot_ticket>`（TTL=30s）授权导航；写请求强制 `Host` 端口校验 + 内存级 `X-YB-Session-Token`。
- **两阶段关闭状态机、系统托盘与 `DRAIN_BLOCKED` 守卫（P0-03）**：复用 WinForms STA `NotifyIcon`（文案硬截断 `<= 63` 字符）。关闭窗口时通过 `ActiveWorkRegistry.try_begin_shutdown_if_idle()` 原子覆盖全部 6 类在途作业（采集/单条/补下/单条蒸馏/批量蒸馏/融合），运行态弹中英三选一；超时未排空进入 `DRAIN_BLOCKED`，严禁提前释放锁或删除运行文件。
- **原生桥接对话框**：实现 `pick_directory`、`pick_youtube_cookies_file`、`save_export_file`（先弹 `SaveFileDialog`，取消零开销；确认后后台生成并 `.tmp -> fsync -> os.replace` 原子落盘）、带全链路重解析点校验的 `reveal_in_explorer`、`open_external_url` 以及扩展卡槽 `pick_local_media_files`。
- **异步两层批量采集引擎与原子数据层（Stage 3A）**：升级 SQLite `user_version = 2`（`works` 41 列 + `capture_jobs` + `capture_job_items` + `publish_journal` 全产物原子发布日志）；四分支原子迁移与提交后恢复隔离；Win32 挂起态 Job Object 进程树强杀与句柄未关前权威归零；四级错误分类与 YouTube 三态凭证健康解耦（bot 验证不污染 `cookie_health`）；启动 4 步崩溃自愈与旧 `suspended_task.json` 无损重建。
- **批次战报与失败补抓闭环（Stage 3B UI）**：新增 5 项 KPI 批次战报摘要卡、条目明细展开与人话原因说明、暂停/继续/终止/归档/重建剩余项操作、状态筛选胶囊（全部 / 可重试失败 / 已跳过受限）、单条重试与专题级一键补抓失败项（含复查首映选项），以及明确的交付形态标签；顶栏 YouTube 状态胶囊联动真实三态健康度。
- **构建与净室脚本升级**：版本号收口至 `app/corpus_factory/__init__.py::__version__` 单一权威源；锁定依赖从 49 升至 56 包并新增 `SQLite FTS5` 必检；C# `YB-Distill.exe` 启动器实装 WebView2 四段版本校验（`ExitCode=10`）、旧版存活拦截（`ExitCode=11`）、单实例唤醒与 200ms Timer 非阻塞启动提示窗；`yt_dlp_shim.cs` 移除 3s 盲退改为完整排空至 EOF。
- **双语门面文档补齐**：`README.md` 与 `README_EN.md` 补齐全部 5 项专题硬约束（含「防迎合式脑补」与「`[YYYY-MM]` 时效年份锚定」）。
- **Inno Setup 6 标准向导安装包（`setup.exe`）与双包发布**：新增 `scripts/installer.iss`、`scripts/installer_zh_CN.isl`（UTF-8 with BOM 中英双语向导）、`scripts/build_installer.ps1`、`scripts/verify_installer_cleanroom.ps1` 与 `tests/test_installer_contract.py`。基于 Inno Setup 6.7.4 便携编译产出 `YB-Distill-v1.1.0-win64-setup.exe`（`312.47 MB`，无 UAC `PrivilegesRequired=lowest`，支持目录写权限预检、运行态 `.data_dir.lock` / `.webview2_profile.lock` 防覆盖拦截与 `5000 ms` WebView2 句柄释放等待、`/NOICONS` 开始菜单守卫、覆盖升级保 `user_data/`、`KEEPUSERDATA` / `WIPEUSERDATA` 双模式安全卸载及 `FILE_ATTRIBUTE_REPARSE_POINT` 目录联接防越界误删），通过 Gate 5 五步全生命周期净室验收（`ALL_PASS`）。

## [1.0.2] - 2026-12-30

### 紧急修复与稳定性加固
- **根治挂起验证死锁（严格区分「用户主动停止」与「真实平台验证挂起」）**：将 `VerificationRequiredError` 上移至 `adapters/base.py` 统一源，仅在适配器真实抛出该异常时才允许写入 `user_data/tmp/suspended_task.json`；用户点击急停（`POST /api/tasks/stop`）、`InterruptedError` 或普通异常（`RuntimeError`）严禁落盘挂起文件，且急停时同步原子清理已存在的 `suspended_task.json`。
- **新增「放弃此任务」逃生口并修复「完成后点此继续」死循环**：后端新增 `DELETE /api/tasks/suspended` 与 `POST /api/tasks/suspended/clear` 原子删除挂起文件并复位 `stop_event` 与运行态；前端黄色挂起提示条清晰展示所属平台（抖音 / YouTube）、目标链接/博主及具体原因，并列「放弃此任务」按钮；`POST /api/tasks/resume` 恢复前强制清除残留 `stop_event` 并校验上下文合法性，遇到损坏 JSON、残缺参数、超 7 天过期或旧版「任务已被用户停止」假挂起时自动清理并返回明确提示（`SUSPENDED_CONTEXT_INVALID`）。
- **按真实平台精准分流验证动作**：抖音挂起点击「打开验证窗口」优先导航至触发风控的实际博主主页或单条视频 URL，并明确提示滑块/登录操作指引；YouTube 触发人机校验/登录限制时抛出 `VerificationRequiredError` 并落盘 `platform="youtube"`，点击验证直接打开前端「YouTube 连接与凭证管理」弹窗核对代理连通性或更新 `cookies.txt`，严禁弹出抖音浏览器窗口。
- **移除 Windows 桌面端 `--no-sandbox` 警告**：新增 `build_browser_launch_options()`，在 Windows 及普通桌面环境显式启用 `chromium_sandbox=True` 并移除/屏蔽 `--no-sandbox` 与 `--disable-setuid-sandbox`（仅非 Windows 的 Linux root/容器环境按需附加），消除 Edge 顶部不受支持的命令行标志安全横幅。
- **静态资源缓存刷新与专项回归测试**：前端 `?v=1.0.2` 同步更新，新增 `tests/test_v1_0_2_bugfixes.py` 覆盖 5 项确定性回归并扩展 Playwright 真浏览器测试验证 YouTube 分流、放弃持久性与零控制台错误。

## [1.0.1] - 2026-12-28

### 修复与体验防复发加固
- **根治首次欢迎弹窗（Onboarding Modal）排版错位与遮挡**：将中英语言切换键 `中文 / EN` 拆至弹窗顶部独立右对齐轻量栏（`width: auto; flex: 0 0 auto; white-space: nowrap;`），彻底与下方标题物理隔离；锁死下方 `200px × 200px` 元宝主图与右侧文字区双栏网格（窄屏 `<= 680px` 自动切为单列上下排布），弹窗限定 `width: min(92vw, 780px); max-height: 90vh;`，消除标题遮挡与正文窄列竖折。
- **全弹窗与抽屉样式加固**：为所有 `.modal-card` / `.modal-card.wide` / `.drawer-body` 补齐 `overflow-x: hidden` 与视口自适应宽度，为弹窗与工具行内联按钮锁定 `flex: 0 0 auto; white-space: nowrap;`，并修复陈旧派生提示 `.stale-badge` / `.stale-banner` 的设计令牌引用。
- **防旧版静态资源缓存残留**：为 `index.html` 中引用的 `tokens.css` / `styles.css` / `i18n.js` / `app.js` 附加 `?v=1.0.1` 查询串，并在后端为 `/` 与 `/static/*` 响应头统一设置 `Cache-Control: no-cache`，确保从 `v1.0.0` 覆盖 `app/` 升级的用户刷新即生效。
- **Playwright 双语几何防复发门禁**：新增 `1280×800` 与 `1920×1080` 双视口、中英双语欢迎弹窗几何断言（语言按钮宽度 `<= 120px` 且与标题零重叠、标题 `h2` 与简介 `p` 宽度 `>= 320px`、全页面与所有弹窗零横向滚动条溢出）。
- **文档下载链接对齐**：双语 README 版本徽章更新为 `v1.0.1`，便携包下载入口统一指向 `releases/latest`。

## [1.0.0] - 2026-12-28

### 双盲终版收口与 P0 数据/蒸馏可靠性修复
- **全链路注入 11 套深加工专题规则 + 防脑补与时效锚定**：免 API 四类指令与 API 单条/批量/增量/全量汇总统一调用 `render_rule_markdown()` 注入完整规则正文，并强制加入「原片未提供 / Not provided in source」防脑补约束与 `[YYYY-MM]` 时效年份锚定。
- **免 API 单条精拆精确绑定与 `_singles` 状态同步**：「复制指令」与「API 自动蒸馏」共用单条作品选择器，生成指令时自动写入精确 `work_uid`、初稿路径、关键帧目录、模态、拆解重点/备注与 `_singles/distilled/` 输出模板；「刷新知识库状态」同步扫描 `_singles/` 目录落盘状态。
- **API 输出截断（`finish_reason`）Fail-Loud 硬拦截**：默认输出上限提升至 `4096` tokens（全量总库 `6144`），严格校验 `length` / `max_tokens` / `content_filter` 与未闭合代码块；截断时如实记录已耗费用，严禁标记批次完成或推进 `_fusion_state.yaml` 水位线。
- **超 35 条作品动态分批预算修复**：补齐真实 `total_chars` 与视觉拼图数估算，所有创作者（含超过 35 条的大号）均同时受「用户设定每批条数（1–10 条）」与「单批字符/视觉拼图上限」双重约束切批。
- **YouTube 频道批量字幕直通 + 历史补抓配额修正**：YouTube 批量采集优先拉取原生/高质量自动字幕跳过下载与 Whisper；「补抓早期历史作品」配合条数上限 `N` 仅统计本次新增/补齐作品，跳过已完成作品不消耗配额。
- **急停续跑与体验加固**：重启蒸馏/采集前自动重置 `stop_event` 防秒停；知识库 Markdown 渲染器完整保留围栏代码块缩进与空行；`本地热测启动.bat` 与 `run_dev.bat` 严格通过 `/api/health` 或实例锁确认自身进程后再平滑重启，端口冲突自动顺延 `18766..18795` 绝不误杀外部 Python 进程。

### 核心体验与双语闭环
- **顶栏双平台胶囊与全站零 Unicode Emoji**：顶栏右侧紧凑集成 GPU 短胶囊、抖音/YouTube 连接与凭证管理弹窗（含 `cookies.txt` 3 步说明/导入/清除）、运行时急停按钮、使用手册、设置与 `中文 / EN` 切换；全站统一单色线性 SVG 与 8px 圆点状态灯，并设静态正则守卫。
- **中英双语零刷新界面与 11 套深加工专题**：词典 `zh-CN` / `en` 1:1 对齐；首次启动欢迎引导弹窗内嵌语言切换并按浏览器语言自动匹配默认语言；后端快照与增量日志解析同时兼容中英文标准二级标题；首项新增默认兜底 `通用干货与随手收藏 / General Knowledge & Inbox`，并支持「专题管理」（重命名/排序/隐藏/安全删除）。
- **双档 Agent 投喂知识包与陈旧派生标记**：修复全量总库之后增量汇总被漏导的问题，新增「来源作品索引表」、「精简规则包 / 完整资料包」双档导出与实时文档数/字符数/Token 预估；移动或删除已引用源素材时自动将对应博主卡与总库标记为「来源有变更 · 建议重提」。
- **效率与安全抛光**：采集完成提供「查看初稿 / 复制本条蒸馏指令 / 立即 API 精拆」快捷接力；新建自定义专题自动预填 5 条通用约束规则骨架；设置页 API Key 改为 `password` 掩码输入框并配单色 SVG 显隐切换；更新双语 README 开发者源码运行指南与隐私边界说明。
- **Windows x64 免安装便携包**：`YB-Distill-v1.0.0-win64-portable.zip` 与 `.sha256`（含 `YB-Distill.exe`、`首次使用必读（1分钟上手）.txt`、`README.md`、`README_EN.md`、`app/`、`user_data/`），全程 `-B` 禁 `.pyc` 并通过中文空格路径净室验收。
