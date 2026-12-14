"""오디오 트랙 백그라운드 작업."""

from PySide6.QtCore import QThread, Signal
import numpy as np

from .track_ops import align_pair


class _LoadTrackWorker(QThread):
    """오디오 파일을 백그라운드에서 읽어 UI 멈춤을 방지한다."""

    loaded = Signal(object, object, str, int, int)
    failed = Signal(str, int, int)

    def __init__(self, path, which, request_id):
        super().__init__()
        self.path = path
        self.which = which
        self.request_id = request_id

    def run(self):
        try:
            import soundfile as sf
            data, sr = sf.read(self.path, dtype="float32", always_2d=False)
            self.loaded.emit(data, sr, self.path, self.which, self.request_id)
        except Exception as e:
            self.failed.emit(str(e), self.which, self.request_id)


class _MixWorker(QThread):
    """반주/보컬 믹싱을 백그라운드에서 수행해 UI 멈춤을 방지한다."""

    finished = Signal(object, int)
    failed = Signal(str)

    def __init__(self, track1, sr1, track2, sr2, v1, v2):
        super().__init__()
        self.track1 = track1
        self.sr1 = sr1
        self.track2 = track2
        self.sr2 = sr2
        self.v1 = v1
        self.v2 = v2

    def run(self):
        try:
            # 트랙 정렬 로직은 panel.py와 track_ops.align_pair로 공유한다.
            d1, d2, _sr = align_pair(
                np.asarray(self.track1).copy(), self.sr1,
                np.asarray(self.track2), self.sr2)
            mixed = d1 * self.v1 + d2 * self.v2
            peak = np.max(np.abs(mixed)) if mixed.size else 1.0
            if peak > 0.99:
                mixed = mixed * (0.99 / peak)
            mixed = mixed.astype(np.float32)
            self.finished.emit(mixed, int(self.sr1))
        except Exception as e:
            self.failed.emit(str(e))
