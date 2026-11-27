"""分段 ASR 后端与 HTTP 接口共用的错误类型。"""


class ASRSegmentError(Exception):
    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
