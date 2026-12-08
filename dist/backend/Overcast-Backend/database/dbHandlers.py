import mimetypes
import os
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

BASE_PATH = Path(__file__).resolve().parents[1]
DB_NAME = os.getenv("DATABASE_PATH", "database/database.db")

ALLOWED_COLUMNS = {
    "UniqueID",
    "FileName",
    "FilePath",
    "LastEdited",
    "Format",
    "PreviewPath",
    "Link",
    "Encryption",
    "Size",
    "SHA256",
    "CreatedAt",
    "MimeType",
}


def getDatabasePath():
    databasePath = Path(DB_NAME)
    if not databasePath.is_absolute():
        databasePath = BASE_PATH / databasePath

    databasePath.parent.mkdir(parents=True, exist_ok=True)
    return databasePath.resolve()


def getConnection():
    try:
        conn = sqlite3.connect(
            str(getDatabasePath()),
            timeout=30,
            isolation_level=None,
        )
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn
    except sqlite3.Error as e:
        print(f"Failed to connect to database: {e}")
        return None


def makeTable():
    conn = getConnection()
    if conn is None:
        return -1

    try:
        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            CREATE TABLE IF NOT EXISTS Files (
                UniqueID TEXT PRIMARY KEY,
                FileName TEXT NOT NULL,
                FilePath TEXT NOT NULL,
                LastEdited TEXT NOT NULL,
                Format TEXT,
                PreviewPath TEXT,
                Link TEXT,
                Encryption TEXT,
                Size INTEGER NOT NULL DEFAULT 0,
                SHA256 TEXT,
                CreatedAt TEXT
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS Trash (
                UID TEXT PRIMARY KEY,
                LastLoc TEXT NOT NULL,
                TrashedDate TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS UploadSessions (
                UploadID TEXT PRIMARY KEY,
                UID TEXT NOT NULL,
                FileName TEXT NOT NULL,
                FilePath TEXT NOT NULL,
                Format TEXT NOT NULL,
                TotalSize INTEGER NOT NULL,
                ChunkSize INTEGER NOT NULL,
                TotalChunks INTEGER NOT NULL,
                ExpectedSHA256 TEXT,
                Encryption TEXT NOT NULL DEFAULT 'none',
                Status TEXT NOT NULL DEFAULT 'uploading',
                CreatedAt TEXT NOT NULL,
                UpdatedAt TEXT NOT NULL
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS UploadChunks (
                UploadID TEXT NOT NULL,
                ChunkIndex INTEGER NOT NULL,
                Size INTEGER NOT NULL,
                SHA256 TEXT,
                ReceivedAt TEXT NOT NULL,
                PRIMARY KEY (UploadID, ChunkIndex),
                FOREIGN KEY (UploadID) REFERENCES UploadSessions(UploadID) ON DELETE CASCADE
            )
        """)

        conn.execute("""
            CREATE TABLE IF NOT EXISTS PreviewJobs (
                JobID INTEGER PRIMARY KEY AUTOINCREMENT,
                UID TEXT NOT NULL,
                FileSHA256 TEXT NOT NULL DEFAULT '',
                MediaType TEXT NOT NULL,
                FileSize INTEGER NOT NULL DEFAULT 0,
                Status TEXT NOT NULL DEFAULT 'pending',
                Priority INTEGER NOT NULL DEFAULT 10,
                RetryCount INTEGER NOT NULL DEFAULT 0,
                MaxRetries INTEGER NOT NULL DEFAULT 3,
                ErrorMessage TEXT,
                PreviewFile TEXT,
                CreatedAt TEXT NOT NULL,
                LastExecutedAt TEXT,
                UpdatedAt TEXT NOT NULL,
                UNIQUE(UID, FileSHA256)
            )
        """)

        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(Files)").fetchall()
        }

        migrations = {
            "Encryption": "ALTER TABLE Files ADD COLUMN Encryption TEXT",
            "Size": "ALTER TABLE Files ADD COLUMN Size INTEGER NOT NULL DEFAULT 0",
            "SHA256": "ALTER TABLE Files ADD COLUMN SHA256 TEXT",
            "CreatedAt": "ALTER TABLE Files ADD COLUMN CreatedAt TEXT",
            "MimeType": "ALTER TABLE Files ADD COLUMN MimeType TEXT",
        }

        for column, statement in migrations.items():
            if column not in columns:
                conn.execute(statement)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_files_path
            ON Files(FilePath)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_files_name_path
            ON Files(FilePath, FileName)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_upload_sessions_updated
            ON UploadSessions(UpdatedAt)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_upload_sessions_lookup
            ON UploadSessions(FilePath, FileName, TotalSize, Status)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_preview_jobs_status_priority
            ON PreviewJobs(Status, Priority, CreatedAt)
        """)

        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_preview_jobs_uid
            ON PreviewJobs(UID)
        """)

        conn.commit()
        return 0

    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to create database table: {e}")
        return -1
    finally:
        conn.close()


def _inferMimeType(fileName, fileFormat=None):
    guessed = mimetypes.guess_type(fileName or "")[0]
    if guessed:
        return guessed
    ext = (fileFormat or Path(fileName or "").suffix).lstrip(".").lower()
    extra = {
        "mkv": "video/x-matroska",
        "webm": "video/webm",
        "m4v": "video/x-m4v",
        "flv": "video/x-flv",
        "webp": "image/webp",
        "flac": "audio/flac",
        "m4a": "audio/mp4",
        "aac": "audio/aac",
        "ogg": "audio/ogg",
        "opus": "audio/opus",
        "md": "text/markdown",
        "log": "text/plain",
        "yaml": "application/x-yaml",
        "yml": "application/x-yaml",
    }
    return extra.get(ext, "application/octet-stream")


def _rowToDict(row):
    if row is None:
        return None

    fileName = row[1]
    fileFormat = row[4]
    mimeType = row[11] if len(row) > 11 and row[11] else _inferMimeType(fileName, fileFormat)

    return {
        "UniqueID": row[0],
        "FileName": fileName,
        "FilePath": row[2],
        "LastEdited": row[3],
        "Format": fileFormat,
        "PreviewPath": row[5],
        "Link": row[6],
        "Encryption": row[7],
        "Size": row[8],
        "SHA256": row[9],
        "CreatedAt": row[10],
        "MimeType": mimeType,
    }


def _previewJobRowToDict(row):
    if row is None:
        return None

    return {
        "JobID": row[0],
        "UID": row[1],
        "FileSHA256": row[2],
        "MediaType": row[3],
        "FileSize": row[4],
        "Status": row[5],
        "Priority": row[6],
        "RetryCount": row[7],
        "MaxRetries": row[8],
        "ErrorMessage": row[9],
        "PreviewFile": row[10],
        "CreatedAt": row[11],
        "LastExecutedAt": row[12],
        "UpdatedAt": row[13],
    }


def _sessionRowToDict(row):
    if row is None:
        return None

    return {
        "UploadID": row[0],
        "UID": row[1],
        "FileName": row[2],
        "FilePath": row[3],
        "Format": row[4],
        "TotalSize": row[5],
        "ChunkSize": row[6],
        "TotalChunks": row[7],
        "ExpectedSHA256": row[8],
        "Encryption": row[9],
        "Status": row[10],
        "CreatedAt": row[11],
        "UpdatedAt": row[12],
    }


def getFile(uniqueID):
    conn = getConnection()
    if conn is None:
        return None

    try:
        row = conn.execute("""
            SELECT UniqueID, FileName, FilePath, LastEdited,
                   Format, PreviewPath, Link, Encryption,
                   Size, SHA256, CreatedAt, MimeType
            FROM Files
            WHERE UniqueID = ?
        """, (uniqueID,)).fetchone()

        return _rowToDict(row)
    except sqlite3.Error as e:
        print(f"Failed to get file: {e}")
        return None
    finally:
        conn.close()


def getID(filePath, fileName):
    conn = getConnection()
    if conn is None:
        return None

    try:
        row = conn.execute("""
            SELECT UniqueID
            FROM Files
            WHERE FilePath = ? AND FileName = ?
            LIMIT 1
        """, (filePath, fileName)).fetchone()

        return row[0] if row else None
    except sqlite3.Error as e:
        print(f"Failed to get ID: {e}")
        return None
    finally:
        conn.close()


def getValue(uniqueID, column):
    if column not in ALLOWED_COLUMNS:
        raise ValueError(f"Invalid column name: {column}")

    conn = getConnection()
    if conn is None:
        return None

    try:
        row = conn.execute(
            f"SELECT {column} FROM Files WHERE UniqueID = ?",
            (uniqueID,),
        ).fetchone()

        return row[0] if row else None
    except sqlite3.Error as e:
        print(f"Failed to get value: {e}")
        return None
    finally:
        conn.close()


def getFiles(filePath=None, includeTrash=False):
    conn = getConnection()
    if conn is None:
        return []

    try:
        query = """
            SELECT UniqueID, FileName, FilePath, LastEdited,
                   Format, PreviewPath, Link, Encryption,
                   Size, SHA256, CreatedAt, MimeType
            FROM Files
        """
        values = []
        conditions = []

        if filePath is not None:
            conditions.append("FilePath = ?")
            values.append(filePath)

        if not includeTrash:
            conditions.append("FilePath != ?")
            values.append("Trash/")

        if conditions:
            query += " WHERE " + " AND ".join(conditions)

        query += " ORDER BY FilePath, FileName"

        rows = conn.execute(query, values).fetchall()
        return [_rowToDict(row) for row in rows]

    except sqlite3.Error as e:
        print(f"Failed to get files: {e}")
        return []
    finally:
        conn.close()


def getFilesUnderPrefix(folderPrefix, includeTrash=False):
    conn = getConnection()
    if conn is None:
        return []

    try:
        prefix = folderPrefix if folderPrefix.endswith("/") else f"{folderPrefix}/"
        allRows = getFiles(includeTrash=includeTrash)
        return [
            item for item in allRows
            if item["FilePath"] == prefix or item["FilePath"].startswith(prefix)
        ]
    except Exception as e:
        print(f"Failed to get files under prefix: {e}")
        return []
    finally:
        conn.close()


def addFile(
    filePath,
    fileName,
    encryption="none",
    uniqueID=None,
    size=0,
    sha256=None,
    mimeType=None,
):
    if uniqueID is None:
        from functions.stringPlay import makeUID
        uniqueID = makeUID(filePath, fileName)

    fileFormat = Path(fileName).suffix.lstrip(".").lower() or "bin"
    resolvedMime = mimeType or _inferMimeType(fileName, fileFormat)

    try:
        from functions.previewHandlers import getPreview
        previewPath = getPreview(uniqueID, fileName, fileFormat)
    except Exception as e:
        print(f"Preview lookup failed: {e}")
        previewPath = None

    now = datetime.now().isoformat(timespec="seconds")
    conn = getConnection()
    if conn is None:
        return None

    try:
        conn.execute("BEGIN IMMEDIATE")

        conn.execute("""
            INSERT INTO Files (
                UniqueID, FileName, FilePath, LastEdited,
                Format, PreviewPath, Link, Encryption,
                Size, SHA256, CreatedAt, MimeType
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(UniqueID) DO UPDATE SET
                FileName = excluded.FileName,
                FilePath = excluded.FilePath,
                LastEdited = excluded.LastEdited,
                Format = excluded.Format,
                PreviewPath = excluded.PreviewPath,
                Link = NULL,
                Encryption = excluded.Encryption,
                Size = excluded.Size,
                SHA256 = excluded.SHA256,
                MimeType = excluded.MimeType
        """, (
            uniqueID,
            fileName,
            filePath,
            now,
            fileFormat,
            previewPath,
            None,
            encryption or "none",
            int(size),
            sha256,
            now,
            resolvedMime,
        ))

        conn.execute("DELETE FROM Trash WHERE UID = ?", (uniqueID,))

        conn.commit()
        return uniqueID

    except sqlite3.IntegrityError:
        conn.rollback()
        print("A file with the same UniqueID already exists")
        return None
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to add file: {e}")
        return None
    finally:
        conn.close()


def updateFileMetadata(uniqueID, size, sha256):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        now = datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute("""
            UPDATE Files
            SET Size = ?, SHA256 = ?, LastEdited = ?
            WHERE UniqueID = ?
        """, (int(size), sha256, now, uniqueID))

        conn.commit()
        return 0 if cursor.rowcount else -1
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to update metadata: {e}")
        return -1
    finally:
        conn.close()


def setLink(uniqueID, link):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        cursor = conn.execute(
            "UPDATE Files SET Link = ? WHERE UniqueID = ?",
            (link, uniqueID),
        )
        conn.commit()
        return 0 if cursor.rowcount else -1
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to set link: {e}")
        return -1
    finally:
        conn.close()


def makeLink(uniqueID):
    return getValue(uniqueID, "Link")


def updateLastEdited(uniqueID):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        now = datetime.now().isoformat(timespec="seconds")
        cursor = conn.execute(
            "UPDATE Files SET LastEdited = ? WHERE UniqueID = ?",
            (now, uniqueID),
        )
        conn.commit()
        return 0 if cursor.rowcount else -1
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to update LastEdited: {e}")
        return -1
    finally:
        conn.close()


def editPath(uniqueID, newPath, newName):
    from functions.stringPlay import makeUID

    oldFile = getFile(uniqueID)
    if oldFile is None:
        return None

    newUID = makeUID(newPath, newName)

    conn = getConnection()
    if conn is None:
        return None

    try:
        conn.execute("BEGIN IMMEDIATE")

        if newUID != uniqueID:
            existing = conn.execute(
                "SELECT 1 FROM Files WHERE UniqueID = ?",
                (newUID,),
            ).fetchone()
            if existing:
                conn.rollback()
                return None

        newFormat = Path(newName).suffix.lstrip(".").lower() or oldFile["Format"]
        newMime = _inferMimeType(newName, newFormat)
        now = datetime.now().isoformat(timespec="seconds")

        conn.execute("""
            UPDATE Files
            SET UniqueID = ?,
                FileName = ?,
                FilePath = ?,
                Format = ?,
                MimeType = ?,
                Link = NULL,
                LastEdited = ?
            WHERE UniqueID = ?
        """, (
            newUID,
            newName,
            newPath,
            newFormat,
            newMime,
            now,
            uniqueID,
        ))

        conn.commit()
        return newUID

    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to edit path: {e}")
        return None
    finally:
        conn.close()


def moveToTrash(uniqueID):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute("""
            SELECT FilePath, FileName
            FROM Files
            WHERE UniqueID = ?
        """, (uniqueID,)).fetchone()

        if row is None:
            conn.rollback()
            return -1

        if row[0] == "Trash/":
            conn.commit()
            return 0

        lastLoc = row[0]
        now = datetime.now().isoformat(timespec="seconds")

        conn.execute("""
            INSERT INTO Trash (UID, LastLoc, TrashedDate)
            VALUES (?, ?, ?)
            ON CONFLICT(UID) DO UPDATE SET
                LastLoc = excluded.LastLoc,
                TrashedDate = excluded.TrashedDate
        """, (uniqueID, lastLoc, now))

        conn.execute("""
            UPDATE Files
            SET FilePath = 'Trash/',
                Link = NULL,
                LastEdited = ?
            WHERE UniqueID = ?
        """, (now, uniqueID))

        conn.commit()
        return 0

    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to move file to trash: {e}")
        return -1
    finally:
        conn.close()


def restoreFromTrash(uniqueID, newPath, newName):
    from functions.stringPlay import makeUID

    newUID = makeUID(newPath, newName)
    conn = getConnection()
    if conn is None:
        return None

    try:
        conn.execute("BEGIN IMMEDIATE")

        fileRow = conn.execute("""
            SELECT FileName, Format
            FROM Files
            WHERE UniqueID = ? AND FilePath = 'Trash/'
        """, (uniqueID,)).fetchone()

        trashRow = conn.execute("""
            SELECT LastLoc
            FROM Trash
            WHERE UID = ?
        """, (uniqueID,)).fetchone()

        if fileRow is None or trashRow is None:
            conn.rollback()
            return None

        if newUID != uniqueID:
            existing = conn.execute(
                "SELECT 1 FROM Files WHERE UniqueID = ?",
                (newUID,),
            ).fetchone()
            if existing:
                conn.rollback()
                return None

        newFormat = Path(newName).suffix.lstrip(".").lower() or fileRow[1]
        newMime = _inferMimeType(newName, newFormat)
        now = datetime.now().isoformat(timespec="seconds")

        conn.execute("""
            UPDATE Files
            SET UniqueID = ?,
                FileName = ?,
                FilePath = ?,
                Format = ?,
                MimeType = ?,
                Link = NULL,
                LastEdited = ?
            WHERE UniqueID = ?
        """, (newUID, newName, newPath, newFormat, newMime, now, uniqueID))

        conn.execute("DELETE FROM Trash WHERE UID = ?", (uniqueID,))

        conn.commit()
        return newUID

    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to restore file: {e}")
        return None
    finally:
        conn.close()


def permanentlyDelete(uniqueID):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        conn.execute("BEGIN IMMEDIATE")

        row = conn.execute("""
            SELECT 1 FROM Files
            WHERE UniqueID = ? AND FilePath = 'Trash/'
        """, (uniqueID,)).fetchone()

        if row is None:
            conn.rollback()
            return -1

        conn.execute("DELETE FROM Trash WHERE UID = ?", (uniqueID,))
        conn.execute("DELETE FROM PreviewJobs WHERE UID = ?", (uniqueID,))
        conn.execute("DELETE FROM Files WHERE UniqueID = ?", (uniqueID,))

        conn.commit()
        return 0

    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to permanently delete file: {e}")
        return -1
    finally:
        conn.close()


def getTrash():
    conn = getConnection()
    if conn is None:
        return []

    try:
        rows = conn.execute("""
            SELECT UID, LastLoc, TrashedDate
            FROM Trash
            ORDER BY TrashedDate DESC
        """).fetchall()

        return [
            {"UID": row[0], "LastLoc": row[1], "TrashedDate": row[2]}
            for row in rows
        ]
    except sqlite3.Error as e:
        print(f"Failed to get trash: {e}")
        return []
    finally:
        conn.close()


def getTrashLocation(uniqueID):
    conn = getConnection()
    if conn is None:
        return None

    try:
        row = conn.execute(
            "SELECT LastLoc FROM Trash WHERE UID = ?",
            (uniqueID,),
        ).fetchone()
        return row[0] if row else None
    except sqlite3.Error as e:
        print(f"Failed to get trash location: {e}")
        return None
    finally:
        conn.close()


def pathExists(filePath):
    conn = getConnection()
    if conn is None:
        return False

    try:
        row = conn.execute("""
            SELECT 1
            FROM Files
            WHERE FilePath = ? AND FilePath != 'Trash/'
            LIMIT 1
        """, (filePath,)).fetchone()
        return row is not None
    except sqlite3.Error as e:
        print(f"Failed to check path: {e}")
        return False
    finally:
        conn.close()


# --- Chunked Upload Session Database Handlers ---

def createUploadSession(
    uploadID,
    uid,
    fileName,
    filePath,
    fileFormat,
    totalSize,
    chunkSize,
    totalChunks,
    expectedSha256=None,
    encryption="none",
):
    conn = getConnection()
    if conn is None:
        return None

    now = datetime.now().isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            INSERT INTO UploadSessions (
                UploadID, UID, FileName, FilePath, Format,
                TotalSize, ChunkSize, TotalChunks,
                ExpectedSHA256, Encryption, Status,
                CreatedAt, UpdatedAt
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'uploading', ?, ?)
        """, (
            uploadID,
            uid,
            fileName,
            filePath,
            fileFormat,
            int(totalSize),
            int(chunkSize),
            int(totalChunks),
            expectedSha256,
            encryption or "none",
            now,
            now,
        ))
        conn.commit()
        return getUploadSession(uploadID)
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to create upload session: {e}")
        return None
    finally:
        conn.close()


def getUploadSession(uploadID):
    conn = getConnection()
    if conn is None:
        return None

    try:
        row = conn.execute("""
            SELECT UploadID, UID, FileName, FilePath, Format,
                   TotalSize, ChunkSize, TotalChunks,
                   ExpectedSHA256, Encryption, Status,
                   CreatedAt, UpdatedAt
            FROM UploadSessions
            WHERE UploadID = ?
        """, (uploadID,)).fetchone()
        return _sessionRowToDict(row)
    except sqlite3.Error as e:
        print(f"Failed to get upload session: {e}")
        return None
    finally:
        conn.close()


def findResumableUploadSession(filePath, fileName, totalSize, chunkSize=None):
    conn = getConnection()
    if conn is None:
        return None

    try:
        if chunkSize is not None:
            row = conn.execute("""
                SELECT UploadID, UID, FileName, FilePath, Format,
                       TotalSize, ChunkSize, TotalChunks,
                       ExpectedSHA256, Encryption, Status,
                       CreatedAt, UpdatedAt
                FROM UploadSessions
                WHERE FilePath = ? AND FileName = ? AND TotalSize = ?
                  AND ChunkSize = ? AND Status = 'uploading'
                ORDER BY UpdatedAt DESC
                LIMIT 1
            """, (filePath, fileName, int(totalSize), int(chunkSize))).fetchone()
        else:
            row = conn.execute("""
                SELECT UploadID, UID, FileName, FilePath, Format,
                       TotalSize, ChunkSize, TotalChunks,
                       ExpectedSHA256, Encryption, Status,
                       CreatedAt, UpdatedAt
                FROM UploadSessions
                WHERE FilePath = ? AND FileName = ? AND TotalSize = ?
                  AND Status = 'uploading'
                ORDER BY UpdatedAt DESC
                LIMIT 1
            """, (filePath, fileName, int(totalSize))).fetchone()
        return _sessionRowToDict(row)
    except sqlite3.Error as e:
        print(f"Failed to find resumable upload session: {e}")
        return None
    finally:
        conn.close()


def countActiveUploadSessions():
    conn = getConnection()
    if conn is None:
        return 0

    try:
        row = conn.execute("""
            SELECT COUNT(*)
            FROM UploadSessions
            WHERE Status IN ('uploading', 'assembling')
        """).fetchone()
        return int(row[0]) if row else 0
    except sqlite3.Error as e:
        print(f"Failed to count active upload sessions: {e}")
        return 0
    finally:
        conn.close()


def recordUploadChunk(uploadID, chunkIndex, size, sha256=None):
    conn = getConnection()
    if conn is None:
        return -1

    now = datetime.now().isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")

        sessionRow = conn.execute("""
            SELECT Status FROM UploadSessions WHERE UploadID = ?
        """, (uploadID,)).fetchone()

        if sessionRow is None or sessionRow[0] != "uploading":
            conn.rollback()
            return -1

        conn.execute("""
            INSERT INTO UploadChunks (UploadID, ChunkIndex, Size, SHA256, ReceivedAt)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(UploadID, ChunkIndex) DO UPDATE SET
                Size = excluded.Size,
                SHA256 = excluded.SHA256,
                ReceivedAt = excluded.ReceivedAt
        """, (uploadID, int(chunkIndex), int(size), sha256, now))

        conn.execute("""
            UPDATE UploadSessions
            SET UpdatedAt = ?
            WHERE UploadID = ?
        """, (now, uploadID))

        conn.commit()
        return 0
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to record upload chunk: {e}")
        return -1
    finally:
        conn.close()


def getUploadChunks(uploadID):
    conn = getConnection()
    if conn is None:
        return []

    try:
        rows = conn.execute("""
            SELECT ChunkIndex, Size, SHA256, ReceivedAt
            FROM UploadChunks
            WHERE UploadID = ?
            ORDER BY ChunkIndex ASC
        """, (uploadID,)).fetchall()
        return [
            {
                "chunkIndex": row[0],
                "size": row[1],
                "sha256": row[2],
                "receivedAt": row[3],
            }
            for row in rows
        ]
    except sqlite3.Error as e:
        print(f"Failed to get upload chunks: {e}")
        return []
    finally:
        conn.close()


def setUploadSessionStatus(uploadID, status, expectedCurrentStatus=None):
    conn = getConnection()
    if conn is None:
        return False

    now = datetime.now().isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")
        if expectedCurrentStatus is not None:
            cursor = conn.execute("""
                UPDATE UploadSessions
                SET Status = ?, UpdatedAt = ?
                WHERE UploadID = ? AND Status = ?
            """, (status, now, uploadID, expectedCurrentStatus))
        else:
            cursor = conn.execute("""
                UPDATE UploadSessions
                SET Status = ?, UpdatedAt = ?
                WHERE UploadID = ?
            """, (status, now, uploadID))
        conn.commit()
        return cursor.rowcount > 0
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to update upload session status: {e}")
        return False
    finally:
        conn.close()


def deleteUploadSession(uploadID):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM UploadChunks WHERE UploadID = ?", (uploadID,))
        conn.execute("DELETE FROM UploadSessions WHERE UploadID = ?", (uploadID,))
        conn.commit()
        return 0
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to delete upload session: {e}")
        return -1
    finally:
        conn.close()


def getExpiredUploadSessions(cutoffIso):
    conn = getConnection()
    if conn is None:
        return []

    try:
        rows = conn.execute("""
            SELECT UploadID, UID, FileName, FilePath, Format,
                   TotalSize, ChunkSize, TotalChunks,
                   ExpectedSHA256, Encryption, Status,
                   CreatedAt, UpdatedAt
            FROM UploadSessions
            WHERE UpdatedAt < ?
        """, (cutoffIso,)).fetchall()
        return [_sessionRowToDict(row) for row in rows]
    except sqlite3.Error as e:
        print(f"Failed to query expired upload sessions: {e}")
        return []
    finally:
        conn.close()


# --- Persistent Preview Generation Queue Database Handlers ---

def updateFilePreviewPath(uniqueID, previewPath):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        cursor = conn.execute(
            "UPDATE Files SET PreviewPath = ? WHERE UniqueID = ?",
            (previewPath, uniqueID),
        )
        conn.commit()
        return 0 if cursor.rowcount else -1
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to update PreviewPath: {e}")
        return -1
    finally:
        conn.close()


def enqueuePreviewJob(
    uid,
    fileSha256,
    mediaType,
    fileSize=0,
    priority=10,
    maxRetries=3,
    force=False,
):
    conn = getConnection()
    if conn is None:
        return None

    sha = str(fileSha256 or "")
    now = datetime.now().isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")

        existingSame = conn.execute("""
            SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                   Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                   CreatedAt, LastExecutedAt, UpdatedAt
            FROM PreviewJobs
            WHERE UID = ? AND FileSHA256 = ?
        """, (uid, sha)).fetchone()

        if existingSame is not None:
            existingDict = _previewJobRowToDict(existingSame)
            if not force and existingDict["Status"] in ("pending", "running", "completed"):
                conn.commit()
                return existingDict

            # Reset failed or forced job back to pending
            conn.execute("""
                UPDATE PreviewJobs
                SET Status = 'pending',
                    Priority = ?,
                    RetryCount = 0,
                    MaxRetries = ?,
                    ErrorMessage = NULL,
                    UpdatedAt = ?
                WHERE JobID = ?
            """, (int(priority), int(maxRetries), now, existingDict["JobID"]))
            row = conn.execute("""
                SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                       Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                       CreatedAt, LastExecutedAt, UpdatedAt
                FROM PreviewJobs
                WHERE JobID = ?
            """, (existingDict["JobID"],)).fetchone()
            conn.commit()
            return _previewJobRowToDict(row)

        # Remove superseded jobs for older versions of this UID
        conn.execute("DELETE FROM PreviewJobs WHERE UID = ? AND FileSHA256 != ?", (uid, sha))

        cursor = conn.execute("""
            INSERT INTO PreviewJobs (
                UID, FileSHA256, MediaType, FileSize, Status,
                Priority, RetryCount, MaxRetries, ErrorMessage,
                PreviewFile, CreatedAt, LastExecutedAt, UpdatedAt
            )
            VALUES (?, ?, ?, ?, 'pending', ?, 0, ?, NULL, NULL, ?, NULL, ?)
        """, (
            uid,
            sha,
            mediaType,
            int(fileSize or 0),
            int(priority),
            int(maxRetries),
            now,
            now,
        ))
        jobId = cursor.lastrowid
        row = conn.execute("""
            SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                   Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                   CreatedAt, LastExecutedAt, UpdatedAt
            FROM PreviewJobs
            WHERE JobID = ?
        """, (jobId,)).fetchone()
        conn.commit()
        return _previewJobRowToDict(row)
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to enqueue preview job: {e}")
        return None
    finally:
        conn.close()


def claimNextPreviewJob(allowVideo=True, staleRunningSeconds=300):
    conn = getConnection()
    if conn is None:
        return None

    now = datetime.now()
    nowIso = now.isoformat(timespec="seconds")
    staleCutoff = (now - timedelta(seconds=staleRunningSeconds)).isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")

        # Reclaim stale running jobs (e.g., from a crashed worker process)
        conn.execute("""
            UPDATE PreviewJobs
            SET Status = CASE WHEN RetryCount + 1 >= MaxRetries THEN 'failed' ELSE 'pending' END,
                RetryCount = RetryCount + 1,
                ErrorMessage = CASE
                    WHEN RetryCount + 1 >= MaxRetries THEN 'Job timed out after worker interruption'
                    ELSE 'Recovered after worker interruption'
                END,
                UpdatedAt = ?
            WHERE Status = 'running' AND UpdatedAt < ?
        """, (nowIso, staleCutoff))

        if allowVideo:
            row = conn.execute("""
                SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                       Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                       CreatedAt, LastExecutedAt, UpdatedAt
                FROM PreviewJobs
                WHERE Status = 'pending'
                ORDER BY Priority ASC, CreatedAt ASC, JobID ASC
                LIMIT 1
            """).fetchone()
        else:
            row = conn.execute("""
                SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                       Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                       CreatedAt, LastExecutedAt, UpdatedAt
                FROM PreviewJobs
                WHERE Status = 'pending' AND MediaType != 'video'
                ORDER BY Priority ASC, CreatedAt ASC, JobID ASC
                LIMIT 1
            """).fetchone()

        if row is None:
            conn.commit()
            return None

        jobId = row[0]
        conn.execute("""
            UPDATE PreviewJobs
            SET Status = 'running',
                LastExecutedAt = ?,
                UpdatedAt = ?
            WHERE JobID = ?
        """, (nowIso, nowIso, jobId))

        claimed = conn.execute("""
            SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                   Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                   CreatedAt, LastExecutedAt, UpdatedAt
            FROM PreviewJobs
            WHERE JobID = ?
        """, (jobId,)).fetchone()
        conn.commit()
        return _previewJobRowToDict(claimed)
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to claim preview job: {e}")
        return None
    finally:
        conn.close()


def completePreviewJob(jobId, uid, previewFileName):
    conn = getConnection()
    if conn is None:
        return -1

    nowIso = datetime.now().isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            UPDATE PreviewJobs
            SET Status = 'completed',
                PreviewFile = ?,
                ErrorMessage = NULL,
                UpdatedAt = ?
            WHERE JobID = ?
        """, (previewFileName, nowIso, int(jobId)))

        conn.execute("""
            UPDATE Files
            SET PreviewPath = ?
            WHERE UniqueID = ?
        """, (previewFileName, uid))

        conn.commit()
        return 0
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to complete preview job {jobId}: {e}")
        return -1
    finally:
        conn.close()


def failPreviewJob(jobId, errorMessage, retryable=True):
    conn = getConnection()
    if conn is None:
        return -1

    nowIso = datetime.now().isoformat(timespec="seconds")
    errText = str(errorMessage or "Preview generation failed")[:500]

    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("""
            SELECT RetryCount, MaxRetries
            FROM PreviewJobs
            WHERE JobID = ?
        """, (int(jobId),)).fetchone()

        if row is None:
            conn.commit()
            return 0

        newRetries = int(row[0]) + 1
        maxRetries = int(row[1])
        nextStatus = "pending" if (retryable and newRetries < maxRetries) else "failed"

        conn.execute("""
            UPDATE PreviewJobs
            SET Status = ?,
                RetryCount = ?,
                ErrorMessage = ?,
                Priority = Priority + 5,
                UpdatedAt = ?
            WHERE JobID = ?
        """, (nextStatus, newRetries, errText, nowIso, int(jobId)))

        conn.commit()
        return 0
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to record preview job failure {jobId}: {e}")
        return -1
    finally:
        conn.close()


def recoverInterruptedPreviewJobs():
    conn = getConnection()
    if conn is None:
        return 0

    nowIso = datetime.now().isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")
        cursor = conn.execute("""
            UPDATE PreviewJobs
            SET Status = CASE WHEN RetryCount + 1 >= MaxRetries THEN 'failed' ELSE 'pending' END,
                RetryCount = RetryCount + 1,
                ErrorMessage = CASE
                    WHEN RetryCount + 1 >= MaxRetries THEN 'Failed after repeated server restarts'
                    ELSE 'Recovered after server restart'
                END,
                UpdatedAt = ?
            WHERE Status = 'running'
        """, (nowIso,))
        recovered = cursor.rowcount
        conn.commit()
        return recovered
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to recover interrupted preview jobs: {e}")
        return 0
    finally:
        conn.close()


def getPreviewJobByUid(uid):
    conn = getConnection()
    if conn is None:
        return None

    try:
        row = conn.execute("""
            SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                   Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                   CreatedAt, LastExecutedAt, UpdatedAt
            FROM PreviewJobs
            WHERE UID = ?
            ORDER BY JobID DESC
            LIMIT 1
        """, (uid,)).fetchone()
        return _previewJobRowToDict(row)
    except sqlite3.Error as e:
        print(f"Failed to get preview job for {uid}: {e}")
        return None
    finally:
        conn.close()


def getPreviewJobsByUids(uids):
    if not uids:
        return {}

    conn = getConnection()
    if conn is None:
        return {}

    try:
        placeholders = ",".join("?" for _ in uids)
        rows = conn.execute(f"""
            SELECT JobID, UID, FileSHA256, MediaType, FileSize, Status,
                   Priority, RetryCount, MaxRetries, ErrorMessage, PreviewFile,
                   CreatedAt, LastExecutedAt, UpdatedAt
            FROM PreviewJobs
            WHERE UID IN ({placeholders})
            ORDER BY JobID ASC
        """, tuple(uids)).fetchall()
        result = {}
        for row in rows:
            job = _previewJobRowToDict(row)
            result[job["UID"]] = job
        return result
    except sqlite3.Error as e:
        print(f"Failed to batch get preview jobs: {e}")
        return {}
    finally:
        conn.close()


def getPreviewQueueStats():
    conn = getConnection()
    if conn is None:
        return {"pending": 0, "running": 0, "completed": 0, "failed": 0}

    try:
        rows = conn.execute("""
            SELECT Status, COUNT(*)
            FROM PreviewJobs
            GROUP BY Status
        """).fetchall()
        stats = {"pending": 0, "running": 0, "completed": 0, "failed": 0}
        for status, count in rows:
            if status in stats:
                stats[status] = int(count)
        return stats
    except sqlite3.Error as e:
        print(f"Failed to get preview queue stats: {e}")
        return {"pending": 0, "running": 0, "completed": 0, "failed": 0}
    finally:
        conn.close()


def deletePreviewJobsForUid(uid):
    conn = getConnection()
    if conn is None:
        return -1

    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM PreviewJobs WHERE UID = ?", (uid,))
        conn.commit()
        return 0
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to delete preview jobs for {uid}: {e}")
        return -1
    finally:
        conn.close()


def migratePreviewJobUid(oldUid, newUid, newPreviewFile=None):
    conn = getConnection()
    if conn is None:
        return -1

    nowIso = datetime.now().isoformat(timespec="seconds")

    try:
        conn.execute("BEGIN IMMEDIATE")
        if newUid != oldUid:
            conn.execute("DELETE FROM PreviewJobs WHERE UID = ?", (newUid,))
            if newPreviewFile is not None:
                conn.execute("""
                    UPDATE PreviewJobs
                    SET UID = ?, PreviewFile = ?, UpdatedAt = ?
                    WHERE UID = ?
                """, (newUid, newPreviewFile, nowIso, oldUid))
                conn.execute("""
                    UPDATE Files
                    SET PreviewPath = ?
                    WHERE UniqueID = ?
                """, (newPreviewFile, newUid))
            else:
                conn.execute("""
                    UPDATE PreviewJobs
                    SET UID = ?, UpdatedAt = ?
                    WHERE UID = ?
                """, (newUid, nowIso, oldUid))
        conn.commit()
        return 0
    except sqlite3.Error as e:
        conn.rollback()
        print(f"Failed to migrate preview job from {oldUid} to {newUid}: {e}")
        return -1
    finally:
        conn.close()


def getFilesMissingPreviews(supportedFormats, limit=200):
    if not supportedFormats:
        return []

    conn = getConnection()
    if conn is None:
        return []

    try:
        placeholders = ",".join("?" for _ in supportedFormats)
        rows = conn.execute(f"""
            SELECT f.UniqueID, f.FileName, f.FilePath, f.LastEdited,
                   f.Format, f.PreviewPath, f.Link, f.Encryption,
                   f.Size, f.SHA256, f.CreatedAt, f.MimeType
            FROM Files f
            LEFT JOIN PreviewJobs pj
              ON pj.UID = f.UniqueID AND pj.FileSHA256 = COALESCE(f.SHA256, '')
            WHERE f.FilePath != 'Trash/'
              AND LOWER(COALESCE(f.Format, '')) IN ({placeholders})
              AND pj.JobID IS NULL
            ORDER BY f.CreatedAt DESC
            LIMIT ?
        """, (*[fmt.lower() for fmt in supportedFormats], int(limit))).fetchall()
        return [_rowToDict(row) for row in rows]
    except sqlite3.Error as e:
        print(f"Failed to get files missing previews: {e}")
        return []
    finally:
        conn.close()


makeTable()
