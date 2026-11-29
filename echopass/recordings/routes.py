from __future__ import annotations

import hashlib
import re
import secrets
from typing import List, Optional

from fastapi import APIRouter, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from echopass.meeting.summarizer import AnalysisUnavailable

from .store import MAX_CHUNK_BYTES, RecordingError

OWNER_COOKIE = "echopass_recordings"
RECORDING_SESSION = re.compile(r"(?:chat_input_|chat_|wake_)?(rec_[0-9a-f]{32})")


def recording_id_for_session(session_id):
    match = RECORDING_SESSION.fullmatch(session_id)
    return match.group(1) if match else None


def recording_owner(connection):
    token = connection.cookies.get(OWNER_COOKIE, "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise RecordingError("录音库未授权", 404)
    return hashlib.sha256(token.encode()).hexdigest()


class CreateRecording(BaseModel):
    request_id: str = Field(min_length=16, max_length=128)
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    participants: List[str] = Field(default_factory=list, max_length=200)
    speaker_identification_enabled: bool = False


class CompleteRecording(BaseModel):
    chunk_count: int = Field(ge=1)


class RenameRecording(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class RecordingParticipants(BaseModel):
    names: List[str] = Field(default_factory=list, max_length=200)


def recording_router(store, summarizer, list_speakers, export_recording, release_live_session):
    router = APIRouter(prefix="/api/recordings")

    def accepted_names(names):
        return sorted(set(names).intersection(list_speakers()))

    @router.get("")
    def list_recordings(request: Request, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        token = request.cookies.get(OWNER_COOKIE, "")
        if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
            token = secrets.token_urlsafe(32)
        response.set_cookie(
            OWNER_COOKIE, token, httponly=True, secure=request.url.scheme == "https",
            samesite="strict", max_age=60 * 60 * 24 * 365,
        )
        owner = hashlib.sha256(token.encode()).hexdigest()
        return {"recordings": store.list(owner)}

    @router.post("")
    def create_recording(request: Request, body: CreateRecording, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return store.create(
            recording_owner(request), body.request_id, body.title,
            accepted_names(body.participants) if body.speaker_identification_enabled and body.participants else [],
            speaker_identification_enabled=body.speaker_identification_enabled,
        )

    @router.get("/{recording_id}")
    def recording_detail(request: Request, recording_id: str, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return store.detail(recording_owner(request), recording_id)

    @router.patch("/{recording_id}")
    def rename_recording(request: Request, recording_id: str, body: RenameRecording):
        return {"title": store.rename(recording_owner(request), recording_id, body.title)}

    @router.delete("/{recording_id}", status_code=204)
    async def delete_recording(request: Request, recording_id: str):
        origin = request.headers.get("origin")
        if origin is not None and origin != f"{request.url.scheme}://{request.url.netloc}":
            raise RecordingError("请从录音页面发起删除", 403)
        await run_in_threadpool(store.delete, recording_owner(request), recording_id)
        await release_live_session(recording_id)
        return Response(status_code=204)

    @router.put("/{recording_id}/chunks/{sequence}")
    async def upload_chunk(request: Request, recording_id: str, sequence: int):
        owner = recording_owner(request)
        await run_in_threadpool(store.authorize, owner, recording_id, live=True)
        pcm = bytearray()
        async for part in request.stream():
            if len(pcm) + len(part) > MAX_CHUNK_BYTES:
                raise RecordingError("录音分块过大", 413)
            pcm.extend(part)
        return await run_in_threadpool(store.append_audio, owner, recording_id, sequence, bytes(pcm))

    @router.post("/{recording_id}/complete")
    async def complete_recording(request: Request, recording_id: str, body: CompleteRecording):
        result = await run_in_threadpool(store.finish, recording_owner(request), recording_id, body.chunk_count)
        await release_live_session(recording_id)
        return result

    @router.api_route("/{recording_id}/audio", methods=["GET", "HEAD"])
    def recording_audio(request: Request, recording_id: str):
        path = store.audio_path(recording_owner(request), recording_id)
        return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "private, no-store"})

    @router.get("/{recording_id}/waveform")
    def recording_waveform(request: Request, recording_id: str, response: Response):
        response.headers["Cache-Control"] = "private, no-store"
        return {"peaks": store.peaks(recording_owner(request), recording_id)}

    @router.post("/{recording_id}/summary")
    async def recording_summary(request: Request, recording_id: str):
        owner = recording_owner(request)
        version, items = await run_in_threadpool(store.transcript, owner, recording_id)
        if not items:
            raise RecordingError("暂无转录可生成纪要", 400)
        try:
            summary = await summarizer.summarize(items, title="录音纪要", allow_fallback=False)
        except AnalysisUnavailable as exc:
            raise RecordingError(str(exc), 502) from exc
        return await run_in_threadpool(store.save_analysis, owner, recording_id, "summary", version, summary)

    @router.post("/{recording_id}/chapters")
    async def recording_chapters(request: Request, recording_id: str):
        owner = recording_owner(request)
        version, items = await run_in_threadpool(store.transcript, owner, recording_id)
        if not items:
            raise RecordingError("暂无转录可生成章节", 400)
        try:
            chapters = await summarizer.chapters(items, allow_fallback=False)
        except AnalysisUnavailable as exc:
            raise RecordingError(str(exc), 502) from exc
        return await run_in_threadpool(store.save_analysis, owner, recording_id, "chapters", version, chapters)

    @router.put("/{recording_id}/participants")
    def recording_participants(request: Request, recording_id: str, body: RecordingParticipants):
        owner = recording_owner(request)
        store.authorize(owner, recording_id)
        return {"names": store.save_participants(owner, recording_id, accepted_names(body.names))}

    @router.delete("/{recording_id}/chat", status_code=204)
    def clear_recording_chat(request: Request, recording_id: str):
        store.clear_history(recording_owner(request), recording_id)
        return Response(status_code=204)

    @router.get("/{recording_id}/export")
    def download_recording(request: Request, recording_id: str):
        owner = recording_owner(request)
        path = store.audio_path(owner, recording_id)
        detail = store.detail(owner, recording_id)
        summary = detail["summary"]
        current_summary = summary and summary["transcript_version"] == detail["transcript_version"]
        return export_recording(
            path, detail["transcript"], summary["result"] if current_summary else None, detail["title"], recording_id,
        )

    return router
