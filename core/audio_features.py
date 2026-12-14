# -*- coding: utf-8 -*-
"""MV 렌더링용 오디오 피처 추출 모듈 (기획서 v2 §6.2).

사운드파일 PCM을 청크 스트리밍으로 읽고 프레임별 밴드 에너지와
온셋 목록을 numpy로 계산한다. 온셋 엔벨로프는 core.timing_offset의
공통 헬퍼(energy_envelope)를 재사용해 단일 소스를 유지한다.
UI 의존성이 없으므로 단독 테스트가 가능하다.
"""

from dataclasses import dataclass

import numpy as np

# soundfile은 compute_features에서 지연 임포트한다(앱 시작 시간 절감).
from core.timing_offset import energy_envelope

# 저역 밴드: 베이스 스냅 줌 구동 (Hz)
BASS_LO_HZ = 60.0
BASS_HI_HZ = 250.0

# 온셋 디글리칭 최소 간격(NFR-9): 이 간격 미만 연속 온셋은 첫 것만 보존
ONSET_MIN_GAP_SEC = 0.4

# 온셋 임계: 지역 이동 중앙값(±0.75s) × 이 배수 초과 + 무음→발성 크로싱 엣지.
# 전역 최대값 비율만 쓰면 지속 패드/믹스 곡에서 엔벨로프가 임계를 상시 초과해
# 크로싱이 소멸하므로(기능테스트 2026-12-14 발견), 지역 적응형 임계와 병행한다.
ONSET_LOCAL_RATIO = 3.0
ONSET_LOCAL_WIN_SEC = 1.5

# 지역 임계 하한: 전역 최대 에너지의 이 비율 + 절대 플로어
ONSET_THRESHOLD_RATIO = 0.05
ONSET_THRESHOLD_FLOOR = 0.01

# 청크 단위 스트리밍 길이(초) — 대용량 곡 메모리 보호
CHUNK_SEC = 30.0


@dataclass
class FeatureTrack:
    """렌더 fps 그리드의 피처 트랙. 컴포지터 카메라 상태 머신의 입력이다."""

    fps: int
    bass_energy: np.ndarray   # 프레임별 저역(60~250Hz) 스펙트럼 RMS
    total_energy: np.ndarray  # 프레임별 전체 대역 시간 영역 RMS
    onsets: list              # 초 단위 온셋 시각 목록(디글리칭 적용)


def spectral_band_rms(frame: np.ndarray, sr: int, lo_hz: float, hi_hz: float) -> float:
    """한 프레임(모노)의 [lo,hi] Hz 밴드 스펙트럼 RMS를 반환한다."""
    if len(frame) < 2:
        return 0.0
    mag = np.abs(np.fft.rfft(frame))
    freqs = np.fft.rfftfreq(len(frame), d=1.0 / sr)
    mask = (freqs >= lo_hz) & (freqs <= hi_hz)
    if not mask.any():
        return 0.0
    return float(np.sqrt(np.mean(mag[mask] ** 2)))


