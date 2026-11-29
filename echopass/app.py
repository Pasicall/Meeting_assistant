# EchoPass · 实时语音会议助手后端 HTTP/WS API
#
# 启动前务必 cd 到仓库根目录，否则找不到包 echopass：
#   cd /path/to/EchoPass
#   pip install -r requirements.txt
#   export MODELSCOPE_CACHE=~/.cache/modelscope        # 可选
#
# 直接启动：
#   ./scripts/run.sh                                    # 推荐
# 或：
#   uvicorn echopass.app:app --host 0.0.0.0 --port 8765
#
# HTTPS（自签证书示例，麦克风跨机访问常用）：
#   uvicorn echopass.app:app --host 0.0.0.0 --port 8765 \
#     --ssl-keyfile /path/to/key.pem --ssl-certfile /path/to/cert.pem
#
# 说话人声纹：默认不连库（纯内存，重启后注册丢失）。需要持久化时再配 PostgreSQL：
#   export SPEAKER_DEMO_PG_DSN="postgresql://..."      # 启用 PG（env 名沿用，向后兼容）
#   export SPEAKER_DEMO_PG_DSN=""                      # 与默认一致，仅用内存
# 建表：psql ... -f sql/schema.sql
#
# ASR 后端由 asr.provider 选择，SPEAKER_ASR_PROVIDER 可覆盖配置。
# 以下 SPEAKER_VOLC_ASR_* 用于火山 ASR。
#   export SPEAKER_VOLC_ASR_APPID=...         # 必需
#   export SPEAKER_VOLC_ASR_TOKEN=...         # 必需
#   export SPEAKER_VOLC_ASR_CLUSTER=...       # 必需
#   export SPEAKER_VOLC_ASR_WS_URL=wss://openspeech.bytedance.com/api/v2/asr   # 可选
#   export SPEAKER_VOLC_ASR_LANGUAGE=zh-CN    # 可选
#   export SPEAKER_VOLC_ASR_WORKFLOW=...      # 可选
#   export SPEAKER_VOLC_ASR_UID=echopass      # 可选
#   export SPEAKER_VOLC_ASR_SEG_MS=15000      # 可选
#
# KWS（关键词唤醒）仍走本地 FunASR，如需指定权重目录可保留：
#   export SPEAKER_FUNASR_BASE=/path/to/dir
#
# LLM 纠错（可选，兼容 OpenAI API 格式）：
#   export SPEAKER_LLM_API_URL=http://your-llm:8080/v1/chat/completions
#   export SPEAKER_LLM_API_KEY=your-api-key
#   export SPEAKER_LLM_MODEL=qwen2.5-7b-instruct
#   export SPEAKER_ASR_LLM_CORRECTION=0                # 0=关闭(默认), 1=开启 ASR 每段纠错
#   export SPEAKER_ASR_HOTWORD="张三 李四 产品A"        # 热词，空格分隔；前端 query 参数优先级更高
#
# 唤醒词（可选，默认「小云小云」，模型 iic/speech_charctc_kws_phone-xiaoyun）：
#   export SPEAKER_KWS_KEYWORDS=小云小云
#   export SPEAKER_KWS_THRESHOLD=0.75
#
# TTS：HTTP 模式为 OpenAI 兼容 POST /v1/audio/speech（需配置 SPEAKER_TTS_URL）；
# 或火山豆包双向流式（见下行）。PCM 转 WAV 参数见 SPEAKER_TTS_PCM_*。
#   export SPEAKER_TTS_URL=http://your-tts:8080/v1
#   export SPEAKER_TTS_API_KEY=none
#   export SPEAKER_TTS_VOICE=default
#   export SPEAKER_TTS_MODEL=tts-1
#   export SPEAKER_TTS_PROVIDER=openai                 # openai | volc_bidirection
#   export SPEAKER_TTS_PCM_SAMPLE_RATE=24000
#   export SPEAKER_TTS_PCM_CHANNELS=1
#   export SPEAKER_TTS_PCM_SAMPLE_WIDTH=2
#
# 火山豆包「双向流式 TTS」V3（https://www.volcengine.com/docs/6561/1329505）：
#   export SPEAKER_TTS_PROVIDER=volc_bidirection
#   export SPEAKER_TTS_VOLC_WS_URL=wss://openspeech.bytedance.com/api/v3/tts/bidirection  # 可选
#   export SPEAKER_TTS_VOLC_APPID=...                  # 可选；空则沿用 SPEAKER_VOLC_ASR_APPID
#   export SPEAKER_TTS_VOLC_ACCESS_KEY=...             # 可选；空则沿用 SPEAKER_VOLC_ASR_TOKEN
#   export SPEAKER_TTS_VOLC_RESOURCE_ID=seed-tts-2.0   # 2.0 音色；1.0 公版可用 volc.service_type.10029
#   export SPEAKER_TTS_VOLC_SPEAKER=zh_female_xxx_moon_bigtts     # 豆包音色 ID（见控制台音色列表）
#
# 浏览器：HTTP 为 http://<IP>:8765/ ，HTTPS 为 https://<IP>:8765/（自签证书需点「高级」继续）
import asyncio
import base64
import datetime as _dt
import io
import json
import os
import re
import sys
import logging
import time
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from weakref import WeakValueDictionary

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
os.chdir(REPO_ROOT)

# ── 在 funasr 导入之前彻底关闭所有 tqdm 进度条 ─────────────────────────
# FunASR 内部 VAD/ASR/标点/KWS 会各自创建 tqdm；disable_pbar 在部分子模型上不生效。
# 这里做三层防护：
#   1) __init__ 里强制注入 disable=True
#   2) display/refresh/update 打印相关方法改为空操作，彻底兜底
#   3) 对 tqdm.std / tqdm.auto / tqdm.asyncio / tqdm.notebook 同步打补丁
os.environ.setdefault("TQDM_DISABLE", "1")


def _silence_tqdm() -> None:
    import importlib

    _noop = lambda *a, **k: None

    for mod_name in ("tqdm.std", "tqdm.auto", "tqdm.asyncio", "tqdm.notebook", "tqdm"):
        try:
            mod = importlib.import_module(mod_name)
        except Exception:  # noqa: BLE001
            continue
        cls = getattr(mod, "tqdm", None)
        if cls is None or not isinstance(cls, type):
            continue
        orig_init = cls.__init__

        def _patched_init(self, *args, __orig=orig_init, **kwargs):
            kwargs["disable"] = True
            return __orig(self, *args, **kwargs)

        try:
            cls.__init__ = _patched_init
            cls.display = _noop
            cls.refresh = _noop
            cls.update = _noop
            cls.close = _noop
            cls.set_description = _noop
            cls.set_description_str = _noop
            cls.set_postfix = _noop
            cls.set_postfix_str = _noop
        except (TypeError, AttributeError):
            pass


try:
    _silence_tqdm()
except Exception:  # noqa: BLE001
    pass

import threading
import tempfile
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import torch
import torchaudio
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from echopass.engine import (
    CamPlusSpeakerEngine,
    DEFAULT_MODEL_ID,
    create_asr_engine,
    LLMCorrector,
    KWSEngine,
)
from echopass.agent.dialogue_manager import DialogueManager
from echopass.agent.llm_client import LLMChatClient
from echopass.agent.participants import ParticipantsRegistry
from echopass.asr_errors import ASRSegmentError
from echopass.asr_stream_pool import AsrStreamPool
from echopass.meeting.cross_meeting import CrossMeetingRef, CrossMeetingSummarizer
from echopass.meeting.summarizer import MeetingSummarizer
from echopass.meeting.transcript_buffer import TranscriptBuffer, TranscriptItem, format_utterance, normalize_speaker
from echopass.recordings.import_routes import recording_import_router
from echopass.recordings.importer import RecordingImporter
from echopass.recordings.routes import recording_id_for_session, recording_owner, recording_router
from echopass.recordings.store import SAMPLE_RATE, RecordingError, RecordingStore, utc_now
from echopass.session.manager import SessionManager
from echopass.transport.schemas import event_message
from echopass.transport.websocket_server import WebSocketHub
from echopass.config import cfg, config_path, to_bool

SIM_THRESHOLD = cfg("speaker.threshold", "SPEAKER_DEMO_THRESHOLD", 0.45, float)
MODEL_ID = cfg("speaker.model_id", "SPEAKER_DEMO_MODEL_ID", DEFAULT_MODEL_ID, str)
logger = logging.getLogger("echopass")
logger.setLevel(logging.INFO)
if not logger.handlers:
    _h = logging.StreamHandler()
    _h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s - %(message)s", "%H:%M:%S"))
    logger.addHandler(_h)
    logger.propagate = False
logger.info("配置文件: %s", config_path())

# PostgreSQL 仅用于说话人持久化；勿在代码中写真实 DSN。可用 SPEAKER_DEMO_PG_DSN 或 yaml 配置；
# 空字符串表示禁用持久化、仅用内存。
_DEMO_PG_DSN = ""
_pg_dsn_raw = cfg("speaker.pg_dsn", "SPEAKER_DEMO_PG_DSN", _DEMO_PG_DSN, str, allow_empty=True)
PG_DSN = _pg_dsn_raw if _pg_dsn_raw else None

engine = CamPlusSpeakerEngine(
    repo_root=REPO_ROOT, model_id=MODEL_ID, pg_dsn=PG_DSN
)
_speaker_model_error: Optional[str] = None
_speaker_retry_at = 0.0
# KWS 仍用本地 FunASR，权重目录沿用 asr.funasr_base / SPEAKER_FUNASR_BASE。
_funasr_base = cfg("asr.funasr_base", "SPEAKER_FUNASR_BASE", "", str)
FUNASR_BASE = Path(_funasr_base).resolve() if _funasr_base else (REPO_ROOT / "pretrained" / "funasr")
asr_engine = create_asr_engine()
asr_stream_pool = AsrStreamPool() if asr_engine.asr_streaming_enabled else None
_asr_max_segment_sec = getattr(asr_engine, "max_segment_sec", None)
_segment_locks = WeakValueDictionary()
_segments_pending = 0
_live_stream_requests = 0

# LLM：仓库不含密钥；在 config 或环境变量中填写 llm.api_url / api_key / model。
_llm_url   = cfg("llm.api_url", "SPEAKER_LLM_API_URL", "", str)
_llm_key   = cfg("llm.api_key", "SPEAKER_LLM_API_KEY", "", str)
_llm_model = cfg("llm.model",   "SPEAKER_LLM_MODEL",   "", str)
_llm_timeout = max(5.0, cfg("llm.timeout_sec", "SPEAKER_LLM_TIMEOUT_SEC", 120.0, float))
_asr_llm_correction = cfg("llm.asr_correction", "SPEAKER_ASR_LLM_CORRECTION", False, to_bool)
_llm_correction_available = bool(_llm_url and _llm_model)
# ASR 热词（前端 query 参数 hotword 优先级更高）
_asr_hotword_env = cfg("asr.hotword", "SPEAKER_ASR_HOTWORD", "", str) if asr_engine.supports_hotwords else ""
llm_corrector = LLMCorrector(api_url=_llm_url, api_key=_llm_key, model=_llm_model)
llm_chat = LLMChatClient(
    api_url=_llm_url, api_key=_llm_key, model=_llm_model, timeout_sec=_llm_timeout,
)

