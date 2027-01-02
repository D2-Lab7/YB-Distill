<div align="center">
  <img src="docs/assets/yb_hero.jpg" alt="YB-Distill mascot Yuanbao" width="320" />
  <h1>YB-Distill</h1>
  <p><strong><a href="./README.md">简体中文</a> | English</strong></p>
  <p><strong>Turn hours of Douyin &amp; YouTube videos into crisp, citation-backed Markdown knowledge packs—for fast human reading and AI Agents.</strong></p>
  <p>
    <img alt="Version" src="https://img.shields.io/badge/version-v1.1.5-1D74D8?style=flat-square" />
    <img alt="Platform" src="https://img.shields.io/badge/platform-Windows%2010%2F11%20x64-231E1C?style=flat-square" />
    <img alt="License" src="https://img.shields.io/badge/license-MIT%20%2B%20Anti--Anthropic-B4690E?style=flat-square" />
    <img alt="Local-First" src="https://img.shields.io/badge/privacy-Local--First%20·%20Zero%20Telemetry-177A48?style=flat-square" />
  </p>
  <p>
    <a href="https://github.com/D2-Lab7/YB-Distill/releases/latest"><strong>Download Windows Setup / Portable</strong></a>
    &nbsp;·&nbsp;
    <a href="docs/ARCHITECTURE.md">Architecture</a>
    &nbsp;·&nbsp;
    <a href="docs/UI_DESIGN_SYSTEM.md">UI Design System</a>
    &nbsp;·&nbsp;
    <a href="THIRD_PARTY_NOTICES.md">Third-Party Notices</a>
  </p>
</div>

---

![YB-Distill Social Preview](docs/assets/social_preview.png)

## Two problems it solves

**YB-Distill** is a small local-first desktop app (`127.0.0.1` only) built to close two loops at once:

1. **Read three hours of video in three minutes.** Most long tutorials and podcasts bury ten useful points inside forty minutes of fluff. Screen-recorded demos are useless as plain transcripts because you cannot tell what button was clicked. Watching seven creators on the same topic leaves you with contradictory claims. YB-Distill strips filler, drops keyframe screenshots right beside the transcript, and separates observed facts from creator opinions.
2. **Give your AI Agents real domain grounding.** General-purpose LLMs love inventing confident nonsense in specialized niches. Harvest a dozen practitioners' channels into one topic, distill them into structured Markdown keeping exact numbers, flags, versions, thresholds, and redlines, and export a single clean **Agent Knowledge Pack (`.md`)** straight into your Agent's context or knowledge base.

It supports **Douyin** and **YouTube** (single video, image post, or full creator channel), switches cleanly between **Simplified Chinese and English** with zero reload, and sends zero telemetry anywhere.

---

## Screenshots

| 1. Capture (dual capsules + 5-KPI report + filters & delivery tags) | 2. Visual demo draft (aligned keyframes & structured metrics) |
| :---: | :---: |
| ![Capture](docs/assets/ui_overview.png) | ![Visual Demo](docs/assets/ui_visual_demo.png) |

| 3. Distill (Zero-API / API dual mode & live progress panel) | 4. Library reader & dual-tier Agent Pack token estimator |
| :---: | :---: |
| ![Distill](docs/assets/ui_dual_mode_distill.png) | ![Library](docs/assets/ui_library_reader.png) |

---

## 11 Deep-Processed Preset Topics &amp; Topic Management

All three workspace tabs share one synced active topic. It ships with **11 bilingual topics**, starting with a catch-all inbox:

1. General Knowledge &amp; Inbox (default fallback)
2. Coding &amp; AI Engineering
3. Finance, Research &amp; Business
4. E-Commerce &amp; Growth Marketing
5. Software UI &amp; Product Teardown
6. Tech Hardware &amp; Buying Guide
7. Workplace Skills &amp; Productivity
8. Exam Prep &amp; Language Learning
9. Recipes &amp; Culinary Guide
10. Fitness, Rehab &amp; Health
11. Humanities &amp; Deep Podcasts