def compute_features(audio_path: str, fps: int = 30) -> FeatureTrack:
    """오디오 파일에서 피처 트랙을 추출한다.

    - 렌더 fps 그리드: 프레임 크기 = round(sr/fps), 잔여는 절반 이상이면 패딩 프레임.
    - 온셋: 10ms RMS 엔벨로프(timing_offset.energy_envelope 재사용)에서
      지역 적응형 임계(이동 중앙값×3 ∨ 전역 max×0.05 ∨ 플로어 0.01) 초과
      크로싱 엣지를 뽑고 400ms 디글리칭.
    - 무음 입력: 배열은 존재하되 모두 0, onsets 빈 목록(크래시 없음).
    """
    import soundfile as sf   # 앱 시작 시간 절감을 위해 지연 임포트
    with sf.SoundFile(audio_path) as f:
        sr = f.samplerate
        frame_size = max(1, int(round(sr / fps)))
        env_frame_size = max(1, int(sr * 0.01))
        chunk_frames = max(frame_size, int(sr * CHUNK_SEC))

        bass_parts = []
        total_parts = []
        env_parts = []
        carry = np.empty(0, dtype=np.float32)
        env_carry = np.empty(0, dtype=np.float32)
        while True:
            block = f.read(frames=chunk_frames, always_2d=True, dtype="float32")
            if block.shape[0] == 0:
                break
            mono = block.mean(axis=1) if block.shape[1] > 1 else block[:, 0]
            # 렌더 프레임 그리드 처리
            buf = np.concatenate([carry, mono]) if carry.size else mono
            n_full = len(buf) // frame_size
            for i in range(n_full):
                fr = buf[i * frame_size:(i + 1) * frame_size]
                total_parts.append(float(np.sqrt(np.mean(fr.astype(np.float64) ** 2))))
                bass_parts.append(spectral_band_rms(fr, sr, BASS_LO_HZ, BASS_HI_HZ))
            carry = buf[n_full * frame_size:]
            # 온셋 엔벨로프 그리드(10ms)는 별도 스트림으로 누적
            ebuf = np.concatenate([env_carry, mono]) if env_carry.size else mono
            ne = len(ebuf) // env_frame_size
            if ne:
                env_parts.append(np.sqrt(
                    np.mean(ebuf[:ne * env_frame_size].reshape(ne, env_frame_size) ** 2, axis=1)
                ))
            env_carry = ebuf[ne * env_frame_size:]
        # 잔여 샘플: 프레임 절반 이상 남으면 제로 패딩 프레임으로 추가
        if carry.size >= max(1, frame_size // 2):
            fr = np.pad(carry, (0, frame_size - carry.size)).astype(np.float32)
            total_parts.append(float(np.sqrt(np.mean(fr.astype(np.float64) ** 2))))
            bass_parts.append(spectral_band_rms(fr, sr, BASS_LO_HZ, BASS_HI_HZ))

    envelope = np.concatenate(env_parts) if env_parts else np.empty(0, dtype=np.float32)
    onsets = _detect_onsets(envelope, sr, env_frame_size)
    return FeatureTrack(
        fps=fps,
        bass_energy=np.asarray(bass_parts, dtype=np.float32),
        total_energy=np.asarray(total_parts, dtype=np.float32),
        onsets=onsets,
    )


def _detect_onsets(envelope: np.ndarray, sr: int, env_frame_size: int) -> list:
    """엔벨로프에서 임계 초과 크로싱 엣지 온셋을 뽑고 최소 간격 디글리칭한다.

    임계값 = max(지역 이동 중앙값 × ONSET_LOCAL_RATIO, 전역 최대 × RATIO, FLOOR).
    지역 중앙값이 곡의 밀도 변화(인트로→코러스 등)를 추적해 패드 위 킥도 감지한다.
    """
    if envelope.size == 0:
        return []
    max_energy = float(np.max(envelope))
    if max_energy <= 0:
        return []
    global_thr = max(max_energy * ONSET_THRESHOLD_RATIO, ONSET_THRESHOLD_FLOOR)
    win = max(3, int(round(ONSET_LOCAL_WIN_SEC * sr / env_frame_size)) | 1)
    pad = win // 2
    ext = np.pad(envelope, pad, mode="edge")
    local_med = np.median(np.lib.stride_tricks.sliding_window_view(ext, win), axis=1)
    threshold = np.maximum(local_med * ONSET_LOCAL_RATIO, global_thr)
    above = envelope > threshold
    # 무음→발성 크로싱: 이번 프레임만 초과하고 직전 프레임은 미초과
    crossing = above.copy()
    crossing[1:] &= ~above[:-1]
    candidates = np.where(crossing)[0]
    min_gap_frames = max(1, int(ONSET_MIN_GAP_SEC * sr / env_frame_size))
    onsets = []
    last_idx = -10 ** 9
    for idx in candidates:
        if int(idx) - last_idx >= min_gap_frames:
            onsets.append(round(float(idx) * env_frame_size / sr, 3))
            last_idx = int(idx)
    return onsets