# 唤醒词引擎（可选，关键词通过 yaml/env 配置）
# kws.enabled 默认 false：不加载本地 CTC 唤醒模型；设为 true 才启用「小云小云」检测
_kws_enabled = cfg("kws.enabled", "SPEAKER_KWS_ENABLED", False, to_bool)
_kws_keywords = cfg("kws.keywords", "SPEAKER_KWS_KEYWORDS", "小云小云", str)
_kws_threshold = cfg("kws.threshold", "SPEAKER_KWS_THRESHOLD", 0.75, float)
_VAD_SILENCE_MS = cfg("meeting.vad.silence_ms", "SPEAKER_VAD_SILENCE_MS", 500, int)
_VAD_MIN_SEC = cfg("meeting.vad.min_sec", "SPEAKER_VAD_MIN_SEC", 2.5, float)
_VAD_MAX_SEC = cfg("meeting.vad.max_sec", "SPEAKER_VAD_MAX_SEC", 8.0, float)
_VAD_SILENCE_THRESH = cfg(
    "meeting.vad.silence_thresh_rms", "SPEAKER_VAD_SILENCE_THRESH", 0.01, float,
)
kws_engine = KWSEngine(
    keywords=_kws_keywords, threshold=_kws_threshold, enabled=_kws_enabled
)

def _normalize_tts_provider(val: object) -> str:
    s = str(val or "").strip().lower()
    return s if s in ("openai", "volc_bidirection") else "volc_bidirection"


# TTS：默认不连任何内网服务；在 yaml/env 中配置 tts.url（OpenAI 兼容）或火山 volc_bidirection 凭据。
# tts.url 允许空串，表示未配置 HTTP TTS（例如仅用火山 TTS）。
_tts_url   = cfg(
    "tts.url", "SPEAKER_TTS_URL",
    "", str,
    allow_empty=True,
)
_tts_key   = cfg("tts.api_key",     "SPEAKER_TTS_API_KEY",     "none", str)
_tts_voice = cfg("tts.voice",       "SPEAKER_TTS_VOICE",       "default", str)
_tts_model = cfg("tts.model",       "SPEAKER_TTS_MODEL",       "tts-1", str)
_tts_provider = cfg(
    "tts.provider", "SPEAKER_TTS_PROVIDER", "volc_bidirection", _normalize_tts_provider,
)
_tts_pcm_sample_rate  = cfg("tts.pcm.sample_rate",  "SPEAKER_TTS_PCM_SAMPLE_RATE",  24000, int)
_tts_pcm_channels     = cfg("tts.pcm.channels",     "SPEAKER_TTS_PCM_CHANNELS",     1, int)
_tts_pcm_sample_width = cfg("tts.pcm.sample_width", "SPEAKER_TTS_PCM_SAMPLE_WIDTH", 2, int)

# 火山豆包「双向流式 TTS」V3（https://www.volcengine.com/docs/6561/1329505）
# appid / access_key 留空时自动回落到 asr.volc.appid / asr.volc.token
_tts_volc_ws_url = cfg(
    "tts.volc.ws_url", "SPEAKER_TTS_VOLC_WS_URL",
    "wss://openspeech.bytedance.com/api/v3/tts/bidirection", str,
)
_tts_volc_appid = (cfg("tts.volc.appid", "SPEAKER_TTS_VOLC_APPID", "", str) or "").strip()
if _tts_provider == "volc_bidirection" and not _tts_volc_appid:
    _tts_volc_appid = (cfg("asr.volc.appid", "SPEAKER_VOLC_ASR_APPID", "", str) or "").strip()
_tts_volc_access_key = (cfg("tts.volc.access_key", "SPEAKER_TTS_VOLC_ACCESS_KEY", "", str) or "").strip()
if _tts_provider == "volc_bidirection" and not _tts_volc_access_key:
    _tts_volc_access_key = (cfg("asr.volc.token", "SPEAKER_VOLC_ASR_TOKEN", "", str) or "").strip()
# 默认 seed-tts-2.0：与多数新公版「大模型 2.0」音色一致；若只用 1.0 音色请改 volc.service_type.10029
_tts_volc_resource_id = cfg(
    "tts.volc.resource_id", "SPEAKER_TTS_VOLC_RESOURCE_ID",
    "seed-tts-2.0", str,
)
_tts_volc_speaker = (cfg("tts.volc.speaker", "SPEAKER_TTS_VOLC_SPEAKER", "", str) or "").strip()
_tts_volc_speech_rate = cfg("tts.volc.speech_rate", "SPEAKER_TTS_VOLC_SPEECH_RATE", 0, int)
_tts_volc_loudness_rate = cfg("tts.volc.loudness_rate", "SPEAKER_TTS_VOLC_LOUDNESS_RATE", 0, int)


def _tts_backend_ready() -> bool:
    if _tts_provider == "volc_bidirection":
        return bool(_tts_volc_appid and _tts_volc_access_key)
    return bool(_tts_url)


ws_hub = WebSocketHub()
transcript_buffer = TranscriptBuffer()
recordings = RecordingStore(Path(cfg(
    "recordings.data_dir", "ECHOPASS_RECORDINGS_DIR", str(Path(__file__).resolve().parent.parent / "data" / "recordings"), str,
)).expanduser())
_assistant_ttl_sec = cfg("assistant.ttl_sec", "SPEAKER_ASSISTANT_TTL_SEC", 25, int)
# 会中助手多轮对话：仅保留最近 N 轮 user+assistant（按 session_id 分桶，进程内内存，重启即失）
_assistant_chat_turns = max(0, cfg("assistant.chat_history_turns", "SPEAKER_ASSISTANT_CHAT_TURNS", 8, int))
_assistant_chat_lock = threading.Lock()
_assistant_chat_history: Dict[str, List[Dict[str, str]]] = {}


def _assistant_history_get(session_id: str) -> List[Dict[str, str]]:
    with _assistant_chat_lock:
        h = _assistant_chat_history.get(session_id)
        return list(h) if h else []


def _assistant_history_append(session_id: str, user_content: str, assistant_content: str) -> None:
    if _assistant_chat_turns <= 0:
        return
    if not session_id or not user_content or not (assistant_content or "").strip():
        return
    with _assistant_chat_lock:
        h = _assistant_chat_history.setdefault(session_id, [])
        h.append({"role": "user", "content": user_content})
        h.append({"role": "assistant", "content": (assistant_content or "").strip()})
        max_pair_msgs = _assistant_chat_turns * 2
        if len(h) > max_pair_msgs:
            _assistant_chat_history[session_id] = h[-max_pair_msgs:]


def _assistant_history_clear_session_ids(*session_ids: str) -> None:
    with _assistant_chat_lock:
        for sid in session_ids:
            if sid:
                _assistant_chat_history.pop(sid, None)


def _assistant_messages_for_llm(
    session_id: str, system_prompt: str, current_user_prompt: str,
) -> List[Dict[str, str]]:
    return (
        [{"role": "system", "content": system_prompt}]
        + _assistant_history_get(session_id)
        + [{"role": "user", "content": current_user_prompt}]
    )


def _safe_wake_ack_audio_path(raw: str) -> str:
    """仅允许 static 目录下的相对路径，防止路径穿越。"""
    s = (raw or "").strip().replace("\\", "/")
    if not s or ".." in s:
        return ""
    s = s.lstrip("/")
    parts = [p for p in s.split("/") if p]
    if not parts or any(p in (".", "..") for p in parts):
        return ""
    return "/".join(parts)


_wake_ack_audio = _safe_wake_ack_audio_path(
    cfg("assistant.wake_ack_audio", "SPEAKER_WAKE_ACK_AUDIO", "", str),
)
dialogue_manager = DialogueManager(ttl_sec=_assistant_ttl_sec)
meeting_summarizer = MeetingSummarizer(llm_chat_client=llm_chat if _llm_url else None)
cross_meeting_summarizer = CrossMeetingSummarizer(llm_chat_client=llm_chat)

# 多会议并发：每个浏览器/标签页用唯一 session_id，由 SessionManager 维护元信息
# session.ttl_sec：长时间无心跳/调用即清理；建议比 assistant.ttl_sec 大一档
_SESSION_TTL_SEC = cfg("session.ttl_sec", "SPEAKER_SESSION_TTL_SEC", 60 * 60 * 4, int)
session_manager = SessionManager(ttl_sec=_SESSION_TTL_SEC)
# 会议参与者白名单（按 session_id），声纹库本身全局共享，但识别可只匹配白名单
participants_registry = ParticipantsRegistry()


def _normalize_session_id(session_id: Optional[str], *, fallback: str = "default") -> str:
    """收口 session_id：去空白；不传或空字符串退回 fallback（保留 default 兼容）。"""
    sid = (session_id or "").strip()
    return sid or fallback


def _touch_session(session_id: str) -> None:
    if session_id and session_id != "default":
        session_manager.touch(session_id)

app = FastAPI(title="EchoPass 实时语音会议助手", version="1.0")

@app.exception_handler(RecordingError)
async def _recording_error(_request, exc):
    return JSONResponse({"detail": str(exc)}, status_code=exc.status, headers={"Cache-Control": "no-store"})


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── 启动预热：选定的 ASR / 可选 KWS ──
# 默认开启；如需保留懒加载（例如调试时想快速重启），设 SPEAKER_PRELOAD_MODELS=0
_PRELOAD_MODELS = cfg("preload_models", "SPEAKER_PRELOAD_MODELS", True, to_bool)


@app.on_event("startup")
async def _preload_models() -> None:
    if not _PRELOAD_MODELS:
        logger.info("模型预加载已关闭（SPEAKER_PRELOAD_MODELS=0），将使用懒加载")
        return

    async def _warm(name: str, task) -> None:
        t0 = time.perf_counter()
        try:
            await task
            logger.info("预加载完成: %s (%.2fs)", name, time.perf_counter() - t0)
        except Exception as e:  # noqa: BLE001
            logger.exception("预加载失败: %s -> %s", name, e)

    logger.info(
        "开始预加载模型 (%s%s) ...",
        asr_engine.provider, " / KWS" if _kws_enabled else "",
    )
    tasks = [_warm(asr_engine.provider, asr_engine.preload())]
    if _kws_enabled:
        tasks.append(_warm("KWS 唤醒词模型", run_in_threadpool(kws_engine._ensure_model)))
    await asyncio.gather(*tasks)
    logger.info("全部模型预加载完成")


class ScoreItem(BaseModel):
    name: str
    score: float


class IdentifyResponse(BaseModel):
    speaker: Optional[str] = None
    score: float
    threshold: float
    scores: List[ScoreItem]
    message: Optional[str] = None


class RecognizeResponse(BaseModel):
    speaker: Optional[str] = None
    score: float
    threshold: float
    scores: List[ScoreItem]
    text: str = ""          # 最终文本（经 LLM 纠错后，若未开启则与 text_raw 相同）
    text_raw: str = ""      # ASR 原始文本
    llm_corrected: bool = False
    start_ms: int = 0       # 相对会议开始的毫秒偏移（前端上传的 offset_ms）
    end_ms: int = 0         # start_ms + 本段音频时长
    duration_sec: float = 0.0
    recording_update: Optional[Dict[str, Any]] = None
    message: Optional[str] = None


class AssistantReplyRequest(BaseModel):
    text: str
    session_id: str = "default"
    speaker: Optional[str] = None
    use_tts: bool = False
    # 可选：实时会议的 session_id，用于把已有的会议纪要作为上下文带给 LLM。
    # 典型来自前端 liveSessionId（形如 sess_xxx），缺省时退回 session_id 自己。
    meeting_session_id: Optional[str] = None
    # 仅火山 TTS：覆盖 config 中的 tts.volc.speaker / tts.voice
    tts_voice: Optional[str] = None


