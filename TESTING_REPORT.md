# Overcast Upgrade – Comprehensive Testing & Regression Report

## 1. Executive Summary

This report documents the automated unit, integration, regression, build, and packaging verification executed against the upgraded **Overcast** system (covering Chunked Uploads, Non-Blocking Background Transfers, Cancellation, Multi-File Selection, Bulk Operations, Image & Video Previews with a Persistent Resource-Aware Queue, Backend Endpoint History, Sorting, Filtering, and One-Command Cross-Platform Deployment). Items requiring physical target hardware are explicitly marked.

---

## 2. Backend Automated Test & Regression Suite (`backend/tests/test_overcast_backend.py`)

Command executed:
```bash
cd backend && ./env/bin/python -m unittest discover -s tests -v
```

### Test Cases & Results (13 / 13 Passed)

| Test ID | Feature / Regression Tested | Verification Details | Result |
| :--- | :--- | :--- | :--- |
| `test_01_health_and_storage` | `/api/health` & `/api/storage` | Verified DB initialization, storage checks, chunk settings, preview queue stats, and disk capacity. | **PASSED** |
| `test_02_small_file_upload_and_download` | Existing small file upload & download | Uploaded `home/docs/readme.txt` via `POST /api/files/upload`, verified SHA-256, size, and byte-exact download. | **PASSED** |
| `test_03_chunked_upload_multi_chunk_and_integrity` | Multi-chunk upload, out-of-order upload, assembly & SHA-256 | Divided 700 KiB random payload into 3 chunks, uploaded out of order (`2, 0, 1`) with `X-Chunk-SHA256`, finalized, verified cleanup and byte-exact download. | **PASSED** |
| `test_04_missing_chunk_detection_and_duplicate_chunk_safety` | Duplicate chunk retry, missing chunk detection & session resume | Uploaded chunk `0` twice safely, verified `400` with `missingChunks: [1, 2]`, resumed via `POST /api/uploads/init` (`resume: true`), and finalized cleanly. | **PASSED** |
| `test_05_upload_cancellation_cleans_up_and_prevents_partial_file` | Upload cancellation (`DELETE /api/uploads/<id>`) | Cancelled mid-upload; verified temp chunks deleted, permanent storage & DB untouched, and subsequent chunk uploads rejected (`404`). | **PASSED** |
| `test_06_security_validations` | Path traversal, uploadId & chunk tampering | Verified rejections on `home/../../etc/`, invalid upload IDs, out-of-bounds chunk index, wrong byte size, and bad `X-Chunk-SHA256`. | **PASSED** |
| `test_07_bulk_download_zip_and_bulk_delete` | Bulk streaming ZIP download & bulk delete | Verified streaming ZIP creation across multiple folders, immediate temp ZIP cleanup, bulk move to Trash, and bulk permanent delete. | **PASSED** |
| `test_08_abandoned_upload_cleanup_policy` | Abandoned upload session TTL cleanup | Backdated session past TTL and verified `cleanupAbandonedTempFiles()` purged both DB rows and disk chunks. | **PASSED** |
| `test_09_image_thumbnail_generation_non_blocking_and_caching` | Non-blocking image preview, Pillow resize, aspect ratio, ETag/304 & original integrity | Uploaded PNG (`800x400`), verified immediate `201` with `PreviewStatus: pending` and `202` on thumbnail endpoint before worker ran; processed job, verified compressed JPEG (`<=360px`, 2:1 ratio), `ETag`, `Cache-Control`, `304 Not Modified`, and unchanged original PNG SHA-256. | **PASSED** |
| `test_10_video_thumbnail_generation_via_ffmpeg` | Video frame extraction via FFmpeg/FFprobe & original integrity | Generated real 2s MP4 clip, uploaded, ran background worker, verified extracted JPEG thumbnail (`<=360px`) and unchanged original MP4 SHA-256. | **PASSED** |
| `test_11_bulk_55_media_uploads_queue_and_throttle` | > 50 simultaneous media uploads & resource-aware bulk throttling | Uploaded 55 PNG images immediately (`201` non-blocking), verified all 55 files immediately browsable, verified persistent queue entered `bulkMode: true` and `throttled: true`, verified batch `/api/previews/status`, and verified progressive worker execution. | **PASSED** |
| `test_12_queue_recovery_after_restart_and_failed_job_retry` | Crash/restart recovery & failed job retries | Claimed job into `running` state, invoked `recoverInterruptedPreviewJobs()`, verified recovery to `pending` (`RetryCount: 1`) and successful completion. Uploaded corrupt JPEG, verified 3 retries -> `failed` with error message, and verified `POST /api/files/<uid>/thumbnail/retry` re-queues cleanly. | **PASSED** |
| `test_13_preview_preserved_on_rename_move_and_cleaned_on_delete` | Rename/move preview persistence, delete cleanup & thumbnail security | Renamed & moved image to `home/archive/renamed.png`, verified thumbnail migrated to new UID without regeneration; permanently deleted from Trash and verified thumbnail + queue entry deleted; verified path traversal and invalid UIDs rejected on thumbnail endpoint. | **PASSED** |

