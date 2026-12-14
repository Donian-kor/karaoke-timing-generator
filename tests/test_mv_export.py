# -*- coding: utf-8 -*-
"""MV 내보내기 기획서 v2 단위 테스트 (docs/karaoke_video_export_spec.md §6.9).

실행: .venv\\Scripts\\python.exe -m unittest tests.test_mv_export -v
헤드리스 렌더링 테스트는 QT_QPA_PLATFORM=offscreen을 사용한다.
"""

import json
import os
import shutil
import subprocess
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import soundfile as sf
from PySide6.QtWidgets import QApplication

# QFontMetrics/QPainterPath 텍스트 렌더는 QGuiApplication 초기화가 선행되어야 한다(미초기화 시 네이티브 크래시).
_app = QApplication.instance() or QApplication([])

from PySide6.QtGui import QColor, QImage

from core.audio_features import (
    BASS_HI_HZ,
    BASS_LO_HZ,
    ONSET_MIN_GAP_SEC,
    FeatureTrack,
    compute_features,
    spectral_band_rms,
)
from core.lrc_scene import (
    LONG_LINE_WARN_SEC,
    Line,
    Scene,
    Word,
    _build_lines,
    _clamp_ts,
    check_lrc_warnings,
    flatten_lines,
    locate_line,
    parse_lrc_to_scenes,
)
from core.mv_compositor import (
    CINEMATIC_RATIO,
    DRIFT_PERIOD_SEC,
    DRIFT_RATIO,
    FLASH_ALPHA,
    LETTERBOX_MAX_BAR_RATIO,
    PAN_SHIFT_RATIO,
    ZOOM_MAX,
    CameraMachine,
    CompositorOpts,
    MvRenderer,
    extract_palette,
    split_two_lines,
)
from core.video_export import (
    ExportOptions,
    _find_ffmpeg,
    build_ffmpeg_cmd,
    export_video,
)
from ui.mv_preview_widget import (
    PREVIEW_MAX_SHORT_SIDE,
    MvPreviewWidget,
    PreviewCanvas,
)

SECTIONED_LRC = "\n".join([
    "[Verse 1]",
    "[00:05.00]<00:05.00>안녕<00:06.20>하세요",
    "[00:08.50]<00:08.50>반갑습니다",
    "[Chorus]",
    "[00:15.00]<00:15.00>노래를<00:16.40>불러요",
    "[Verse 2]",
    "[00:22.00]<00:22.00>다시<00:23.10>한번",
])


class ParseLrcToScenesTest(unittest.TestCase):
    """기획서 §6.9 항목 1~4: 장면 분할·보정·폴백."""

    def test_section_tags_split_scenes(self):
        """항목 1: 섹션 태그 3개 → Scene 3개, 경계 정확, 단어 수 = <..> 태그 수."""
        scenes, warnings = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        self.assertEqual(len(scenes), 3)
        names = [s.name for s in scenes]
        self.assertEqual(names, ["Verse 1", "Chorus", "Verse 2"])
        # 장면 경계: 각 장면의 첫 줄 시작 == 다음 장면 시작과 정합
        self.assertAlmostEqual(scenes[0].start_s, 5.0)
        self.assertAlmostEqual(scenes[1].start_s, 15.0)
        self.assertAlmostEqual(scenes[2].start_s, 22.0)
        # 단어 태그 총 7개(안녕/하세요/반갑습니다/노래를/불러요/다시/한번) → Word 7개
        all_words = [w for s in scenes for ln in s.lines for w in ln.words]
        self.assertEqual(len(all_words), 7)
        self.assertEqual(warnings, [])

    def test_last_line_end_clamped_by_duration(self):
        """항목 2: 마지막 줄 끝 ≤ 오디오 길이 (v1 회귀 계승)."""
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=24.0)
        last = flatten_lines(scenes)[-1]
        self.assertLessEqual(last.end_s, 24.0)
        # 단어 종료(23.1) + 꼬리(2.0) = 25.1 > 24 → 24로 클램프
        self.assertAlmostEqual(last.end_s, 24.0)

    def test_duration_shorter_than_lyrics_no_crash(self):
        """오디오보다 가사가 길면 시작+0.5s 역전 보정으로 수렴(크래시 없음)."""
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=17.0)
        last = flatten_lines(scenes)[-1]
        # min(단어끝 23.1+꼬리 2.0, 17.0)=17.0 < 시작 22.0 → 역전 보정 22.5
        self.assertAlmostEqual(last.end_s, 22.5)

    def test_reversed_and_negative_timestamps_fixed(self):
        """항목 3: 끝<시작 → 시작+0.5s, 음수 타임스탬프 → 0 클램프."""
        self.assertEqual(_clamp_ts(-5.0), 0.0)
        # 역전된 next_start(끝 8.0 < 시작 10.0)를 가진 엔트리를 직접 주입.
        # 마지막 줄이 아니어야 역전 보정 분기가 타므로 다음 줄을 하나 더 둔다.
        entries = [
            (10.0, 8.0, [(9.0, 12.0, "역전단어")], "역전단어"),
            (12.0, 14.0, [], "다음줄"),
        ]
        lines = _build_lines(entries, audio_duration_s=0.0, section=None)
        self.assertAlmostEqual(lines[0].end_s, 10.5)  # 시작+0.5s 보정

    def test_no_tags_single_scene_or_gap_split(self):
        """항목 4: 태그 없는 LRC → 크래시 없이 단일 Scene 또는 골짜기 분할."""
        plain = "[00:03.00]첫번째 줄\n[00:07.00]두번째 줄\n[00:12.00]세번째 줄"
        scenes, _ = parse_lrc_to_scenes(plain, audio_duration_s=20.0)
        self.assertEqual(len(scenes), 1)
        self.assertIsNone(scenes[0].name)
        # 무음 골짜기 폴백: 3초 이상 무음 중간에서 분할
        gaps = [(7.5, 11.5)]  # 4초 무음 → mid=9.5 → 두번째 줄(7초) 이후 분할
        scenes2, _ = parse_lrc_to_scenes(plain, audio_duration_s=20.0,
                                         silence_gaps=gaps)
        self.assertGreaterEqual(len(scenes2), 1)
        starts = [s.start_s for s in scenes2]
        self.assertEqual(starts, sorted(starts))

    def test_empty_lrc_blocks_with_warning(self):
        """LRC 비어있음 → 경고 목록에 차단 사유 (FR-1)."""
        scenes, warnings = parse_lrc_to_scenes("", audio_duration_s=60.0)
        self.assertEqual(scenes, [])
        self.assertTrue(any("비어" in w for w in warnings))