class MeetingSummaryRequest(BaseModel):
    session_id: str = "default"
    title: str = "会议纪要"


class CrossMeetingInputItem(BaseModel):
    """跨场总结中单场输入；未来可从 DB 批量拉取后映射为此结构。"""

    session_id: str
    title: str = "会议"
    summary_text: str = ""
    captured_at: Optional[str] = None


class CrossMeetingSummaryRequest(BaseModel):
    """POST /api/meeting/summary/cross 请求体（预留；当前返回 stub 结构）。"""

    meetings: List[CrossMeetingInputItem]
    title: str = "跨会议总结"
    focus: str = ""


class MeetingChaptersRequest(BaseModel):
    session_id: str = "default"


class ParticipantsSetRequest(BaseModel):
    session_id: str
    names: List[str] = []


class SessionStartRequest(BaseModel):
    session_id: str
    label: Optional[str] = None


class SessionStopRequest(BaseModel):
    session_id: str


def _check_recording_access(connection, session_id, *, writable=False):
    recording_id = recording_id_for_session(session_id)
    if recording_id:
        owner = recording_owner(connection)
        recordings.authorize(owner, recording_id, writable=writable and session_id == recording_id)
        return owner
    return None


def _speaker_enabled_for_asr(connection, session_id: str) -> bool:
    recording_id = recording_id_for_session(session_id)
    if recording_id is None:
        # Standalone recognition clients retain the legacy speaker-identification behavior.
        return True
    metadata = recordings.authorize(
        recording_owner(connection), recording_id, writable=session_id == recording_id, live=session_id == recording_id,
    )
    return metadata["speaker_identification_enabled"]


def _llm_correction_for_asr(session_id: str, requested: Optional[bool]) -> bool:
    if not _llm_correction_available:
        return False
    # The browser preference only applies to the meeting recording it is transcribing.
    if requested is not None and recording_id_for_session(session_id) == session_id:
        return requested
    return _asr_llm_correction


async def emit_event(event_type: str, session_id: str = "default", payload: Optional[Dict[str, Any]] = None) -> None:
    await ws_hub.emit(
        event_message(event_type=event_type, session_id=session_id, payload=payload or {}),
        session_id=session_id, include_global=recording_id_for_session(session_id) is None,
    )


async def _record_transcript(sid, speaker, text, raw, corrected, start_ms, end_ms, duration_sec,
                             *, is_final=True, merge_adjacent=True, source_key=None):
    if recording_id_for_session(sid) == sid:
        if not is_final:
            return None
        item = TranscriptItem(speaker, text.strip(), raw.strip() or text.strip(), corrected, utc_now(),
                              start_ms, end_ms, duration_sec)
        return await run_in_threadpool(recordings.append_transcript, sid, item, source_key, merge_adjacent)
    transcript_buffer.append(
        session_id=sid, speaker=speaker, text=text, text_raw=raw, llm_corrected=corrected,
        start_ms=start_ms, end_ms=end_ms, duration_sec=duration_sec, merge_adjacent=merge_adjacent,
    )
    return None


_MEETING_CTX_MAX_ITEMS = cfg("assistant.meeting_ctx.max_items", "SPEAKER_MEETING_CTX_ITEMS", 20, int)
_MEETING_CTX_MAX_CHARS = cfg("assistant.meeting_ctx.max_chars", "SPEAKER_MEETING_CTX_CHARS", 1500, int)


def _volc_tts_speaker_effective(tts_voice: Optional[str]) -> str:
    v = (tts_voice or "").strip()
    if v:
        return v
    if (_tts_volc_speaker or "").strip():
        return _tts_volc_speaker.strip()
    if _tts_voice and str(_tts_voice).strip().lower() != "default":
        return str(_tts_voice).strip()
    return ""


def _flush_volc_stream_tts_buf(buf: str) -> Tuple[List[str], str]:
    """按标点切分 TTS 片段；剩余留在 buf。"""
    segs: List[str] = []
    rest = buf
    strong = set("。！？\n")
    weak = set("，、；：")
    while rest:
        cut = -1
        for i, ch in enumerate(rest):
            if ch in strong:
                cut = i
                break
            if ch in weak and i >= 6:
                cut = i
                break
        if cut >= 0:
            piece = rest[: cut + 1].strip()
            rest = rest[cut + 1 :]
            if piece:
                segs.append(piece)
            continue
        if len(rest) >= 36:
            segs.append(rest[:18].strip())
            rest = rest[18:]
            continue
        break
    return [s for s in segs if s], rest


def _apply_participants_filter(
    session_id: str,
    spk: Optional[str],
    best: float,
    scores: List[Tuple[str, float]],
    threshold: float,
) -> Tuple[Optional[str], float, List[Tuple[str, float]]]:
    """按会议白名单过滤识别结果。

    - 白名单为空 → 维持原值。
    - 白名单非空 → ``scores`` 只保留白名单内的条目；从剩余里挑最高分作为 ``spk``，
      高于 ``threshold`` 才返回，否则 ``spk=None``。
    """
    recording_id = recording_id_for_session(session_id)
    wl = (
        recordings.participants(None, recording_id)
        if recording_id else participants_registry.get(session_id)
    )
    if not wl:
        return spk, float(best), scores
    filtered = [(n, float(s)) for (n, s) in scores if n in wl]
    if not filtered:
        return None, 0.0, []
    filtered.sort(key=lambda x: -x[1])
    top_name, top_score = filtered[0]
    new_spk = top_name if top_score >= float(threshold) else None
    return new_spk, top_score, filtered


def _report_speaker_model_error(exc: Exception) -> str:
    global _speaker_model_error, _speaker_retry_at
    if isinstance(exc, FileNotFoundError):
        message = "声纹模型权重缺失，可继续使用普通录音。"
    else:
        message = f"声纹模型加载失败（{type(exc).__name__}），可继续使用普通录音。"
    _speaker_model_error = message
    _speaker_retry_at = time.monotonic() + 30
    return message


def _match_transcript_speaker(pcm_16k: np.ndarray, session_id: str, threshold: float):
    try:
        emb = engine.embedding_from_pcm_float32(pcm_16k, 16000)
        spk, score, scores = engine.identify(emb, threshold)
        name, score, scores = _apply_participants_filter(session_id, spk, score, scores, threshold)
        return normalize_speaker(name), score, scores
    except Exception as exc:  # Voice matching is optional once ASR has accepted the audio.
        if engine._model is None and not isinstance(exc, ValueError):
            _report_speaker_model_error(exc)
        logger.warning("声纹匹配失败，保留转录 session=%s type=%s", session_id, type(exc).__name__)
        return None, 0.0, []


async def _speaker_for_transcript(pcm_16k, session_id: str, threshold: float, enabled: bool):
    if not enabled or pcm_16k is None or pcm_16k.size < 8000:
        return None, 0.0, []
    if engine._model is None and time.monotonic() < _speaker_retry_at:
        return None, 0.0, []
    return await run_in_threadpool(_match_transcript_speaker, pcm_16k, session_id, threshold)


async def _correct_asr_text(text, speaker, enabled):
    if enabled and text.strip():
        try:
            return await llm_corrector.correct(text, context=speaker or ""), True
        except Exception:
            pass
    return text, False


async def _finalize_stream_utterance(
    *,
    session_id: str,
    text_raw: str,
    start_ms: int,
    end_ms: int,
    pcm_16k: Optional[np.ndarray],
    threshold: float,
    llm_correction: bool,
    hotword: Optional[str] = None,
    speaker_enabled: bool = True,
) -> None:
    """火山流式 definite utterance：声纹识别、写转写缓冲并广播 WS 事件。"""
    text_raw = (text_raw or "").strip()
    if not text_raw:
        return

    sid = _normalize_session_id(session_id)
    duration_sec = max(0, end_ms - start_ms) / 1000.0
    spk, best, scores = await _speaker_for_transcript(pcm_16k, sid, threshold, speaker_enabled)
    hw = (hotword or _asr_hotword_env or "").strip() or None

    top_str = ", ".join(f"{n}={s:.3f}" for n, s in scores[:3])
    logger.info(
        "ASR [%s] speaker=%s score=%.3f top=[%s] hotword=%s text=%s",
        sid,
        spk or "未知",
        float(best),
        top_str or "-",
        (hw or "-"),
        text_raw,
    )

    text_final, corrected = await _correct_asr_text(text_raw, spk, llm_correction)

    stored = await _record_transcript(
        sid, spk, text_final, text_raw, corrected, start_ms, end_ms, duration_sec,
        source_key=f"stream:{start_ms}:{end_ms}:{text_raw}",
    )
    await emit_event(
        "asr_final",
        session_id=sid,
        payload={
            "speaker": spk,
            "text": text_final,
            "text_raw": text_raw,
            "llm_corrected": corrected,
            "score": float(best),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "duration_sec": duration_sec,
            "recording_update": stored,
        },
    )


def _resample_pcm16k(pcm: np.ndarray, sample_rate: int) -> np.ndarray:
    if sample_rate == 16000:
        return np.asarray(pcm, dtype=np.float32).reshape(-1)
    wav_t = torch.from_numpy(np.asarray(pcm, dtype=np.float32).reshape(-1))
    return torchaudio.functional.resample(wav_t, sample_rate, 16000).numpy()


def _build_meeting_context(session_id: str, owner=None) -> str:
    """取最近的发言，拼成可读的上下文喂给 LLM。"""
    if owner and recording_id_for_session(session_id) == session_id:
        _, items = recordings.transcript(owner, session_id)
    else:
        items = transcript_buffer.list_items(session_id)
    if not items:
        return ""
    items = items[-_MEETING_CTX_MAX_ITEMS:]
    lines: List[str] = []
    total = 0
    for it in reversed(items):  # 优先保留最近的发言，向前累加到字符上限
        line = format_utterance(it.speaker, it.text.strip())
        if not line.strip():
            continue
        if total + len(line) > _MEETING_CTX_MAX_CHARS and lines:
            break
        lines.append(line)
        total += len(line)
    lines.reverse()
    return "\n".join(lines)


@app.get("/api/health")
async def health():
    return {
        "ok": True,
        "model_ready": engine._model is not None,
        "speaker_model_error": _speaker_model_error if engine._model is None else None,
        "asr_ready": await asr_engine.check_ready(),
        "asr_provider": asr_engine.provider,
        "asr_streaming": asr_engine.asr_streaming_enabled,
        "asr_ws_url": asr_engine.ws_url,
        "asr_max_concurrent": asr_engine.max_concurrent,
        "asr_hotwords": asr_engine.supports_hotwords,
        "asr_independent_segments": asr_engine.independent_segments,
        "asr_max_segment_sec": _asr_max_segment_sec,
        # 兼容保留（前端 status lamp 仍引用这两个字段）：云端引擎下值固定
        "funasr_base": str(FUNASR_BASE),
        "funasr_local_weights": True,
        "llm_correction": _llm_correction_available and _asr_llm_correction,
        "llm_correction_available": _llm_correction_available,
        "llm_timeout_sec": _llm_timeout,
        "kws_enabled": _kws_enabled,
        "kws_keywords": _kws_keywords,
        "kws_threshold": _kws_threshold,
        "kws_ready": (not _kws_enabled) or (kws_engine._model is not None),
        "tts_enabled": _tts_backend_ready(),
        "tts_provider": _tts_provider,
        "device": str(engine._device),
        "model_id": MODEL_ID,
        "threshold": SIM_THRESHOLD,
        "persistence": "postgresql" if engine._pg_dsn else "memory",
        "speakers": await run_in_threadpool(engine.list_speakers),
        # 相对 echopass/static/，如 audio/wake_ack.mp3；空表示不播放
        "wake_ack_audio": _wake_ack_audio,
        "vad": {
            "silence_ms": int(_VAD_SILENCE_MS),
            "min_sec": float(_VAD_MIN_SEC),
            "max_sec": float(_VAD_MAX_SEC),
            "silence_thresh_rms": float(_VAD_SILENCE_THRESH),
        },
    }


