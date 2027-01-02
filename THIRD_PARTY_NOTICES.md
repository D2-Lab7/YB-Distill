# Third-Party Notices

YB-Distill integrates with and (in the Windows portable release package)
bundles the following open-source components. Each component remains governed by
its own upstream license.

> Note on license compatibility: The **FFmpeg / FFprobe** binaries bundled under
> `app/bin/` are invoked solely as standalone external command-line subprocesses
> (no linking into YB-Distill source code). Their respective upstream GPL/LGPL
> licenses continue to govern those binaries independently.

| Component | Role in YB-Distill | Upstream License | Project URL |
| --- | --- | --- | --- |
| **FFmpeg / FFprobe** | Standalone CLI media stream probing, `-vn` audio extraction, and keyframe sampling (`app/bin/`) | GPLv3+ (build-dependent, standalone binary) | https://ffmpeg.org/ |
| **yt-dlp** | YouTube channel/video metadata, subtitle fast-path, and media retrieval (`app/bin/` shim + Python package) | Unlicense | https://github.com/yt-dlp/yt-dlp |
| **yt-dlp-ejs** | Official YouTube JS challenge solver scripts used by `yt-dlp` (`0.9.0`) | Unlicense AND MIT AND ISC | https://github.com/yt-dlp/ejs |
| **Deno** | Bundled standalone JavaScript runtime (`app/bin/deno.exe`, `2.9.10`) for YouTube EJS `n`/`sig` challenge solving | MIT | https://github.com/denoland/deno |
| **CPython (3.12)** | Embedded standalone Python runtime in Windows portable build (`app/python/`) | PSF License 2.0 | https://www.python.org/ |
| **Faster-Whisper** | Local VAD-assisted multilingual ASR engine | MIT | https://github.com/SYSTRAN/faster-whisper |
| **CTranslate2** | CPU/CUDA Transformer inference engine (zero PyTorch) | MIT | https://github.com/OpenNMT/CTranslate2 |
| **RapidOCR (rapidocr-onnxruntime)** | Local OCR for `image_carousel` and on-screen text extraction | Apache-2.0 | https://github.com/RapidAI/RapidOCR |
| **ONNX Runtime** | Cross-platform inference backend for RapidOCR | MIT | https://github.com/microsoft/onnxruntime |
| **FastAPI** | Localhost `127.0.0.1` web backend and REST API | MIT | https://fastapi.tiangolo.com/ |
| **Uvicorn** | ASGI server hosting the local web console | BSD-3-Clause | https://www.uvicorn.org/ |
| **Pydantic** | Request/schema validation | MIT | https://docs.pydantic.dev/ |
| **HTTPX** | Direct IPv4 (`trust_env=False`) & proxy-aware HTTP client | BSD-3-Clause | https://www.python-httpx.org/ |
| **Playwright for Python** | Isolated browser automation driving locally installed Edge/Chrome | Apache-2.0 | https://playwright.dev/python/ |
| **Pillow (PIL)** | Image decoding verification, contact sheets, and icon assets | MIT-CMU (HPND) | https://python-pillow.org/ |
| **OpenCV (headless/contrib via RapidOCR)** | Frame differencing and resize utilities | Apache-2.0 | https://opencv.org/ |
| **NumPy** | Numerical array utilities for frame metrics | BSD-3-Clause | https://numpy.org/ |
| **python-docx** | Exporting Markdown + embedded images to `.docx` | MIT | https://python-docx.readthedocs.io/ |
| **PyYAML** | YAML configuration, frontmatter, and watermark state persistence | MIT | https://pyyaml.org/ |
| **psutil** | Cross-platform process-tree inspection and termination | BSD-3-Clause | https://github.com/giampaolo/psutil |
| **pywebview** | Standalone Windows desktop shell hosting Microsoft Edge WebView2 (`6.1`) | BSD-3-Clause | https://pywebview.flowrl.com/ |
| **pythonnet** | .NET Framework CLR interop bridge for WinForms & WebView2 (`3.2.1`) | MIT | https://pythonnet.github.io/ |
| **clr_loader** | Low-level CLR runtime loader for pythonnet (`0.3.1`) | MIT | https://github.com/pythonnet/clr-loader |
| **cffi** | Foreign function interface supporting clr_loader (`2.1.1`) | MIT-0 | https://cffi.readthedocs.io/ |
| **pycparser** | C parser used by cffi (`3.12`) | BSD-3-Clause | https://github.com/eliben/pycparser |
| **bottle** | Lightweight internal WSGI helper required by pywebview (`0.13.5`) | MIT | https://bottlepy.org/ |
| **proxy_tools** | Proxy object helper required by pywebview (`0.1.0`) | MIT | https://github.com/jtushman/proxy_tools |

## Bundled Licenses & Corresponding Source Notices

- **Deno (`app/bin/deno.exe`, `v2.9.10`)**: The full upstream MIT License text is
  bundled at `app/licenses/DENO_LICENSE.txt` inside every Windows release
  package (matching upstream `https://github.com/denoland/deno/blob/v2.9.10/LICENSE.md`).
- **Optional NVIDIA CUDA 12 Runtime (`nvidia-cublas-cu12`, `nvidia-cudnn-cu12`)**:
  These proprietary NVIDIA runtime libraries are **not** bundled inside the
  base YB-Distill installer or portable archive. They are downloaded on demand
  only when the user explicitly triggers GPU acceleration in Settings, verified
  via SHA-256 against PyPI/mirror metadata, and stored locally under
  `user_data/cache/cuda12_runtime/` together with their upstream NVIDIA license
  files (retained across upgrades).
