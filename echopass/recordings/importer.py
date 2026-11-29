"""Durable ingestion of audio files into the regular recording store."""
from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sqlite3
import tempfile
from contextlib import suppress
from pathlib import Path

import numpy as np
from starlette.concurrency import run_in_threadpool

from echopass.asr_errors import ASRSegmentError

from .store import MAX_CHUNK_BYTES, MAX_DURATION_SEC, SAMPLE_RATE, RecordingError

logger = logging.getLogger(__name__)
FORMATS = ("wav", "mp3", "m4a", "aac")
_MAX_PCM_BYTES = MAX_DURATION_SEC * SAMPLE_RATE * 2


class InvalidAudio(ValueError):
    pass


class RecordingImporter:
    def __init__(self, store, max_bytes, *, window_samples, can_transcribe, transcribe, summarize, reset_asr):
        self.store = store
        self.max_bytes = max_bytes
        self.ffmpeg = shutil.which("ffmpeg")
        self.window_samples = window_samples
        self.can_transcribe = can_transcribe
        self.transcribe = transcribe
        self.summarize = summarize
        self.reset_asr = reset_asr
        self.task = None
        self.wake = None

    def start(self):
        if not self.ffmpeg:
            logger.warning("没有找到 FFmpeg，上传录音需要服务端安装 FFmpeg。")
        self.wake = asyncio.Event()
        self.task = asyncio.create_task(self.run(), name="recording-import")

    def notify(self):
        if self.wake is not None:
            self.wake.set()

    async def stop(self):
        if self.task is not None:
            self.task.cancel()
            with suppress(asyncio.CancelledError):
                await self.task

    async def run(self):
        # Hold a separate SQLite writer lock so multiple server processes share one
        # worker without ever holding the recordings database during ASR.
        while True:
            lock = sqlite3.connect(str(self.store.root / "import-worker.sqlite3"), timeout=0, isolation_level=None)
            try:
                try:
                    lock.execute("BEGIN IMMEDIATE")
                except sqlite3.OperationalError:
                    await asyncio.sleep(1)
                    continue
                await run_in_threadpool(self.store.recover_imports)
                await self.process_queue()
            except Exception:
                logger.exception("录音导入队列暂时不可用")
                await asyncio.sleep(1)
            finally:
                lock.close()

    async def process_queue(self):
        summary_task = None
        try:
            while True:
                self.wake.clear()
                if summary_task is not None and summary_task.done():
                    await summary_task
                    summary_task = None
                if summary_task is None:
                    summary = await run_in_threadpool(self.store.pending_import_summary)
                    summary_task = asyncio.create_task(self.generate_summary(*summary)) if summary else None
                job = await run_in_threadpool(self.store.next_import, self.can_transcribe())
                if job is not None:
                    await self.process_until_deleted(job)
                    continue
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), timeout=1)
        finally:
            if summary_task is not None:
                summary_task.cancel()
                with suppress(asyncio.CancelledError):
                    await summary_task

    async def process_until_deleted(self, job):
        async def monitor():
            while await run_in_threadpool(self.store.import_exists, job["recording_id"]):
                await asyncio.sleep(0.5)

        work = asyncio.create_task(self.process(job))
        deletion = asyncio.create_task(monitor())
        try:
            done, _ = await asyncio.wait((work, deletion), return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            for task in (work, deletion):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, deletion, return_exceptions=True)

    async def generate_summary(self, owner, recording_id):
        try:
            await self.summarize(owner, recording_id)
        except RecordingError as exc:
            if exc.status != 404:
                logger.warning("无法生成导入录音的纪要 id=%s: %s", recording_id, exc)
        except Exception:
            logger.exception("无法生成导入录音的纪要 id=%s", recording_id)
        # A canceled task is left pending for the next worker.
        await run_in_threadpool(self.store.clear_import_summary, recording_id)

    async def process(self, job):
        recording_id = job["recording_id"]
        phase = job["phase"]
        try:
            directory = self.store.import_directory(recording_id)
            pcm_path = directory / "normalized.pcm"
            if phase == "parsing":
                if not pcm_path.is_file():
                    await self.decode(directory / "upload.source", pcm_path)
                await self.write_chunks(job, pcm_path)
                await self.set_phase(recording_id, phase, "waiting")
                return
            if phase == "publishing":
                await run_in_threadpool(self.store.finish, job["owner"], recording_id, job["chunk_count"], imported=True)
                await run_in_threadpool(self.store.cleanup_import_files, recording_id)
                return
            if not self.can_transcribe():
                if phase == "transcribing":
                    await self.set_phase(recording_id, phase, "waiting")
                return
            if phase == "waiting":
                if not await self.set_phase(recording_id, phase, "transcribing"):
                    return
                phase = "transcribing"
            start = job["processed_samples"]
            end = min(job["sample_count"], start + self.window_samples())
            pcm = await run_in_threadpool(self.read_pcm, pcm_path, start, end)
            try:
                items = await self.transcribe(job, pcm, start)
            finally:
                self.reset_asr(recording_id)
            await run_in_threadpool(self.store.commit_import_transcript, recording_id, start, end, items)
        except InvalidAudio as exc:
            (self.store.import_directory(recording_id) / "upload.source").unlink(missing_ok=True)
            await self.set_phase(recording_id, phase, "invalid", str(exc))
        except RecordingError as exc:
            if exc.status != 404:
                await self.failed(recording_id, phase, str(exc))
        except ASRSegmentError as exc:
            await self.failed(recording_id, phase, str(exc))
        except Exception:
            logger.exception("录音导入失败 id=%s phase=%s", recording_id, phase)
            await self.failed(recording_id, phase, "")

    async def failed(self, recording_id, phase, message):
        label = {"parsing": "解析音频失败", "publishing": "保存音频失败"}.get(phase, "转写失败")
        next_phase = "parse_failed" if phase == "parsing" else "failed"
        await self.set_phase(recording_id, phase, next_phase, label + ("。" + message if message else "，请重试。"))

    async def set_phase(self, recording_id, expected, phase, error=None):
        return await run_in_threadpool(self.store.set_import_phase, recording_id, expected, phase, error)

    async def decode(self, source, target):
        if not self.ffmpeg:
            raise RecordingError("服务端未安装 FFmpeg", 503)
        for stale in target.parent.glob(".decode-*"):
            stale.unlink(missing_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".decode-", delete=False) as out:
            temporary = Path(out.name)
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                self.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-xerror",
                "-protocol_whitelist", "file,pipe", "-format_whitelist", "wav,mp3,mov,aac",
                "-threads", "1", "-i", str(source), "-map", "0:a:0",
                "-vn", "-sn", "-dn", "-t", str(MAX_DURATION_SEC + 1),
                "-ac", "1", "-ar", str(SAMPLE_RATE), "-c:a", "pcm_s16le", "-f", "s16le", "-y", str(temporary),
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            status = await process.wait()
            if status:
                raise InvalidAudio("无法解码音频。请选择可播放的 WAV、MP3、M4A 或 AAC 文件。")
            size = temporary.stat().st_size
            if size > _MAX_PCM_BYTES:
                raise InvalidAudio("音频时长超过 6 小时，请选择较短的文件。")
            if not size or size % 2:
                raise InvalidAudio("文件没有可用的音频。")
            await run_in_threadpool(self.commit_decoded_file, temporary, target)
        finally:
            if process is not None and process.returncode is None:
                with suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
            temporary.unlink(missing_ok=True)

    @staticmethod
    def commit_decoded_file(temporary, target):
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(str(temporary), str(target))

    async def write_chunks(self, job, path):
        with path.open("rb") as source:
            sequence = job["chunk_count"]
            source.seek(sequence * MAX_CHUNK_BYTES)
            while True:
                pcm = await run_in_threadpool(source.read, MAX_CHUNK_BYTES)
                if not pcm:
                    break
                await run_in_threadpool(
                    self.store.append_audio, job["owner"], job["recording_id"], sequence, pcm, imported=True,
                )
                sequence += 1

    @staticmethod
    def read_pcm(path, start, end):
        with path.open("rb") as stream:
            stream.seek(start * 2)
            pcm = stream.read((end - start) * 2)
        if len(pcm) != (end - start) * 2:
            raise RecordingError("音频数据不完整")
        return np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
