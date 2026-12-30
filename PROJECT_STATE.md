# PROJECT_STATE · YB-Distill (`v1.0.2`)

- **项目名称**：`YB-Distill`（元宝视频知识蒸馏工坊）
- **出品方**：`D² Lab` (`328608614+D2-Lab7@users.noreply.github.com`)
- **当前版本**：`v1.0.2`（公开仓库 `D2-Lab7/YB-Distill`，`visibility: PUBLIC`，`Latest` Release 已发布）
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