- **FFmpeg / FFprobe (`app/bin/ffmpeg.exe`, `app/bin/ffprobe.exe`)**: Prebuilt
  standalone static binaries compiled with `--enable-gpl --enable-version3`
  (without `--enable-nonfree`). The exact upstream banner (`N-130592-g2f9b44c128-20261223`),
  commit hash (`2f9b44c128`), full configure flags, and SHA-256 digests are
  locked in `scripts/portable_build_lock.json` and recorded in
  `app/BUILD_MANIFEST.json`. Corresponding source and build scripts are
  published at `https://git.ffmpeg.org/gitweb/ffmpeg.git/commit/2f9b44c128` and
  `https://github.com/BtbN/FFmpeg-Builds`. Users may freely inspect, replace, or
  upgrade `app/bin/ffmpeg.exe` and `app/bin/ffprobe.exe` with any compatible
  upstream build.

## Complete Locked Python Dependency Inventory (57 Packages)

The table below matches `scripts/portable_build_lock.json` (`schema_version: 2`,
`app_version: "1.1.5"`) and `app/BUILD_MANIFEST.json` inside the Windows
portable release archive 1:1.

| # | Package | Locked Version | License |
| --- | --- | --- | --- |
| 1 | `annotated-doc` | `0.0.7` | MIT |
| 2 | `annotated-types` | `0.8.0` | MIT |
| 3 | `anyio` | `4.16.0` | MIT |
| 4 | `av` | `19.1.0` | BSD-3-Clause |
| 5 | `bottle` | `0.13.5` | MIT |
| 6 | `certifi` | `2026.11.20` | MPL-2.0 |
| 7 | `cffi` | `2.1.1` | MIT-0 |
| 8 | `click` | `8.5.1` | BSD-3-Clause |
| 9 | `clr_loader` | `0.3.1` | MIT |
| 10 | `colorama` | `0.4.6` | BSD-3-Clause |
| 11 | `ctranslate2` | `4.9.5` | MIT |
| 12 | `fastapi` | `0.168.5` | MIT |
| 13 | `faster-whisper` | `1.2.1` | MIT |
| 14 | `filelock` | `4.7.0` | MIT |
| 15 | `flatbuffers` | `26.12.11` | Apache-2.0 |
| 16 | `fsspec` | `2026.9.0` | BSD-3-Clause |
| 17 | `greenlet` | `3.5.6` | MIT AND PSF-2.0 |
| 18 | `h11` | `0.16.0` | MIT |
| 19 | `hf-xet` | `1.8.2` | Apache-2.0 |
| 20 | `httpcore` | `1.0.9` | BSD-3-Clause |
| 21 | `httpcore2` | `2.18.2` | BSD-3-Clause |
| 22 | `httpx` | `0.29.0` | BSD-3-Clause |
| 23 | `httpx2` | `2.18.2` | BSD-3-Clause |
| 24 | `huggingface_hub` | `2.8.0` | Apache-2.0 |
| 25 | `idna` | `3.22` | BSD-3-Clause |
| 26 | `lxml` | `6.2.1` | BSD-3-Clause |
| 27 | `numpy` | `2.5.5` | BSD-3-Clause / 0BSD / MIT / Zlib / CC0-1.0 |
| 28 | `onnxruntime` | `1.32.0` | MIT |
| 29 | `opencv-python` | `5.1.0.95` | Apache-2.0 |
| 30 | `opentelemetry-api` | `1.46.2` | Apache-2.0 |
| 31 | `packaging` | `26.4` | Apache-2.0 OR BSD-2-Clause |
| 32 | `pillow` | `13.0.0` | MIT-CMU |
| 33 | `playwright` | `1.66.1` | Apache-2.0 |
| 34 | `protobuf` | `7.37.1` | BSD-3-Clause |
| 35 | `proxy_tools` | `0.1.0` | MIT |
| 36 | `psutil` | `7.2.2` | BSD-3-Clause |
| 37 | `pyclipper` | `1.4.0` | MIT |
| 38 | `pycparser` | `3.12` | BSD-3-Clause |
| 39 | `pydantic` | `2.14.4` | MIT |
| 40 | `pydantic_core` | `2.50.5` | MIT |
| 41 | `python-docx` | `1.2.0` | MIT |
| 42 | `pythonnet` | `3.2.1` | MIT |
| 43 | `pywebview` | `6.1` | BSD-3-Clause |
| 44 | `PyYAML` | `6.0.5` | MIT |
| 45 | `rapidocr-onnxruntime` | `1.4.4` | Apache-2.0 |
| 46 | `shapely` | `2.2.0` | BSD-3-Clause |
| 47 | `six` | `1.17.0` | MIT |
| 48 | `socksio` | `1.0.0` | MIT |
| 49 | `starlette` | `1.11.2` | BSD-3-Clause |
| 50 | `tokenizers` | `0.23.3` | Apache-2.0 |
| 51 | `tqdm` | `4.70.2` | MPL-2.0 AND MIT |
| 52 | `truststore` | `0.10.5` | MIT |
| 53 | `typing-inspection` | `0.4.5` | MIT |
| 54 | `typing_extensions` | `4.16.0` | PSF-2.0 |
| 55 | `uvicorn` | `0.58.0` | BSD-3-Clause |
| 56 | `yt-dlp` | `2026.12.12` | Unlicense |
| 57 | `yt-dlp-ejs` | `0.9.0` | Unlicense AND MIT AND ISC |
