# PACS Admin Tool - Test Suite

This project uses [pytest](https://docs.pytest.org/) for automated testing. The tests live in the `tests/` directory and cover core logic that does **not** require a running DICOM or HL7 server.

## Prerequisites

```bash
pip install pytest
```

All other dependencies are listed in `requirements.txt`.

## Running the Tests

**Run the full suite:**

```bash
pytest tests/
```

**Run with verbose output:**

```bash
pytest tests/ -v
```

**Run a single test file:**

```bash
pytest tests/test_config.py
pytest tests/test_mllp.py
pytest tests/test_validation.py
pytest tests/test_video_dicom.py
pytest tests/test_video_viewing.py
pytest tests/test_web_api.py
pytest tests/test_relay.py
```

**Run a specific test class or method:**

```bash
pytest tests/test_config.py::TestDeepMerge
pytest tests/test_config.py::TestDeepMerge::test_nested_merge
```

## Test Files

### `test_config.py` - Configuration Management

Tests for the config system in `config/manager.py`.

| Class | Tests | What it covers |
|-------|-------|----------------|
| `TestDeepMerge` | 8 | The `_deep_merge()` function that recursively merges saved config with defaults. Ensures new default keys are preserved, nested dicts merge correctly, non-dict values override properly, and the base dict is never mutated. |
| `TestSaveConfig` | 3 | Atomic config writes via `save_config()`. Verifies that the saved file contains valid JSON, no temp files are left behind after a write, and overwrites work correctly. Uses `monkeypatch` to redirect `CONFIG_PATH` to a temp directory. |

### `test_mllp.py` - HL7 MLLP Framing

Tests for the MLLP (Minimal Lower Layer Protocol) framing functions in `hl7_module/messaging.py`.

| Class | Tests | What it covers |
|-------|-------|----------------|
| `TestWrapMllp` | 3 | `wrap_mllp()` correctly wraps an HL7 message string with the MLLP start byte (`0x0B`) and end bytes (`0x1C 0x0D`). Also tests empty messages. |
| `TestUnwrapMllp` | 5 | `unwrap_mllp()` correctly strips MLLP framing. Tests round-trip fidelity (`unwrap(wrap(msg)) == msg`), partial framing (only start or only end), and no framing at all. |
| `TestFormatRawBytes` | 5 | `format_raw_bytes()` renders byte buffers for debug display. Printable ASCII is shown as-is, control bytes are shown as `<0x..>`, carriage returns as `<CR>`, the optional label prefix is formatted correctly, and output without a label contains only the rendered bytes. |

### `test_validation.py` - Web API Input Validation

Tests for the web server's input validation, exercised through Flask's test client. These tests do **not** make real DICOM or HL7 connections.

| Class | Tests | What it covers |
|-------|-------|----------------|
| `TestWebValidationHelpers` | 4 | **Health endpoint**: `GET /api/health` returns 200 with `status`, `scp_running`, and `hl7_listener_running` fields. **Missing fields**: `POST /api/dicom/find` and `POST /api/hl7/send` with empty JSON bodies return HTTP 400. **Invalid port**: `POST /api/dicom/find` with `port: "abc"` returns HTTP 400. |

### `test_web_api.py` - Web API Integration

Full integration tests for the Flask web server using an isolated temporary data directory. Each test gets a fresh user store and config — no state leaks between tests.

| Class | Tests | What it covers |
|-------|-------|----------------|
| `TestPublicEndpoints` | 3 | `/api/health` is always public. `/api/version` requires authentication once users exist and returns version/app_dir info when authenticated. |
| `TestSetup` | 4 | `GET /setup` redirects to `/` when users already exist. `POST /setup` creates the first admin and returns 200. Short passwords are rejected with 400. A second setup attempt returns 403. |
| `TestAuth` | 4 | Successful login returns 200 and sets a session. Wrong password returns 401. Logout clears the session (subsequent requests return 401). `GET /api/me` returns the current user's username and role. |
| `TestAuthGuard` | 3 | `/api/config` and `/api/locale/languages` return 401 for unauthenticated clients. `/api/health` remains public regardless of auth state. |
| `TestConfig` | 5 | `GET /api/config` returns the current config dict. `POST /api/config` accepts valid keys (`log_level: DEBUG`). Rejects unknown keys (400), invalid log level values (400), and out-of-range port numbers (400). |
| `TestLocale` | 3 | `/api/locale/languages` returns a list that includes `en`. `/api/locale/current` returns the active language. `/api/translations` returns a dict of translation strings. |
| `TestUserManagement` | 6 | List users, create and delete a user, reject duplicate usernames (409), prevent self-deletion (400), block non-admin users from listing users (403), and allow changing own password. |
| `TestSCPFiles` | 1 | `GET /api/scp/files` returns 200 with an empty `files` list when the SCP receive directory is empty. |

### `test_relay.py` - Anonymisation Relay

Tests for the de-identification relay (`dicom/deid/*`, `dicom/relay.py`, `web/routes/relay_routes.py`).

| Class | What it covers |
|-------|----------------|
| `TestConditions` | CTP-compatible condition parser: operators and precedence, tag/sequence paths, nested search, syntax errors (no `eval`). |
| `TestPixels` | Built-in CTP signature library parses; signatures match and black out the right regions (RGB, MONOCHROME1, multi-frame, JPEG, RLE 16-bit); video is refused; burned-in risk detection; script error line numbers. |
| `TestProfile` | PS3.15 Basic Profile actions, consistent HMAC UID replacement incl. references, safe private tags, retain options, date shifting, keep/remove overrides, SR clean structured content. |
| `TestKeyStore` | Study number assignment, manual registration and conflicts, pre-registered-only mode, exact-match lookup both directions, CSV import/export. |
| `TestRelayEndToEnd` | Real DICOM associations on localhost: a fake PACS sends to the relay and receives the de-identified study back; anonymise mode keeps no link; unknown ultrasound is quarantined, then released with a new rule; filters; unknown sender; destination down and retried; validation. |
| `TestRelayApi` | Pipeline CRUD, registry import/export, lookup audit, rule editing, admin/user permissions. |
| `TestKeyListCorrections` / `TestKeyListApi` | Correcting and deleting key list entries (conflicts, not found, studies count), paging beyond 100 patients, and registering a quarantined patient followed by automatic release to the PACS. |
| `TestCtpImport` | RSNA CTP import: config.xml stages, XML and properties anonymizer scripts, lookup table, filter comments, pixel scripts (built-in entries skipped, negative regions), ZIP unpacking with path-traversal guard, missing-file reporting. |
| `TestCtpImportApi` | Preview saves nothing, apply is all-or-nothing on validation errors, creates presets, registry entries and rules. |

### `test_video_dicom.py` - DICOM Video Support

Tests for encapsulated video (MPEG-2, MPEG-4 AVC/H.264, HEVC/H.265) in `dicom/dicomize.py` and `dicom/operations.py`. The C-STORE tests start the built-in Storage SCP on a free loopback port and send to it, so they need no external PACS.

| Class | Tests | What it covers |
|-------|-------|----------------|
| `TestMp4Parser` | 4 | `_parse_mp4_info()` reads width, height, frame count and the codec fourcc out of the MP4/MOV box structure, and returns zeros instead of raising on garbage or truncated input. |
| `TestCodecTransferSyntax` | 10 | The codec → transfer syntax mapping: `avc1`/`avc3`/`h264` → MPEG-4 AVC, `hvc1`/`hev1` → HEVC, `mp4v` → MPEG-2, case-insensitive matching, and the MPEG-4 AVC fallback for unknown or missing codecs. |
| `TestVideoToDicom` | 9 | `video_to_dicom()` emits a Video Photographic Image Storage object, picks the transfer syntax and `LossyImageCompressionMethod` from the codec, carries the dimensions and frame count across, never declares zero frames, and stores the bitstream verbatim. |
| `TestVideoContextLists` | 7 | `VIDEO_TRANSFER_SYNTAXES` covers the MPEG-2 / MPEG-4 AVC / HEVC syntaxes and holds only valid UIDs, `VIDEO_STORAGE_SOPS` covers the three Video Image Storage classes, and the proposed-context budget matches the DICOM limit of 128. |
| `TestIsEncapsulatedSyntax` | 8 | `is_encapsulated_syntax()` classifies compressed and video syntaxes as encapsulated and uncompressed ones as not, including empty input. |
| `TestVideoStoreRoundTrip` | 5 | The regression itself: video is accepted by the SCP for each codec instead of being refused with "No presentation context … has been accepted by the peer", the bitstream survives the transfer byte-for-byte, and adding the video contexts does not crowd out ordinary uncompressed instances in a mixed batch. |
| `TestVideoRetrieve` | 1 | C-GET against a minimal Query/Retrieve SCP returns the video instance intact — the storage sub-operations need SCP/SCU role selection, without which every retrieve failed. |

### `test_video_viewing.py` - DICOM Video Playback

Tests for playing encapsulated video in the web UI (`dicom/video.py` and the SCP routes). The browser-side DICOM viewer has no MPEG decoder, so video instances are played by extracting their bitstream instead of rendering them.

| Class | Tests | What it covers |
|-------|-------|----------------|
| `TestDetectContainer` | 8 | Container sniffing from the leading bytes: MP4/ISO BMFF, WebM, MPEG-2 program and transport streams, H.264/H.265 Annex B in both start-code forms, and unrecognised or empty input. |
| `TestIsVideoTransferSyntax` | 8 | Which transfer syntaxes count as encapsulated video, including the fragmentable variants, and that still-image syntaxes do not. |
| `TestExtractBitstream` | 4 | Pulling the bitstream back out of PixelData: single and multi-fragment encapsulation, keeping the basic offset table out of the stream, and rejecting an instance with no pixel data. |
| `TestVideoForPlayback` | 2 | An MP4-wrapped stream is served untouched, and a raw bitstream with no ffmpeg available raises an error that names ffmpeg. |
| `TestVideoEndpoint` | 6 | `/api/scp/files/video` serves the stream as `video/mp4`, honours Range requests so the player can seek, reuses the extracted stream across repeat requests instead of re-reading the file, rejects non-video instances and paths outside the storage root, and requires login. |
| `TestVideoFlags` | 3 | The `video` flags on `/api/scp/series/list` and `/api/scp/files/preview?info=1` that tell the front end to use a player, and the clear refusal when a video is sent to the still-frame renderer. |

## Test Count Summary

| File | Tests |
|------|-------|
| `test_config.py` | 11 |
| `test_diagnose.py` | 41 |
| `test_dicom_validator.py` | 47 |
| `test_mllp.py` | 20 |
| `test_review_fixes.py` | 14 |
| `test_validation.py` | 4 |
| `test_video_dicom.py` | 43 |
| `test_video_viewing.py` | 31 |
| `test_web_api.py` | 68 |
| **Total** | **279** |

## Adding New Tests

When adding tests, follow these conventions:

1. **File naming**: `tests/test_<module>.py`
2. **Class naming**: `Test<Feature>` (e.g., `TestDeepMerge`)
3. **Method naming**: `test_<what_it_checks>` (e.g., `test_nested_merge`)
4. **Imports**: Each test file adds the project root to `sys.path` so modules can be imported directly
5. **No network**: Tests should not depend on external DICOM/HL7 servers. Use Flask's test client for HTTP endpoints and mock/monkeypatch for filesystem operations.
6. **Isolated data dir**: Tests that touch the web server must set `PACS_DATA_DIR` to a `tmp_path` and reload `config.manager`, `web.auth`, and `web.server` in that order so module-level path constants are re-evaluated against the temp directory.

## CI Integration

To run tests in a CI pipeline, add this step:

```bash
pip install -r requirements.txt
pip install pytest
pytest tests/ -v --tb=short
```

The exit code is `0` when all tests pass and non-zero on any failure.
