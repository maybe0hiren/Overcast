import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    from PIL import Image, ImageOps
    PILLOW_AVAILABLE = True
except ImportError:
    Image = None
    ImageOps = None
    PILLOW_AVAILABLE = False

BASE_PATH = Path(__file__).resolve().parents[1]

PREVIEWABLE_IMAGE_EXTENSIONS = {
    "jpg", "jpeg", "png", "gif", "webp", "bmp", "tif", "tiff",
}

PREVIEWABLE_VIDEO_EXTENSIONS = {
    "mp4", "mkv", "avi", "mov", "wmv", "flv", "webm", "m4v",
    "mpeg", "mpg", "3gp",
}

ALL_PREVIEWABLE_EXTENSIONS = (
    PREVIEWABLE_IMAGE_EXTENSIONS | PREVIEWABLE_VIDEO_EXTENSIONS
)

UID_SAFE_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{4,64}$")


def getPreviewStorageDir() -> Path:
    previewStorage = Path(os.getenv("PREVIEW_STORAGE", "preview/"))
    if not previewStorage.is_absolute():
        previewStorage = BASE_PATH / previewStorage
    previewStorage.mkdir(parents=True, exist_ok=True)
    return previewStorage.resolve()


def getStorageDir() -> Path:
    storage = Path(os.getenv("STORAGE", "storage/"))
    if not storage.is_absolute():
        storage = BASE_PATH / storage
    return storage.resolve()


def getPreviewMaxDimension() -> int:
    try:
        return max(64, min(1024, int(os.getenv("PREVIEW_MAX_DIMENSION", "360"))))
    except ValueError:
        return 360


def getPreviewJpegQuality() -> int:
    try:
        return max(40, min(95, int(os.getenv("PREVIEW_JPEG_QUALITY", "82"))))
    except ValueError:
        return 82


def isSafeUid(uniqueID: str) -> bool:
    return bool(uniqueID and UID_SAFE_PATTERN.match(str(uniqueID)))


def getMediaType(fileName: str, fileFormat: str = None, mimeType: str = None):
    ext = (fileFormat or Path(fileName or "").suffix).lstrip(".").lower()
    if ext in PREVIEWABLE_IMAGE_EXTENSIONS:
        return "image"
    if ext in PREVIEWABLE_VIDEO_EXTENSIONS:
        return "video"
    mime = (mimeType or "").lower()
    if mime.startswith("image/") and "svg" not in mime:
        return "image"
    if mime.startswith("video/"):
        return "video"
    return None


def getThumbnailFileName(uniqueID: str) -> str:
    if not isSafeUid(uniqueID):
        raise ValueError("Invalid file unique ID")
    return f"{uniqueID}.jpg"


def getThumbnailPath(uniqueID: str) -> Path:
    previewDir = getPreviewStorageDir()
    thumbPath = (previewDir / getThumbnailFileName(uniqueID)).resolve()
    if thumbPath.parent != previewDir:
        raise ValueError("Invalid thumbnail path")
    return thumbPath


def getPreview(uniqueID: str, fileName: str, fileFormat: str):
    """Backward-compatible lookup returning existing thumbnail filename if present."""
    if not isSafeUid(uniqueID):
        return None
    try:
        thumbPath = getThumbnailPath(uniqueID)
        if thumbPath.exists() and thumbPath.stat().st_size > 0:
            return thumbPath.name
    except ValueError:
        return None
    return None


def deleteThumbnail(uniqueID: str):
    if not isSafeUid(uniqueID):
        return
    try:
        thumbPath = getThumbnailPath(uniqueID)
        thumbPath.unlink(missing_ok=True)
    except (ValueError, OSError):
        pass


def moveThumbnail(oldUID: str, newUID: str):
    """Preserve thumbnail association when a file is renamed or moved."""
    if not isSafeUid(oldUID) or not isSafeUid(newUID):
        return None
    if oldUID == newUID:
        existing = getThumbnailPath(oldUID)
        return existing.name if existing.exists() else None
    try:
        oldPath = getThumbnailPath(oldUID)
        newPath = getThumbnailPath(newUID)
        if oldPath.exists():
            os.replace(oldPath, newPath)
            return newPath.name
    except (ValueError, OSError) as e:
        print(f"Failed to move thumbnail {oldUID} -> {newUID}: {e}")
    return None


