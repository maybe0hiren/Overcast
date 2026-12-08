import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

from PIL import Image

# Set isolated test directories before importing backend modules
TEST_ROOT = Path(tempfile.mkdtemp(prefix="overcast_test_"))
os.environ["STORAGE"] = str(TEST_ROOT / "storage")
os.environ["PREVIEW_STORAGE"] = str(TEST_ROOT / "preview")
os.environ["TEMP_STORAGE"] = str(TEST_ROOT / "temp")
os.environ["DATABASE_PATH"] = str(TEST_ROOT / "database" / "database.db")
os.environ["CHUNK_UPLOAD_SIZE"] = str(256 * 1024)  # 256 KiB default for fast tests
os.environ["MIN_CHUNK_UPLOAD_SIZE"] = str(64 * 1024)  # 64 KiB min
os.environ["PREVIEW_WORKER_AUTOSTART"] = "0"  # Control background worker deterministically in unit tests
os.environ["PREVIEW_BULK_THRESHOLD"] = "50"

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import main as overcast_main
import database.dbHandlers as dbHandlers
import functions.previewHandlers as previewHandlers


class OvercastBackendTestSuite(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        overcast_main.initialise()
        cls.client = overcast_main.app.test_client()

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(TEST_ROOT, ignore_errors=True)

    def setUp(self):
        # Reset tables and storage between tests
        conn = dbHandlers.getConnection()
        conn.execute("DELETE FROM PreviewJobs")
        conn.execute("DELETE FROM UploadChunks")
        conn.execute("DELETE FROM UploadSessions")
        conn.execute("DELETE FROM Trash")
        conn.execute("DELETE FROM Files")
        conn.close()

        overcast_main.previewWorker._recent_uploads.clear()

        for folder in [
            overcast_main.STORAGE,
            overcast_main.PREVIEW_STORAGE,
            overcast_main.TEMP_STORAGE,
            overcast_main.CHUNK_TEMP_STORAGE,
            overcast_main.ZIP_TEMP_STORAGE,
        ]:
            if folder.exists():
                shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True, exist_ok=True)

    def test_01_health_and_storage(self):
        res = self.client.get("/api/health")
        self.assertEqual(res.status_code, 200)
        data = res.get_json()
        self.assertEqual(data["status"], "ok")
        self.assertTrue(data["database"])
        self.assertTrue(data["storage"])

        s_res = self.client.get("/api/storage")
        self.assertEqual(s_res.status_code, 200)
        s_data = s_res.get_json()
        self.assertGreater(s_data["total"], 0)
        self.assertGreater(s_data["free"], 0)

    def test_02_small_file_upload_and_download(self):
        payload = b"Hello Overcast small file upload test!\n" * 100
        expected_sha = hashlib.sha256(payload).hexdigest()

        res = self.client.post(
            "/api/files/upload",
            data={
                "path": "home/docs/",
                "file": (io.BytesIO(payload), "readme.txt"),
            },
            content_type="multipart/form-data",
        )
        self.assertEqual(res.status_code, 201)
        meta = res.get_json()
        self.assertEqual(meta["FileName"], "readme.txt")
        self.assertEqual(meta["FilePath"], "home/docs/")
        self.assertEqual(meta["Size"], len(payload))
        self.assertEqual(meta["SHA256"], expected_sha)

        dl = self.client.get(f"/api/files/{meta['UniqueID']}/download")
        self.assertEqual(dl.status_code, 200)
        self.assertEqual(dl.data, payload)
        dl.close()

    def test_03_chunked_upload_multi_chunk_and_integrity(self):
        # Create a 700 KiB payload divided into 256 KiB chunks (3 chunks: 256K, 256K, 188K)
        chunk_size = 256 * 1024
        total_size = 700 * 1024
        payload = os.urandom(total_size)
        expected_sha = hashlib.sha256(payload).hexdigest()

        init_res = self.client.post(
            "/api/uploads/init",
            json={
                "fileName": "large_video.mp4",
                "filePath": "home/videos/",
                "totalSize": total_size,
                "chunkSize": chunk_size,
                "totalChunks": 3,
                "sha256": expected_sha,
            },
        )
        self.assertEqual(init_res.status_code, 201)
        session = init_res.get_json()
        upload_id = session["uploadId"]
        self.assertEqual(session["totalChunks"], 3)

        # Upload chunks out of order (2, 0, 1) to verify proper ordered assembly
        for idx in [2, 0, 1]:
            start = idx * chunk_size
            end = min(total_size, start + chunk_size)
            chunk_bytes = payload[start:end]
            chunk_sha = hashlib.sha256(chunk_bytes).hexdigest()

            c_res = self.client.put(
                f"/api/uploads/{upload_id}/chunks/{idx}",
                data={
                    "chunk": (io.BytesIO(chunk_bytes), f"chunk_{idx}.part"),
                },
                headers={"X-Chunk-SHA256": chunk_sha},
                content_type="multipart/form-data",
            )
            self.assertEqual(c_res.status_code, 200, c_res.get_data(as_text=True))

        # Check status before finalizing
        st_res = self.client.get(f"/api/uploads/{upload_id}")
        self.assertEqual(st_res.status_code, 200)
        st_data = st_res.get_json()
        self.assertEqual(st_data["receivedChunks"], [0, 1, 2])
        self.assertEqual(st_data["missingChunks"], [])
        self.assertEqual(st_data["receivedBytes"], total_size)

        # Complete upload
        comp_res = self.client.post(f"/api/uploads/{upload_id}/complete")
        self.assertEqual(comp_res.status_code, 201, comp_res.get_data(as_text=True))
        file_meta = comp_res.get_json()
        self.assertEqual(file_meta["FileName"], "large_video.mp4")
        self.assertEqual(file_meta["FilePath"], "home/videos/")
        self.assertEqual(file_meta["Size"], total_size)
        self.assertEqual(file_meta["SHA256"], expected_sha)

        # Verify temporary chunk folder was cleaned up
        self.assertFalse((overcast_main.CHUNK_TEMP_STORAGE / upload_id).exists())

        # Verify downloaded content matches byte-for-byte
        dl_res = self.client.get(f"/api/files/{file_meta['UniqueID']}/download")
        self.assertEqual(dl_res.status_code, 200)
        self.assertEqual(dl_res.data, payload)
        dl_res.close()

    def test_04_missing_chunk_detection_and_duplicate_chunk_safety(self):
        chunk_size = 128 * 1024
        total_size = 300 * 1024
        payload = os.urandom(total_size)

        init_res = self.client.post(
            "/api/uploads/init",
            json={
                "fileName": "archive.bin",
                "filePath": "home/",
                "totalSize": total_size,
                "chunkSize": chunk_size,
                "totalChunks": 3,
            },
        )
        self.assertEqual(init_res.status_code, 201)
        upload_id = init_res.get_json()["uploadId"]

        # Upload chunk 0 twice (duplicate chunk retry simulation)
        chunk0 = payload[0:chunk_size]
        for _ in range(2):
            res0 = self.client.put(
                f"/api/uploads/{upload_id}/chunks/0",
                data={"chunk": (io.BytesIO(chunk0), "chunk_0.part")},
                content_type="multipart/form-data",
            )
            self.assertEqual(res0.status_code, 200)

        # Try completing while chunks 1 and 2 are missing -> must fail with 400
        early_complete = self.client.post(f"/api/uploads/{upload_id}/complete")
        self.assertEqual(early_complete.status_code, 400)
        err_data = early_complete.get_json()
        self.assertEqual(err_data["missingChunks"], [1, 2])

        # Test resuming session via init with resume=True
        resume_res = self.client.post(
            "/api/uploads/init",
            json={
                "fileName": "archive.bin",
                "filePath": "home/",
                "totalSize": total_size,
                "chunkSize": chunk_size,
                "resume": True,
            },
        )
        self.assertEqual(resume_res.status_code, 200)
        resumed_data = resume_res.get_json()
        self.assertTrue(resumed_data["resumed"])
        self.assertEqual(resumed_data["uploadId"], upload_id)
        self.assertEqual(resumed_data["receivedChunks"], [0])

        # Upload remaining chunks 1 and 2
        for idx in [1, 2]:
            start = idx * chunk_size
            end = min(total_size, start + chunk_size)
            c_res = self.client.put(
                f"/api/uploads/{upload_id}/chunks/{idx}",
                data={"chunk": (io.BytesIO(payload[start:end]), f"c_{idx}.part")},
                content_type="multipart/form-data",
            )
            self.assertEqual(c_res.status_code, 200)

        comp_res = self.client.post(f"/api/uploads/{upload_id}/complete")
        self.assertEqual(comp_res.status_code, 201)
        self.assertEqual(
            comp_res.get_json()["SHA256"],
            hashlib.sha256(payload).hexdigest(),
        )

    def test_05_upload_cancellation_cleans_up_and_prevents_partial_file(self):
        chunk_size = 128 * 1024
        total_size = 256 * 1024
        payload = os.urandom(total_size)

        init_res = self.client.post(
            "/api/uploads/init",
            json={
                "fileName": "cancelled_file.dat",
                "filePath": "home/",
                "totalSize": total_size,
                "chunkSize": chunk_size,
            },
        )
        upload_id = init_res.get_json()["uploadId"]

        # Upload first chunk
        r0 = self.client.put(
            f"/api/uploads/{upload_id}/chunks/0",
            data={"chunk": (io.BytesIO(payload[:chunk_size]), "c0.part")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r0.status_code, 200)
        self.assertTrue((overcast_main.CHUNK_TEMP_STORAGE / upload_id).exists())

        # Cancel upload
        del_res = self.client.delete(f"/api/uploads/{upload_id}")
        self.assertEqual(del_res.status_code, 200)
        self.assertEqual(del_res.get_json()["status"], "cancelled")

        # Verify temporary chunks are deleted and file is not in storage or DB
        self.assertFalse((overcast_main.CHUNK_TEMP_STORAGE / upload_id).exists())
        self.assertEqual(len(list(overcast_main.STORAGE.iterdir())), 0)
        files_res = self.client.get("/api/files")
        self.assertEqual(files_res.get_json(), [])

        # Subsequent chunk upload to cancelled session returns 404
        r1 = self.client.put(
            f"/api/uploads/{upload_id}/chunks/1",
            data={"chunk": (io.BytesIO(payload[chunk_size:]), "c1.part")},
            content_type="multipart/form-data",
        )
        self.assertEqual(r1.status_code, 404)

    def test_06_security_validations(self):
        # 1. Path traversal in filePath
        res = self.client.post(
            "/api/uploads/init",
            json={
                "fileName": "test.txt",
                "filePath": "home/../../etc/",
                "totalSize": 100,
                "chunkSize": 64 * 1024,
            },
        )
        self.assertEqual(res.status_code, 400)

        # 2. Invalid uploadId traversal attempt
        bad_status = self.client.get("/api/uploads/invalid_upload_id_123")
        self.assertIn(bad_status.status_code, (400, 404))
        bad_traversal = self.client.get("/api/uploads/..%2F..%2Fetc")
        self.assertIn(bad_traversal.status_code, (400, 404, 405))

        # 3. Invalid chunk size / corrupt chunk SHA-256
        init_res = self.client.post(
            "/api/uploads/init",
            json={
                "fileName": "sec.bin",
                "filePath": "home/",
                "totalSize": 1024,
                "chunkSize": 64 * 1024,
            },
        )
        self.assertEqual(init_res.status_code, 201)
        upload_id = init_res.get_json()["uploadId"]

        # Out of bounds chunk index
        oob_res = self.client.put(
            f"/api/uploads/{upload_id}/chunks/5",
            data={"chunk": (io.BytesIO(b"x" * 1024), "c5.part")},
            content_type="multipart/form-data",
        )
        self.assertEqual(oob_res.status_code, 400)

        # Wrong byte size for chunk 0
        wrong_size = self.client.put(
            f"/api/uploads/{upload_id}/chunks/0",
            data={"chunk": (io.BytesIO(b"too short"), "c0.part")},
            content_type="multipart/form-data",
        )
        self.assertEqual(wrong_size.status_code, 400)

        # Wrong SHA-256 for chunk 0
        wrong_sha = self.client.put(
            f"/api/uploads/{upload_id}/chunks/0",
            data={"chunk": (io.BytesIO(b"a" * 1024), "c0.part")},
            headers={"X-Chunk-SHA256": "0" * 64},
            content_type="multipart/form-data",
        )
        self.assertEqual(wrong_sha.status_code, 400)

    def test_07_bulk_download_zip_and_bulk_delete(self):
        # Upload 3 files across 2 directories
        files_to_create = [
            ("home/", "alpha.txt", b"Alpha file content"),
            ("home/", "beta.txt", b"Beta file content"),
            ("home/Projects/", "code.py", b"print('Overcast')\n"),
        ]
        created_ids = []
        for fpath, fname, content in files_to_create:
            r = self.client.post(
                "/api/files/upload",
                data={
                    "path": fpath,
                    "file": (io.BytesIO(content), fname),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(r.status_code, 201)
            created_ids.append(r.get_json()["UniqueID"])

        # Test bulk download of 2 files + 1 folder
        zip_res = self.client.post(
            "/api/files/bulk-download",
            json={
                "fileIds": [created_ids[0], created_ids[1]],
                "folderPaths": ["home/Projects/"],
                "basePath": "home/",
                "archiveName": "MySelection.zip",
            },
        )
        self.assertEqual(zip_res.status_code, 200)
        self.assertEqual(zip_res.mimetype, "application/zip")
        zip_bytes = zip_res.data

        with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
            names = set(zf.namelist())
            self.assertIn("alpha.txt", names)
            self.assertIn("beta.txt", names)
            self.assertIn("Projects/code.py", names)
            self.assertEqual(zf.read("alpha.txt"), b"Alpha file content")
            self.assertEqual(zf.read("Projects/code.py"), b"print('Overcast')\n")

        # Verify temporary ZIP file was cleaned up immediately after streaming
        remaining_zips = list(overcast_main.ZIP_TEMP_STORAGE.iterdir())
        self.assertEqual(remaining_zips, [])

        # Test bulk delete (move to Trash) of 1 file + 1 folder
        del_res = self.client.post(
            "/api/files/bulk-delete",
            json={
                "fileIds": [created_ids[0]],
                "folderPaths": ["home/Projects/"],
                "permanent": False,
            },
        )
        self.assertEqual(del_res.status_code, 200)
        del_data = del_res.get_json()
        self.assertEqual(del_data["deletedCount"], 2)
        self.assertEqual(del_data["failed"], [])

        # Only beta.txt should remain in active files
        active_files = self.client.get("/api/files").get_json()
        self.assertEqual(len(active_files), 1)
        self.assertEqual(active_files[0]["FileName"], "beta.txt")

        # Trash should have 2 files
        trash_files = self.client.get("/api/trash").get_json()
        self.assertEqual(len(trash_files), 2)

        # Bulk permanent delete from Trash
        perm_res = self.client.post(
            "/api/files/bulk-delete",
            json={
                "fileIds": [t["UniqueID"] for t in trash_files],
                "permanent": True,
            },
        )
        self.assertEqual(perm_res.status_code, 200)
        self.assertEqual(perm_res.get_json()["deletedCount"], 2)
        self.assertEqual(self.client.get("/api/trash").get_json(), [])

    def test_08_abandoned_upload_cleanup_policy(self):
        init_res = self.client.post(
            "/api/uploads/init",
            json={
                "fileName": "stale.bin",
                "filePath": "home/",
                "totalSize": 1024,
                "chunkSize": 64 * 1024,
            },
        )
        upload_id = init_res.get_json()["uploadId"]
        session_dir = overcast_main.CHUNK_TEMP_STORAGE / upload_id
        self.assertTrue(session_dir.exists())

        # Backdate UpdatedAt in DB beyond TTL
        old_time = (datetime.now() - timedelta(days=2)).isoformat(timespec="seconds")
        conn = dbHandlers.getConnection()
        conn.execute(
            "UPDATE UploadSessions SET UpdatedAt = ? WHERE UploadID = ?",
            (old_time, upload_id),
        )
        conn.close()

        overcast_main.cleanupAbandonedTempFiles()
        self.assertFalse(session_dir.exists())
        self.assertIsNone(dbHandlers.getUploadSession(upload_id))

    def _make_sample_png(self, width=800, height=500, color=(40, 120, 220)) -> bytes:
        buf = io.BytesIO()
        img = Image.new("RGB", (width, height), color)
        img.save(buf, format="PNG")
        return buf.getvalue()

    def test_09_image_thumbnail_generation_non_blocking_and_caching(self):
        png_bytes = self._make_sample_png(800, 400, (12, 180, 140))
        original_sha = hashlib.sha256(png_bytes).hexdigest()

        # Upload returns immediately while thumbnail is queued (pending)
        up = self.client.post(
            "/api/files/upload",
            data={"path": "home/photos/", "file": (io.BytesIO(png_bytes), "sunset.png")},
            content_type="multipart/form-data",
        )
        self.assertEqual(up.status_code, 201)
        meta = up.get_json()
        uid = meta["UniqueID"]
        self.assertEqual(meta["PreviewStatus"], "pending")
        self.assertEqual(meta["MimeType"], "image/png")

        # Thumbnail endpoint returns 202 while pending
        pending_res = self.client.get(f"/api/files/{uid}/thumbnail")
        self.assertEqual(pending_res.status_code, 202)
        self.assertEqual(pending_res.get_json()["status"], "pending")

        # Process one background job
        self.assertTrue(overcast_main.previewWorker.process_one_job())

        # Preview status should now be ready
        st = self.client.get(f"/api/files/{uid}/preview-status")
        self.assertEqual(st.status_code, 200)
        st_data = st.get_json()
        self.assertEqual(st_data["status"], "ready")
        self.assertIn(f"/api/files/{uid}/thumbnail", st_data["thumbnailUrl"])

        # Thumbnail response is valid resized JPEG with ETag & Cache-Control
        thumb_res = self.client.get(f"/api/files/{uid}/thumbnail")
        self.assertEqual(thumb_res.status_code, 200)
        self.assertEqual(thumb_res.mimetype, "image/jpeg")
        etag = thumb_res.headers.get("ETag")
        self.assertTrue(etag)
        self.assertIn("max-age=", thumb_res.headers.get("Cache-Control", ""))

        with Image.open(io.BytesIO(thumb_res.data)) as thumb_img:
            self.assertLessEqual(thumb_img.width, 360)
            self.assertLessEqual(thumb_img.height, 360)
            # Aspect ratio 2:1 preserved
            self.assertAlmostEqual(thumb_img.width / thumb_img.height, 2.0, delta=0.1)
        thumb_res.close()

        # Conditional GET with ETag returns 304 Not Modified
        cached_res = self.client.get(
            f"/api/files/{uid}/thumbnail",
            headers={"If-None-Match": etag},
        )
        self.assertEqual(cached_res.status_code, 304)

        # Original file remains completely untouched
        orig_res = self.client.get(f"/api/files/{uid}/download")
        self.assertEqual(hashlib.sha256(orig_res.data).hexdigest(), original_sha)
        orig_res.close()

    def test_10_video_thumbnail_generation_via_ffmpeg(self):
        ffmpeg = shutil.which("ffmpeg")
        if not ffmpeg:
            self.skipTest("ffmpeg not installed on test host")

        video_tmp = TEST_ROOT / "sample_clip.mp4"
        proc = subprocess.run(
            [
                ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
                "-f", "lavfi", "-i", "testsrc=duration=2:size=640x360:rate=15",
                "-pix_fmt", "yuv420p",
                str(video_tmp),
            ],
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode(errors="ignore"))
        video_bytes = video_tmp.read_bytes()
        original_sha = hashlib.sha256(video_bytes).hexdigest()

        up = self.client.post(
            "/api/files/upload",
            data={"path": "home/videos/", "file": (io.BytesIO(video_bytes), "clip.mp4")},
            content_type="multipart/form-data",
        )
        self.assertEqual(up.status_code, 201)
        uid = up.get_json()["UniqueID"]
        self.assertEqual(up.get_json()["PreviewStatus"], "pending")

        self.assertTrue(overcast_main.previewWorker.process_one_job())

        thumb_res = self.client.get(f"/api/files/{uid}/thumbnail")
        self.assertEqual(thumb_res.status_code, 200)
        self.assertEqual(thumb_res.mimetype, "image/jpeg")
        with Image.open(io.BytesIO(thumb_res.data)) as img:
            self.assertGreater(img.width, 0)
            self.assertLessEqual(img.width, 360)
        thumb_res.close()

        # Verify original video untouched
        dl = self.client.get(f"/api/files/{uid}/download")
        self.assertEqual(hashlib.sha256(dl.data).hexdigest(), original_sha)
        dl.close()

    def test_11_bulk_55_media_uploads_queue_and_throttle(self):
        # Upload 55 media files (> 50 threshold) without blocking uploads
        uploaded_uids = []
        base_png = self._make_sample_png(200, 150, (90, 60, 200))
        for i in range(55):
            r = self.client.post(
                "/api/files/upload",
                data={
                    "path": "home/bulk/",
                    "file": (io.BytesIO(base_png), f"img_{i:03d}.png"),
                },
                content_type="multipart/form-data",
            )
            self.assertEqual(r.status_code, 201)
            uploaded_uids.append(r.get_json()["UniqueID"])

        # All 55 files immediately available in listing
        files_res = self.client.get("/api/files?path=home/bulk/")
        self.assertEqual(len(files_res.get_json()), 55)

        # Queue entered bulk mode (>50 threshold) and holds 55 persistent pending jobs
        q_res = self.client.get("/api/previews/queue").get_json()
        self.assertEqual(q_res["pending"], 55)
        self.assertTrue(q_res["bulkMode"])
        self.assertTrue(q_res["throttled"])

        # Batch preview status endpoint returns status for all 55 items
        batch = self.client.post(
            "/api/previews/status",
            json={"fileIds": uploaded_uids},
        ).get_json()
        self.assertEqual(len(batch["statuses"]), 55)
        self.assertEqual(batch["statuses"][uploaded_uids[0]]["status"], "pending")

        # Worker progressively generates thumbnails cleanly
        for _ in range(5):
            self.assertTrue(overcast_main.previewWorker.process_one_job())
        q_after = self.client.get("/api/previews/queue").get_json()
        self.assertEqual(q_after["completed"], 5)
        self.assertEqual(q_after["pending"], 50)

    def test_12_queue_recovery_after_restart_and_failed_job_retry(self):
        png_bytes = self._make_sample_png(300, 300)
        up = self.client.post(
            "/api/files/upload",
            data={"path": "home/", "file": (io.BytesIO(png_bytes), "recover.png")},
            content_type="multipart/form-data",
        )
        uid = up.get_json()["UniqueID"]

        # Simulate a job stuck in 'running' state when backend crashed/restarted
        job = dbHandlers.claimNextPreviewJob()
        self.assertIsNotNone(job)
        self.assertEqual(job["Status"], "running")

        # On backend restart, recoverInterruptedPreviewJobs resets it to 'pending'
        recovered = dbHandlers.recoverInterruptedPreviewJobs()
        self.assertEqual(recovered, 1)
        reloaded = dbHandlers.getPreviewJobByUid(uid)
        self.assertEqual(reloaded["Status"], "pending")
        self.assertEqual(reloaded["RetryCount"], 1)

        # Worker finishes the recovered job cleanly
        self.assertTrue(overcast_main.previewWorker.process_one_job())
        self.assertEqual(
            self.client.get(f"/api/files/{uid}/preview-status").get_json()["status"],
            "ready",
        )

        # Corrupt image triggers retries and eventually marks 'failed'
        corrupt_up = self.client.post(
            "/api/files/upload",
            data={"path": "home/", "file": (io.BytesIO(b"not-a-valid-jpeg"), "broken.jpg")},
            content_type="multipart/form-data",
        )
        bad_uid = corrupt_up.get_json()["UniqueID"]
        for _ in range(3):
            self.assertTrue(overcast_main.previewWorker.process_one_job())

        bad_status = self.client.get(f"/api/files/{bad_uid}/preview-status").get_json()
        self.assertEqual(bad_status["status"], "failed")
        self.assertTrue(bad_status["error"])

        # Manual retry endpoint re-queues cleanly
        retry_res = self.client.post(f"/api/files/{bad_uid}/thumbnail/retry")
        self.assertEqual(retry_res.status_code, 202)
        self.assertEqual(dbHandlers.getPreviewJobByUid(bad_uid)["Status"], "pending")

    def test_13_preview_preserved_on_rename_move_and_cleaned_on_delete(self):
        png_bytes = self._make_sample_png(400, 400, (200, 100, 50))
        up = self.client.post(
            "/api/files/upload",
            data={"path": "home/", "file": (io.BytesIO(png_bytes), "original.png")},
            content_type="multipart/form-data",
        )
        old_uid = up.get_json()["UniqueID"]
        self.assertTrue(overcast_main.previewWorker.process_one_job())
        self.assertTrue(previewHandlers.getThumbnailPath(old_uid).exists())

        # Rename & move to another folder -> thumbnail moves with file, stays ready
        mv = self.client.put(
            f"/api/files/{old_uid}/path",
            json={"newPath": "home/archive/", "newName": "renamed.png"},
        )
        self.assertEqual(mv.status_code, 200)
        new_uid = mv.get_json()["UniqueID"]
        self.assertNotEqual(old_uid, new_uid)
        self.assertFalse(previewHandlers.getThumbnailPath(old_uid).exists())
        self.assertTrue(previewHandlers.getThumbnailPath(new_uid).exists())
        self.assertEqual(
            self.client.get(f"/api/files/{new_uid}/preview-status").get_json()["status"],
            "ready",
        )

        # Trash and permanently delete -> thumbnail & job removed
        self.assertEqual(self.client.delete(f"/api/files/{new_uid}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/trash/{new_uid}").status_code, 200)
        self.assertFalse(previewHandlers.getThumbnailPath(new_uid).exists())
        self.assertIsNone(dbHandlers.getPreviewJobByUid(new_uid))

        # Security: invalid UIDs rejected on thumbnail endpoint
        bad_uid_res = self.client.get("/api/files/bad..uid/thumbnail")
        self.assertEqual(bad_uid_res.status_code, 400)
        bad_thumb = self.client.get("/api/files/..%2F..%2Fetc/thumbnail")
        self.assertIn(bad_thumb.status_code, (400, 404, 405))


if __name__ == "__main__":
    unittest.main(verbosity=2)
