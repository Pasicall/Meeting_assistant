"""使用本地 SenseVoiceSmall 权重在 CPU 上完成分段转写。"""

import asyncio
import logging
import re
import time
from pathlib import Path
from typing import Optional

import numpy as np

from echopass.asr_errors import ASRSegmentError
from echopass.config import cfg

logger = logging.getLogger("echopass")

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SAMPLE_RATE = 16000
_MIN_FRAME_SAMPLES = 400  # FunASR WavFrontend 的 25 ms 分析窗
_LANGUAGES = {"zh", "yue", "en", "ja", "ko", "auto"}
_TAGS = re.compile(r"<\|[^<>]*\|>")


class SenseVoiceASREngine:
    provider = "sensevoice"
    ws_url = ""
    asr_streaming_enabled = False
    supports_hotwords = False
    independent_segments = True
    max_segment_sec = 30
    max_concurrent = 1
    segment_capacity = 2  # 运行中和等待中的片段共用，由 API 入队时限制

    def __init__(self) -> None:
        self.model_dir = cfg("asr.sensevoice.model_dir", default="./pretrained/sensevoice-small")
        self.language = cfg("asr.sensevoice.language", default="zh")
        if not isinstance(self.language, str) or self.language not in _LANGUAGES:
            raise ValueError("asr.sensevoice.language 必须为 zh、yue、en、ja、ko 或 auto")
        self.use_itn = cfg("asr.sensevoice.use_itn", default=True)
        if not isinstance(self.use_itn, bool):
            raise ValueError("asr.sensevoice.use_itn 必须为 YAML 布尔值 true 或 false")

        self._model = None
        self._load_future: Optional[asyncio.Future] = None
        self._inference_slot = asyncio.Lock()

    def _load_model(self) -> None:
        try:
            if not isinstance(self.model_dir, str):
                raise ValueError("asr.sensevoice.model_dir 必须是本地目录路径")
            model_dir = (_REPO_ROOT / Path(self.model_dir).expanduser()).resolve()
            for filename in ("config.yaml", "model.pt"):
                path = model_dir / filename
                if not path.is_file() or path.stat().st_size == 0:
                    raise FileNotFoundError(f"缺少或为空: {path}")

            from funasr import AutoModel

            self._model = AutoModel(
                model=str(model_dir),
                init_param=str(model_dir / "model.pt"),
                device="cpu",
                disable_update=True,
                disable_pbar=True,
                trust_remote_code=False,
                ignore_init_mismatch=False,
            )
        except Exception:
            logger.exception(
                "SenseVoice 模型加载失败，请检查 asr.sensevoice.model_dir=%r "
                "是否指向完整的 SenseVoiceSmall 快照，并在修复后重启",
                self.model_dir,
            )

    async def check_ready(self) -> bool:
        return self._model is not None

    async def preload(self) -> None:
        # 启动预热和首次转写共享同一次加载。取消单个请求不会中断模型加载。
        if self._load_future is None:
            self._load_future = asyncio.get_running_loop().run_in_executor(None, self._load_model)
        await asyncio.shield(self._load_future)
        if self._model is None:
            raise ASRSegmentError(503, "SenseVoice 模型未就绪，请检查本地模型目录和服务日志")

    def reset_session(self, session_id: str) -> None:
        """每段独立推理，无会话状态需要清除。"""

    async def transcribe_segment(
        self, pcm_16k: np.ndarray, session_id: str, *,
        is_final: bool = False, hotword: Optional[str] = None,
    ) -> str:
        if pcm_16k.ndim != 1 or pcm_16k.dtype != np.float32 or not pcm_16k.size:
            raise ASRSegmentError(400, "SenseVoice 需要非空的 16 kHz 单声道 float32 PCM")
        if pcm_16k.size > self.max_segment_sec * _SAMPLE_RATE:
            raise ASRSegmentError(400, f"SenseVoice 单段音频最长 {self.max_segment_sec} 秒")
        if not np.isfinite(pcm_16k).all():
            raise ASRSegmentError(400, "PCM 包含无效采样值")
        if np.max(np.abs(pcm_16k)) < 1e-5:
            return ""

        await self.preload()
        queued_at = time.monotonic()
        await self._inference_slot.acquire()
        started_at = time.monotonic()
        try:
            work = asyncio.get_running_loop().run_in_executor(None, self._infer, pcm_16k)
        except Exception:
            self._inference_slot.release()
            raise

        def release_slot(done: asyncio.Future) -> None:
            self._inference_slot.release()
            if not done.cancelled():
                done.exception()  # 请求取消后，后台推理仍可能抛错。
            logger.info(
                "SenseVoice session=%s duration=%.3fs queue=%.3fs inference=%.3fs",
                session_id, pcm_16k.size / _SAMPLE_RATE, started_at - queued_at,
                time.monotonic() - started_at,
            )

        # 取消 HTTP 请求时，仍等工作线程完成再释放槽位，避免同时调用同一个模型。
        work.add_done_callback(release_slot)
        try:
            return await asyncio.shield(work)
        except asyncio.CancelledError:
            await asyncio.wait({work})  # 同时保留调用方的会话锁和入队名额。
            raise

    def _infer(self, pcm_16k: np.ndarray) -> str:
        try:
            if pcm_16k.size < _MIN_FRAME_SAMPLES:
                pcm_16k = np.pad(pcm_16k, (0, _MIN_FRAME_SAMPLES - pcm_16k.size))
            results = self._model.generate(
                input=pcm_16k, fs=_SAMPLE_RATE, language=self.language, use_itn=self.use_itn, batch_size=1,
            )
            return _TAGS.sub("", results[0]["text"]).strip() if results else ""
        except Exception as exc:
            logger.exception("SenseVoice 推理异常")
            raise ASRSegmentError(500, "SenseVoice 推理失败，请查看服务日志") from exc