@app.websocket("/ws/control")
async def ws_control(websocket: WebSocket, session_id: str = "default"):
    """会议级 WS：每个浏览器/标签页用唯一 session_id 连接。

    旧客户端可能仍传 ``global`` 作为运维频道；服务端依旧接受，但所有 ``emit_event``
    都按真实业务 session_id 广播，``global`` 仅作可选 admin 监听通道。
    """
    sid = _normalize_session_id(session_id, fallback="default")
    try:
        await run_in_threadpool(_check_recording_access, websocket, sid)
    except RecordingError:
        await websocket.close(code=4404)
        return
    await ws_hub.connect(websocket, session_id=sid)
    if sid not in ("default", "global"):
        try:
            session_manager.start(sid)
        except Exception:  # noqa: BLE001
            logger.exception("session_manager.start failed for sid=%s", sid)
    # 注意：send_json 也要包在 try 里。客户端在握手完成后立刻关页/刷新/掉网，
    # 首帧 send 就会抛 WebSocketDisconnect(code=1006)；不捕的话会冒成红色 ERROR。
    try:
        await websocket.send_json(
            event_message(
                event_type="ws_connected",
                session_id=sid,
                payload={"assistant_active": dialogue_manager.is_active(sid)},
            )
        )
        while True:
            msg = await websocket.receive_json()
            cmd = str(msg.get("command", "")).strip().lower()
            if cmd == "ping":
                _touch_session(sid)
                await websocket.send_json(event_message("pong", session_id=sid, payload={"ok": True}))
            elif cmd == "assistant_stop":
                dialogue_manager.stop(sid)
                await emit_event("assistant_session_stopped", sid, {"source": "ws_command"})
            elif cmd == "meeting_summary_requested":
                await emit_event("meeting_summary_requested", sid, {"source": "ws_command"})
            else:
                await websocket.send_json(event_message("ws_unknown_command", session_id=sid, payload={"command": cmd}))
    except WebSocketDisconnect:
        # 客户端正常断开（关页/刷新/网络抖断），属预期行为，不打日志
        pass
    except Exception:  # noqa: BLE001
        # 非预期异常才上报，仍走 finally 做清理
        logger.exception("/ws/control 未预期异常 session_id=%s", sid)
    finally:
        await ws_hub.disconnect(websocket, session_id=sid)


@app.websocket("/ws/asr")
async def ws_asr_stream(
    websocket: WebSocket,
    session_id: str = "default",
    sample_rate: int = 16000,
    threshold: Optional[float] = None,
    hotword: Optional[str] = None,
    llm_correction: Optional[bool] = None,
):
    """会议录音 ASR 长连接：浏览器持续送 PCM，火山云端 VAD 产出 definite utterances。"""
    global _live_stream_requests
    _live_stream_requests += 1
    try:
        await _run_ws_asr_stream(websocket, session_id, sample_rate, threshold, hotword, llm_correction)
    finally:
        _live_stream_requests -= 1


async def _run_ws_asr_stream(websocket, session_id, sample_rate, threshold, hotword, llm_correction):
    if asr_stream_pool is None:
        await websocket.accept()
        await websocket.close(code=4403, reason=f"{asr_engine.provider} uses /api/recognize_pcm")
        return

    sid = _normalize_session_id(session_id)
    try:
        speaker_enabled = await run_in_threadpool(_speaker_enabled_for_asr, websocket, sid)
    except RecordingError:
        await websocket.close(code=4404)
        return
    correction_enabled = _llm_correction_for_asr(sid, llm_correction)
    _touch_session(sid)
    th = threshold if threshold is not None else SIM_THRESHOLD
    hw = (hotword or _asr_hotword_env or "").strip() or None
    sr = max(8000, int(sample_rate or 16000))

    await websocket.accept()
    try:
        stream = await asr_engine.create_stream()
    except Exception as exc:  # noqa: BLE001
        logger.exception("创建 ASR 流式会话失败 session_id=%s", sid)
        await websocket.close(code=4500, reason=str(exc))
        return

    async def _on_partial(partial: str, payload: dict) -> None:
        await emit_event(
            "asr_interim",
            session_id=sid,
            payload={
                "text": partial,
                "text_raw": partial,
                "partial_start_ms": payload.get("partial_start_ms"),
                "speaker": None,
                "is_final": False,
            },
        )

    async def _on_sentence(meta: dict, pcm_slice: Optional[np.ndarray]) -> None:
        text = str(meta.get("text") or "").strip()
        if not text:
            return
        start_ms = int(meta.get("start_ms") or 0)
        end_ms = int(meta.get("end_ms") or 0)
        try:
            await _finalize_stream_utterance(
                session_id=sid,
                text_raw=text,
                start_ms=start_ms,
                end_ms=end_ms,
                pcm_16k=pcm_slice,
                threshold=th,
                llm_correction=correction_enabled,
                hotword=hw,
                speaker_enabled=speaker_enabled,
            )
        except Exception:  # noqa: BLE001
            logger.exception(
                "流式定稿写入失败 session=%s", sid,
            )

    stream.set_callbacks(on_partial=_on_partial, on_sentence=_on_sentence, retain_pcm=speaker_enabled)
    requested_stop = False

    try:
        await asr_stream_pool.replace(sid, stream)
        try:
            await stream.start(hotword=hw)
        except (OSError, ConnectionError, TimeoutError) as exc:
            logger.error(
                "/ws/asr 无法连接 ASR 后端 session_id=%s url=%s: %s",
                sid,
                asr_engine.ws_url,
                exc,
            )
            await websocket.close(
                code=4502,
                reason=f"ASR backend unreachable: {exc}",
            )
            return
        await websocket.send_json(
            event_message(
                event_type="asr_stream_started",
                session_id=sid,
                payload={"provider": asr_engine.provider, "sample_rate": sr},
            )
        )

        while True:
            msg = await websocket.receive()
            if msg.get("type") == "websocket.disconnect":
                break
            if msg.get("type") != "websocket.receive":
                continue

            data = msg.get("bytes")
            if data:
                if len(data) < 64 or len(data) % 4 != 0:
                    continue
                pcm = np.frombuffer(data, dtype=np.float32)
                pcm_16k = _resample_pcm16k(pcm, sr)
                await stream.feed_pcm16k(pcm_16k)
                continue

            text = msg.get("text")
            if not text:
                continue
            try:
                payload = json.loads(text)
            except json.JSONDecodeError:
                continue
            cmd = str(payload.get("cmd") or payload.get("command") or "").strip().lower()
            if cmd in ("stop", "close"):
                requested_stop = True
                break
            if cmd == "ping":
                await websocket.send_json(event_message("pong", session_id=sid, payload={"ok": True}))

    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        logger.exception("/ws/asr 未预期异常 session_id=%s", sid)
    finally:
        stopped = await asr_stream_pool.close_session(sid, expected=stream)
        if requested_stop:
            # Keep the acknowledgement ordered after asr_final on the control socket.
            await emit_event("asr_stream_stopped", sid, {"ok": stopped})
        try:
            await websocket.send_json(
                event_message("asr_stream_stopped", session_id=sid, payload={"ok": stopped}),
            )
        except Exception:  # noqa: BLE001
            pass


@app.get("/api/speakers")
def list_speakers():
    return {"speakers": engine.list_speakers()}


@app.post("/api/speakers/prepare")
async def prepare_speaker_model():
    if not await run_in_threadpool(engine.list_speakers):
        raise HTTPException(409, "先为至少一位发言人注册声纹")
    try:
        await run_in_threadpool(engine.prepare_model)
    except Exception as exc:
        logger.warning("声纹模型预备失败 type=%s", type(exc).__name__)
        raise HTTPException(503, _report_speaker_model_error(exc)) from exc
    return {"model_ready": True}


@app.post("/api/enroll")
async def enroll(
    name: str = Form(...),
    audio: UploadFile = File(...),
):
    name = name.strip()
    if not name:
        raise HTTPException(400, "name 不能为空")
    raw = await audio.read()
    if not raw:
        raise HTTPException(400, "未收到音频")
    suffix = Path(audio.filename or "x.wav").suffix or ".wav"
    try:
        emb = await run_in_threadpool(engine.embedding_from_upload, raw, suffix=suffix)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    except Exception as exc:
        logger.warning("声纹注册失败 type=%s", type(exc).__name__)
        detail = _report_speaker_model_error(exc) if engine._model is None else "声纹注册失败，请重试。"
        raise HTTPException(503, detail) from exc
    await run_in_threadpool(engine.enroll, name, emb)
    return {"ok": True, "name": name, "speakers": engine.list_speakers()}


@app.post("/api/identify_file")
async def identify_file(
    request: Request,
    audio: UploadFile = File(...),
    threshold: Optional[float] = None,
    session_id: Optional[str] = None,
):
    th = threshold if threshold is not None else SIM_THRESHOLD
    raw = await audio.read()
    if not raw:
        raise HTTPException(400, "未收到音频")
    suffix = Path(audio.filename or "x.wav").suffix or ".wav"
    try:
        emb = engine.embedding_from_upload(raw, suffix=suffix)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    spk, best, scores = engine.identify(emb, th)
    sid = _normalize_session_id(session_id)
    await run_in_threadpool(_check_recording_access, request, sid)
    spk, best, scores = _apply_participants_filter(sid, spk, best, scores, th)
    score_items = [ScoreItem(name=n, score=s) for n, s in scores]
    return IdentifyResponse(
        speaker=spk,
        score=best,
        threshold=th,
        scores=score_items,
        message=None if spk else ("未匹配已注册说话人（可提高阈值或重新注册）" if scores else "请先注册说话人"),
    )


@app.post("/api/identify_pcm")
async def identify_pcm(
    request: Request,
    sample_rate: int,
    threshold: Optional[float] = None,
    session_id: Optional[str] = None,
):
    """原始 float32 小端 PCM，单声道；sample_rate 为浏览器 AudioContext 采样率（常见 48000）。"""
    th = threshold if threshold is not None else SIM_THRESHOLD
    body = await request.body()
    if len(body) < 256:
        raise HTTPException(400, "PCM 过短")
    if len(body) % 4 != 0:
        raise HTTPException(400, "PCM 长度须为 4 的倍数（float32）")
    pcm = np.frombuffer(body, dtype=np.float32)
    try:
        emb = engine.embedding_from_pcm_float32(pcm, sample_rate)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    spk, best, scores = engine.identify(emb, th)
    sid = _normalize_session_id(session_id)
    await run_in_threadpool(_check_recording_access, request, sid)
    spk, best, scores = _apply_participants_filter(sid, spk, best, scores, th)
    score_items = [ScoreItem(name=n, score=s) for n, s in scores]
    return IdentifyResponse(
        speaker=spk,
        score=best,
        threshold=th,
        scores=score_items,
        message=None if spk else ("未匹配已注册说话人" if scores else "请先注册说话人"),
    )