class CheckLrcWarningsTest(unittest.TestCase):
    """항목 2 보조: 가장 긴 줄 >10초 경고."""

    def test_long_line_triggers_warning(self):
        scenes = [Scene(name=None, start_s=0.0, end_s=60.0, lines=[Line(
            words=[Word("긴줄", 0.0, 12.5)], start_s=0.0, end_s=12.5,
            full_text="아주 긴 가사 한 줄입니다")])]
        warnings = check_lrc_warnings(scenes, 60.0)
        self.assertEqual(len(warnings), 1)
        self.assertIn("싱크 아티팩트", warnings[0])

    def test_short_lines_no_warning(self):
        scenes = [Scene(name=None, start_s=0.0, end_s=60.0, lines=[Line(
            words=[], start_s=0.0, end_s=3.0, full_text="짧은 줄")])]
        self.assertEqual(check_lrc_warnings(scenes, 60.0), [])


class LocateLineTest(unittest.TestCase):
    def test_bisect_lookup(self):
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        self.assertIsNone(locate_line(scenes, 1.0))          # 첫 줄 이전
        line = locate_line(scenes, 6.0)
        # 단어 태그 사이 공백 보존(2026-12-14 붙어쓰기 수정 이후 기준)
        self.assertEqual(line.full_text, "안녕 하세요")      # 5.0~8.5 구간
        self.assertEqual(locate_line(scenes, 99.0).full_text, "다시 한번")  # 마지막 유지


