# -*- coding: utf-8 -*-
"""MV 내보내기 QThread 워커 (기획서 v2 §6.5).

export_video를 워커 스레드에서 호출하고 결과를 시그널로 메인스레드에 전달한다.
취소 폴링(should_cancel)은 워커 스레드에서 매 프레임 수행된다.

주의: transcribe_worker.py는 `progress = Signal(str)`(인자 1개)지만,
내보내기 워커는 퍼센트가 필요하므로 `Signal(int, str)`로 별도 정의했다.
`finished = Signal(dict)` 섀도잉은 TranscribeWorker와 동일한 기법이다.
"""

from dataclasses import asdict

from PySide6.QtCore import QThread, Signal

from core.video_export import ExportError, ExportOptions, export_video


class ExportWorker(QThread):
    """MV 내보내기 워커. GUI는 시그널로 진행률/결과/실패를 받는다."""

    progress = Signal(int, str)   # (퍼센트, 상태 문구) — FR-7 프레임 기반
    finished = Signal(dict)      # ExportResult의 dict 버전(cancelled 플래그 포함)
    failed = Signal(str)         # 한국어 실패 사유

    def __init__(self, opts: ExportOptions, parent=None):
        super().__init__(parent)
        self.opts = opts
        self._cancel_requested = False

    def request_cancel(self) -> None:
        """GUI 취소 버튼 → 다음 프레임 폴링에서 감지된다."""
        self._cancel_requested = True

    def run(self):
        try:
            result = export_video(
                self.opts,
                on_progress=self._on_progress,
                should_cancel=lambda: self._cancel_requested,
            )
        except ExportError as e:
            self.failed.emit(str(e))
            return
        except Exception as e:
            self.failed.emit(f"내보내기 중 예외: {e}")
            return
        payload = asdict(result)
        self.finished.emit(payload)

    def _on_progress(self, percent: int, status: str) -> None:
        self.progress.emit(percent, status)