@asynccontextmanager
async def _ordered_segments(session_id: str, *, admit: bool = False):
    """串行处理同一会议的识别、纠错、写入及重置。"""
    global _segments_pending
    capacity = asr_engine.segment_capacity
    if admit and capacity and _segments_pending >= capacity:
        raise ASRSegmentError(503, "转写队列已满，本段未转写")
    lock = _segment_locks.get(session_id)
    if lock is None:
        lock = _segment_locks[session_id] = asyncio.Lock()
    if admit:
        _segments_pending += 1
    try:
        async with lock:
            yield
    finally:
        if admit:
            _segments_pending -= 1


def _prepare_segment(pcm: np.ndarray, sample_rate: int, is_final: bool) -> Optional[np.ndarray]:
    # Torch needs a writable input when resampling the read-only request body.
    pcm_16k = _resample_pcm16k(pcm.copy(), sample_rate)
    if not pcm_16k.size or not np.isfinite(pcm_16k).all():
        raise ValueError("PCM 包含无效采样值")
    if (asr_engine.independent_segments or is_final) and np.max(np.abs(pcm_16k)) < 1e-5:
        return None
    return pcm_16k


@app.post("/api/recognize_pcm")
async def recognize_pcm(
    request: Request,
    sample_rate: int,
    session_id: str = "default",
    is_final: bool = False,
    threshold: Optional[float] = None,
    hotword: Optional[str] = None,
    offset_ms: int = 0,
    llm_correction: Optional[bool] = None,
):
    """对一段单声道 float32 PCM 进行说话人识别和转写。"""
    th = threshold if threshold is not None else SIM_THRESHOLD
    if sample_rate <= 0:
        raise HTTPException(400, "sample_rate 必须为正数")
    sid = _normalize_session_id(session_id)
    speaker_enabled = await run_in_threadpool(_speaker_enabled_for_asr, request, sid)
    correction_enabled = _llm_correction_for_asr(sid, llm_correction)
    queued_at = time.monotonic()
    try:
        async with _ordered_segments(sid, admit=True):
            if asr_engine.independent_segments:
                logger.info("%s session=%s offset_ms=%d session_queue=%.3fs",
                            asr_engine.provider, sid, offset_ms, time.monotonic() - queued_at)
            return await _recognize_segment(
                request, sample_rate, sid, is_final, th, hotword, offset_ms, speaker_enabled, correction_enabled,
            )
    except ASRSegmentError as exc:
        logger.warning("%s session=%s offset_ms=%d: %s", asr_engine.provider, sid, offset_ms, exc)
        raise HTTPException(exc.status_code, str(exc)) from exc


async def _recognize_segment(
    request: Request, sample_rate: int, sid: str, is_final: bool,
    th: float, hotword: Optional[str], offset_ms: int, speaker_enabled: bool,
    llm_correction: bool,
) -> RecognizeResponse:
    body = await request.body()
    if len(body) < 256:
        raise HTTPException(400, "PCM 过短")
    if len(body) % 4 != 0:
        raise HTTPException(400, "PCM 长度须为 4 的倍数（float32）")
    pcm = np.frombuffer(body, dtype="<f4")
    # 本段音频时长（按请求里的 sample_rate 折算；与重采样无关）
    duration_sec = pcm.size / sample_rate
    if _asr_max_segment_sec is not None and duration_sec > _asr_max_segment_sec:
        raise ASRSegmentError(400, f"单段音频最长 {_asr_max_segment_sec} 秒")
    _touch_session(sid)
    start_ms = int(offset_ms or 0)
    end_ms = int(start_ms + round(duration_sec * 1000))
    await emit_event("audio_chunk_received", session_id=sid, payload={"sample_rate": sample_rate, "samples": int(pcm.size), "is_final": bool(is_final)})

    try:
        pcm_16k = await run_in_threadpool(_prepare_segment, pcm, sample_rate, is_final)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    hw = ((hotword or _asr_hotword_env).strip() or None) if asr_engine.supports_hotwords else None
    text_raw = ""
    if pcm_16k is not None:
        text_raw = await asr_engine.transcribe_segment(pcm_16k, sid, is_final=is_final, hotword=hw)
    spk, best, scores = await _speaker_for_transcript(pcm_16k, sid, th, speaker_enabled)
    if text_raw.strip():
        logger.info(
            "ASR [%s] speaker=%s score=%.3f hotword=%s text=%s",
            sid, spk or "未知", float(best), (hw or "-"), text_raw.strip(),
        )

    text_final, corrected = await _correct_asr_text(text_raw, spk, llm_correction)

    stored = None
    if text_final.strip():
        finalized = is_final or asr_engine.independent_segments
        stored = await _record_transcript(
            sid, spk, text_final, text_raw, corrected, start_ms, end_ms, duration_sec,
            is_final=finalized, merge_adjacent=not asr_engine.independent_segments, source_key=f"segment:{start_ms}",
        )
        await emit_event(
            "asr_final" if is_final or asr_engine.independent_segments else "asr_interim",
            session_id=sid,
            payload={
                "speaker": spk,
                "text": text_final,
                "text_raw": text_raw,
                "llm_corrected": corrected,
                "score": float(best),
                "start_ms": start_ms,
                "end_ms": end_ms,
                "duration_sec": duration_sec,
                "recording_update": stored,
            },
        )

    return RecognizeResponse(
        speaker=spk,
        score=best,
        threshold=th,
        scores=[ScoreItem(name=name, score=score) for name, score in scores],
        text=text_final,
        text_raw=text_raw,
        llm_corrected=corrected,
        start_ms=start_ms,
        end_ms=end_ms,
        duration_sec=duration_sec,
        recording_update=stored,
        message=None if spk or not speaker_enabled else ("未匹配已注册说话人" if scores else "请先注册说话人"),
    )


@app.post("/api/asr_reset")
async def asr_reset(request: Request, session_id: str = "default"):
    """重置 ASR 流式 session（开始新一轮对话时调用）。

    同一场会议在录音/暂停切换时会反复 reset，因此 **不** 在这里清空参与者白名单；
    白名单生命周期跟随 ``session_manager.stop`` 或 ``/api/meeting/sessions/stop``。
    """
    sid = _normalize_session_id(session_id)
    await run_in_threadpool(_check_recording_access, request, sid)
    async with _ordered_segments(sid):
        if asr_stream_pool is not None:
            await asr_stream_pool.close_session(sid)
        asr_engine.reset_session(sid)
        transcript_buffer.clear(sid)
    dialogue_manager.stop(sid)
    dialogue_manager.stop(f"wake_{sid}")
    _assistant_history_clear_session_ids(
        sid, f"chat_{sid}", f"wake_{sid}",
    )
    if sid != "default":
        session_manager.touch(sid)
    return {"ok": True}


@app.post("/api/kws")
async def kws(request: Request, sample_rate: int, session_id: str = "default"):
    """关键词唤醒检测。Body 为 float32 小端单声道 PCM。"""
    sid = _normalize_session_id(session_id)
    await run_in_threadpool(_check_recording_access, request, sid)
    _touch_session(sid)
    body = await request.body()
    if len(body) < 256 or len(body) % 4 != 0:
        return {
            "triggered": False,
            "score": None,
            "kws_enabled": _kws_enabled,
            "message": "音频过短或格式错误",
        }
    pcm = np.frombuffer(body, dtype=np.float32).copy()
    # 重采样到 16kHz
    if sample_rate != 16000:
        wav_t = torchaudio.functional.resample(
            torch.from_numpy(pcm), sample_rate, 16000
        )
        pcm = wav_t.numpy()
    triggered, score, raw = kws_engine.detect(pcm)
    if triggered:
        logger.info("KWS [%s] triggered keywords=%s score=%.3f", sid, _kws_keywords, float(score) if score is not None else -1.0)
        dialogue_manager.start(sid)
        await emit_event("wakeword_detected", session_id=sid, payload={"score": score, "keywords": _kws_keywords})
        await emit_event("assistant_session_started", session_id=sid, payload={"ttl_sec": _assistant_ttl_sec})
    return {
        "kws_enabled": _kws_enabled,
        "triggered": triggered,
        "score": score,
        "threshold": _kws_threshold,
        "keywords": _kws_keywords,
        "message": (None if _kws_enabled else "语音唤醒未启用（kws.enabled 为 false 或未设置；设为 true 才使用本地 KWS）"),
        "debug_raw": str(raw) if raw is not None else ("" if _kws_enabled else "kws_disabled"),
    }


@app.post("/api/tts")
async def tts_proxy(request: Request):
    """
    将文本转发给配置的 TTS 服务并返回音频流。
    支持两种后端：
      1) OpenAI 兼容：POST /v1/audio/speech（需配置 tts.url / SPEAKER_TTS_URL）
      2) 火山豆包双向流式 TTS V3：provider=volc_bidirection（需 tts.volc.* 或与 ASR 共用 appid/token）
    Body:
      {
        "text": "...",
        "voice": "optional",
        "session_id": "optional",
        "provider": "optional 覆盖默认 tts.provider（openai | volc_bidirection）"
      }
    """
    import json as _json
    import io as _io
    import urllib.request as _ur
    import wave as _wave
    from fastapi.responses import StreamingResponse
    import asyncio

    loop = asyncio.get_event_loop()

    def _pcm_to_wav_bytes(pcm_bytes: bytes) -> bytes:
        buf = _io.BytesIO()
        with _wave.open(buf, "wb") as wf:
            wf.setnchannels(_tts_pcm_channels)
            wf.setsampwidth(_tts_pcm_sample_width)
            wf.setframerate(_tts_pcm_sample_rate)
            wf.writeframes(pcm_bytes)
        return buf.getvalue()

    body = await request.json()
    text = body.get("text", "").strip()
    session_id = _normalize_session_id(str(body.get("session_id", "default")))
    await run_in_threadpool(_check_recording_access, request, session_id)
    _touch_session(session_id)
    if not text:
        raise HTTPException(400, "text 不能为空")
    voice = body.get("voice", _tts_voice)

    provider = _normalize_tts_provider(str(body.get("provider", _tts_provider)).strip() or _tts_provider)
    logger.info(
        "tts_proxy called: sid=%s provider=%s text_len=%d",
        session_id,
        provider,
        len(text),
    )

    if provider == "volc_bidirection":
        if not _tts_volc_appid or not _tts_volc_access_key:
            raise HTTPException(
                503,
                "火山双向 TTS 未配置：请设置 tts.volc.appid / tts.volc.access_key，"
                "或与 ASR 共用 asr.volc.appid / asr.volc.token",
            )
        spk = (
            (str(voice).strip() if voice is not None else "")
            or _tts_volc_speaker
            or (_tts_voice if _tts_voice and str(_tts_voice).strip().lower() != "default" else "")
        )
        if not spk:
            raise HTTPException(
                400,
                "未配置豆包音色：请在 config 中设置 tts.volc.speaker，或请求体传入 voice（官方音色 ID）",
            )
        from echopass.volc_bidirectional_tts import synthesize_pcm_bytes_sync

        await emit_event(
            "tts_started",
            session_id=session_id,
            payload={"text_len": len(text), "backend": "volc_bidirection", "speaker": spk},
        )

        def _call_volc() -> bytes:
            return synthesize_pcm_bytes_sync(
                text=text,
                app_key=_tts_volc_appid,
                access_key=_tts_volc_access_key,
                resource_id=_tts_volc_resource_id,
                ws_url=_tts_volc_ws_url,
                speaker=spk,
                sample_rate=_tts_pcm_sample_rate,
                speech_rate=_tts_volc_speech_rate,
                loudness_rate=_tts_volc_loudness_rate,
            )

        try:
            pcm = await loop.run_in_executor(None, _call_volc)
        except Exception as e:  # noqa: BLE001
            logger.exception("火山双向 TTS 调用失败: %s", e)
            raise HTTPException(502, f"火山 TTS 失败：{e}") from e
        if not pcm:
            raise HTTPException(502, "火山 TTS 返回空音频")
        audio_bytes = _pcm_to_wav_bytes(pcm)
        await emit_event(
            "tts_finished",
            session_id=session_id,
            payload={"content_type": "audio/wav", "bytes": len(audio_bytes)},
        )
        return StreamingResponse(
            iter([audio_bytes]),
            media_type="audio/wav",
            headers={"Content-Disposition": "inline; filename=tts.wav"},
        )

    if not _tts_url:
        raise HTTPException(
            503,
            "OpenAI 兼容 TTS 未配置：请设置 tts.url 或环境变量 SPEAKER_TTS_URL；"
            "或改用 tts.provider=volc_bidirection 使用火山双向 TTS。",
        )

    url = _tts_url.rstrip("/")
    headers = {"Content-Type": "application/json"}
    payload = _json.dumps(
        {
            "model": _tts_model,
            "input": text,
            "voice": voice,
        }
    ).encode()
    if not url.endswith("/audio/speech"):
        url += "/audio/speech"
    headers["Authorization"] = f"Bearer {_tts_key}"
    req = _ur.Request(url, data=payload, headers=headers, method="POST")

    def _call():
        with _ur.urlopen(req, timeout=30) as resp:
            return resp.read(), resp.headers.get("Content-Type", "audio/mpeg")

    await emit_event("tts_started", session_id=session_id, payload={"text_len": len(text)})
    audio_bytes, ct = await loop.run_in_executor(None, _call)
    media_type = ct
    filename = "tts.mp3"
    if "audio/pcm" in (ct or "").lower():
        audio_bytes = _pcm_to_wav_bytes(audio_bytes)
        media_type = "audio/wav"
        filename = "tts.wav"
    await emit_event("tts_finished", session_id=session_id, payload={"content_type": media_type, "bytes": len(audio_bytes)})
    return StreamingResponse(
        iter([audio_bytes]),
        media_type=media_type,
        headers={"Content-Disposition": f"inline; filename={filename}"},
    )


