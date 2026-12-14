# -*- coding: utf-8 -*-
"""오디오 트랙 편집의 순수 numpy/soundfile 연산 (audio_editor/panel.py에서 분리).

UI·히스토리·플롯 갱신과 무관한 배열 연산만 다룬다. panel.py와
track_worker.py가 함께 사용해 중복 구현을 제거한다.

주의: 호출자는 기존 동작 보존을 위해 '초→샘플 변환 후 클램프' 규칙을
따른다(time_range_to_samples). 반올림 방식은 원본과 동일하게 유지한다.
"""
import os

import numpy as np
import soundfile as sf


def resample(data, sr_src, sr_dst):
    """샘플레이트를 변환한다. 스코피의 다상(resample_poly) 필터 사용."""
    if data is None or sr_src == sr_dst:
        return data
    from scipy import signal
    if np.ndim(data) == 1:
        return signal.resample_poly(data, sr_dst, sr_src).astype(np.float32)
    out = np.zeros((int(round(data.shape[0] * sr_dst / sr_src)), data.shape[1]), dtype=np.float32)
    for c in range(data.shape[1]):
        out[:, c] = signal.resample_poly(data[:, c], sr_dst, sr_src)
    return out


def align_pair(d1, sr1, d2, sr2):
    """두 트랙의 샘플레이트/채널/길이를 맞춘다. (d1, d2, 기준_sr) 반환."""
    d2 = resample(d2, sr2, sr1)
    if np.ndim(d1) != np.ndim(d2):
        if np.ndim(d1) == 1 and np.ndim(d2) == 2:
            d1 = np.column_stack([d1, d1])
        elif np.ndim(d2) == 1 and np.ndim(d1) == 2:
            d2 = np.column_stack([d2, d2])
    n = max(d1.shape[0], d2.shape[0])
    if d1.shape[0] < n:
        pad = n - d1.shape[0]
        if np.ndim(d1) == 1:
            d1 = np.concatenate([d1, np.zeros(pad, dtype=d1.dtype)])
        else:
            d1 = np.concatenate([d1, np.zeros((pad, d1.shape[1]), dtype=d1.dtype)], axis=0)
    if d2.shape[0] < n:
        pad = n - d2.shape[0]
        if np.ndim(d2) == 1:
            d2 = np.concatenate([d2, np.zeros(pad, dtype=d2.dtype)])
        else:
            d2 = np.concatenate([d2, np.zeros((pad, d2.shape[1]), dtype=d2.dtype)], axis=0)
    return d1, d2, sr1


def time_range_to_samples(s_sec, e_sec, sr, length):
    """초 단위 구간을 클램프된 샘플 인덱스 (i0, i1)로 변환한다.

    원본 패널 동작과 동일하게 반올림 후 [0, length] 범위로 자른다.
    호출자는 i1 > i0 여부를 직접 확인해 빈 구간을 걸러낸다.
    """
    i0 = int(round(s_sec * sr))
    i1 = int(round(e_sec * sr))
    i0 = max(0, min(i0, length))
    i1 = max(0, min(i1, length))
    return i0, i1


def mute_range(data, i0, i1):
    """[i0, i1) 구간을 0으로 만든 복사본을 반환한다. 전체 길이는 유지된다."""
    new_data = data.copy()
    if np.ndim(data) == 1:
        new_data[i0:i1] = 0
    else:
        new_data[i0:i1, :] = 0
    return new_data


def slice_range(data, i0, i1):
    """[i0, i1) 구간 슬라이스를 반환한다. 뷰이므로 저장 시 호출측에서 복사한다."""
    return data[i0:i1] if np.ndim(data) == 1 else data[i0:i1, :]


def delete_range(data, i0, i1):
    """[i0, i1) 구간을 잘라내고 양쪽을 이어 붙인 새 배열을 반환한다."""
    if np.ndim(data) == 1:
        return np.concatenate([data[:i0], data[i1:]])
    return np.concatenate([data[:i0], data[i1:]], axis=0)


def insert_at(data, pos, segment):
    """pos 샘플 위치에 segment를 삽입한 새 배열을 반환한다."""
    if np.ndim(data) == 1:
        return np.concatenate([data[:pos], segment, data[pos:]])
    return np.concatenate([data[:pos], segment, data[pos:]], axis=0)


def normalize_peak(data):
    """전체 트랙 볼륨을 최대치 1.0에 맞춘다. (스케일된 데이터, 피크) 반환.

    피크가 0 이하이거나 이미 1.0 이상이면 원본 그대로 돌려준다(노오퍼).
    """
    peak = np.max(np.abs(data))
    if peak <= 0 or peak >= 1.0:
        return data, peak
    return data * (1.0 / peak), peak


def apply_fade_in_out(data, sr, fade_sec=1.0):
    """전체 트랙에 페이드 인(처음 fade_sec초)/아웃(마지막 fade_sec초)을 적용한다.

    (사유, 결과) 튜플을 반환한다.
    - ("ok", 페이드된 복사본)
    - ("no_samples", None): 반올림 후 페이드 샘플이 0개
    - ("too_short", None): 페이드 길이가 전체의 절반 이상
    """
    n_fade = int(round(fade_sec * sr))
    if n_fade <= 0:
        return "no_samples", None
    if n_fade * 2 >= len(data):
        return "too_short", None
    faded = data.copy()
    # 페이드 인: 처음 n_fade 샘플을 0→1로 선형 증가, 아웃은 역순 램프
    ramp = np.linspace(0.0, 1.0, n_fade)
    if np.ndim(data) == 1:
        faded[:n_fade] = faded[:n_fade] * ramp
        faded[-n_fade:] = faded[-n_fade:] * ramp[::-1]
    else:
        faded[:n_fade, :] = faded[:n_fade, :] * ramp[:, None]
        faded[-n_fade:, :] = faded[-n_fade:, :] * ramp[::-1][:, None]
    return "ok", faded


def write_audio(path, data, sr):
    """확장자에 맞춰 저장한다. 음질 보존: WAV는 32비트 float, FLAC은 24비트 PCM."""
    ext = os.path.splitext(path)[1].lower()
    if ext == ".wav":
        sf.write(path, data, sr, subtype='FLOAT')
    elif ext == ".flac":
        sf.write(path, data, sr, subtype='PCM_24')
    else:
        sf.write(path, data, sr)
