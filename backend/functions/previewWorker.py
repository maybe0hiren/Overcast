import os
import threading
import time
from collections import deque
from pathlib import Path

import database.dbHandlers as dbHandlers
import functions.previewHandlers as previewHandlers


class PreviewWorkerManager:
    """
    Persistent, resource-aware background thumbnail worker pool.
    - Backed by SQLite PreviewJobs table (survives restarts & recovers interrupted jobs).
    - Prioritizes uploads and normal API responsiveness over preview generation.
    - Handles > PREVIEW_BULK_THRESHOLD (default 50) simultaneous media uploads
      without delaying uploads, progressively generating thumbnails as resources allow.
    - Caps video FFmpeg concurrency separately from lightweight image thumbnails.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._wakeup = threading.Event()
        self._stop_event = threading.Event()
        self._started = False
        self._threads = []
        self._recent_uploads = deque()
        self._last_upload_ts = 0.0
        self._video_semaphore = threading.Semaphore(
            self.max_concurrent_videos
        )
        self._active_workers = 0

    @property
    def worker_concurrency(self) -> int:
        try:
            return max(1, min(8, int(os.getenv("PREVIEW_WORKER_CONCURRENCY", "2"))))
        except ValueError:
            return 2

    @property
    def max_concurrent_videos(self) -> int:
        try:
            return max(1, min(4, int(os.getenv("PREVIEW_MAX_CONCURRENT_VIDEOS", "1"))))
        except ValueError:
            return 1

    @property
    def bulk_threshold(self) -> int:
        try:
            return max(1, int(os.getenv("PREVIEW_BULK_THRESHOLD", "50")))
        except ValueError:
            return 50

    @property
    def max_retries(self) -> int:
        try:
            return max(1, min(10, int(os.getenv("PREVIEW_MAX_RETRIES", "3"))))
        except ValueError:
            return 3

    @property
    def cpu_load_limit(self) -> float:
        try:
            return max(0.25, min(4.0, float(os.getenv("PREVIEW_CPU_LOAD_LIMIT", "0.85"))))
        except ValueError:
            return 0.85

    def start(self):
        with self._lock:
            if self._started:
                return
            self._stop_event.clear()
            self._video_semaphore = threading.Semaphore(self.max_concurrent_videos)

            # Recover any jobs that were mid-flight when the server previously stopped
            dbHandlers.recoverInterruptedPreviewJobs()

            # Spawn bounded background worker threads
            count = self.worker_concurrency
            self._threads = []
            for idx in range(count):
                t = threading.Thread(
                    target=self._worker_loop,
                    args=(idx,),
                    name=f"overcast-preview-worker-{idx}",
                    daemon=True,
                )
                t.start()
                self._threads.append(t)

            # Spawn a low-priority startup scanner to queue existing media files missing thumbnails
            scanner = threading.Thread(
                target=self._scan_existing_files_bg,
                name="overcast-preview-scanner",
                daemon=True,
            )
            scanner.start()
            self._threads.append(scanner)
            self._started = True

    def stop(self, timeout: float = 2.0):
        with self._lock:
            if not self._started:
                return
            self._stop_event.set()
            self._wakeup.set()
            threads = list(self._threads)
            self._threads = []
            self._started = False
        for t in threads:
            if t.is_alive() and t is not threading.current_thread():
                t.join(timeout=timeout)

    def _prune_recent_uploads(self, now: float):
        # 60-second rolling upload burst window
        cutoff = now - 60.0
        while self._recent_uploads and self._recent_uploads[0] < cutoff:
            self._recent_uploads.popleft()

    def is_bulk_upload_mode(self) -> bool:
        now = time.monotonic()
        with self._lock:
            self._prune_recent_uploads(now)
            recent_count = len(self._recent_uploads)
        if recent_count > self.bulk_threshold:
            return True
        stats = dbHandlers.getPreviewQueueStats()
        return stats.get("pending", 0) > self.bulk_threshold

    def is_system_under_load(self) -> bool:
        try:
            load1, _, _ = os.getloadavg()
            cpus = os.cpu_count() or 1
            return (load1 / float(cpus)) >= self.cpu_load_limit
        except (OSError, AttributeError):
            return False

    def should_yield_for_uploads(self) -> float:
        """
        Returns a backoff delay in seconds when uploads or system load should take priority,
        or 0.0 when workers may process promptly.
        """
        now = time.monotonic()
        with self._lock:
            self._prune_recent_uploads(now)
            recent_count = len(self._recent_uploads)
            since_last_upload = now - self._last_upload_ts if self._last_upload_ts > 0 else 999.0

        active_sessions = dbHandlers.countActiveUploadSessions()

        # Bulk burst (> 50 media files uploaded together): pause briefly while uploads are still landing
        if recent_count > self.bulk_threshold:
            if since_last_upload < 2.5 or active_sessions > 0:
                return 1.5
            # Progressive paced processing for large queues
            return 0.25

        # Active large chunked uploads in flight: yield slightly so disk & CPU prioritize upload I/O
        if active_sessions >= 2:
            return 0.6

        if self.is_system_under_load():
            return 1.0

        return 0.0

    def enqueue_for_file(
        self,
        fileRecord: dict,
        from_upload: bool = True,
        force: bool = False,
    ):
        if not fileRecord:
            return None

        uid = fileRecord.get("UniqueID")
        fileName = fileRecord.get("FileName") or ""
        fileFormat = fileRecord.get("Format") or ""
        mimeType = fileRecord.get("MimeType")
        sha256 = fileRecord.get("SHA256") or ""
        fileSize = int(fileRecord.get("Size") or 0)

        mediaType = previewHandlers.getMediaType(fileName, fileFormat, mimeType)
        if mediaType is None:
            return None

        # Skip redundant enqueue if matching completed thumbnail already exists on disk
        if not force:
            try:
                thumbPath = previewHandlers.getThumbnailPath(uid)
                existingJob = dbHandlers.getPreviewJobByUid(uid)
                if (
                    existingJob is not None
                    and existingJob["FileSHA256"] == sha256
                    and existingJob["Status"] == "completed"
                    and thumbPath.exists()
                    and thumbPath.stat().st_size > 0
                ):
                    return existingJob
            except ValueError:
                return None

        priority = 10
        if from_upload:
            now = time.monotonic()
            with self._lock:
                self._recent_uploads.append(now)
                self._last_upload_ts = now
                self._prune_recent_uploads(now)
                if len(self._recent_uploads) > self.bulk_threshold:
                    # Bulk batch (> 50): lower priority & larger files after smaller images
                    priority = 30 if mediaType == "image" else 40
                elif mediaType == "video" and fileSize > 25 * 1024 * 1024:
                    priority = 18
        else:
            # Backfill of existing files without thumbnails runs at lower priority than new uploads
            priority = 25 if mediaType == "image" else 35

        job = dbHandlers.enqueuePreviewJob(
            uid=uid,
            fileSha256=sha256,
            mediaType=mediaType,
            fileSize=fileSize,
            priority=priority,
            maxRetries=self.max_retries,
            force=force,
        )
        self._wakeup.set()
        return job

    def queue_missing_existing_files(self, limit: int = 200) -> int:
        missing = dbHandlers.getFilesMissingPreviews(
            previewHandlers.ALL_PREVIEWABLE_EXTENSIONS,
            limit=limit,
        )
        queued = 0
        for record in missing:
            if self._stop_event.is_set():
                break
            job = self.enqueue_for_file(record, from_upload=False)
            if job is not None:
                queued += 1
        return queued

    def _scan_existing_files_bg(self):
        # Delay slightly so initial server startup & first HTTP requests remain instant
        if self._stop_event.wait(1.5):
            return
        try:
            self.queue_missing_existing_files(limit=300)
        except Exception as e:
            print(f"Background preview scanner error: {e}")

    def process_one_job(self) -> bool:
        """Claims and executes a single queued preview job. Returns True if a job was processed."""
        acquired_video = self._video_semaphore.acquire(blocking=False)
        try:
            job = dbHandlers.claimNextPreviewJob(allowVideo=acquired_video)
            if job is None:
                return False

            if job["MediaType"] != "video" and acquired_video:
                self._video_semaphore.release()
                acquired_video = False

            self._execute_job(job)
            return True
        finally:
            if acquired_video:
                self._video_semaphore.release()

    def _execute_job(self, job: dict):
        jobId = job["JobID"]
        uid = job["UID"]
        mediaType = job["MediaType"]

        fileRecord = dbHandlers.getFile(uid)
        if fileRecord is None or fileRecord.get("FilePath") == "Trash/":
            # File was deleted or trashed before preview ran
            dbHandlers.deletePreviewJobsForUid(uid)
            return

        # Skip if file content changed since this job was queued (newer job supersedes it)
        currentSha = str(fileRecord.get("SHA256") or "")
        if job["FileSHA256"] and currentSha and job["FileSHA256"] != currentSha:
            dbHandlers.failPreviewJob(
                jobId,
                "Superseded by newer file version",
                retryable=False,
            )
            return

        fileFormat = (fileRecord.get("Format") or "bin").lstrip(".").lower()
        sourcePath = previewHandlers.getStorageDir() / f"{uid}.{fileFormat}"
        if not sourcePath.exists():
            dbHandlers.failPreviewJob(
                jobId,
                "Original file missing from storage",
                retryable=False,
            )
            return

        try:
            destPath = previewHandlers.getThumbnailPath(uid)
            if mediaType == "image":
                previewHandlers.generateImageThumbnail(sourcePath, destPath)
            elif mediaType == "video":
                previewHandlers.generateVideoThumbnail(sourcePath, destPath)
            else:
                dbHandlers.failPreviewJob(
                    jobId,
                    f"Unsupported media type: {mediaType}",
                    retryable=False,
                )
                return

            dbHandlers.completePreviewJob(jobId, uid, destPath.name)
        except Exception as e:
            dbHandlers.failPreviewJob(jobId, str(e), retryable=True)

    def _worker_loop(self, worker_idx: int):
        while not self._stop_event.is_set():
            try:
                backoff = self.should_yield_for_uploads()
                if backoff > 0:
                    if self._stop_event.wait(backoff):
                        break
                    continue

                processed = self.process_one_job()
                if processed:
                    # Brief yield in bulk mode to keep disk & CPU responsive for user browsing
                    if self.is_bulk_upload_mode():
                        self._stop_event.wait(0.08)
                    continue

                # Idle wait until new work arrives or periodic poll interval elapses
                self._wakeup.wait(timeout=2.0)
                self._wakeup.clear()
            except Exception as e:
                print(f"Preview worker {worker_idx} error: {e}")
                self._stop_event.wait(1.0)

    def get_queue_overview(self) -> dict:
        stats = dbHandlers.getPreviewQueueStats()
        backoff = self.should_yield_for_uploads()
        return {
            **stats,
            "bulkThreshold": self.bulk_threshold,
            "bulkMode": self.is_bulk_upload_mode(),
            "workerConcurrency": self.worker_concurrency,
            "maxConcurrentVideos": self.max_concurrent_videos,
            "throttled": backoff > 0,
            "started": self._started,
        }


previewWorker = PreviewWorkerManager()

