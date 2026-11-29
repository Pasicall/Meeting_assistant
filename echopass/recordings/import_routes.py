from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .importer import FORMATS
from .routes import CreateRecording, recording_owner
from .store import MAX_DURATION_SEC, RecordingError


class ImportFile(CreateRecording):
    filename: str = Field(min_length=1, max_length=255)
    file_size: int = Field(ge=1)
    speaker_threshold: float = Field(default=0.45, ge=0, le=1)
    hotword: str = Field(default="", max_length=2000)
    llm_correction: bool = False


class ReplacementFile(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    file_size: int = Field(ge=1)


def recording_import_router(importer, list_speakers):
    router = APIRouter(prefix="/api/recordings")
    store = importer.store

    def validate_file(body):
        if not importer.ffmpeg:
            raise RecordingError("服务端未安装 FFmpeg，暂时无法上传录音", 503)
        if body.file_size > importer.max_bytes:
            raise RecordingError(f"文件超过上传上限（{importer.max_bytes:,} 字节）", 413)
        filename = body.filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        if Path(filename).suffix.lower().lstrip(".") not in FORMATS:
            raise RecordingError("请选择 WAV、MP3、M4A 或 AAC 文件", 400)
        return filename

    @router.get("/import/config")
    def import_config(response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return {"available": bool(importer.ffmpeg), "formats": FORMATS,
                "max_bytes": importer.max_bytes, "max_duration_sec": MAX_DURATION_SEC}

    @router.post("/import")
    def create_import(request: Request, body: ImportFile):
        owner = recording_owner(request)
        filename = validate_file(body)
        participants = []
        if body.speaker_identification_enabled and body.participants:
            participants = sorted(set(body.participants).intersection(list_speakers()))
        options = {"speaker_threshold": body.speaker_threshold, "hotword": body.hotword,
                   "llm_correction": body.llm_correction}
        return store.create(
            owner, body.request_id, body.title or Path(filename).stem, participants, body.speaker_identification_enabled,
            upload=(filename, body.file_size, options),
        )

    @router.post("/{recording_id}/import/file")
    def replace_file(request: Request, recording_id: str, body: ReplacementFile):
        return store.replace_import(recording_owner(request), recording_id, validate_file(body), body.file_size)

    @router.put("/{recording_id}/import/file")
    async def receive_file(request: Request, recording_id: str):
        owner = recording_owner(request)
        data, stream, revision = await run_in_threadpool(store.stage_import, owner, recording_id)
        if stream is None:
            return data
        path = Path(stream.name)
        limit = data["import_status"]["file_size"]
        size = 0
        try:
            if limit > importer.max_bytes:
                raise RecordingError("文件超过当前部署的上传上限", 413)
            content_length = request.headers.get("content-length")
            if content_length is not None and content_length != str(limit):
                raise RecordingError("文件大小与所选录音不符", 400)
            async for part in request.stream():
                size += len(part)
                if size > limit:
                    raise RecordingError("文件大小与所选录音不符", 413)
                if part:
                    await run_in_threadpool(stream.write, part)
            if size != limit:
                raise RecordingError("文件尚未上传完整，请重新选择原文件", 400)
            await run_in_threadpool(sync_file, stream)
            result = await run_in_threadpool(store.accept_import, owner, recording_id, path, size, revision)
            importer.notify()
            return result
        except ClientDisconnect as exc:
            raise RecordingError("上传未完成，请重新选择原文件", 400) from exc
        finally:
            stream.close()
            path.unlink(missing_ok=True)

    @router.post("/{recording_id}/import/retry")
    async def retry_import(request: Request, recording_id: str):
        result = await run_in_threadpool(store.import_operation, recording_owner(request), recording_id)
        importer.notify()
        return result

    @router.post("/{recording_id}/import/audio-only")
    async def save_audio_only(request: Request, recording_id: str):
        result = await run_in_threadpool(store.import_operation, recording_owner(request), recording_id, audio_only=True)
        importer.notify()
        return result

    return router


def sync_file(stream):
    stream.flush()
    os.fsync(stream.fileno())
    stream.close()
