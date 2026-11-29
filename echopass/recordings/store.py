from __future__ import annotations

import array
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
import uuid
import wave
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

from echopass.meeting.transcript_buffer import TranscriptItem, merge_transcript_item, normalize_speaker

SAMPLE_RATE = 16000
CHUNK_SECONDS = 5
MAX_CHUNK_BYTES = SAMPLE_RATE * 2 * CHUNK_SECONDS
MAX_DURATION_SEC = 6 * 60 * 60
MAX_CHUNKS = MAX_DURATION_SEC // CHUNK_SECONDS + 1
logger = logging.getLogger(__name__)


class RecordingError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RecordingStore:
    def __init__(self, root: Path):
        self.root = root
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.audio_root = self.root / "audio"
        self.audio_root.mkdir(mode=0o700, exist_ok=True)
        with self.connection(transaction=False) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS recordings (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    saved_at TEXT,
                    sample_count INTEGER NOT NULL DEFAULT 0,
                    chunk_count INTEGER NOT NULL DEFAULT 0,
                    transcript_version INTEGER NOT NULL DEFAULT 0,
                    participants TEXT NOT NULL DEFAULT '[]',
                    speaker_identification_enabled INTEGER NOT NULL DEFAULT 0,
                    UNIQUE (owner, request_id)
                );
                CREATE INDEX IF NOT EXISTS recordings_by_owner
                    ON recordings (owner, created_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS audio_chunks (
                    recording_id TEXT NOT NULL REFERENCES recordings(id),
                    sequence INTEGER NOT NULL,
                    byte_count INTEGER NOT NULL,
                    digest TEXT NOT NULL,
                    peaks TEXT NOT NULL,
                    PRIMARY KEY (recording_id, sequence)
                );
                CREATE TABLE IF NOT EXISTS transcript_lines (
                    recording_id TEXT NOT NULL REFERENCES recordings(id),
                    position INTEGER NOT NULL,
                    id TEXT NOT NULL UNIQUE,
                    data TEXT NOT NULL,
                    PRIMARY KEY (recording_id, position)
                );
                CREATE TABLE IF NOT EXISTS transcript_events (
                    recording_id TEXT NOT NULL REFERENCES recordings(id),
                    source_key TEXT NOT NULL,
                    PRIMARY KEY (recording_id, source_key)
                );
                CREATE TABLE IF NOT EXISTS analyses (
                    recording_id TEXT NOT NULL REFERENCES recordings(id),
                    kind TEXT NOT NULL,
                    transcript_version INTEGER NOT NULL,
                    generated_at TEXT NOT NULL,
                    result TEXT NOT NULL,
                    PRIMARY KEY (recording_id, kind)
                );
                CREATE TABLE IF NOT EXISTS chat_turns (
                    id INTEGER PRIMARY KEY,
                    recording_id TEXT NOT NULL REFERENCES recordings(id),
                    question TEXT NOT NULL,
                    answer TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS chat_turns_by_recording ON chat_turns (recording_id, id);
                CREATE TABLE IF NOT EXISTS recording_deletions (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    request_id TEXT,
                    audio_removed INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS recording_imports (
                    recording_id TEXT PRIMARY KEY REFERENCES recordings(id) ON DELETE CASCADE,
                    filename TEXT NOT NULL,
                    file_size INTEGER NOT NULL,
                    options TEXT NOT NULL,
                    phase TEXT NOT NULL DEFAULT 'awaiting_file',
                    file_revision INTEGER NOT NULL DEFAULT 0,
                    revision INTEGER NOT NULL DEFAULT 0,
                    processed_samples INTEGER NOT NULL DEFAULT 0,
                    error TEXT,
                    audio_only INTEGER NOT NULL DEFAULT 0,
                    summary_pending INTEGER NOT NULL DEFAULT 0
                );
            """)
            pending_deletions = list(db.execute("SELECT id FROM recording_deletions WHERE audio_removed = 0"))
        with self.connection(write=True) as db:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(recordings)")}
            if "speaker_identification_enabled" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN speaker_identification_enabled INTEGER NOT NULL DEFAULT 0")
                # Recordings made before the switch always attempted speaker identification.
                db.execute("UPDATE recordings SET speaker_identification_enabled = 1")
            deletion_columns = {column["name"] for column in db.execute("PRAGMA table_info(recording_deletions)")}
            if "request_id" not in deletion_columns:
                db.execute("ALTER TABLE recording_deletions ADD COLUMN request_id TEXT")
            db.execute("CREATE INDEX IF NOT EXISTS deleted_recording_requests ON recording_deletions (owner, request_id)")
        for row in pending_deletions:
            try:
                self._remove_deleted_audio(row["id"])
            except OSError:
                logger.exception("无法清理已删除录音的音频 id=%s", row["id"])

    @contextmanager
    def connection(self, *, write=False, transaction=True):
        db = sqlite3.connect(str(self.root / "recordings.sqlite3"), timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if transaction:
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    _RECORDING_QUERY = """
        SELECT r.*, i.filename, i.file_size, i.phase AS import_phase,
               i.processed_samples, i.error AS import_error, i.audio_only, i.summary_pending, i.revision AS import_revision
        FROM recordings r LEFT JOIN recording_imports i ON i.recording_id = r.id
    """

    @classmethod
    def _recording(cls, db, recording_id, owner=None):
        if owner is None:
            row = db.execute(cls._RECORDING_QUERY + " WHERE r.id = ?", (recording_id,)).fetchone()
        else:
            row = db.execute(
                cls._RECORDING_QUERY + " WHERE r.id = ? AND r.owner = ?", (recording_id, owner)
            ).fetchone()
        if row is None:
            raise RecordingError("找不到录音", 404)
        return row

    @staticmethod
    def _metadata(row):
        data = {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "saved_at": row["saved_at"],
            "duration_sec": row["sample_count"] / SAMPLE_RATE,
            "chunk_count": row["chunk_count"],
            "transcript_version": row["transcript_version"],
            "speaker_identification_enabled": bool(row["speaker_identification_enabled"]),
            "status": "saved" if row["saved_at"] else "incomplete",
            "source": "upload" if row["import_phase"] else "live",
        }
        if row["import_phase"]:
            data["import_status"] = {
                "phase": row["import_phase"], "filename": row["filename"], "file_size": row["file_size"],
                "processed_sec": row["processed_samples"] / SAMPLE_RATE, "error": row["import_error"],
                "audio_only": bool(row["audio_only"]),
                "summary_pending": bool(row["summary_pending"]),
                "revision": row["import_revision"],
            }
        return data

    def authorize(self, owner, recording_id, *, writable=False, live=False):
        with self.connection() as db:
            row = self._recording(db, recording_id, owner)
            if writable and row["saved_at"]:
                raise RecordingError("录音已保存")
            if live and row["import_phase"]:
                raise RecordingError("上传录音由导入任务处理")
            return self._metadata(row)

    def create(self, owner, request_id, title, participants, speaker_identification_enabled=False, *, upload=None):
        with self.connection(write=True) as db:
            row = db.execute(
                self._RECORDING_QUERY + " WHERE r.owner = ? AND r.request_id = ?", (owner, request_id),
            ).fetchone()
            if row is not None:
                if bool(row["import_phase"]) != bool(upload):
                    raise RecordingError("请求 ID 已用于另一种录音来源")
                return self._metadata(row)
            if upload and db.execute(
                "SELECT 1 FROM recording_deletions WHERE owner = ? AND request_id = ?", (owner, request_id),
            ).fetchone():
                raise RecordingError("这次导入已删除", 410)
            title = (title or "").strip()
            if not title:
                count = db.execute("SELECT COUNT(*) FROM recordings WHERE owner = ?", (owner,)).fetchone()[0]
                title = f"新录音{count + 1}"
            recording_id = "rec_" + uuid.uuid4().hex
            db.execute("""
                INSERT INTO recordings (id, owner, request_id, title, created_at, participants, speaker_identification_enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (recording_id, owner, request_id, title, utc_now(),
                  json.dumps(participants), int(speaker_identification_enabled)))
            if upload:
                filename, size, options = upload
                db.execute("""
                    INSERT INTO recording_imports (recording_id, filename, file_size, options) VALUES (?, ?, ?, ?)
                """, (recording_id, filename, size, json.dumps(options)))
            return self._metadata(self._recording(db, recording_id))

    def list(self, owner):
        with self.connection() as db:
            rows = db.execute(self._RECORDING_QUERY + " WHERE r.owner = ? ORDER BY r.created_at DESC, r.id DESC", (owner,))
            return [self._metadata(row) for row in rows]

    def rename(self, owner, recording_id, title):
        title = title.strip()
        if not title or len(title) > 200:
            raise RecordingError("录音名称需为 1 至 200 个字符", 400)
        with self.connection(write=True) as db:
            self._recording(db, recording_id, owner)
            db.execute("UPDATE recordings SET title = ? WHERE id = ?", (title, recording_id))
        return title

    def delete(self, owner, recording_id):
        with self.connection(write=True) as db:
            pending = db.execute("SELECT owner FROM recording_deletions WHERE id = ?", (recording_id,)).fetchone()
            if pending is not None:
                if pending["owner"] != owner:
                    raise RecordingError("找不到录音", 404)
            else:
                row = self._recording(db, recording_id, owner)
                # Record the remaining filesystem work before removing the index.
                db.execute(
                    "INSERT INTO recording_deletions (id, owner, request_id) VALUES (?, ?, ?)",
                    (recording_id, owner, row["request_id"] if row["import_phase"] else None),
                )
                for table in ("audio_chunks", "transcript_lines", "transcript_events", "analyses", "chat_turns"):
                    db.execute(f"DELETE FROM {table} WHERE recording_id = ?", (recording_id,))
                db.execute("DELETE FROM recordings WHERE id = ?", (recording_id,))
        try:
            self._remove_deleted_audio(recording_id)
        except OSError as exc:
            raise RecordingError("录音资料已移除，音频文件清理失败，请重试", 503) from exc

    def _remove_deleted_audio(self, recording_id):
        with self.connection(write=True) as db:
            pending = db.execute(
                "SELECT audio_removed FROM recording_deletions WHERE id = ?", (recording_id,)
            ).fetchone()
            if pending is None or pending["audio_removed"]:
                return
            directory = self.audio_root / recording_id
            try:
                shutil.rmtree(directory)
            except FileNotFoundError:
                if directory.exists():
                    raise
            db.execute("UPDATE recording_deletions SET audio_removed = 1 WHERE id = ?", (recording_id,))

    @staticmethod
    def _lines(db, recording_id):
        rows = db.execute(
            "SELECT id, data FROM transcript_lines WHERE recording_id = ? ORDER BY position",
            (recording_id,),
        )
        lines = []
        for row in rows:
            line = json.loads(row["data"])
            line["speaker"] = normalize_speaker(line.get("speaker"))
            lines.append({"id": row["id"], **line})
        return lines

    @staticmethod
    def _history(db, recording_id, limit=None):
        rows = list(db.execute(
            "SELECT question, answer FROM chat_turns WHERE recording_id = ? ORDER BY id DESC LIMIT ?",
            (recording_id, -1 if limit is None else limit),
        ))
        return [message for row in reversed(rows) for message in (
            {"role": "user", "content": row["question"]}, {"role": "assistant", "content": row["answer"]},
        )]

    def detail(self, owner, recording_id):
        with self.connection() as db:
            row = self._recording(db, recording_id, owner)
            analyses = {
                result["kind"]: {
                    "result": json.loads(result["result"]),
                    "transcript_version": result["transcript_version"],
                    "generated_at": result["generated_at"],
                }
                for result in db.execute("SELECT * FROM analyses WHERE recording_id = ?", (recording_id,))
            }
            chapters = analyses.get("chapters")
            if chapters:
                for chapter in chapters["result"]:
                    names = (normalize_speaker(name) for name in chapter.get("speakers") or [])
                    chapter["speakers"] = [name for name in names if name]
            return {
                **self._metadata(row),
                "sample_rate": SAMPLE_RATE,
                "audio_url": f"/api/recordings/{recording_id}/audio" if row["saved_at"] and row["sample_count"] else None,
                "transcript": self._lines(db, recording_id),
                "summary": analyses.get("summary"),
                "chapters": chapters,
                "participants": json.loads(row["participants"]),
                "chat": self._history(db, recording_id),
            }

    def _chunk_path(self, recording_id, sequence):
        return self.audio_root / recording_id / "chunks" / f"{sequence}.pcm"

    def _wave_path(self, recording_id):
        return self.audio_root / recording_id / "recording.wav"

    def import_directory(self, recording_id):
        return self.audio_root / recording_id

    def stage_import(self, owner, recording_id):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            if not row["import_phase"]:
                raise RecordingError("找不到导入任务", 404)
            if row["import_phase"] != "awaiting_file":
                return self._metadata(row), None, None
            directory = self.import_directory(recording_id)
            directory.mkdir(mode=0o700, exist_ok=True)
            revision = db.execute(
                "SELECT file_revision FROM recording_imports WHERE recording_id = ?", (recording_id,),
            ).fetchone()[0]
            stream = tempfile.NamedTemporaryFile(dir=directory, prefix=".upload-", delete=False)
            return self._metadata(row), stream, revision

    def accept_import(self, owner, recording_id, path, size, revision):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            if row["import_phase"] != "awaiting_file":
                return self._metadata(row)
            current_revision = db.execute(
                "SELECT file_revision FROM recording_imports WHERE recording_id = ?", (recording_id,),
            ).fetchone()[0]
            if revision != current_revision or size != row["file_size"]:
                raise RecordingError("上传文件与本次导入不符", 400)
            os.replace(str(path), str(self.import_directory(recording_id) / "upload.source"))
            db.execute("""
                UPDATE recording_imports SET phase = 'parsing', error = NULL, revision = revision + 1 WHERE recording_id = ?
            """, (recording_id,))
            return self._metadata(self._recording(db, recording_id, owner))

    def replace_import(self, owner, recording_id, filename, size):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            if row["import_phase"] == "awaiting_file" and row["filename"] == filename and row["file_size"] == size:
                return self._metadata(row)
            if row["import_phase"] != "invalid":
                raise RecordingError("当前任务无需重新选择文件")
            directory = self.import_directory(recording_id)
            (directory / "upload.source").unlink(missing_ok=True)
            db.execute("""
                UPDATE recording_imports SET filename = ?, file_size = ?, phase = 'awaiting_file',
                    file_revision = file_revision + 1, revision = revision + 1, error = NULL WHERE recording_id = ?
            """, (filename, size, recording_id))
            return self._metadata(self._recording(db, recording_id, owner))

    def import_operation(self, owner, recording_id, *, audio_only=False):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            phase = row["import_phase"]
            if phase not in ("failed", "parse_failed"):
                # A repeated request after the state transition can just return the current job.
                if phase in ("parsing", "waiting", "transcribing", "publishing", "ready"):
                    return self._metadata(row)
                raise RecordingError("当前任务无法执行此操作")
            if audio_only and phase == "parse_failed":
                raise RecordingError("解析完成后才能保存音频")
            audio_only = audio_only or bool(row["audio_only"])
            next_phase = ("parsing" if phase == "parse_failed" else
                          "publishing" if audio_only or row["processed_samples"] == row["sample_count"] else "waiting")
            db.execute("""
                UPDATE recording_imports SET phase = ?, error = NULL, audio_only = ?, revision = revision + 1
                WHERE recording_id = ?
            """, (next_phase, int(audio_only), recording_id))
            return self._metadata(self._recording(db, recording_id, owner))

    def next_import(self, can_transcribe):
        with self.connection(write=not can_transcribe) as db:
            if not can_transcribe:
                db.execute("""
                    UPDATE recording_imports SET phase = 'waiting', revision = revision + 1 WHERE phase = 'transcribing'
                """)
            row = db.execute("""
                SELECT i.*, r.owner, r.sample_count, r.chunk_count, r.speaker_identification_enabled
                FROM recording_imports i JOIN recordings r ON r.id = i.recording_id
                WHERE phase IN ('parsing', 'publishing') OR
                      (? AND phase IN ('waiting', 'transcribing'))
                ORDER BY CASE phase WHEN 'publishing' THEN 0 WHEN 'parsing' THEN 1 ELSE 2 END,
                         r.created_at, r.id LIMIT 1
            """, (can_transcribe,)).fetchone()
            return {**dict(row), **json.loads(row["options"])} if row else None

    def set_import_phase(self, recording_id, expected, phase, error=None):
        with self.connection(write=True) as db:
            return bool(db.execute("""
                UPDATE recording_imports SET phase = ?, error = ?, revision = revision + 1
                WHERE recording_id = ? AND phase = ?
            """, (phase, error, recording_id, expected)).rowcount)

    def recover_imports(self):
        with self.connection(write=True) as db:
            for row in db.execute("""
                SELECT recording_id, file_size FROM recording_imports WHERE phase = 'awaiting_file'
            """).fetchall():
                source = self.import_directory(row["recording_id"]) / "upload.source"
                if source.is_file() and source.stat().st_size == row["file_size"]:
                    db.execute("""
                        UPDATE recording_imports SET phase = 'parsing', revision = revision + 1 WHERE recording_id = ?
                    """, (row["recording_id"],))
            db.execute("""
                UPDATE recording_imports SET phase = 'waiting', revision = revision + 1 WHERE phase = 'transcribing'
            """)
            ready = [row[0] for row in db.execute("SELECT recording_id FROM recording_imports WHERE phase = 'ready'")]
        for recording_id in ready:
            self.cleanup_import_files(recording_id)

    def cleanup_import_files(self, recording_id):
        directory = self.import_directory(recording_id)
        for name in ("upload.source", "normalized.pcm", ".decode-*", ".upload-*", ".publish-*"):
            for path in directory.glob(name):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("无法清理导入临时文件 id=%s", recording_id)
        shutil.rmtree(str(directory / "chunks"), ignore_errors=True)

    def import_exists(self, recording_id):
        with self.connection() as db:
            return db.execute(
                "SELECT 1 FROM recording_imports WHERE recording_id = ?", (recording_id,),
            ).fetchone() is not None

    def pending_import_summary(self):
        with self.connection() as db:
            row = db.execute("""
                SELECT r.id, r.owner FROM recording_imports i JOIN recordings r ON r.id = i.recording_id
                WHERE i.summary_pending = 1 ORDER BY r.created_at, r.id LIMIT 1
            """).fetchone()
            return (row["owner"], row["id"]) if row else None

    def clear_import_summary(self, recording_id):
        with self.connection(write=True) as db:
            db.execute("""
                UPDATE recording_imports SET summary_pending = 0, revision = revision + 1 WHERE recording_id = ?
            """, (recording_id,))

    @staticmethod
    def _peaks(pcm):
        samples = array.array("h")
        samples.frombytes(pcm)
        if sys.byteorder != "little":
            samples.byteswap()
        return [max(map(abs, samples[i:i + 1600])) for i in range(0, len(samples), 1600)]

    def append_audio(self, owner, recording_id, sequence, pcm, *, imported=False):
        if sequence < 0 or sequence >= MAX_CHUNKS or not pcm or len(pcm) > MAX_CHUNK_BYTES or len(pcm) % 2:
            raise RecordingError("无效的录音分块", 400)
        digest = hashlib.sha256(pcm).hexdigest()
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            if bool(row["import_phase"]) != imported:
                raise RecordingError("录音来源与写入方式不符")
            existing = db.execute(
                "SELECT digest FROM audio_chunks WHERE recording_id = ? AND sequence = ?", (recording_id, sequence)
            ).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise RecordingError("分块序号已存在，但音频内容不同")
                return self._metadata(row)
            if row["saved_at"] or sequence != row["chunk_count"]:
                raise RecordingError("录音已保存或分块不连续")
            if row["sample_count"] + len(pcm) // 2 > MAX_DURATION_SEC * SAMPLE_RATE:
                raise RecordingError("录音超过 6 小时上限", 400)
            target = self._chunk_path(recording_id, sequence)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            temp = None
            try:
                with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                    temp = Path(out.name)
                    out.write(pcm)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(str(temp), str(target))
            finally:
                if temp is not None and temp.exists():
                    temp.unlink()
            db.execute(
                "INSERT INTO audio_chunks VALUES (?, ?, ?, ?, ?)",
                (recording_id, sequence, len(pcm), digest, json.dumps(self._peaks(pcm))),
            )
            db.execute("""
                UPDATE recordings SET chunk_count = chunk_count + 1, sample_count = sample_count + ?
                WHERE id = ?
            """, (len(pcm) // 2, recording_id))
            return self._metadata(self._recording(db, recording_id, owner))

    def finish(self, owner, recording_id, chunk_count, *, imported=False):
        with self.connection() as db:
            row = self._recording(db, recording_id, owner)
            if bool(row["import_phase"]) != imported:
                raise RecordingError("录音来源与保存方式不符")
            if chunk_count != row["chunk_count"]:
                raise RecordingError("音频分块尚未全部上传")
            if row["saved_at"]:
                return self._metadata(row)
            if not chunk_count:
                raise RecordingError("还没有可保存的音频")
            chunks = db.execute(
                "SELECT * FROM audio_chunks WHERE recording_id = ? ORDER BY sequence", (recording_id,),
            ).fetchall()
        target = self._wave_path(recording_id)
        temp = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".publish-", delete=False) as out:
                temp = Path(out.name)
                with wave.open(out, "wb") as writer:
                    writer.setparams((1, 2, SAMPLE_RATE, row["sample_count"], "NONE", "not compressed"))
                    for chunk in chunks:
                        pcm = self._chunk_path(recording_id, chunk["sequence"]).read_bytes()
                        if len(pcm) != chunk["byte_count"] or hashlib.sha256(pcm).hexdigest() != chunk["digest"]:
                            raise RecordingError("已上传的音频分块校验失败")
                        writer.writeframesraw(pcm)
                out.flush()
                os.fsync(out.fileno())
            with self.connection(write=True) as db:
                row = self._recording(db, recording_id, owner)
                if chunk_count != row["chunk_count"]:
                    raise RecordingError("音频分块尚未全部上传")
                if not row["saved_at"]:
                    os.replace(str(temp), str(target))
                    db.execute("UPDATE recordings SET saved_at = ? WHERE id = ?", (utc_now(), recording_id))
                    if imported:
                        db.execute("""
                            UPDATE recording_imports SET phase = 'ready', error = NULL, summary_pending = ?, revision = revision + 1
                            WHERE recording_id = ?
                        """, (int(row["transcript_version"] > 0), recording_id))
                result = self._metadata(self._recording(db, recording_id, owner))
        except FileNotFoundError:
            result = self.authorize(owner, recording_id)
            if not result["saved_at"]:
                raise
            if result["chunk_count"] != chunk_count:
                raise RecordingError("音频分块尚未全部上传")
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)
        shutil.rmtree(str(target.parent / "chunks"), ignore_errors=True)
        return result

    def audio_path(self, owner, recording_id):
        row = self.authorize(owner, recording_id)
        if not row["saved_at"] or not row["duration_sec"]:
            raise RecordingError("音频尚未保存", 404)
        return self._wave_path(recording_id)

    def peaks(self, owner, recording_id):
        with self.connection() as db:
            self._recording(db, recording_id, owner)
            peaks = [
                value / 32768
                for row in db.execute("SELECT peaks FROM audio_chunks WHERE recording_id = ? ORDER BY sequence", (recording_id,))
                for value in json.loads(row["peaks"])
            ]
        step = max(1, (len(peaks) + 799) // 800)
        return [max(peaks[i:i + step]) for i in range(0, len(peaks), step)]

    def append_transcript(self, recording_id, item: TranscriptItem, source_key: str, merge_adjacent: bool):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id)
            if row["import_phase"]:
                raise RecordingError("上传录音由导入任务处理")
            return self._append_transcript(db, row, item, source_key, merge_adjacent)

    def commit_import_transcript(self, recording_id, start, end, items):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id)
            if row["import_phase"] != "transcribing" or row["processed_samples"] != start:
                raise RecordingError("导入任务状态已变更")
            for index, item in enumerate(items):
                self._append_transcript(db, row, item, f"upload:{start}:{index}", False)
                row = self._recording(db, recording_id)
            phase = "publishing" if end == row["sample_count"] else "transcribing"
            db.execute("""
                UPDATE recording_imports SET processed_samples = ?, phase = ?, revision = revision + 1 WHERE recording_id = ?
            """, (end, phase, recording_id))

    def _append_transcript(self, db, row, item, source_key, merge_adjacent):
        recording_id = row["id"]
        if row["saved_at"]:
            raise RecordingError("录音已保存")
        if item.speaker and not row["speaker_identification_enabled"]:
            item = replace(item, speaker=None)
        if not db.execute("INSERT OR IGNORE INTO transcript_events VALUES (?, ?)", (recording_id, source_key)).rowcount:
            return None
        last = db.execute(
            "SELECT * FROM transcript_lines WHERE recording_id = ? ORDER BY position DESC LIMIT 1",
            (recording_id,),
        ).fetchone()
        if last and merge_adjacent and item.speaker and (previous := TranscriptItem(**json.loads(last["data"]))).speaker == item.speaker:
            position, line_id = last["position"], last["id"]
            merge_transcript_item(previous, item)
            item = previous
            db.execute("UPDATE transcript_lines SET data = ? WHERE id = ?", (json.dumps(item.as_dict()), line_id))
        else:
            position = last["position"] + 1 if last else 0
            line_id = uuid.uuid4().hex
            db.execute(
                "INSERT INTO transcript_lines VALUES (?, ?, ?, ?)",
                (recording_id, position, line_id, json.dumps(item.as_dict())),
            )
        version = row["transcript_version"] + 1
        db.execute("UPDATE recordings SET transcript_version = ? WHERE id = ?", (version, recording_id))
        return {"line": {"id": line_id, **item.as_dict()}, "position": position, "version": version}

    def transcript(self, owner, recording_id):
        with self.connection() as db:
            row = self._recording(db, recording_id, owner)
            lines = self._lines(db, recording_id)
            return row["transcript_version"], [TranscriptItem(**{k: v for k, v in line.items() if k != "id"}) for line in lines]

    def save_analysis(self, owner, recording_id, kind, version, result):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            if row["transcript_version"] != version:
                raise RecordingError("转录已更新，请重新生成")
            ts = utc_now()
            db.execute("""
                INSERT INTO analyses VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (recording_id, kind) DO UPDATE SET
                    transcript_version = excluded.transcript_version, generated_at = excluded.generated_at, result = excluded.result
            """, (recording_id, kind, version, ts, json.dumps(result)))
            return {"result": result, "transcript_version": version, "generated_at": ts, "title": row["title"]}

    def participants(self, owner, recording_id):
        with self.connection() as db:
            return json.loads(self._recording(db, recording_id, owner)["participants"])

    def save_participants(self, owner, recording_id, names):
        with self.connection(write=True) as db:
            self._recording(db, recording_id, owner)
            db.execute("UPDATE recordings SET participants = ? WHERE id = ?", (json.dumps(names), recording_id))
        return names

    def history(self, owner, recording_id, limit):
        with self.connection() as db:
            self._recording(db, recording_id, owner)
            return self._history(db, recording_id, limit)

    def add_turn(self, owner, recording_id, question, answer):
        if not answer or not answer.strip():
            return
        with self.connection(write=True) as db:
            self._recording(db, recording_id, owner)
            db.execute("INSERT INTO chat_turns (recording_id, question, answer) VALUES (?, ?, ?)", (recording_id, question, answer.strip()))

    def clear_history(self, owner, recording_id):
        with self.connection(write=True) as db:
            self._recording(db, recording_id, owner)
            db.execute("DELETE FROM chat_turns WHERE recording_id = ?", (recording_id,))
