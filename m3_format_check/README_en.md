# M3 Format Validation — Standalone Test Package

From `m3_format_check/`, run `pytest ../api_formatter` for M4 Chat Completions (459 items, default model `MiniMax-M4`). Select one input modality with `-m text`, `-m image` or `-m video`. Video takes precedence over image, then text. Override the model with `M4_MODEL`.

The new entry point uses only `M4_*` settings. Set `M4_BASE_URL` without `/v1/chat/completions` and `M4_API_KEY` for Bearer authentication (or `M4_AUTH_TYPE=none` for unauthenticated endpoints). Pass routing headers as a JSON object in `M4_EXTRA_HEADERS`. Optional: `M4_MODEL_MINI`, `M4_MAX_TOKENS`, `M4_RUN_LOG`, `M4_LONG_VIDEO_DIR`. The `M3_*` settings below are for the legacy entry point.

This directory collects 431 items: 423 existing M3-family items plus 2 M4 identity and 6 M4 packet-size checks. All use the same configured endpoint and model. Run `M3_MODEL=MiniMax-M4 pytest m4_text_test.py m4_stream_test.py` for just those 8 M4 checks.

## Directory layout

```
m3_format_check/
├── conftest.py              # pytest fixtures + xdist-aware log path injection
├── helpers.py               # HTTP client + all assertion helpers + embedded base64 media data URLs
├── image_tools.py           # Arbitrary-size solid-color PNG generators + video fixture paths
├── m3_text_tests.py         # Text modality (basic chat, tool calls, param stress, ...)
├── m3_image_tests.py        # Image modality (base64, URL, multi-image, resolution tiers, ...)
├── m3_video_tests.py        # Video modality (base64, URL, MOV/MKV, fps, resolution, ...)
├── pytest.ini               # python_files=m3_*_tests.py m4_*_test.py m4_*_tests.py / timeout=1800s
├── requirements.txt         # httpx + pytest + pytest-timeout + pytest-xdist + jsonschema
├── logs/                    # Per-run jsonl output (auto-created, git-ignored)
├── docs/                    # Per-case explanations (bilingual zh/en, matching the test suites)
│   ├── m3_text_cases.md   / m3_text_cases_en.md    # M3 text modality case reference
│   ├── m3_image_cases.md  / m3_image_cases_en.md   # M3 image modality case reference
│   ├── m3_stream_cases.md / m3_stream_cases_en.md  # M3 streaming modality case reference
│   ├── m3_video_cases.md  / m3_video_cases_en.md   # M3 video modality case reference
│   ├── m4_text_cases.md   / m4_text_cases_en.md    # M4 text modality case reference
│   ├── m4_image_cases.md  / m4_image_cases_en.md   # M4 image modality case reference
│   ├── m4_stream_cases.md / m4_stream_cases_en.md  # M4 streaming modality case reference
│   └── m4_video_cases.md  / m4_video_cases_en.md   # M4 video modality case reference
└── fixtures/                # Test media assets (~107MB total)
    ├── 476117246902419462.mp4    # ~5MB cartoon pony clip (PONY base64/URL real-asset cases)
    ├── video_<W>x<H>.mp4         # 5 fixed resolutions (400x300/640x480/1280x720/1920x1080/3840x2160)
    ├── m3_test_videos/           # Read by m3_video_tests.py
    │   ├── real_2s.mp4           # 105KB real 2-second video (content understanding cases)
    │   ├── 12s_real.mp4          # 628KB 12-second video (fps valid-tier cases)
    │   ├── flower-video.mp4      # ~1MB (second clip in image+video mixed cases)
    │   ├── test_video.{mov,mkv,avi}   # Real non-MP4 formats for module 03 smoke
    │   └── D_{300,600,1200,1800}s.mp4 # 5/10/20/30-min long videos (module 11)
    └── m3_test_images/real/      # Read by m3_image_tests.py
        ├── sx1.jpg               # 234KB 2000×1334, woman by the sea
        └── zn6.jpg               # 2.2MB 4284×5712, woman at aquarium (multi-image comparison)
```

## Required environment variables

```bash
export M3_BASE_URL="https://your-endpoint.example.com"   # API base URL, **without** the /v1/chat/completions suffix
export M3_API_KEY="sk-xxx"
```

## Optional environment variables