async def _save_assistant_turn(owner, recording_id, session_id, question, prompt, answer):
    if recording_id:
        await run_in_threadpool(recordings.add_turn, owner, recording_id, question, answer)
    else:
        _assistant_history_append(session_id, prompt, answer)


@app.post("/api/assistant/reply")
async def assistant_reply(req: AssistantReplyRequest, request: Request):
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "text 不能为空")
    sid = _normalize_session_id(req.session_id)
    req.session_id = sid
    await run_in_threadpool(_check_recording_access, request, sid)
    meeting_sid = (req.meeting_session_id or "").strip() or sid
    owner = await run_in_threadpool(_check_recording_access, request, meeting_sid)
    recording_id = recording_id_for_session(meeting_sid)
    if recording_id and meeting_sid != recording_id:
        recording_id = None
    if recording_id and recording_id_for_session(sid) != recording_id:
        # A legacy default/global session must never broadcast a private recording's answer.
        sid = f"chat_{recording_id}"
        req.session_id = sid
    _touch_session(sid)
    if not dialogue_manager.is_active(sid):
        dialogue_manager.start(sid)
        await emit_event("assistant_session_started", sid, {"source": "api_assistant_reply"})
    else:
        dialogue_manager.touch(sid)

    # 会议上下文：优先取实时识别的 session，回退到 wake 自己的 session。
    meeting_ctx = await run_in_threadpool(_build_meeting_context, meeting_sid, owner)

    system_prompt = "你是会议语音助手，回答需要简洁准确、口语化、可直接口播。"
    if meeting_ctx:
        system_prompt += (
            "下面是当前会议正在讨论的内容（按发言顺序，可能截断）；"
            "如果用户的问题与会议内容相关，请结合上下文回答；"
            "否则忽略上下文，只回答用户问题。"
            f"\n\n【会议实时纪要】\n{meeting_ctx}"
        )

    speaker_tag = normalize_speaker(req.speaker)
    user_msg = f"【{speaker_tag}】{text}" if speaker_tag else text
    prompt = f"用户说：{user_msg}\n请给出简洁、可口播的中文回复。"
    if recording_id:
        history = await run_in_threadpool(recordings.history, owner, recording_id, _assistant_chat_turns)
        messages = [{"role": "system", "content": system_prompt}, *history, {"role": "user", "content": prompt}]
    else:
        messages = _assistant_messages_for_llm(req.session_id, system_prompt, prompt)
    llm_text = await llm_chat.chat_complete(messages, max_tokens=256, temperature=0.3)
    await _save_assistant_turn(owner, recording_id, sid, text, prompt, llm_text)
    logger.info(
        "Assistant [%s] ctx_chars=%d use_tts=%s user=%s reply=%s",
        req.session_id, len(meeting_ctx), bool(req.use_tts), text, (llm_text or "").strip(),
    )
    await emit_event("llm_response_ready", req.session_id, {"input": text, "response": llm_text})
    return {
        "session_id": req.session_id,
        "assistant_text": llm_text,
        "use_tts": bool(req.use_tts and _tts_backend_ready()),
        "tts_enabled": _tts_backend_ready(),
    }