Every built-in rule sheet enforces **5 hard constraints** instead of vague chapter summaries:
- **Preserve quantitative &amp; concrete anchors**: CLI flags, versions, financial metric formulas/thresholds, gram weights/temps/seconds, SKUs, price bands—no empty filler like "configure appropriately" or "manage risk carefully."
- **Hard fact vs. opinion separation**: split demonstrated results/data from creator theses, and explicitly record preconditions and failure boundaries.
- **Executable `Scenario -> Action -> Pitfall Redline` format**: structured so exported Agent packs drop directly into vertical Agent decision rules.
- **Anti-hallucination grounding (`Not provided in source`)**: whenever a video omits parameters, prerequisites, or outcomes, explicitly mark them as `Not provided in source` instead of guessing or fabricating.
- **`[YYYY-MM]` temporal anchoring**: time-sensitive conclusions (model versions, pricing, platform rules, policies) must carry a `[YYYY-MM]` publication year-month anchor.

Click **Manage** next to the topic selector to **rename** (display metadata only—slugs, files, and SQLite links never break), **pin/reorder**, **hide** unused built-in topics, or safely **delete** custom topics. Inside **Edit Rules**, built-in topics include a **Restore Default Rules** button.

---

## 4-Step Quick Start

### Step 1: Launch &amp; Platform Connections
- **Standard installer (recommended for most Windows users)**: download `YB-Distill-v1.1.5-win64-setup.exe` from [Releases](https://github.com/D2-Lab7/YB-Distill/releases/latest), run the wizard to pick any writable directory (no admin prompt, supports spaces and non-ASCII paths), create Desktop and Start Menu shortcuts, and uninstall cleanly via Windows Installed Apps or `unins000.exe`. In-place upgrades preserve `user_data/`; uninstall lets you keep (default) or permanently delete `user_data/` (custom external library folders are never touched).
- **Portable zip (USB / multi-instance)**: download `YB-Distill-v1.1.5-win64-portable.zip`, extract completely to a regular folder (do **not** double-click inside the archive preview window), and launch `YB-Distill.exe`. Both editions open a native desktop window powered by `pywebview + WebView2` with system tray background mode, native Save As (including scrubbed diagnostics `.zip`) / folder dialogs, bundled `yt-dlp-ejs` + `Deno` with two-pass native YouTube subtitle extraction (including CJK single-character space cleaning) and fast `web_embedded` fallback for rotated/expired cookies, plus smooth real-time percentage progress bars across download, model fetch, and ASR transcription. The base installer stays compact (`< 400 MB`); NVIDIA GPU users can enable **one-click CUDA 12 acceleration** in Settings (SHA-256 verified, persisted in `user_data/cache/cuda12_runtime/` across upgrades).
- **Source hot-test**: double-click `本地热测启动.bat` (or run `.\run_dev.bat`) at the repo root. It opens the standalone desktop window directly (or brings the existing instance to front). Pass `--restart` to gracefully restart when idle, or `--headless-server` for CLI/headless debugging.
- Two status capsules sit on the top right:
  - **Douyin capsule** (`Signed in` / `Guest`): single videos usually work logged-out; use the modal to open an isolated browser for QR login when batch-harvesting channels or hitting frequent captchas.
  - **YouTube capsule** (`Cookies` / `Direct`): public videos capture without signing in by default. When bot verification, age-restricted, or members-only access is triggered, the modal shows two side-by-side options upfront: (1) **Option 1 (Popup Sign-In)**—sign in once inside an isolated native browser window and sync (if Google forces a Passkey or `g.co/sc` prompt, a built-in bypass bar lets you close the popup and jump straight to Option 2); (2) **Option 2 (Daily Browser Export)**—direct link and copy-URL button for `Get cookies.txt LOCALLY` (Edge users click Get on the store page), export Netscape `.txt` from an open YouTube tab, close the tab without signing out, and import with staged validation and automatic paused-batch resume (stored strictly in local `user_data/.local_profile/`, excluded from diagnostics).

### Step 2: Capture &amp; Organize
- Paste a Douyin or YouTube URL (auto-detected). Toggle keyframe screenshots for software demos and slides. Channel batch capture runs on an **async two-layer fault-tolerant job engine** with **Pause / Resume / Cancel / Archive**, a **5-KPI Batch Report Card** (Discovered / Succeeded / Existing Skipped / Restricted Skipped / Retryable Failed), plain-language skip/failure reasons (members-only, age-restricted, upcoming premiere, subprocess timeout), status filter pills, single-item retry, one-click topic retry pool (with optional upcoming premiere recheck), and explicit delivery mode tags (`Direct Subtitle · No Video`, `Images & Frames · No Video`, `Whisper ASR · No Video`, `Local Video Saved`).
- **Move or Delete items** directly from Recent Captures or the Library toolbar. Moving atomically migrates raw Markdown, keyframes, single breakdown notes, archived media paths, `index.csv`, and SQLite records (blocked cleanly if a distillation job is active on either topic). Deleting lets you choose whether to also remove the archived video in `media_archive/`.

### Step 3: Distill (Zero-API or API Auto-Distill)

| | Zero-API Copy Prompt | API Auto-Distill |
| --- | --- | --- |
| **Best for** | Folks already using a local AI Agent who don't want extra API bills | One-click batch cards and topic synthesis inside the app |
| **How it works** | Pick a task -> Copy Prompt -> paste into your Agent -> click Scan Library Status | Fill Base URL, model, and API key in Settings -> hit **Test Connection** -> run |
| **Tool compatibility** | Prompts include local paths, so use file-capable Agents: **Antigravity, Codex, Cursor / Trae, Gemini Desktop / CLI, Doubao Desktop, Qwen Desktop**. Web-only chats can copy drafts straight from Library. | Any OpenAI-compatible text model and optional Vision Model (VLM) for silent recordings |

### Step 4: Read &amp; Export
- **For yourself**: browse formatted notes with inline screenshots, copy rich text for docs/chat apps, or export an illustrated **Word (`.docx`)** file.
- **For your AI Agent**: pick **Full Topic Pack** and click **Export Agent Pack (`.md`)** to bundle the topic master, creator cards, and single breakdowns with YAML frontmatter and verbose incremental logs stripped out.

---

## Practical Notes &amp; FAQ

1. **Windows SmartScreen ("Windows protected your PC"):**
   This is an indie open-source tool without a pricey commercial code-signing certificate. On first launch click **More info -> Run anyway**. Verify release zips against the accompanying `.sha256` file if desired.
2. **Narrated videos with background music won't be misclassified as silent:**
   The energy VAD and effective-character guard protect real narration even with BGM or demo pauses. Truly silent screen recordings keep their raw `.mp4` locally, and missing/broken Whisper dependencies fail loudly with clear errors instead of silently turning into blank transcripts.
3. **YouTube proxy timeouts or "Sign in to confirm you're not a bot":**
   Open the **YouTube** capsule in the topbar: auto-detect your system proxy and run **Test YouTube Connectivity** (leave blank if you use TUN global mode or don't need a proxy). When YouTube asks for bot verification or restricted access, pick either option: (1) **Option 1 (Popup Sign-In)**—open the isolated browser window, sign in, and click sync to save and close; (2) **Option 2 (Daily Browser Export—best when Passkey or `g.co/sc` blocks the popup)**—close the popup, install `Get cookies.txt LOCALLY` in your daily Chrome/Edge browser via the built-in link (Edge users click Get), export Netscape `.txt` from an open YouTube tab, close that tab (do not sign out), and import it for staged validation and auto-resume.
4. **Upgrading and uninstalling without losing data:**
   Code and data live in separate folders:

```text
YB-Distill/
├── YB-Distill.exe         # Portable launcher (Windows)
├── unins000.exe           # Standard uninstaller (setup.exe installs)
├── 本地热测启动.bat         # One-click source hot-test launcher
├── app/                   # Program code — replace this on upgrade
└── user_data/             # Everything yours — ALWAYS keep this
    ├── config.yaml / state.db
    ├── .local_profile/    # Isolated Douyin & YouTube browser profiles / cookies
    ├── media_archive/     # Saved original videos / images
    └── Corpus_Library/    # Distilled Markdown notes & keyframes
```

   Quit the running app completely (including the system tray) before upgrading. For the **standard installer (`setup.exe`)**, run the new installer over the same directory to keep `user_data/` intact; when uninstalling, choose Yes (default) to keep `user_data/` or No to wipe only the directory's `user_data/` (external library folders stay untouched). For the **portable zip** (and `v1.0.x` upgrades), overwrite only `YB-Distill.exe` and `app/`, leaving `user_data/` untouched. First launch automatically backs up the legacy database (`user_data/backups/state_pre_v110_*.db`) and migrates all history and settings losslessly.

---

## Hardware Expectations

| Machine | Mode | Suggested Whisper Model | ~10 min Video Time | Notes |
| --- | --- | --- | --- | --- |
| Thin-and-light laptop (CPU) | `CPU Mode` | `small` / `medium` | ~4–12 min | YouTube uses direct subtitles in seconds |
| Entry GPU (6–8 GB VRAM) | `CUDA Ready` | `medium` / `large-v3-turbo` | ~40–90 sec | Hover topbar chip for GPU model &amp; free VRAM |
| Mainstream GPU (12–16+ GB) | `CUDA Ready` | `large-v3-turbo` | ~20–45 sec | Smooth for full-channel batch runs |

---

## Privacy, Network Boundary &amp; License

- **Zero telemetry**: Runs strictly on `127.0.0.1`. No analytics, crash reporting, or background uploads.
- **Explicit outbound network boundary**: Outbound traffic occurs ONLY when (1) you actively capture a Douyin or YouTube URL, (2) a selected Whisper model is downloaded once on first local ASR use, or (3) you explicitly configure and invoke an external LLM/VLM API test or auto-distillation run. All data stays in local `user_data/`.
- **Secret masking**: API keys use password inputs with monochrome visibility toggles and stay scrubbed from diagnostic exports.
- **License**: **MIT License + Anti-Anthropic / No-Claude-Training Exclusion Clause** (see [`LICENSE`](LICENSE) and [`ai.txt`](ai.txt)). Free for individuals, researchers, and independent teams under MIT; scraping, indexing, training, or commercial use by Anthropic, PBC and Claude crawlers/products is explicitly prohibited. Third-party notices live in [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md).
- **Responsible use**: Intended for personal study, research, and lawful knowledge organization. Respect platform terms and creators' rights.

## Running from Source (Developers)

```powershell
# 1. Clone and create a Python 3.12 virtual environment
git clone https://github.com/D2-Lab7/YB-Distill.git
cd YB-Distill
py -3.12 -m venv .venv
.\.venv\Scripts\pip install -r requirements.txt

# 2. Place ffmpeg.exe / ffprobe.exe / yt-dlp.exe in app\bin\ (or ensure they are on PATH)
# 3. Start local hot-test server (reuses user_data\, safely avoids killing external Python apps)
.\run_dev.bat            # or double-click .\本地热测启动.bat

# 4. Run full automated checks
.\.venv\Scripts\python.exe -B -m pytest -q
node --check app/static/i18n.js
node --check app/static/app.js
```

---

## About "YB" (Yuanbao)

The **YB** in YB-Distill stands for **Yuanbao**, a blue-point cat who kept me company for years. He loved folding himself inside a clear plastic storage bin and tilting his head quietly while watching me work.

I built this little tool partly to keep that box-loving guy around—hoping he gets to keep happily raising his paw somewhere on the digital side too.

<p align="center"><sub>Made with care by <strong>D² Lab</strong>.</sub></p>