---

## 3. Frontend Analyzer, Unit & Integration Tests (`frontend/test/widget_test.dart`)

Commands executed:
```bash
cd frontend
flutter analyze --no-pub
flutter test --no-pub
```

### Results
- **`flutter analyze`**: `No issues found!` (0 errors, 0 warnings, 0 lints).
- **`flutter test`** (`6 / 6 Passed`):
  1. **Model Serialization (`OvercastFile`, `UploadSessionInfo`, `BulkDeleteResult`)**: Verified metadata parsing, MIME detection, chunked upload session state, and bulk delete responses. (**PASSED**)
  2. **End-to-End Multi-Chunk Upload with Automatic Chunk Retry (`TransferManager`)**: Verified sequential chunk upload, single-chunk HTTP `500` recovery without restarting earlier chunks, finalization, and progress tracking. (**PASSED**)
  3. **Download Cancellation & Safe Disposal (`TransferManager`)**: Verified immediate cancel transition, token cancellation, partial file cleanup, and dispose safety. (**PASSED**)
  4. **Backend Endpoint History (`EndpointHistoryManager`)**: Verified URL normalization, credential/token stripping, deduplication, promoting most recent successful connection, persistence across simulated restart, and endpoint removal. (**PASSED**)
  5. **File Sorting & MIME Category Filtering (`BrowserPreferencesController`)**: Verified case-insensitive File Name (asc/desc) and Date Modified (asc/desc) sorting, all 7 filter categories (`All`, `Images`, `Videos`, `Audio`, `Text Documents`, `PDFs`, `Other`), combined filter + sort, and persistence across restart. (**PASSED**)
  6. **Automatic Thumbnail Status Polling & Caching (`ThumbnailManager`)**: Verified `pending` -> `ready` automatic status polling against a local mock HTTP server, JPEG byte fetch with `ETag`, LRU caching, and live UI notification without manual refresh. (**PASSED**)

---

## 4. Build, Packaging & Deployment Verification

| Target | Build / Package Script | Verification Status | Output Artifact |
| :--- | :--- | :--- | :--- |
| **Docker Backend Package** | `./deployment/backend/package_backend.sh` | **VERIFIED** — Includes Pillow + FFmpeg in `Dockerfile`, unified `/data` volume mount, `PreviewJobs` migration, and `setup.sh`. | `dist/backend/Overcast-Backend.zip` & `.tar.gz` |
| **Linux Desktop Client** | `./deployment/linux/package_linux.sh` | **VERIFIED** — Built native Linux x64 release with GStreamer video player, thumbnails, sorting, filtering, and endpoint history; installed & verified via `setup.sh`. | `dist/linux/Overcast-Linux.zip` & `.tar.gz` |
| **Android Mobile Client** | `./deployment/android/build.sh` | **VERIFIED** — Built release APK via `flutter build apk --release`. | `dist/android/Overcast-Android.apk` |
| **Windows Desktop Client** | `./deployment/windows/package_windows_from_linux.sh` / `.\deployment\windows\package_windows.ps1` | **TRANSFER ARCHIVE VERIFIED / NATIVE EXE REQUIRES WINDOWS HOST** — `dist/windows/Overcast-Windows.zip` packaged with `setup.ps1` and `package_windows.ps1`; compiling the Windows `.exe` and testing installation without Flutter requires running on a Windows machine. | `dist/windows/Overcast-Windows.zip` |
| **Debian Host Reboot & Physical Android Handset** | `./setup.sh` on Debian & APK install on Android phone | **UNVERIFIED (REQUIRES TARGET HARDWARE)** — `docker-compose.yml` (`restart: unless-stopped`), `setup.sh` (`systemctl enable --now docker`), and persistent SQLite `PreviewJobs` recovery are implemented and unit-tested, but physical Debian host reboot and real Android handset testing must be performed on your target devices. | `dist/backend/Overcast-Backend.zip` & `dist/android/Overcast-Android.apk` |
