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
from typing import Optional

from echopass.meeting.transcript_buffer import TranscriptItem, merge_transcript_item, normalize_speaker

SAMPLE_RATE = 16000
CHUNK_SECONDS = 5
MAX_CHUNK_BYTES = SAMPLE_RATE * 2 * CHUNK_SECONDS
MAX_CHUNKS = 6 * 60 * 60 // CHUNK_SECONDS + 1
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
                    audio_removed INTEGER NOT NULL DEFAULT 0
                );
            """)
            pending_deletions = list(db.execute("SELECT id FROM recording_deletions WHERE audio_removed = 0"))
        with self.connection(write=True) as db:
            columns = {column["name"] for column in db.execute("PRAGMA table_info(recordings)")}
            if "speaker_identification_enabled" not in columns:
                db.execute("ALTER TABLE recordings ADD COLUMN speaker_identification_enabled INTEGER NOT NULL DEFAULT 0")
                # Recordings made before the switch always attempted speaker identification.
                db.execute("UPDATE recordings SET speaker_identification_enabled = 1")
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

    @staticmethod
    def _recording(db, recording_id, owner=None):
        if owner is None:
            row = db.execute("SELECT * FROM recordings WHERE id = ?", (recording_id,)).fetchone()
        else:
            row = db.execute(
                "SELECT * FROM recordings WHERE id = ? AND owner = ?", (recording_id, owner)
            ).fetchone()
        if row is None:
            raise RecordingError("找不到录音", 404)
        return row

    @staticmethod
    def _metadata(row):
        return {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "saved_at": row["saved_at"],
            "duration_sec": row["sample_count"] / SAMPLE_RATE,
            "chunk_count": row["chunk_count"],
            "transcript_version": row["transcript_version"],
            "speaker_identification_enabled": bool(row["speaker_identification_enabled"]),
            "status": "saved" if row["saved_at"] else "incomplete",
        }

    def authorize(self, owner, recording_id, *, writable=False):
        with self.connection() as db:
            row = self._recording(db, recording_id, owner)
            if writable and row["saved_at"]:
                raise RecordingError("录音已保存")
            return self._metadata(row)

    def create(self, owner, request_id, title, participants, speaker_identification_enabled=False):
        with self.connection(write=True) as db:
            db.execute("""
                INSERT INTO recordings (id, owner, request_id, title, created_at, participants, speaker_identification_enabled)
                VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (owner, request_id) DO NOTHING
            """, ("rec_" + uuid.uuid4().hex, owner, request_id, title, utc_now(),
                  json.dumps(participants), int(speaker_identification_enabled)))
            row = db.execute("SELECT * FROM recordings WHERE owner = ? AND request_id = ?", (owner, request_id)).fetchone()
            return self._metadata(row)

    def list(self, owner):
        with self.connection() as db:
            rows = db.execute("SELECT * FROM recordings WHERE owner = ? ORDER BY created_at DESC, id DESC", (owner,))
            return [self._metadata(row) for row in rows]

    def delete(self, owner, recording_id):
        with self.connection(write=True) as db:
            pending = db.execute("SELECT owner FROM recording_deletions WHERE id = ?", (recording_id,)).fetchone()
            if pending is not None:
                if pending["owner"] != owner:
                    raise RecordingError("找不到录音", 404)
            else:
                self._recording(db, recording_id, owner)
                # Record the remaining filesystem work before removing the index.
                db.execute("INSERT INTO recording_deletions (id, owner) VALUES (?, ?)", (recording_id, owner))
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

    @staticmethod
    def _peaks(pcm):
        samples = array.array("h")
        samples.frombytes(pcm)
        if sys.byteorder != "little":
            samples.byteswap()
        return [max(map(abs, samples[i:i + 1600])) for i in range(0, len(samples), 1600)]

    def append_audio(self, owner, recording_id, sequence, pcm):
        if sequence < 0 or sequence >= MAX_CHUNKS or not pcm or len(pcm) > MAX_CHUNK_BYTES or len(pcm) % 2:
            raise RecordingError("无效的录音分块", 400)
        digest = hashlib.sha256(pcm).hexdigest()
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            existing = db.execute(
                "SELECT digest FROM audio_chunks WHERE recording_id = ? AND sequence = ?", (recording_id, sequence)
            ).fetchone()
            if existing:
                if existing["digest"] != digest:
                    raise RecordingError("分块序号已存在，但音频内容不同")
                return self._metadata(row)
            if row["saved_at"] or sequence != row["chunk_count"]:
                raise RecordingError("录音已保存或分块不连续")
            if row["sample_count"] + len(pcm) // 2 > 6 * 60 * 60 * SAMPLE_RATE:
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

    def finish(self, owner, recording_id, chunk_count):
        with self.connection(write=True) as db:
            row = self._recording(db, recording_id, owner)
            if chunk_count != row["chunk_count"]:
                raise RecordingError("音频分块尚未全部上传")
            if row["saved_at"]:
                return self._metadata(row)
            if not chunk_count:
                raise RecordingError("还没有可保存的音频")
            target = self._wave_path(recording_id)
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as out:
                temp = Path(out.name)
            try:
                with temp.open("wb") as out:
                    with wave.open(out, "wb") as writer:
                        writer.setparams((1, 2, SAMPLE_RATE, row["sample_count"], "NONE", "not compressed"))
                        chunks = db.execute("SELECT * FROM audio_chunks WHERE recording_id = ? ORDER BY sequence", (recording_id,))
                        for chunk in chunks:
                            pcm = self._chunk_path(recording_id, chunk["sequence"]).read_bytes()
                            if len(pcm) != chunk["byte_count"] or hashlib.sha256(pcm).hexdigest() != chunk["digest"]:
                                raise RecordingError("已上传的音频分块校验失败")
                            writer.writeframesraw(pcm)
                    out.flush()
                    os.fsync(out.fileno())
                os.replace(str(temp), str(target))
            finally:
                if temp.exists():
                    temp.unlink()
            db.execute("UPDATE recordings SET saved_at = ? WHERE id = ?", (utc_now(), recording_id))
            result = self._metadata(self._recording(db, recording_id, owner))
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

    def save_analysis(self, owner, recording_id, kind, version, result, title: Optional[str] = None):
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
            if title:
                db.execute("UPDATE recordings SET title = ? WHERE id = ?", (title[:200], recording_id))
            return {"result": result, "transcript_version": version, "generated_at": ts, "title": title or row["title"]}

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