@app.post("/api/assistant/stream")
async def assistant_stream(req: AssistantReplyRequest, request: Request):
    """LLM 流式输出（SSE）；在 provider=volc_bidirection 且 use_tts 时串联火山双向流式 TTS。

    事件行：`data: {"type":"text_delta"|"audio_pcm_b64"|"done"|"error", ...}\\n\\n`
    协议参考：https://www.volcengine.com/docs/6561/1329505
    """
    text = req.text.strip()
    if not text:
        raise HTTPException(400, "text 不能为空")
    sid = _normalize_session_id(req.session_id)
    req.session_id = sid
    await run_in_threadpool(_check_recording_access, request, sid)
    meeting_sid = (req.meeting_session_id or "").strip() or sid
    owner = await run_in_threadpool(_check_recording_access, request, meeting_sid)
    recording_id = recording_id_for_session(meeting_sid)
    if recording_id and meeting_sid != recording_id:
        recording_id = None
    if recording_id and recording_id_for_session(sid) != recording_id:
        # A legacy default/global session must never broadcast a private recording's answer.
        sid = f"chat_{recording_id}"
        req.session_id = sid
    _touch_session(sid)
    if not dialogue_manager.is_active(sid):
        dialogue_manager.start(sid)
        await emit_event(
            "assistant_session_started", sid, {"source": "api_assistant_stream"},
        )
    else:
        dialogue_manager.touch(sid)

    meeting_ctx = await run_in_threadpool(_build_meeting_context, meeting_sid, owner)

    system_prompt = "你是会议语音助手，回答需要简洁准确、口语化、可直接口播。"
    if meeting_ctx:
        system_prompt += (
            "下面是当前会议正在讨论的内容（按发言顺序，可能截断）；"
            "如果用户的问题与会议内容相关，请结合上下文回答；"
            "否则忽略上下文，只回答用户问题。"
            f"\n\n【会议实时纪要】\n{meeting_ctx}"
        )

    speaker_tag = normalize_speaker(req.speaker)
    user_msg = f"【{speaker_tag}】{text}" if speaker_tag else text
    prompt = f"用户说：{user_msg}\n请给出简洁、可口播的中文回复。"
    if recording_id:
        history = await run_in_threadpool(recordings.history, owner, recording_id, _assistant_chat_turns)
        llm_messages = [{"role": "system", "content": system_prompt}, *history, {"role": "user", "content": prompt}]
    else:
        llm_messages = _assistant_messages_for_llm(req.session_id, system_prompt, prompt)

    stream_volc_tts = (
        bool(req.use_tts)
        and _tts_provider == "volc_bidirection"
        and bool(_tts_volc_appid)
        and bool(_tts_volc_access_key)
    )
    spk = _volc_tts_speaker_effective(req.tts_voice)

    async def event_gen():
        full_parts: List[str] = []
        try:
            if stream_volc_tts and not spk:
                yield (
                    "data: "
                    + json.dumps(
                        {"type": "error", "message": "未配置豆包 TTS 音色（tts.volc.speaker）"},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
                return

            if not stream_volc_tts:
                async for delta in llm_chat.stream_chat(
                    llm_messages, max_tokens=256, temperature=0.25,
                ):
                    full_parts.append(delta)
                    yield (
                        "data: "
                        + json.dumps({"type": "text_delta", "content": delta}, ensure_ascii=False)
                        + "\n\n"
                    )
                full = "".join(full_parts)
                await _save_assistant_turn(owner, recording_id, sid, text, prompt, full)
                logger.info(
                    "Assistant stream [%s] ctx_chars=%d stream_tts=0 user=%s reply_len=%d",
                    req.session_id, len(meeting_ctx), text, len(full),
                )
                await emit_event(
                    "llm_response_ready", req.session_id, {"input": text, "response": full},
                )
                yield (
                    "data: "
                    + json.dumps(
                        {"type": "done", "full_text": full, "stream_tts": False},
                        ensure_ascii=False,
                    )
                    + "\n\n"
                )
                return

            from echopass.volc_bidirectional_tts import BidirectionalTtsStreamSession

            out_q: asyncio.Queue = asyncio.Queue(maxsize=512)
            tts = BidirectionalTtsStreamSession(
                app_key=_tts_volc_appid,
                access_key=_tts_volc_access_key,
                resource_id=_tts_volc_resource_id,
                ws_url=_tts_volc_ws_url,
                speaker=spk,
                sample_rate=_tts_pcm_sample_rate,
                speech_rate=_tts_volc_speech_rate,
                loudness_rate=_tts_volc_loudness_rate,
            )
            await tts.connect()
            down_task = asyncio.create_task(tts.run_downlink(out_q))

            async def llm_worker() -> None:
                buf = ""
                try:
                    async for delta in llm_chat.stream_chat(
                        llm_messages, max_tokens=256, temperature=0.25,
                    ):
                        await out_q.put({"type": "text", "content": delta})
                        buf += delta
                        frags, buf = _flush_volc_stream_tts_buf(buf)
                        for fg in frags:
                            await tts.send_text_fragment(fg)
                    if buf.strip():
                        await tts.send_text_fragment(buf.strip())
                    await tts.finish()
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # noqa: BLE001
                    await out_q.put({"type": "error", "message": str(e)})
                finally:
                    await out_q.put({"type": "llm_done"})

            llm_task = asyncio.create_task(llm_worker())
            try:
                while True:
                    item = await out_q.get()
                    t = item.get("type")
                    if t == "text":
                        c = str(item.get("content", ""))
                        full_parts.append(c)
                        yield (
                            "data: "
                            + json.dumps({"type": "text_delta", "content": c}, ensure_ascii=False)
                            + "\n\n"
                        )
                    elif t == "pcm":
                        raw = item.get("data") or b""
                        if raw:
                            yield (
                                "data: "
                                + json.dumps(
                                    {
                                        "type": "audio_pcm_b64",
                                        "b64": base64.b64encode(raw).decode("ascii"),
                                        "sample_rate": _tts_pcm_sample_rate,
                                        "channels": _tts_pcm_channels,
                                        "sample_width": _tts_pcm_sample_width,
                                    },
                                    ensure_ascii=False,
                                )
                                + "\n\n"
                            )
                    elif t == "error":
                        yield (
                            "data: "
                            + json.dumps(
                                {"type": "error", "message": item.get("message", "")},
                                ensure_ascii=False,
                            )
                            + "\n\n"
                        )
                        break
                    elif t == "audio_done":
                        break
            finally:
                await tts.close()
                for tsk in (llm_task, down_task):
                    if not tsk.done():
                        tsk.cancel()
                    try:
                        await tsk
                    except asyncio.CancelledError:
                        pass
                    except Exception:  # noqa: BLE001
                        pass

            full = "".join(full_parts)
            await _save_assistant_turn(owner, recording_id, sid, text, prompt, full)
            logger.info(
                "Assistant stream [%s] ctx_chars=%d stream_tts=1 user=%s reply_len=%d",
                req.session_id, len(meeting_ctx), text, len(full),
            )
            await emit_event(
                "llm_response_ready", req.session_id, {"input": text, "response": full},
            )
            yield (
                "data: "
                + json.dumps(
                    {"type": "done", "full_text": full, "stream_tts": True},
                    ensure_ascii=False,
                )
                + "\n\n"
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("assistant stream: %s", e)
            yield (
                "data: "
                + json.dumps({"type": "error", "message": str(e)}, ensure_ascii=False)
                + "\n\n"
            )

    return StreamingResponse(
        event_gen(),
        media_type="text/event-stream; charset=utf-8",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/api/meeting/summary")
async def meeting_summary(req: MeetingSummaryRequest):
    sid = _normalize_session_id(req.session_id)
    if recording_id_for_session(sid):
        raise HTTPException(404, "请通过录音接口访问")
    _touch_session(sid)
    await emit_event("meeting_summary_requested", sid, {"title": req.title})
    items = transcript_buffer.list_items(sid)
    summary = await meeting_summarizer.summarize(items, title=req.title)
    await emit_event("meeting_summary_ready", sid, {"title": summary.get("title", req.title)})
    return summary


@app.post("/api/meeting/summary/cross")
async def meeting_summary_cross(req: CrossMeetingSummaryRequest):
    """跨会议总结（预留）：多场 ``summary_text`` + 可选 ``focus`` → 与单场兼容的 JSON。

    实现 LLM 与持久化后，可在此触发展示用事件 ``meeting_cross_summary_ready``。
    """
    refs = [
        CrossMeetingRef(
            session_id=_normalize_session_id(m.session_id),
            title=(m.title or "会议").strip() or "会议",
            summary_text=(m.summary_text or "").strip(),
            captured_at=(m.captured_at or "").strip() or None,
        )
        for m in req.meetings
    ]
    payload = await cross_meeting_summarizer.summarize(
        refs, title=req.title.strip() or "跨会议总结", focus=(req.focus or "").strip(),
    )
    return payload


@app.get("/api/meeting/transcript")
def meeting_transcript(session_id: str = "default"):
    sid = _normalize_session_id(session_id)
    if recording_id_for_session(sid):
        raise HTTPException(404, "请通过录音接口访问")
    _touch_session(sid)
    return {"session_id": sid, "items": transcript_buffer.list_dicts(sid)}


@app.post("/api/meeting/chapters")
async def meeting_chapters(req: MeetingChaptersRequest):
    """根据当前转录生成"AI 章节"列表（精炼标题 + 2-4 句摘要 + 起止时间）。

    返回 {"session_id": ..., "generated_at": iso8601, "chapters": [...]}.
    """
    sid = _normalize_session_id(req.session_id)
    if recording_id_for_session(sid):
        raise HTTPException(404, "请通过录音接口访问")
    _touch_session(sid)
    items = transcript_buffer.list_items(sid)
    chapters = await meeting_summarizer.chapters(items)
    return {
        "session_id": sid,
        "generated_at": _dt.datetime.utcnow().isoformat() + "Z",
        "chapters": chapters,
    }


# ---------------------------------------------------------------------------
# 会议导出：把 原始音频 + 语音识别内容 + 最终会议纪要 打成 ZIP 返回
# 前端在"结束录音"后把 state 里最新的 WAV/transcript/summary 一起传上来；
# 后端不再调用 LLM、不再落库，只做拼包，保证和用户看到的一致。
# ---------------------------------------------------------------------------


def _fmt_mmss(sec: float) -> str:
    """秒 → mm:ss 或 h:mm:ss。"""
    try:
        sec = max(0, int(float(sec or 0)))
    except (TypeError, ValueError):
        sec = 0
    m, s = divmod(sec, 60)
    if m >= 60:
        h, m = divmod(m, 60)
        return f"{h:d}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def _sanitize_filename(s: str, fallback: str = "meeting") -> str:
    s = re.sub(r"[\\/:*?\"<>|\r\n\t]+", "_", (s or "").strip())
    s = s.strip(" .")
    return s or fallback


def _build_transcript_txt(items: List[Dict[str, Any]]) -> str:
    """把 transcript 列表渲染成人类可读文本。"""
    if not items:
        return "(无转录内容)\n"
    lines: List[str] = []
    for it in items:
        start_ms = it.get("start_ms")
        ts = _fmt_mmss(start_ms / 1000.0) if start_ms is not None else "--:--"
        who = normalize_speaker(it.get("speaker")) or it.get("who")
        text = (it.get("text") or "").strip()
        if not text:
            continue
        lines.append(f"[{ts}] {format_utterance(who, text)}")
    return "\n".join(lines) + "\n"


def _build_summary_md(summary: Optional[Dict[str, Any]], title: str, generated_at: str) -> str:
    """把结构化纪要渲染成 Markdown。

    优先按新版 modules 渲染（编号模块化报告，与前端 UI 一致）；
    无 modules 时回退到旧的 key_points/decisions/... 五段式。
    """
    md: List[str] = [f"# {title}", "", f"**导出时间**：{generated_at}", ""]
    if not summary:
        md.append("_（未生成纪要）_")
        return "\n".join(md) + "\n"

    if summary.get("summary"):
        md += ["> " + str(summary["summary"]).strip(), ""]

    modules = summary.get("modules") or []
    if isinstance(modules, list) and modules:
        for m in modules:
            if not isinstance(m, dict):
                continue
            no = str(m.get("no") or "").strip()
            mtitle = str(m.get("title") or "").strip()
            heading = f"## {no} / {mtitle}" if no else f"## {mtitle}"
            md += [heading, ""]
            if m.get("intro"):
                md += ["_" + str(m["intro"]).strip() + "_", ""]
            mtype = (m.get("type") or "").strip().lower()
            if mtype == "bullets":
                for it in (m.get("items") or []):
                    if isinstance(it, dict):
                        label = (it.get("label") or "").strip()
                        desc = (it.get("desc") or "").strip()
                        if label and desc:
                            md.append(f"- **{label}**：{desc}")
                        elif label:
                            md.append(f"- **{label}**")
                        elif desc:
                            md.append(f"- {desc}")
                    elif isinstance(it, str):
                        md.append(f"- {it}")
                md.append("")
            elif mtype == "table":
                cols = m.get("columns") or []
                rows = m.get("rows") or []
                if cols and rows:
                    md.append("| " + " | ".join(str(c) for c in cols) + " |")
                    md.append("| " + " | ".join("---" for _ in cols) + " |")
                    for r in rows:
                        if isinstance(r, list):
                            md.append("| " + " | ".join(str(c) for c in r) + " |")
                    md.append("")
            elif mtype == "actions":
                for it in (m.get("items") or []):
                    if not isinstance(it, dict):
                        continue
                    task = (it.get("task") or "").strip()
                    if not task:
                        continue
                    extra = ""
                    if it.get("owner"):
                        extra += f"（负责人：{it['owner']}）"
                    due = it.get("due") or it.get("due_date")
                    if due:
                        extra += f"  截止：{due}"
                    md.append(f"- {task}{extra}")
                md.append("")
            elif mtype == "callout":
                for x in (m.get("items") or []):
                    md.append(f"> - {x}")
                md.append("")
        return "\n".join(md) + "\n"

    # ─ 旧字段回退（无 modules 时）
    def _bullets(key: str, heading: str) -> None:
        arr = summary.get(key) or []
        if not arr:
            return
        md.append(f"## {heading}")
        md.append("")
        for x in arr:
            if isinstance(x, dict):
                t = x.get("task") or x.get("text") or x.get("title") or json.dumps(x, ensure_ascii=False)
                owner = x.get("owner")
                due = x.get("due_date") or x.get("due")
                extra = ""
                if owner:
                    extra += f"（负责人：{owner}）"
                if due:
                    extra += f"  截止：{due}"
                md.append(f"- {t}{extra}")
            else:
                md.append(f"- {x}")
        md.append("")

    _bullets("key_points", "要点")
    _bullets("decisions", "决议")
    _bullets("action_items", "待办")
    _bullets("risks", "风险")
    return "\n".join(md) + "\n"


@app.post("/api/meeting/export")
async def meeting_export(
    audio: UploadFile = File(..., description="整段 WAV 音频（16kHz 16bit mono）"),
    transcript_json: str = Form("[]", description="前端 transcriptLines 的 JSON 字符串"),
    summary_json: str = Form("null", description="前端 summaryData 的 JSON 字符串"),
    title: str = Form("会议记录", description="纪要标题，将影响 ZIP 文件名"),
    session_id: str = Form("default"),
):
    """把原始音频 / 转录 / 纪要打包成 ZIP 供用户下载。"""
    session_id = _normalize_session_id(session_id)
    _touch_session(session_id)
    audio_bytes = await audio.read()
    if not audio_bytes or len(audio_bytes) < 44:
        raise HTTPException(400, "音频为空或长度异常，请确认已完成录音")

    try:
        transcript_items = json.loads(transcript_json or "[]")
        if not isinstance(transcript_items, list):
            transcript_items = []
    except json.JSONDecodeError:
        raise HTTPException(400, "transcript_json 不是合法 JSON")

    try:
        summary_obj = json.loads(summary_json or "null")
        if summary_obj is not None and not isinstance(summary_obj, dict):
            summary_obj = None
    except json.JSONDecodeError:
        summary_obj = None

    buf = io.BytesIO()
    disposition = _pack_meeting_zip(buf, audio_bytes, transcript_items, summary_obj, title, session_id)
    return Response(
        content=buf.getvalue(), media_type="application/zip",
        headers={"Content-Disposition": disposition},
    )


def _pack_meeting_zip(output, audio, transcript_items, summary_obj, title, session_id):
    now = _dt.datetime.now()
    stamp = now.strftime("%Y-%m-%d_%H%M%S")
    generated_at = now.strftime("%Y-%m-%d %H:%M:%S")
    safe_title = _sanitize_filename(title, fallback="meeting")
    zip_name = f"{safe_title}_{stamp}.zip"

    transcript_txt = _build_transcript_txt(transcript_items)
    summary_md = _build_summary_md(summary_obj, title=safe_title, generated_at=generated_at)

    readme = (
        f"{safe_title}\n"
        f"导出时间：{generated_at}\n"
        f"Session: {session_id}\n"
        f"\n"
        f"文件说明：\n"
        f"  audio.wav       - 整场会议原始音频（16kHz / 16bit / 单声道）\n"
        f"  transcript.txt  - 语音识别内容（人类可读，时间戳 + 说话人）\n"
        f"  transcript.json - 语音识别结构化数据（完整字段，便于程序化处理）\n"
        f"  summary.md      - 最终会议纪要（Markdown）\n"
        f"  summary.json    - 最终会议纪要结构化数据\n"
    )

    with zipfile.ZipFile(output, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
        # 音频不压缩（WAV 是 PCM，压缩效果差且拖慢导出）
        zi = zipfile.ZipInfo(filename="audio.wav", date_time=now.timetuple()[:6])
        zi.compress_type = zipfile.ZIP_STORED
        if isinstance(audio, Path):
            zf.write(audio, arcname="audio.wav", compress_type=zipfile.ZIP_STORED)
        else:
            zf.writestr(zi, audio)
        zf.writestr("transcript.txt", transcript_txt)
        zf.writestr(
            "transcript.json",
            json.dumps(transcript_items, ensure_ascii=False, indent=2),
        )
        zf.writestr("summary.md", summary_md)
        zf.writestr(
            "summary.json",
            json.dumps(summary_obj or {}, ensure_ascii=False, indent=2),
        )
        zf.writestr("README.txt", readme)

    # Content-Disposition 的 filename 要兼容 ASCII + UTF-8
    ascii_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", zip_name) or "meeting.zip"
    from urllib.parse import quote
    utf8_name = quote(zip_name)
    disposition = f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{utf8_name}"
    return disposition


def _export_saved_recording(audio_path, transcript_items, summary_obj, title, session_id):
    with tempfile.NamedTemporaryFile(suffix=".zip", delete=False) as tmp:
        archive = Path(tmp.name)
    try:
        disposition = _pack_meeting_zip(archive, audio_path, transcript_items, summary_obj, title, session_id)
    except BaseException:
        archive.unlink()
        raise
    return FileResponse(
        archive, media_type="application/zip",
        headers={"Content-Disposition": disposition, "Cache-Control": "private, no-store"},
        background=BackgroundTask(archive.unlink),
    )


@app.get("/api/meeting/participants")
def get_meeting_participants(session_id: str):
    """获取本场会议的参与者白名单（声纹库筛选用）。空数组表示不过滤。"""
    sid = _normalize_session_id(session_id)
    if recording_id_for_session(sid):
        raise HTTPException(404, "请通过录音接口访问")
    if sid == "default":
        raise HTTPException(400, "session_id 不能为空或 default")
    _touch_session(sid)
    return {
        "session_id": sid,
        "names": participants_registry.list(sid),
        "all_speakers": engine.list_speakers(),
    }


@app.post("/api/meeting/participants")
def set_meeting_participants(req: ParticipantsSetRequest):
    """设置本场会议的参与者白名单。``names`` 为空 => 等同于不过滤。"""
    sid = _normalize_session_id(req.session_id)
    if recording_id_for_session(sid):
        raise HTTPException(404, "请通过录音接口访问")
    if sid == "default":
        raise HTTPException(400, "session_id 不能为空或 default")
    _touch_session(sid)
    if sid not in (s.session_id for s in session_manager.list()):
        session_manager.start(sid)
    all_known = set(engine.list_speakers())
    incoming = [str(n).strip() for n in (req.names or []) if str(n).strip()]
    unknown = [n for n in incoming if n not in all_known]
    accepted = [n for n in incoming if n in all_known]
    participants_registry.set(sid, accepted)
    sess = session_manager.get(sid)
    if sess is not None:
        sess.participants = set(accepted)
    return {
        "session_id": sid,
        "names": sorted(accepted),
        "ignored": sorted(unknown),
        "all_speakers": sorted(all_known),
    }


@app.get("/api/meeting/sessions")
def list_meeting_sessions():
    """列出后端已知的活跃会议（运维 / 管理用）。"""
    out = []
    for s in session_manager.list():
        if recording_id_for_session(s.session_id):
            continue
        out.append({
            "session_id": s.session_id,
            "label": s.label,
            "created_at": s.created_at,
            "last_active_at": s.last_active_at,
            "participants": sorted(s.participants),
            "transcript_items": len(transcript_buffer.list_items(s.session_id)),
        })
    return {"sessions": out, "ttl_sec": session_manager.ttl_sec}


@app.post("/api/meeting/sessions/start")
def start_meeting_session(req: SessionStartRequest):
    sid = _normalize_session_id(req.session_id)
    if recording_id_for_session(sid):
        raise HTTPException(404, "请通过录音接口访问")
    if sid == "default":
        raise HTTPException(400, "session_id 不能为空或 default")
    s = session_manager.start(sid, label=req.label)
    return {
        "session_id": s.session_id,
        "label": s.label,
        "created_at": s.created_at,
        "last_active_at": s.last_active_at,
    }


@app.post("/api/meeting/sessions/stop")
async def stop_meeting_session(req: SessionStopRequest):
    sid = _normalize_session_id(req.session_id)
    if recording_id_for_session(sid):
        raise HTTPException(404, "请通过录音接口访问")
    if sid == "default":
        raise HTTPException(400, "session_id 不能为空或 default")
    async with _ordered_segments(sid):
        if asr_stream_pool is not None:
            await asr_stream_pool.close_session(sid)
        asr_engine.reset_session(sid)
        transcript_buffer.clear(sid)
    dialogue_manager.stop(sid)
    dialogue_manager.stop(f"wake_{sid}")
    _assistant_history_clear_session_ids(
        sid, f"chat_{sid}", f"wake_{sid}",
    )
    participants_registry.clear(sid)
    removed = session_manager.stop(sid)
    return {"ok": True, "removed": removed, "session_id": sid}


@app.delete("/api/speakers/{name}")
def delete_speaker(name: str):
    if not engine.remove_speaker(name):
        raise HTTPException(404, "无此说话人")
    return {"ok": True, "speakers": engine.list_speakers()}


async def _release_live_recording(recording_id):
    try:
        async with _ordered_segments(recording_id):
            if asr_stream_pool is not None:
                await asr_stream_pool.close_session(recording_id)
            asr_engine.reset_session(recording_id)
            asr_engine.reset_session(f"wake_{recording_id}")
        transcript_buffer.clear(f"wake_{recording_id}")
        transcript_buffer.clear(f"chat_input_{recording_id}")
        session_manager.stop(recording_id)
    except Exception:
        logger.exception("录音已归档，但清理实时会话失败 id=%s", recording_id)


def _import_asr_available():
    limit = asr_engine.max_concurrent
    # Leave a connection available for live recording when the provider allows it.
    return not limit or _segments_pending + _live_stream_requests < max(1, limit - 1)


def _import_window_samples():
    if asr_engine.asr_streaming_enabled:
        return 15 * SAMPLE_RATE
    return int(min(_asr_max_segment_sec or 30, max(0.5, _VAD_MAX_SEC)) * SAMPLE_RATE)


def _import_voice_intervals(pcm):
    frame_size = SAMPLE_RATE // 10
    minimum = int(min(max(0, _VAD_MIN_SEC), max(0.5, _VAD_MAX_SEC)) * SAMPLE_RATE)
    allowed_gap = max(frame_size, int(SAMPLE_RATE * _VAD_SILENCE_MS / 1000))
    start = None
    last_voice = 0
    for offset in range(0, len(pcm), frame_size):
        frame = pcm[offset:offset + frame_size]
        if float(np.sqrt(np.mean(frame * frame))) > max(0, _VAD_SILENCE_THRESH):
            if start is None:
                start = offset
            last_voice = offset + len(frame)
        elif start is not None and offset + len(frame) - last_voice >= allowed_gap and offset - start >= minimum:
            yield start, last_voice
            start = None
    if start is not None:
        yield start, last_voice


async def _transcribe_import_window(job, pcm, file_offset):
    intervals = list(_import_voice_intervals(pcm))
    if not intervals:
        return []
    sid = job["recording_id"]
    speaker_enabled = bool(job["speaker_identification_enabled"])
    hotword = ((job["hotword"] or _asr_hotword_env).strip() or None) if asr_engine.supports_hotwords else None
    correction = _llm_correction_for_asr(sid, job["llm_correction"])
    results = []
    if asr_engine.asr_streaming_enabled:
        stream = await asr_engine.create_stream()

        async def sentence(meta, _pcm):
            start = min(pcm.size, max(0, int(meta["start_ms"] * SAMPLE_RATE // 1000)))
            end = min(pcm.size, max(start, int(meta["end_ms"] * SAMPLE_RATE // 1000)))
            results.append((start, end, str(meta["text"] or "")))

        stream.set_callbacks(on_sentence=sentence, retain_pcm=False)
        try:
            await stream.start(hotword=hotword)
            for offset in range(0, pcm.size, SAMPLE_RATE // 5):
                await stream.feed_pcm16k(pcm[offset:offset + SAMPLE_RATE // 5])
                await asyncio.sleep(0)
            await stream.stop()
            stream.require_complete()
        finally:
            await stream.close()
    else:
        options = {"is_final": True, "hotword": hotword}
        if asr_engine.supports_hotwords:
            options["raise_on_error"] = True
        for start, end in intervals:
            raw = await asr_engine.transcribe_segment(pcm[start:end], sid, **options)
            results.append((start, end, raw))
    items = []
    for start, end, raw in sorted(results, key=lambda item: item[:2]):
        raw = (raw or "").strip()
        if not raw or end <= start:
            continue
        speaker, _, _ = await _speaker_for_transcript(pcm[start:end], sid, job["speaker_threshold"], speaker_enabled)
        text, corrected = await _correct_asr_text(raw, speaker, correction)
        start_ms = round((file_offset + start) * 1000 / SAMPLE_RATE)
        end_ms = round((file_offset + end) * 1000 / SAMPLE_RATE)
        items.append(TranscriptItem(speaker, text.strip(), raw, corrected, utc_now(),
                                    start_ms, end_ms, (end - start) / SAMPLE_RATE))
    return items


async def _summarize_import(owner, recording_id):
    detail = await run_in_threadpool(recordings.detail, owner, recording_id)
    if detail["summary"]:
        return
    version, items = await run_in_threadpool(recordings.transcript, owner, recording_id)
    if items:
        summary = await meeting_summarizer.summarize(items, title="录音纪要", allow_fallback=False)
        await run_in_threadpool(recordings.save_analysis, owner, recording_id, "summary", version, summary)


recording_importer = RecordingImporter(
    recordings, max(1, cfg("recordings.upload_max_bytes", "ECHOPASS_RECORDING_UPLOAD_MAX_BYTES", 256 * 1024 * 1024, int)),
    window_samples=_import_window_samples, can_transcribe=_import_asr_available,
    transcribe=_transcribe_import_window, summarize=_summarize_import, reset_asr=asr_engine.reset_session,
)


@app.on_event("startup")
async def _start_recording_imports():
    recording_importer.start()


@app.on_event("shutdown")
async def _stop_recording_imports():
    await recording_importer.stop()


app.include_router(recording_import_router(recording_importer, engine.list_speakers))
app.include_router(recording_router(
    recordings, meeting_summarizer, engine.list_speakers, _export_saved_recording, _release_live_recording,
))


STATIC = Path(__file__).resolve().parent / "static"
if STATIC.is_dir():
    app.mount("/", StaticFiles(directory=str(STATIC), html=True), name="static")
