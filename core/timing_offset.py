# -*- coding: utf-8 -*-
"""타이밍 오프셋 조정 유틸리티 (karaoke_gui.py에서 분리).

LRC 타임스탬프를 밀리초 단위로 이동하거나, 오디오 onset을 감지하는
순수 함수 모듈이다. UI 의존성이 없으므로 단독 테스트가 가능하다.
"""

import re

import numpy as np

# soundfile은 detect_audio_onset에서 지연 임포트한다(앱 시작 시간 절감).


def shift_ts(text: str, ms: int) -> str:
    """LRC 텍스트의 모든 타임스탬프를 ms만큼 이동한다."""
    def shift(m, open_c, close_c):
        mm = int(m.group(1))
        ss = int(m.group(2))
        cc = m.group(3)
        if len(cc) >= 3:
            total_ms = (mm * 60 + ss) * 1000 + int(cc) + ms
            total_ms = max(0, total_ms)
            minutes, remainder_ms = divmod(total_ms, 60_000)
            seconds, milliseconds = divmod(remainder_ms, 1000)
            return (
                f"{open_c}{minutes:02d}:{seconds:02d}."
                f"{milliseconds:03d}{close_c}"
            )
        else:
            total_ms = (mm * 60 + ss) * 1000 + int(cc) * 10 + ms
            total_ms = max(0, total_ms)
            total_cs, remainder_ms = divmod(total_ms, 10)
            if remainder_ms > 5 or (remainder_ms == 5 and total_cs % 2):
                total_cs += 1
            minutes, remainder_cs = divmod(total_cs, 6_000)
            seconds, centiseconds = divmod(remainder_cs, 100)
            return (
                f"{open_c}{minutes:02d}:{seconds:02d}."
                f"{centiseconds:02d}{close_c}"
            )
    text = re.sub(r"\[(\d+):(\d+)\.(\d+)\]", lambda m: shift(m, "[", "]"), text)
    text = re.sub(r"<(\d+):(\d+)\.(\d+)>", lambda m: shift(m, "<", ">"), text)
    return text


def energy_envelope(data: np.ndarray, sr: int, frame_sec: float = 0.01):
    """모노 데이터의 프레임별 RMS 엔벨로프를 반환한다(기본 10ms 프레임).

    MV 피처 추출(core.audio_features)과 온셋 감지가 같은 공식을 공유하도록
    단일 소스로 통합한 헬퍼다. 프레임보다 짧은 입력이면 빈 배열을 반환한다.
    """
    frame_size = max(1, int(sr * frame_sec))
    n_frames = len(data) // frame_size
    if n_frames == 0:
        return np.empty(0, dtype=np.float32)
    return np.sqrt(
        np.mean(data[:n_frames * frame_size].reshape(n_frames, frame_size) ** 2, axis=1)
    )


def detect_audio_onset(audio_path: str):
    """오디오에서 첫 발화 시작 시간을 초 단위로 추정한다. 실패 시 None."""
    try:
        import soundfile as sf   # 앱 시작 시간 절감을 위해 지연 임포트
        with sf.SoundFile(audio_path) as f:
            sr = f.samplerate
            total_frames = len(f)
            # 온셋은 곡 앞부분에만 있으므로 전체를 읽지 않는다 (대용량 파일 메모리 보호).
            frames = min(total_frames, int(120 * sr))
            data = f.read(frames=frames, always_2d=True, dtype="float32")
        if data.size == 0:
            return None
        if data.shape[1] > 1:
            data = np.mean(data, axis=1)  # 모노 변환
        energy = energy_envelope(data, sr)
        if len(energy) == 0:
            return 0.0
        max_energy = np.max(energy)
        if max_energy <= 0:
            return 0.0
        threshold = max(max_energy * 0.05, 0.01)
        onset_indices = np.where(energy > threshold)[0]
        if len(onset_indices) == 0:
            return 0.0
        onset_frame = onset_indices[0]
        return onset_frame * 0.01  # energy_envelope 기본 프레임 길이(10ms)와 동일
    except Exception as e:
        # 0.0을 반환하면 "첫 발화가 0초"로 받아들여 오프셋이 조용히 오적용된다.
        print(f"자동 오프셋 감지 오류: {e}")
        return None


def get_first_word_timestamp(lrc_text: str):
    """LRC 텍스트에서 첫 단어 타임스탬프(초)를 추출한다."""
    matches = re.findall(r"[\[<](\d+):(\d+)\.(\d+)", lrc_text)
    if not matches:
        return None
    mm, ss, cc = matches[0]
    frac = int(cc) / 1000.0 if len(cc) >= 3 else int(cc) / 100.0
    return int(mm) * 60 + int(ss) + frac
