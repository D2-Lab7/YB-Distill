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

## Corresponding Source & Replacement Notice for FFmpeg

The Windows portable archive includes prebuilt standalone `ffmpeg.exe` and
`ffprobe.exe` binaries obtained from standard upstream FFmpeg static builds
compiled with `--enable-gpl --enable-version3` (and without `--enable-nonfree`).
Exact upstream build banner, commit identifier, full configure flags, binary
SHA-256 digests, and locked versions of all bundled Python packages are recorded
in `app/BUILD_MANIFEST.json` inside each portable release archive so every
bundled component can be verified against its exact upstream source revision.
Users may freely inspect, replace, or upgrade `app/bin/ffmpeg.exe` and
`app/bin/ffprobe.exe` with any compatible upstream build. Upstream source code
and build scripts are available at https://ffmpeg.org/download.html and
https://github.com/BtbN/FFmpeg-Builds.