def generateImageThumbnail(sourcePath: Path, destPath: Path) -> bool:
    if not PILLOW_AVAILABLE:
        raise RuntimeError("Pillow is not installed on the backend")

    if not sourcePath.exists():
        raise FileNotFoundError(f"Source image missing: {sourcePath.name}")

    maxDim = getPreviewMaxDimension()
    quality = getPreviewJpegQuality()
    destPath.parent.mkdir(parents=True, exist_ok=True)

    fd, tempName = tempfile.mkstemp(
        prefix=f".thumb-{destPath.stem}-",
        suffix=".jpg.tmp",
        dir=str(destPath.parent),
    )
    os.close(fd)
    tempPath = Path(tempName)

    try:
        with Image.open(sourcePath) as img:
            # Take first frame for animated GIFs/WebPs
            if getattr(img, "is_animated", False):
                img.seek(0)
            img = ImageOps.exif_transpose(img)

            # Flatten transparency onto dark neutral background matching Overcast theme
            if img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            ):
                rgba = img.convert("RGBA")
                bg = Image.new("RGB", rgba.size, (13, 20, 36))
                bg.paste(rgba, mask=rgba.split()[3])
                rgbImg = bg
            elif img.mode != "RGB":
                rgbImg = img.convert("RGB")
            else:
                rgbImg = img.copy()

            rgbImg.thumbnail((maxDim, maxDim), Image.Resampling.LANCZOS)
            rgbImg.save(
                tempPath,
                format="JPEG",
                quality=quality,
                optimize=True,
                progressive=True,
            )

        if not tempPath.exists() or tempPath.stat().st_size == 0:
            raise RuntimeError("Generated empty image thumbnail")

        os.replace(tempPath, destPath)
        tempPath = None
        return True
    finally:
        if tempPath is not None:
            tempPath.unlink(missing_ok=True)


def _probeVideoDuration(sourcePath: Path) -> float:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return 0.0
    try:
        proc = subprocess.run(
            [
                ffprobe,
                "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(sourcePath),
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        raw = (proc.stdout or "").strip()
        if raw:
            val = float(raw)
            if val > 0:
                return val
    except (ValueError, subprocess.SubprocessError, OSError):
        pass
    return 0.0


def generateVideoThumbnail(sourcePath: Path, destPath: Path) -> bool:
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg is not installed on the backend")

    if not sourcePath.exists():
        raise FileNotFoundError(f"Source video missing: {sourcePath.name}")

    maxDim = getPreviewMaxDimension()
    quality = getPreviewJpegQuality()
    destPath.parent.mkdir(parents=True, exist_ok=True)

    duration = _probeVideoDuration(sourcePath)
    if duration >= 6.0:
        seekSeconds = min(3.0, duration * 0.15)
    elif duration >= 1.5:
        seekSeconds = 0.75
    else:
        seekSeconds = 0.0

    fd, tempRawName = tempfile.mkstemp(
        prefix=f".vthumb-{destPath.stem}-",
        suffix=".jpg",
        dir=str(destPath.parent),
    )
    os.close(fd)
    tempRawPath = Path(tempRawName)

    # Attempt 1: Use FFmpeg thumbnail filter to avoid completely black intro frames
    # Attempt 2: Direct frame extraction at seekSeconds
    # Attempt 3: Direct frame extraction at 0s (for ultra-short or stream-only clips)
    scaleExpr = f"scale='min({maxDim},iw)':-2:force_original_aspect_ratio=decrease"
    attempts = [
        (seekSeconds, f"thumbnail=24,{scaleExpr}"),
        (seekSeconds, scaleExpr),
        (0.0, scaleExpr),
    ]

    lastErr = "FFmpeg failed to extract video frame"
    extracted = False

    try:
        for ss, vf in attempts:
            tempRawPath.unlink(missing_ok=True)
            cmd = [
                ffmpeg,
                "-hide_banner",
                "-loglevel", "error",
                "-y",
                "-threads", "2",
                "-ss", f"{ss:.2f}",
                "-i", str(sourcePath),
                "-vf", vf,
                "-frames:v", "1",
                "-q:v", "4",
                str(tempRawPath),
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=30,
                    check=False,
                )
                if (
                    proc.returncode == 0
                    and tempRawPath.exists()
                    and tempRawPath.stat().st_size > 0
                ):
                    extracted = True
                    break
                if proc.stderr:
                    lastErr = proc.stderr.strip().splitlines()[-1]
            except subprocess.TimeoutExpired:
                lastErr = "FFmpeg frame extraction timed out"
            except OSError as e:
                lastErr = str(e)

        if not extracted:
            raise RuntimeError(lastErr)

        # Re-encode / resize cleanly via Pillow if available for consistent quality & bounds
        if PILLOW_AVAILABLE:
            fd2, tempFinalName = tempfile.mkstemp(
                prefix=f".vthumb-final-{destPath.stem}-",
                suffix=".jpg.tmp",
                dir=str(destPath.parent),
            )
            os.close(fd2)
            tempFinalPath = Path(tempFinalName)
            try:
                with Image.open(tempRawPath) as img:
                    rgb = img.convert("RGB")
                    rgb.thumbnail((maxDim, maxDim), Image.Resampling.LANCZOS)
                    rgb.save(
                        tempFinalPath,
                        format="JPEG",
                        quality=quality,
                        optimize=True,
                        progressive=True,
                    )
                os.replace(tempFinalPath, destPath)
                tempFinalPath = None
            finally:
                if tempFinalPath is not None:
                    tempFinalPath.unlink(missing_ok=True)
        else:
            os.replace(tempRawPath, destPath)
            tempRawPath = None

        return True
    finally:
        if tempRawPath is not None:
            tempRawPath.unlink(missing_ok=True)