| Variable | Default | Description |
|------|------|------|
| `M3_MODEL` | `MiniMax-M3` | Primary model ID |
| `M3_MODEL_MINI` | `MiniMax-M2-mini` | Mini model ID (used by the model-name compatibility case; if no such model is registered on the endpoint, that case is xfailed) |
| `M3_RUN_LOG` | `logs/run_<UTC-ts>.jsonl` | Override the jsonl output path |
| `M3_EXTRA_HEADERS` | (empty) | JSON string of extra request headers to inject, e.g. `'{"X-Custom-Header": "value"}'` |
| `M3_SKIP_REASONING_SPLIT` | `0` | Set to `1` to skip cases that depend on `reasoning_split` (some implementations do not pass through this OAI extension) |
| `M3_LONG_VIDEO_DIR` | `fixtures/m3_test_videos` | Long-video (D_*s.mp4) directory. Defaults to the in-repo fixtures; override to point at a different set. |

## Running

```bash
# 1. Install dependencies
pip install -r requirements.txt

# 2. Set environment variables (see above)
export M3_BASE_URL=...
export M3_API_KEY=...

# 3a. Run the 431 items in this directory against the configured model
pytest

# 3b. Run a single modality (or fan out as 3 parallel subprocesses)
pytest m3_text_tests.py
pytest m3_image_tests.py
pytest m3_video_tests.py
# The M3.1-Flash text / stream / image / video suites are not collected by default, so name them explicitly
# (m3_1_flash_reasoning_effort_tests.py matches m3_*_tests.py and is collected by default)
pytest m3_1_flash_text_test.py
# M4 only: run the formatter from this directory
pytest ../api_formatter -m text

# 3c. Parallelize within a modality via pytest-xdist
pytest m3_text_tests.py -n 8

# 3d. Reproduce a single case
pytest m3_image_tests.py::TestImageBase64::test_01_01_base64_image -v
```

**Probabilistic cases (M3.1-Flash / M4 suites):** cases that assert model output or behaviour (counting, image content, tool use, thinking, cache hits) carry the `probabilistic` marker and vary between runs. Format runs deselect them:

```bash
pytest m3_1_flash_text_test.py m3_1_flash_stream_test.py m3_1_flash_image_test.py m3_1_flash_reasoning_effort_tests.py -m "not probabilistic"
pytest ../api_formatter -m "not probabilistic"
```

Currently marked: text 10_04, 14_06, 14_07, 14_08, 16_11; image 03_01, 07_04, 11_04, `test_12_01_count_at_max_acknowledged`, `test_12_02_count_over_max_acknowledged`; reasoning_effort `test_01_01_valid_effort_thinking`, `test_01_09_effort_with_image_thinking`.

## Output

- **stdout**: standard pytest output. The first line shows the jsonl path, e.g.
  `[m3_api_test] run log → /path/to/m3_format_check/logs/run_20260605T021800Z.jsonl`
- **jsonl log**: one line per `oai_chat()` call, containing the full request + full
  response (or per-chunk stream array) + status code + elapsed ms + trace_id.
  Failures and exceptions also leave a trace line.

## Missing size-limit fixtures (auto-downloaded on demand)

The 5 fixtures used for server-side size-limit cases (image ≤ 10MB / video ≤ 50MB
/ request body ≤ 64MB) are **not vendored** (~150MB total).
`helpers.load_size_fixture()` downloads them to `fixtures/` on first access:

| File | Size | Remote URL |
|------|-----:|---------|
| `image_9mb.png`  | ~9.2 MB | https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com/m3-test/image_9mb.png |
| `image_11mb.png` | ~11 MB | https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com/m3-test/image_11mb.png |
| `image_65mb.png` | ~67 MB | https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com/m3-test/image_65mb.png |
| `video_49mb.mp4` | ~47 MB | https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com/m3-test/video_49mb.mp4 |
| `video_51mb.mp4` | ~52 MB | https://qa-tool-1315599187.cos.ap-shanghai.myqcloud.com/m3-test/video_51mb.mp4 |

The first run of `m3_image_tests.py::TestImageSizeLimit` /
`m3_video_tests.py::TestVideoSizeLimit` triggers the download and caches it
under `fixtures/` (subsequent runs read locally).

## Integration

- To embed this suite into another project, wrap `pytest` as a subprocess or
  call `pytest.main([...])` directly.
- The jsonl schema is defined inline in `helpers._write_log_line` /
  `helpers.oai_chat` (see the `record` dict at the end of `oai_chat`).

## Total footprint ~107MB

```
107M  fixtures/  total
 60M    fixtures/m3_test_videos/         (D_*s.mp4 long videos dominate)
 38M    fixtures/video_*.mp4             (5 resolution tiers)
4.9M    fixtures/476117246902419462.mp4  (PONY)
2.4M    fixtures/m3_test_images/real/    (sx1.jpg + zn6.jpg)
```
