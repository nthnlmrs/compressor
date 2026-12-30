# SmartCompress — Universal Lossless & Smart Compression Tool

A modular, resource-efficient **Hybrid Desktop GUI (PySide6 / Qt6) + Headless CLI** universal compression suite targeting **Python 3.12** on **Intel CPU + NVIDIA GPU** workstations.

---

## Key Features & Architecture

- **Zero-Freeze PySide6 GUI + Zero-Overhead CLI:** `PySide6` is strictly lazy-imported. Running CLI commands (`compress`, `doctor`) never imports Qt modules.
- **Constant-Memory Streaming I/O:** File hashing, copying, Zstandard/LZMA compression, and tar archiving stream in fixed **8 MB chunks** (`CHUNK_SIZE = 8 * 1024 * 1024`).
- **3-Tier Resource Governor (`Low` | `Medium` | `High`) with Atomic State-Machine Transitions:**
  - `IDLE` → `RUNNING` → `TRANSITIONING` → `RUNNING` → `IDLE`
  - Switching tiers mid-batch immediately locks the selector, stops dispatching new pending tasks, allows in-flight tasks/subprocesses to finish cleanly under their immutable profile snapshot, rebuilds the worker pool and NVENC slot limits only when `in_flight == 0`, and resumes seamlessly.
  - Never uses `HIGH_PRIORITY_CLASS` or `REALTIME_PRIORITY_CLASS`, protecting OS responsiveness.
  - Automatic NVIDIA NVENC fallback: if `High` mode (`2` concurrent NVENC slots) hits a GPU driver session limit, the governor gracefully drops NVENC concurrency to `1` and requeues the job cleanly.
- **Magic-Byte Format Detection (`core/detector.py`):** Identifies real file types via binary signatures and container inspection (`DOCX`/`XLSX`/`PPTX`/`EPUB`, PE `EXE`/`DLL`, ISO-BMFF `MP4`/`MOV`/`M4A`, `GLB`/`GLTF`/`OBJ`, etc.) rather than trusting extensions.
- **Strict Size Guard & Data Safety:**
  - Every engine writes to a unique temporary staging file (`.sctmp`) on the destination volume.
  - If `compressed_size >= original_size`, the staging file is deleted, the original is kept untouched (or mirrored into `-o` when an output folder is specified), and the item is marked **`Skipped (Already Optimal)`**.
  - Source files are never overwritten by default.

---

## 7 Compression Pipelines

| Category | Formats | External Power Tools (Auto-Detected) | Built-in Python Fallback |
| --- | --- | --- | --- |
| **Video** | `MP4, MKV, MOV, AVI, WEBM` | `ffmpeg` (`av1_nvenc` → `hevc_nvenc` → `libsvtav1`/`libx265`/`libx264`), `ffprobe` | Universal Zstandard catch-all |
| **Images** | `PNG, JPG/JPEG, WEBP, BMP, TIFF` | `oxipng`, `jpegtran`, `cjxl` | Pillow lossless PNG/WebP/TIFF + pure-Python lossless JPEG marker stripper |
| **Audio** | `WAV, AIFF, FLAC, MP3, M4A, OGG` | `ffmpeg` (`FLAC -8`, `Opus 48k` voice preset, metadata strip remux) | Universal Zstandard catch-all |
| **Documents** | `PDF, DOCX, XLSX, PPTX, EPUB` | `oxipng` / `jpegtran` for embedded assets | `pikepdf` stream/object recompression + OOXML/EPUB lossless media & DEFLATE-9 repacker |
| **3D Assets** | `GLB, GLTF, OBJ` | `gltfpack` (`-noq` lossless / `-cc` smallest) | Pure-Python GLTF/GLB JSON compaction + embedded PNG lossless optimization + streaming OBJ cleaner |
| **Executables** | `EXE, DLL` (opt-in) | `upx --best` + `upx -t` verification | Skipped / generic catch-all when disabled |
| **Catch-All & Bundles** | Any file (`TXT, CSV, JSON, LOG, BIN, ...`) | `7z` CLI (solid LZMA2) | Streaming `zstandard` (level 1–19, RAM-adaptive), `.zip` (DEFLATE-9, ZIP64), `py7zr`, or stdlib `lzma` (`.xz`) |

---

## Installation

```powershell
cd C:\Users\Windows\Downloads\smart_compress
python -m venv .venv
.\.venv\Scripts\activate
python -m pip install -r requirements.txt
```

### Optional External Power Tools (Windows `winget`)

SmartCompress works completely out-of-the-box with pure Python libraries. Installing these optional binaries unlocks hardware video encoding (`NVENC`), faster PNG/JPEG optimization, native 7-Zip, and UPX packing:

```powershell
# FFmpeg (Video NVENC/AV1/HEVC/FFV1 + Audio FLAC/Opus)
winget install -e --id Gyan.FFmpeg

# OxiPNG (Multithreaded lossless PNG optimizer)
winget install -e --id Shssoichiro.Oxipng

# 7-Zip (Fast multithreaded solid LZMA2 CLI)
winget install -e --id 7zip.7zip

# UPX (Opt-in EXE/DLL executable packer)
winget install -e --id UPX.UPX
```

Additional optional tools:
- **`gltfpack`** (3D GLB/GLTF/OBJ mesh compression): `npm install -g gltfpack`
- **`jpegtran`** (lossless Huffman JPEG optimization): install **libjpeg-turbo** and add its `bin` folder to `PATH`
- **`cjxl`** (lossless JPEG → JPEG XL transcode): install **libjxl** binaries and add them to `PATH`

> **Note:** After installing tools via `winget`, **restart your terminal** (or sign out and back in) so the updated `PATH` environment variable takes effect. Run `python main.py doctor` afterward to confirm detection.