class ComputeFeaturesTest(unittest.TestCase):
    """기획서 §6.9 항목 5: 온셋 감지·밴드 에너지 순서·무음 크래시 없음."""

    SR = 24000

    def _write_wav(self, tmpdir, mono: np.ndarray) -> str:
        path = os.path.join(tmpdir, "feat_test.wav")
        sf.write(path, mono.astype(np.float32), self.SR)
        return path

    def test_onsets_detected_at_burst_starts(self):
        """1초 간격 저역 버스트 6개 → 온셋 6개, 각 버스트 시작 ±0.15초 이내."""
        duration_s = 8.0
        t = np.arange(int(self.SR * duration_s)) / self.SR
        sig = np.full_like(t, 1e-4)  # 무음 바닥(미세 디더)
        burst_starts = [0.5 + i * 1.0 for i in range(6)]
        for bs in burst_starts:
            m = (t >= bs) & (t < bs + 0.3)
            sig[m] = 0.8 * np.sin(2 * np.pi * 100 * t[m])
        with tempfile.TemporaryDirectory() as tmp:
            feats = compute_features(self._write_wav(tmp, sig), fps=30)
        self.assertGreaterEqual(len(feats.onsets), 6)
        for bs in burst_starts:
            self.assertTrue(
                any(abs(o - bs) <= 0.15 for o in feats.onsets),
                f"온셋 누락: 버스트 시작 {bs}초 근처에 감지 실패 ({feats.onsets})",
            )
        # 디글리칭: 연속 온셋 최소 간격 준수(NFR-9)
        gaps = np.diff(feats.onsets)
        if len(gaps):
            self.assertGreaterEqual(float(np.min(gaps)), ONSET_MIN_GAP_SEC - 0.05)

    def test_band_energy_order_low_over_high(self):
        """순수 80Hz 사인파: 저역 밴드 RMS > 고역 밴드 RMS."""
        frame = (0.8 * np.sin(2 * np.pi * 80 * np.arange(self.SR // 30) / self.SR)).astype(np.float32)
        low = spectral_band_rms(frame, self.SR, BASS_LO_HZ, BASS_HI_HZ)
        high = spectral_band_rms(frame, self.SR, 4000, 8000)
        self.assertGreater(low, high)
        self.assertGreater(low, 0.0)

    def test_compute_features_arrays_aligned(self):
        """bass/total 배열 길이 일치 + 프레임 그리드 크기 확인."""
        duration_s = 3.0
        t = np.arange(int(self.SR * duration_s)) / self.SR
        sig = 0.5 * np.sin(2 * np.pi * 120 * t)
        with tempfile.TemporaryDirectory() as tmp:
            feats = compute_features(self._write_wav(tmp, sig), fps=30)
        expected_frames = int(self.SR * duration_s) // max(1, round(self.SR / 30))
        self.assertEqual(len(feats.bass_energy), expected_frames)
        self.assertEqual(len(feats.total_energy), expected_frames)
        self.assertTrue(np.all(feats.bass_energy >= 0))
        self.assertTrue(np.any(feats.bass_energy > 0))

    def test_silent_input_no_crash(self):
        """전무음 입력 → 크래시 없음, 온셋 빈 목록, 에너지 모두 0."""
        sig = np.zeros(int(self.SR * 4.0), dtype=np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            feats = compute_features(self._write_wav(tmp, sig), fps=30)
        self.assertEqual(feats.onsets, [])
        self.assertTrue(np.all(feats.bass_energy == 0))
        self.assertTrue(np.all(feats.total_energy == 0))

    def test_onsets_detected_over_sustained_pad(self):
        """지속 패드 위 주기적 킥 — E2E 기능테스트 2026-12-14 회귀.

        전역 최대값 비율 임계만 쓰면 패드 RMS가 엔벨로프를 상시 초과해
        크로싱 엣지가 소멸한다(구버전: 킥 24개 중 1개만 감지). 지역 적응형
        임계(이동 중앙값 × ONSET_LOCAL_RATIO)가 모든 킥을 잡아야 한다.
        """
        duration_s = 8.0
        t = np.arange(int(self.SR * duration_s)) / self.SR
        # 지속 패드: 프레임별 RMS ≈ 0.137로 안정적 → 구버전 전역임계(0.54×0.05≈0.027)에 상시 초과
        sig = 0.16 * np.sin(2 * np.pi * 196 * t) + 0.11 * np.sin(2 * np.pi * 294 * t)
        kick_starts = [0.5 + i * 0.5 for i in range(14)]   # 0.5s 주기 ≥ 디글리칭 0.4s
        for ks in kick_starts:
            m = (t >= ks) & (t < ks + 0.12)
            sig[m] += 0.85 * np.sin(2 * np.pi * 52 * t[m]) * np.exp(-(t[m] - ks) * 30)
        with tempfile.TemporaryDirectory() as tmp:
            feats = compute_features(self._write_wav(tmp, sig), fps=30)
        self.assertGreaterEqual(len(feats.onsets), 10)
        missed = [ks for ks in kick_starts
                  if not any(abs(o - ks) <= 0.15 for o in feats.onsets)]
        self.assertEqual(missed, [], f"패드 위 온셋 누락: {missed}, 감지={feats.onsets}")


def _img_to_rgb_array(img):
    """QImage(RGB32)를 (h, w, 4) uint8 배열로 변환한다(bytesPerLine==w*4)."""
    g = img.convertToFormat(QImage.Format_RGB32)
    buf = bytes(g.constBits())
    return np.frombuffer(buf, dtype=np.uint8).reshape(g.height(), g.width() * 4)


class RenderFrameSmokeTest(unittest.TestCase):
    """기획서 §6.9 항목 6: 오프스크린 렌더 크래시 없음 + 자막 영역 픽셀 시간 변화."""

    LRC = "[00:05.00]<00:05.00>안녕<00:06.20>하세요\n[00:09.00]<00:09.00>반갑습니다"

    def _renderer(self, **overrides):
        scenes, _ = parse_lrc_to_scenes(self.LRC, audio_duration_s=12.0)
        opts = CompositorOpts(width=426, height=240, fps=30,
                              grain=False, vignette=False, palette_gradient=False)
        for k, v in overrides.items():
            setattr(opts, k, v)
        return MvRenderer(scenes, features=None, cover_img=None, opts=opts)

    def test_render_no_exception_and_size(self):
        r = self._renderer()
        img = r.render_frame(6.0)
        self.assertEqual((img.width(), img.height()), (426, 240))
        self.assertFalse(img.isNull())

    def test_subtitle_pixels_change_with_fill(self):
        """단어 채움 진행에 따라 자막 밴드 픽셀이 변한다."""
        r = self._renderer()
        band_top = int(240 * 0.78) - 20   # sub_y 78% 기준 밴드
        band_bot = min(240, int(240 * 0.78) + 20)

        def band_diff(t1, t2):
            a = _img_to_rgb_array(r.render_frame(t1))[band_top:band_bot]
            b = _img_to_rgb_array(r.render_frame(t2))[band_top:band_bot]
            return int(np.count_nonzero(a != b))

        # 첫 단어 진행 중(5.3초, 안녕 25% 채움) vs 전체 채움(7.0초)
        self.assertGreater(band_diff(5.3, 7.0), 30)
        # 자막 이전(4.0초, 줄 없음) vs 진행 중(5.3초)
        self.assertGreater(band_diff(4.0, 5.3), 30)

    def test_letterbox_bars_pure_black_and_geometry(self):
        """레터박스 ON: 상·하단 시네마틱 바가 순검정 + 높이 공식 일치(E2E 회귀).

        구버전에는 바 렌더링 코드가 자체가 없었음(opts 저장만 되고 미사용).
        """
        cover = QImage(320, 320, QImage.Format_RGB888)
        cover.fill(QColor(210, 70, 70))   # 밝은 단색 커버 → OFF면 상단이 밝아야 함
        scenes, _ = parse_lrc_to_scenes(self.LRC, audio_duration_s=12.0)
        feats = FeatureTrack(fps=30, bass_energy=np.zeros(360),
                             total_energy=np.zeros(360), onsets=[])
        w, h = 640, 360
        expected_bar = min((h - int(round(w / CINEMATIC_RATIO))) // 2,
                           int(h * LETTERBOX_MAX_BAR_RATIO))
        self.assertGreater(expected_bar, 0)

        def render(letterbox):
            opts = CompositorOpts(width=w, height=h, subs_on=False, grain=False,
                                  vignette=False, palette_gradient=False,
                                  letterbox=letterbox)
            return MvRenderer(scenes, features=feats, cover_img=cover, opts=opts)

        def rgb(img):
            a = _img_to_rgb_array(img).reshape(h, w, 4)[:, :, :3].astype(np.int32)
            return a

        arr_on = rgb(render(True).render_frame(2.0))
        arr_off = rgb(render(False).render_frame(2.0))
        self.assertLess(arr_on[:expected_bar].mean(), 5.0)     # 상단 바 순검정
        self.assertLess(arr_on[h - expected_bar:].mean(), 5.0)  # 하단 바 순검정
        self.assertGreater(arr_off[:expected_bar].mean(), 80.0)  # OFF면 커버 노출
        # 바 경계 직하행은 커버가 보여야 함 → 바 높이 공식 검증
        self.assertGreater(arr_on[expected_bar + 4].mean(), 20.0)

    def test_render_with_cover_and_effects(self):
        """커버+그레인+비네트 조합 렌더도 크래시 없음."""
        cover = QImage(320, 180, QImage.Format_RGB888)
        cover.fill(QColor(90, 60, 140))
        scenes, _ = parse_lrc_to_scenes(self.LRC, audio_duration_s=12.0)
        feats = FeatureTrack(fps=30, bass_energy=np.zeros(360),
                             total_energy=np.zeros(360), onsets=[5.0, 9.0])
        r = MvRenderer(scenes, features=feats, cover_img=cover,
                       opts=CompositorOpts(width=426, height=240))
        for t in (0.0, 5.0, 9.04, 11.9):
            img = r.render_frame(t)
            self.assertEqual((img.width(), img.height()), (426, 240))


class CameraMachineTest(unittest.TestCase):
    """기획서 §6.9 항목 7: 줌 클램프 1.0~1.12(NFR-9), 스냅 간격 ≥400ms."""

    def _setup(self):
        scenes = [
            Scene(name="Verse 1", start_s=0.0, end_s=10.0, lines=[]),
            Scene(name="Chorus", start_s=10.0, end_s=20.0, lines=[]),
            Scene(name=None, start_s=20.0, end_s=30.0, lines=[]),
        ]
        # 0.5초 간격 온셋(디글리칭 계약 준수) + 피처
        onsets = [round(i * 0.5, 3) for i in range(0, 60)]
        feats = FeatureTrack(fps=30, bass_energy=np.zeros(900),
                             total_energy=np.zeros(900), onsets=onsets)
        return scenes, feats, CameraMachine(scenes, feats)

    def test_zoom_clamped_1_to_1p12(self):
        scenes, feats, cam = self._setup()
        t = 0.0
        while t < 30.0:
            z = cam.zoom_at(t)
            self.assertGreaterEqual(z, 1.0)
            self.assertLessEqual(z, ZOOM_MAX)
            t += 1.0 / 30.0

    def test_onset_gap_at_least_400ms(self):
        _, feats, _ = self._setup()
        gaps = np.diff(feats.onsets)
        self.assertTrue(np.all(gaps >= ONSET_MIN_GAP_SEC - 1e-6))

    def test_snap_bump_decays_within_300ms(self):
        scenes, feats, cam = self._setup()
        o = 10.5  # 코러스 경계 직후 온셋 (온셋은 0.5초 주기라 비교점은 간격 밖으로 고름)
        z_near = cam.zoom_at(o + 0.05)   # 스냅 살아있는 구간(감쇠 ~83% 남음)
        z_late = cam.zoom_at(o + 0.35)   # 감쇠 완료(다음 온셋 11.0 전)
        z_base = cam.zoom_at(9.9)        # 스냅 이전 베이스 푸시인
        self.assertGreater(z_near, z_late)             # 스냅이 줌을 끌어올림
        self.assertLessEqual(z_near, ZOOM_MAX)
        self.assertGreaterEqual(z_late, 1.0)
        self.assertGreater(z_near, z_base - 0.02)      # 베이스 수준 이상 유지

    def test_whip_pan_ease_out_and_flash(self):
        scenes, feats, cam = self._setup()
        b = 10.0  # 장면 경계
        pan_start = abs(cam.pan_offset_x(b + 0.01))
        pan_mid = abs(cam.pan_offset_x(b + 0.12))
        pan_end = abs(cam.pan_offset_x(b + 0.24))
        self.assertGreater(pan_start, pan_mid)
        self.assertGreater(pan_mid, pan_end)          # ease-out 단조 감쇠
        self.assertLessEqual(pan_start, PAN_SHIFT_RATIO + 1e-6)
        self.assertEqual(cam.pan_offset_x(5.0), 0.0)   # 경계 아니면 무팬
        # 화이트 플래시: 경계 직후 2프레임만 알파 ≤ FLASH_ALPHA
        self.assertAlmostEqual(cam.flash_alpha(b + 0.01), FLASH_ALPHA)
        self.assertAlmostEqual(cam.flash_alpha(b + 0.05), FLASH_ALPHA)
        self.assertEqual(cam.flash_alpha(b + 0.2), 0.0)

    def test_drift_pan_bounded_and_varies(self):
        """켄번즈 드리프트 팬 — E2E 기능테스트 2026-12-14 회귀.

        구버전에는 상시 모션이 없어 배경 차이가 0.08에 불과했음.
        사인 드리프트가 진폭 제한 내 전 범위를 순회해야 한다.
        """
        scenes, feats, cam = self._setup()
        ts = np.arange(0.0, 30.0, 0.05)
        vals = [cam.drift_offset_x(t) for t in ts]
        self.assertLessEqual(max(abs(v) for v in vals), DRIFT_RATIO + 1e-9)
        self.assertGreater(max(vals) - min(vals), 1.8 * DRIFT_RATIO)   # 30s ≥ 3주기 순회
        self.assertAlmostEqual(cam.drift_offset_x(2.0),
                               cam.drift_offset_x(2.0 + DRIFT_PERIOD_SEC), places=9)


class PaletteDeterminismTest(unittest.TestCase):
    """기획서 §6.9 항목 9: 동일 이미지 → 동일 지배색."""

    def _make_image(self):
        arr = np.zeros((180, 320, 3), dtype=np.uint8)
        arr[..., 0] = np.linspace(200, 20, 180).astype(np.uint8)[:, None]
        arr[..., 2] = np.linspace(10, 220, 320).astype(np.uint8)[None, :]
        return QImage(arr.tobytes(), 320, 180, QImage.Format_RGB888).copy()

    def test_same_image_same_palette(self):
        p1 = extract_palette(self._make_image(), n_colors=2)
        p2 = extract_palette(self._make_image(), n_colors=2)
        self.assertEqual(len(p1), 2)
        for c1, c2 in zip(p1, p2):
            self.assertEqual(c1.rgb(), c2.rgb())

    def test_null_image_empty_palette(self):
        self.assertEqual(extract_palette(None), [])
        self.assertEqual(extract_palette(QImage()), [])


class FfmpegCmdBuildTest(unittest.TestCase):
    """기획서 §6.9 항목 8: 인자 조립 검증(ffmpeg 실행 없이)."""

    def _opts(self, **overrides):
        scenes, _ = parse_lrc_to_scenes("[00:05.00]가사", audio_duration_s=30.0)
        base = dict(
            audio_path=r"C:\곡경로\노래.mp3", out_path=r"C:\출력\mv.mp4",
            scenes=scenes, features=None, title='따옴표"개행\n테스트',
            width=1280, height=720, fps=30, duration_s=42.5,
        )
        base.update(overrides)
        return ExportOptions(**base)

    def test_rawvideo_pipe_params(self):
        cmd = build_ffmpeg_cmd(self._opts(), 42.5)
        joined = " ".join(cmd)
        self.assertIn("-f rawvideo", joined)
        self.assertIn("-pix_fmt rgb24", joined)
        self.assertIn("-s 1280x720", joined)
        self.assertIn("-r 30", joined)
        self.assertIn("-i pipe:0", joined)          # 프레임 파이프 입력
        self.assertIn("-i C:\\곡경로\\노래.mp3", joined)  # 오디오 입력(한글 경로)
        self.assertIn("-c:v libx264", joined)
        self.assertIn("-crf 18", joined)
        self.assertIn("-pix_fmt yuv420p", joined)   # 호환 출력 포맷
        self.assertIn("-c:a aac", joined)
        self.assertIn("-b:a 192k", joined)
        self.assertIn("-movflags +faststart", joined)

    def test_duration_t_flag_explicit(self):
        """-t는 프레임 수와 동일 명시 길이(기획서 §6.4)."""
        cmd = build_ffmpeg_cmd(self._opts(), 42.5)
        idx = cmd.index("-t")
        self.assertEqual(cmd[idx + 1], "42.500")

    def test_title_sanitized(self):
        cmd = build_ffmpeg_cmd(self._opts(), 42.5)
        meta = cmd[cmd.index("-metadata") + 1]
        title_value = meta.split("=", 1)[1]
        self.assertNotIn('"', title_value)
        self.assertNotIn("\n", title_value)
        self.assertIn("따옴표 개행 테스트", title_value)

    def test_sanitize_title_edge_cases(self):
        from core.video_export import sanitize_title
        self.assertEqual(sanitize_title(""), "MV")            # 빈 값 폴백
        self.assertEqual(sanitize_title("   "), "MV")
        long_title = sanitize_title("가" * 200, max_len=80)
        self.assertLessEqual(len(long_title), 80)


class PreviewCanvasPaintTest(unittest.TestCase):
    """미리보기 캔버스 스케일링·드래그 좌표 회귀 (2026-12-14 사용자 신고).

    구버전은 drawImage(x, y, img)로 원본 크기로 그려, 창을 키우면 영상이
    왼쪽 위에 작게 남고 드래그 판정 사각형과 어긋나 드래그가 동작하지 않았다.
    """

    def _quadrant_frame(self):
        img = QImage(200, 100, QImage.Format_RGB888)
        for y in range(100):
            for x in range(200):
                img.setPixelColor(x, y, QColor(
                    255 if x >= 100 else 0, 255 if y >= 50 else 0, 0))
        return img

    def test_frame_scaled_to_fit_widget(self):
        from PySide6.QtCore import Qt
        canvas = PreviewCanvas()
        canvas.set_frame(self._quadrant_frame())
        canvas.resize(800, 800)
        canvas.show()
        _app.processEvents()
        pix = canvas.grab().toImage().convertToFormat(QImage.Format_RGB888)
        # 200x100 → 800x400, 세로 중앙 패딩 y=200~600
        bottom_right = pix.pixelColor(700, 550)
        self.assertEqual((bottom_right.red(), bottom_right.green()), (255, 255))
        top_left = pix.pixelColor(100, 250)
        self.assertEqual((top_left.red(), top_left.green()), (0, 0))
        padding = pix.pixelColor(700, 100)   # 콘텐츠 위 패딩 영역은 배경색
        self.assertEqual((padding.red(), padding.green(), padding.blue()), (0x0F, 0x17, 0x2A))

    def test_mouse_ratio_matches_painted_rect(self):
        from PySide6.QtCore import Qt, QPointF
        from PySide6.QtGui import QMouseEvent
        canvas = PreviewCanvas()
        canvas.set_frame(self._quadrant_frame())
        canvas.resize(800, 800)
        seen = {}
        canvas.on_press = lambda rx, ry: seen.update(rx=rx, ry=ry)
        ev = QMouseEvent(QMouseEvent.Type.MouseButtonPress, QPointF(600, 500),
                         Qt.LeftButton, Qt.LeftButton, Qt.NoModifier)
        canvas.mousePressEvent(ev)
        # 콘텐츠 사각형 (0,200,800,400) 기준 (600,500) → (0.75, 0.75)
        self.assertAlmostEqual(seen["rx"], 0.75, places=6)
        self.assertAlmostEqual(seen["ry"], 0.75, places=6)


class MvPreviewWidgetDynamicTest(unittest.TestCase):
    """미리보기 동적 해상도 + 드래그 (2026-12-14 사용자 신고 후속).

    고정 480 프레임 확대 시 해상도가 깨져 보였고, 캔버스 크기에 맞는
    렌더 해상도로 추종해야 한다.
    """

    def _make_widget(self):
        from PySide6.QtTest import QTest
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        w = MvPreviewWidget()
        w.resize(1400, 900)
        w.show()
        _app.processEvents()
        w.set_render_context(scenes, duration_s=30.0)
        QTest.qWait(350)   # 리사이즈 디바운스(200ms) 경과 후 재렌더
        _app.processEvents()
        return w

    def test_frame_tracks_canvas_size(self):
        w = self._make_widget()
        frame = w.canvas._frame
        self.assertIsNotNone(frame)
        # 1400x900 캔버스(16:9 콘텐츠 짧은 변 ≒ 780) → 상한 720 적용 (1280x720)
        self.assertGreaterEqual(frame.width(), 1000)
        self.assertGreaterEqual(frame.height(), 600)
        self.assertLessEqual(min(frame.width(), frame.height()), PREVIEW_MAX_SHORT_SIDE)

    def test_render_context_syncs_resolution_immediately(self):
        """컨텍스트 주입 직후 디바운스 없이 표시 크기에 맞는 프레임이 나와야 한다."""
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        w = MvPreviewWidget()
        w.resize(1600, 900)
        w.show()
        _app.processEvents()
        w.set_render_context(scenes, duration_s=30.0)   # qWait 없이 즉시 측정
        frame = w.canvas._frame
        self.assertIsNotNone(frame)
        desired = w._desired_short_side(w.canvas.width(), w.canvas.height())
        short_frame = min(frame.width(), frame.height())
        self.assertLessEqual(abs(short_frame - desired), 2)   # 짝수 치수 보정분

    def test_drag_moves_subtitle(self):
        from PySide6.QtCore import Qt, QPoint
        from PySide6.QtTest import QTest
        w = self._make_widget()
        rect = w.canvas._content_rect()
        _, sub_y = w.get_sub_position()
        sx = rect.x() + int(rect.width() * 0.5)
        sy = rect.y() + int(rect.height() * sub_y / 100.0)
        ty = rect.y() + int(rect.height() * 0.50)
        QTest.mousePress(w.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(sx, sy))
        QTest.mouseMove(w.canvas, QPoint(sx, ty))
        QTest.mouseRelease(w.canvas, Qt.LeftButton, Qt.NoModifier, QPoint(sx, ty))
        _sx, new_y = w.get_sub_position()
        self.assertAlmostEqual(new_y, 50.0, delta=1.0)


class LrcSpacingTest(unittest.TestCase):
    """붙어쓴 Enhanced LRC의 띄어쓰기 보존 (2026-12-14 사용자 신고).

    전사 생성 LRC는 단어 태그 사이 공백 없이 붙어 있어 태그를 그냥 제거하면
    "안녕하세요테스트곡입니다"처럼 한 줄로 뭉쳐 표시됐다.
    """

    def test_build_enhanced_lrc_separates_words(self):
        from core.lrc_parser import build_enhanced_lrc
        segs = [{"start": 0.5, "text": "안녕하세요 테스트 곡입니다",
                 "words": [{"word": "안녕하세요", "start": 0.5},
                           {"word": "테스트", "start": 2.0},
                           {"word": "곡입니다", "start": 3.5}]}]
        lrc = build_enhanced_lrc(segs)
        self.assertIn(">안녕하세요 <00:02.00>테스트 <00:03.50>곡입니다", lrc)

    def test_parse_full_text_has_spaces(self):
        from core.lrc_parser import parse_lrc_words
        glued = "[00:00.50]<00:00.50>안녕<00:01.20>하세요<00:02.00>테스트"
        entries = parse_lrc_words(glued)
        self.assertEqual(entries[0][3], "안녕 하세요 테스트")

    def test_strip_word_tags_keeps_existing_space(self):
        from core.lrc_parser import strip_word_tags
        self.assertEqual(strip_word_tags("<00:00.50>가 <00:01.00>나"), "가 나")
        self.assertEqual(strip_word_tags("<00:00.50>가<00:01.00>나"), "가 나")


class CameraContinuityTest(unittest.TestCase):
    """온셋 줌/경계 팬의 시간 연속성 (스크럽 시 커버 흔들림 신고).

    구버전은 온셋 순간에 줌이 한 스텝에 최대 8% 점프해 커버가 튄다.
    """

    def _cam(self, onsets):
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        feats = FeatureTrack(fps=30, bass_energy=np.zeros(900),
                             total_energy=np.zeros(900), onsets=list(onsets))
        return CameraMachine(scenes, feats)

    def test_zoom_step_smooth_dense_onsets(self):
        cam = self._cam([i * 0.25 for i in range(120)])   # 4Hz 밀도 온셋
        # 장면 경계는 의도된 줌 리셋이 있으므로 한 장면 내부(5~14.8초)만 측정한다.
        ts = np.arange(5.0, 14.8, 0.012)
        zs = [cam.zoom_at(float(t)) for t in ts]
        steps = np.abs(np.diff(zs))
        self.assertLess(steps.max(), 0.03)      # 구버전: 0.08 점프

    def test_pan_continuous_at_scene_boundary(self):
        cam = self._cam([])
        b = 15.0   # SECTIONED_LRC의 [Chorus] 경계
        before = cam.pan_offset_x(b - 1e-6)
        after = cam.pan_offset_x(b + 1e-6)
        self.assertLess(abs(after - before), 0.005)


class SubtitleWrapTest(unittest.TestCase):
    """긴 자막 줄의 2줄 랩핑 (한 줄에 붙어 보이는 신고)."""

    def test_split_two_lines_near_space_middle(self):
        out = split_two_lines("가나 다라 마바 사아 자차 카타 타파")
        self.assertEqual(len(out), 2)
        self.assertTrue(all(out))
        self.assertEqual(split_two_lines("한단어"), ["한단어"])

    def test_long_line_renders_without_exception(self):
        lrc = "[00:05.00]<00:05.00>" + " ".join(
            f"단어{i}" for i in range(30))
        scenes, _ = parse_lrc_to_scenes(lrc, audio_duration_s=12.0)
        opts = CompositorOpts(width=854, height=480, fps=30,
                              grain=False, vignette=False)
        r = MvRenderer(scenes, features=None, cover_img=None, opts=opts)
        img = r.render_frame(6.0)
        self.assertFalse(img.isNull())


class IntegrationExportTest(unittest.TestCase):
    """합성 오디오+커버로 실제 ffmpeg 인코딩까지 검증(기획서 §6.9 항목 10)."""

    DURATION_S = 6.0

    def _make_assets(self, tmpdir):
        """킥 패턴 WAV(온셋 감지용)와 커버 PNG를 생성한다."""
        sr = 44100
        n = int(sr * self.DURATION_S)
        t = np.arange(n) / sr
        sig = 0.05 * np.sin(2 * np.pi * 220 * t)          # 깔맞춤 톤
        for kick_t in np.arange(0.5, self.DURATION_S, 0.5):  # 0.5초 주기 킥 → 온셋
            m = (t >= kick_t) & (t < kick_t + 0.08)
            sig[m] += 0.9 * np.sin(2 * np.pi * 55 * t[m]) * np.exp(-(t[m] - kick_t) * 30)
        wav_path = os.path.join(tmpdir, "통합테스트_사운드.wav")
        sf.write(wav_path, sig.astype(np.float32), sr)
        cover = QImage(240, 240, QImage.Format_RGB32)
        cover.fill(QColor("#7c3aed"))
        cover_path = os.path.join(tmpdir, "커버.png")
        self.assertTrue(cover.save(cover_path))
        return wav_path, cover_path

    def _lrc(self):
        return ("[Verse]\n"
                "[00:01.00]<00:01.00>통합<00:02.50>테스트\n"
                "[00:04.00]<00:04.00>완료")

    def test_full_export_ffprobe_verified(self):
        try:
            ffmpeg = _find_ffmpeg()
        except Exception:
            self.skipTest("ffmpeg 없음 — 통합 인코딩 스킵")
        with tempfile.TemporaryDirectory(prefix="mv_it_") as tmpdir:
            wav_path, cover_path = self._make_assets(tmpdir)
            scenes, warnings = parse_lrc_to_scenes(self._lrc(), audio_duration_s=self.DURATION_S)
            self.assertTrue(scenes)
            features = compute_features(wav_path, fps=30)
            out_path = os.path.join(tmpdir, "MV 출력.mp4")   # 한글 경로 안전성 검증
            opts = ExportOptions(
                audio_path=wav_path, out_path=out_path, scenes=scenes,
                features=features, cover_path=cover_path, title='통합"테스트',
                width=640, height=360, fps=30, duration_s=self.DURATION_S,
                grain=True, vignette=True, palette_gradient=True,
            )
            result = export_video(opts)
            self.assertTrue(result.success, result.error)
            self.assertFalse(result.cancelled)
            self.assertTrue(os.path.isfile(out_path))
            self.assertGreater(os.path.getsize(out_path), 10_000)
            self.assertEqual(result.frames_rendered, int(round(self.DURATION_S * 30)))

            ffprobe = os.path.join(os.path.dirname(ffmpeg),
                                   "ffprobe.exe" if os.name == "nt" else "ffprobe")
            if not os.path.isfile(ffprobe):
                ffprobe = shutil.which("ffprobe")
            if not ffprobe:
                return  # 인코딩 성공까지만 검증
            probe = subprocess.run(
                [ffprobe, "-v", "error", "-print_format", "json",
                 "-show_format", "-show_streams", out_path],
                capture_output=True, text=True, check=True)
            info = json.loads(probe.stdout)
            streams = info.get("streams", [])
            v = next((s for s in streams if s.get("codec_type") == "video"), None)
            a = next((s for s in streams if s.get("codec_type") == "audio"), None)
            self.assertIsNotNone(v, "비디오 스트림 없음")
            self.assertIsNotNone(a, "오디오 스트림 없음")
            self.assertEqual(v["codec_name"], "h264")
            self.assertEqual(a["codec_name"], "aac")
            self.assertEqual(int(v["width"]), 640)
            self.assertEqual(int(v["height"]), 360)
            dur = float(info["format"]["duration"])
            self.assertGreaterEqual(dur, self.DURATION_S - 0.5)
            self.assertLessEqual(dur, self.DURATION_S + 0.5)

    def test_cancel_deletes_partial_file(self):
        try:
            _find_ffmpeg()
        except Exception:
            self.skipTest("ffmpeg 없음 — 취소 검증 스킵")
        with tempfile.TemporaryDirectory(prefix="mv_cancel_") as tmpdir:
            wav_path, cover_path = self._make_assets(tmpdir)
            scenes, _ = parse_lrc_to_scenes(self._lrc(), audio_duration_s=self.DURATION_S)
            out_path = os.path.join(tmpdir, "취소출력.mp4")
            opts = ExportOptions(
                audio_path=wav_path, out_path=out_path, scenes=scenes,
                features=None, cover_path=cover_path, title="취소",
                width=320, height=180, fps=30, duration_s=self.DURATION_S,
            )
            counter = {"n": 0}

            def should_cancel():
                counter["n"] += 1
                return counter["n"] > 30   # 30프레임 이후 취소

            result = export_video(opts, should_cancel=should_cancel)
            self.assertFalse(result.success)
            self.assertTrue(result.cancelled)
            self.assertLessEqual(counter["n"], 32)          # 즉시 중단됐어야 함
            self.assertFalse(os.path.exists(out_path), "부분 파일 잔여(NFR-3 위반)")


if __name__ == "__main__":
    unittest.main()