---

## Usage

### Launch Desktop GUI
```powershell
python main.py
# or explicitly:
python main.py gui
```

### Environment & Accelerator Check (`doctor`)
```powershell
python main.py doctor
python main.py doctor --json
```

### Headless CLI (`compress`)
```powershell
# Individual lossless optimization into a target directory (Low background resource tier)
python main.py compress .\media .\docs -o .\compressed --resource low

# Zoom / screen-recording ultra-small video optimization with 15 fps cap
python main.py compress .\lectures --profile smallest --video-preset zoom --fps-cap 15 --resource medium -o .\lectures_small

# Optimize compressible media/docs first, then pack everything into one solid .tar.zst archive
python main.py compress .\project_assets --mode bundle --archive-format tar.zst --bundle-name release_assets -o .\out

# Pack into solid .7z or universal .zip archive
python main.py compress .\dataset --mode bundle --archive-format 7z --resource high -o .\out
python main.py compress .\dataset --mode bundle --archive-format zip -o .\out

# Preview format detection and engine routing without modifying or writing files
python main.py compress .\folder --dry-run
```

#### CLI Flags (`compress`)
| Flag | Values / Default | Description |
| --- | --- | --- |
| `--mode` | `individual` \| `bundle` (`individual`) | Optimize each file individually or optimize + pack into one solid archive |
| `--profile` | `lossless` \| `smallest` (`lossless`) | Strictly lossless vs visually lossless media options |
| `--video-preset` | `zoom` \| `media` \| `lossless` (`media`) | Screen-record VFR+Opus 32k, visually lossless media, or FFV1 true lossless |
| `--resource` | `low` \| `medium` \| `high` (`medium`) | Resource governor concurrency & OS process priority profile |
| `-o`, `--output` | `<dir>` | Output directory preserving relative subdirectory structure |
| `--overwrite` | flag | Overwrite originals in-place when output format matches |
| `--suffix` | string (`.min`) | Suffix added when outputting beside source files |
| `--no-nvenc` | flag | Force CPU video encoding instead of NVIDIA NVENC |
| `--enable-upx` | flag | Opt-in UPX packing for Windows `EXE`/`DLL` files |
| `--jxl` | flag | Transcode JPEGs losslessly to `.jxl` when `cjxl` is installed |
| `--smart-q85` | flag | Visually lossless Smart Q85 JPEG re-encoding (requires `--profile smallest`) |
| `--lossless-webp` | flag | Convert PNG/BMP/TIFF to lossless WebP |
| `--voice-opus` | flag | Encode audio to 48 kbps mono Opus voice preset (requires `--profile smallest`) |
| `--fps-cap` | `15` \| `24` | Optional FPS cap for the `zoom` video preset |
| `--archive-format` | `tar.zst` \| `7z` \| `zip` (`tar.zst`) | Archive container format in `--mode bundle` |
| `--generic-format` | `zst` \| `7z` \| `zip` (`zst`) | Catch-all compressor format for generic files |
| `--zstd-level` | `1..19` (`19`) | Zstandard compression level (auto-adapts down to 12 if free RAM < 2 GB) |
| `--no-verify` | flag | Skip post-compression SHA-256 / pixel verification |
| `--no-recursive` | flag | Only process top-level files in input directories |
| `--bundle-name` | string | Custom output filename for `--mode bundle` |
| `--dry-run` | flag | Show detected formats and engine plan without compressing |
| `--json` | flag | Output machine-readable JSON summary |
| `-q`, `--quiet` | flag | Suppress per-file progress output |

---

## Project Layout

```text
smart_compress/
├── main.py                  # Lazy-import hybrid GUI / CLI entry point
├── requirements.txt
├── pytest.ini
├── README.md
├── core/
│   ├── models.py            # Enums, dataclasses, exceptions
│   ├── governor.py          # 3-tier Resource Governor & atomic transition state machine
│   ├── detector.py          # Magic-byte & container format detection
│   ├── router.py            # Category routing, size guard, individual batch runner
│   ├── bundler.py           # 2-phase optimize-then-pack (.tar.zst / .7z) bundler
│   └── utils.py             # 8 MB streaming I/O, binary discovery, governed subprocesses
├── engines/
│   ├── base.py              # BaseEngine contract & cached capability/NVENC prober
│   ├── video_ffmpeg.py      # FFmpeg video engine (NVENC auto-probe + CPU fallback)
│   ├── image_opt.py         # oxipng, jpegtran, cjxl, Pillow & lossless JPEG stripper
│   ├── audio_opt.py         # FFmpeg FLAC-8, Opus voice, metadata-strip remux
│   ├── doc_repack.py        # DOCX/XLSX/PPTX/EPUB repacker + pikepdf PDF optimizer
│   ├── asset3d_opt.py       # gltfpack + pure-Python GLTF/GLB/OBJ optimizer
│   ├── binary_upx.py        # Opt-in UPX executable packer with integrity check
│   └── generic_zstd.py      # Streaming Zstandard / 7z / stdlib LZMA catch-all
├── cli/
│   └── commands.py          # Headless argparse CLI (zero PySide6 imports)
├── gui/
│   ├── app.py               # QApplication bootstrap + smoke-test hook
│   ├── main_window.py       # Dark-mode main window, live search/filter, governor controls
│   ├── queue_model.py       # QueueTableModel & QueueFilterProxy
│   ├── workers.py           # CapabilityWorker, ScanWorker, thread-safe BatchController
│   └── theme.py             # Fusion dark palette & QSS stylesheet
└── tests/
    ├── test_governor_transition.py
    ├── test_detector_and_fallback.py
    └── test_e2e_real_files.py
```

---

## Running Tests

```powershell
python -m pytest -v
```
# compressor
