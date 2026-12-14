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
    PAN_ATTACK_SEC,
    PAN_DURATION_SEC,
    PAN_SHIFT_RATIO,
    SNAP_ATTACK_SEC,
    SNAP_BUMP,
    ZOOM_DEFAULT,
    ZOOM_MAX,
    CameraMachine,
    CompositorOpts,
    EffectSettings,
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
from PySide6.QtCore import QObject, Signal
from ui.mv_preview_widget import (
    PREVIEW_MAX_SHORT_SIDE,
    PREVIEW_MIN_SHORT_SIDE,
    SCRUB_CALM_MS,
    SCRUB_RENDER_COALESCE_MS,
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

    def test_cover_base_stays_sharp(self):
        """원본 커버가 저해상도 타일로 뭉개지면 안 된다(2026-12-14 픽셀 깨짐 신고).

        구버전은 커버를 w//8 다운스케일→업스케일한 블러를 메인으로 써서
        고화질 원본(예: 2216x1080)이 통째로 번져 보였다. 선명 베이스는
        줄무늬 경계에서 큰 인접 픽셀 차이를 유지해야 한다.
        """
        from PySide6.QtGui import QPainter
        # 커버 치수를 베이스(캔버스×1.30)와 동일하게 → 스케일 1:1, 업스케일 뭉개짐 제거
        cover = QImage(1248, 702, QImage.Format_RGB32)
        cp = QPainter(cover)
        for i in range(0, 1248, 120):
            cp.fillRect(i, 0, 60, 702, QColor("#ff0000"))
            cp.fillRect(i + 60, 0, 60, 702, QColor("#ffffff"))
        cp.end()
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        opts = CompositorOpts(width=960, height=540, fps=30, subs_on=False,
                              grain=False, vignette=False, palette_gradient=False)
        r = MvRenderer(scenes, features=None, cover_img=cover, opts=opts)
        img = r.render_frame(5.5)   # 장면 초기: 줌≈1.0(1:1 블릿 구간)
        row = [QColor(img.pixel(x, img.height() // 2)).lightness()
               for x in range(img.width())]
        max_step = max(abs(row[i + 1] - row[i]) for i in range(len(row) - 1))
        self.assertGreater(max_step, 40)    # 구버전 블러 업스케일: 10 이하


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

    def test_diag_overlay_shows_render_dims_and_scale(self):
        """우상단 진단: 렌더 치수·배율이 표시돼야 흐림 원인(업스케일 여부)을 즉시 구분 가능."""
        w = self._make_widget()
        diag = w.canvas._diag
        self.assertIsNotNone(diag)
        self.assertIn("렌더", diag)
        self.assertIn("배율", diag)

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


class ResolutionPresetTest(unittest.TestCase):
    """정확 크기 해상도 프리셋 + 직접 입력 (2026-12-14 요청).

    짧은 변 사다리만 있으면 1024x1024처럼 정확한 치수를 고를 수 없었다.
    콤보에는 화면비별 환산된 정확한 WxH가 표시되고, 직접 입력 모드는
    설정 저장/복원을 왕복해야 한다.
    """

    def _section(self):
        from ui.export_section import ExportSection
        s = ExportSection()
        s.resize(1280, 800)
        s.show()
        _app.processEvents()
        return s

    def test_dims_for_aspect_exact_pairs(self):
        from ui.export_section import dims_for_aspect
        self.assertEqual(dims_for_aspect("16:9", 1080), (1920, 1080))
        self.assertEqual(dims_for_aspect("16:9", 720), (1280, 720))
        self.assertEqual(dims_for_aspect("1:1", 1024), (1024, 1024))
        self.assertEqual(dims_for_aspect("9:16", 1080), (1080, 1920))
        self.assertEqual(dims_for_aspect("4:5", 1080), (1080, 1350))

    def test_combo_default_1080_shows_exact_dims(self):
        s = self._section()
        self.assertEqual(s.resolution_combo.currentData(), 1080)
        self.assertEqual(s.resolution_combo.currentText(), "1920x1080")
        labels = [s.resolution_combo.itemText(i)
                  for i in range(s.resolution_combo.count())]
        self.assertIn("직접 입력", labels)

    def test_aspect_switch_preserves_tier_and_relables(self):
        s = self._section()
        idx = s.resolution_combo.findData(1024)
        self.assertGreaterEqual(idx, 0)
        s.resolution_combo.setCurrentIndex(idx)
        s.aspect_combo.setCurrentText("1:1")
        self.assertEqual(s.resolution_combo.currentData(), 1024)   # 런 보존
        self.assertEqual(s.resolution_combo.currentText(), "1024x1024")
        opts = s.build_compositor_opts(50.0, 78.0)
        self.assertEqual((opts.width, opts.height), (1024, 1024))

    def test_custom_mode_exact_and_odd_evenized(self):
        from ui.export_section import CUSTOM_RESOLUTION
        s = self._section()
        s.resolution_combo.setCurrentIndex(s.resolution_combo.findData(CUSTOM_RESOLUTION))
        self.assertTrue(s.custom_w_spin.isVisible())              # CUSTOM 선택 시 표시
        s.custom_w_spin.setValue(1024)
        s.custom_h_spin.setValue(1081)                            # 홀수 → 짝수 내림
        opts = s.build_compositor_opts(50.0, 78.0)
        self.assertEqual((opts.width, opts.height), (1024, 1080))

    def test_settings_roundtrip_custom_mode(self):
        from ui.export_section import CUSTOM_RESOLUTION
        s = self._section()
        s.resolution_combo.setCurrentIndex(s.resolution_combo.findData(CUSTOM_RESOLUTION))
        s.custom_w_spin.setValue(1920)
        s.custom_h_spin.setValue(1080)
        data = s.collect_settings()
        self.assertEqual(data["res_mode"], "custom")
        self.assertIsNone(data["short_side"])
        s2 = self._section()
        s2.load_settings(data)
        self.assertEqual(s2.resolution_combo.currentData(), CUSTOM_RESOLUTION)
        opts = s2.build_compositor_opts(50.0, 78.0)
        self.assertEqual((opts.width, opts.height), (1920, 1080))

    def test_legacy_short_side_settings_still_work(self):
        """구 설정(short_side만 있음)도 프리셋 경로로 복원되어야 한다."""
        s = self._section()
        s.load_settings({"aspect": "16:9", "short_side": 720})
        self.assertEqual(s.resolution_combo.currentData(), 720)
        opts = s.build_compositor_opts(50.0, 78.0)
        self.assertEqual((opts.width, opts.height), (1280, 720))


class AdaptiveGuardHysteresisTest(unittest.TestCase):
    """적응형 해상도 가드 히스테리시스 (2026-12-14 흐림 신고 후속).

    구버전은 예산 초과 단일 프레임에 즉시 ×0.7 강하해 컨텍스트 주입마다
    최소 해상도까지 연쇄 강하·고착시켰다. 연속 3프레임 초과 시에만 강하,
    연속 10프레임 예산 미만이면 캔버스 기대값으로 복구해야 한다.
    """

    def test_no_shrink_before_streak_reached(self):
        from ui.mv_preview_widget import ADAPTIVE_SHRINK_STREAK, PREVIEW_MIN_SHORT_SIDE
        w = MvPreviewWidget()
        w._preview_short_side = 1080
        for _ in range(ADAPTIVE_SHRINK_STREAK - 1):   # 2프레임: 아직 강하 금지
            w._last_render_ms = 60.0
            w._adapt_resolution()
        self.assertEqual(w._preview_short_side, 1080)
        w._last_render_ms = 60.0                     # 3프레임 → 강하
        w._adapt_resolution()
        self.assertLess(w._preview_short_side, 1080)
        self.assertGreaterEqual(w._preview_short_side, PREVIEW_MIN_SHORT_SIDE)

    def test_no_restore_to_proven_slow_level(self):
        """네이티브에서 느림이 증명되면 자동 복귀 금지, 캔버스가 1.15배 커질 때만 복구."""
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        w = MvPreviewWidget()
        w.resize(1400, 900)
        w.show()
        _app.processEvents()
        w.set_render_context(scenes, duration_s=30.0)
        native = w._preview_short_side
        self.assertGreater(native, PREVIEW_MIN_SHORT_SIDE * 1.5)
        for _ in range(3):                       # 연속 지연 → 강하 + 레벨 기록
            w._last_render_ms = 60.0
            w._adapt_resolution()
        shrunk = w._preview_short_side
        self.assertLess(shrunk, native)
        for _ in range(12):                      # 빠른 프레임: 네이티브로 복귀하면 안 됨
            w._last_render_ms = 8.0
            w._adapt_resolution()
        self.assertEqual(w._preview_short_side, shrunk)
        from PySide6.QtTest import QTest
        w.resize(2200, 1400)                     # 캔버스 확장 → 기대값이 상한 초과
        QTest.qWait(300)                         # 디바운스(200ms) 경과
        _app.processEvents()
        self.assertGreater(w._preview_short_side, shrunk)

    def test_restore_after_fast_streak(self):
        from ui.mv_preview_widget import (ADAPTIVE_FRAME_BUDGET_MS,
                                          ADAPTIVE_RESTORE_STREAK)
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        w = MvPreviewWidget()
        w.resize(1400, 900)
        w.show()
        _app.processEvents()
        w.set_render_context(scenes, duration_s=30.0)
        desired = w._desired_short_side(w.canvas.width(), w.canvas.height())
        self.assertGreater(desired, 360)
        w._preview_short_side = 360                  # 인위적 강하 상태
        for _ in range(ADAPTIVE_RESTORE_STREAK):     # 예산 절반 미만 연속 프레임
            w._last_render_ms = ADAPTIVE_FRAME_BUDGET_MS / 4.0
            w._adapt_resolution()
        self.assertEqual(w._preview_short_side, desired)


class _ScrubEngine(QObject):
    """테스트용 경량 엔진: seek 호출만 기록한다."""

    position_changed = Signal(int)

    def __init__(self):
        super().__init__()
        self.seeks = []

    def seek(self, ms):
        self.seeks.append(int(ms))


class ScrubShakeTest(unittest.TestCase):
    """스크럽 중 미리보기 화면 흔들림 방지 (2026-12-14 신고).

    슬라이더 틱마다 동기 전체 렌더를 하면 UI 스레드가 포화돼 캔버스가 진동한다.
    ① 스크럽 중 렌더+시크를 40ms 코얼레싱(최종 위치만 1회), ② 적응형 가드 동결,
    ③ 종료 후 500ms 쿨다운에 스트릭 리셋해야 한다.
    """

    DURATION_S = 30.0

    def _widget(self):
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC,
                                        audio_duration_s=self.DURATION_S)
        w = MvPreviewWidget()
        w.resize(1280, 720)
        w.show()
        _app.processEvents()
        w.set_render_context(scenes, duration_s=self.DURATION_S)
        return w

    def test_rapid_scrub_coalesces_to_single_render(self):
        from PySide6.QtTest import QTest
        w = self._widget()
        renders = []
        orig_render = w._renderer.render_frame
        w._renderer.render_frame = lambda t: (renders.append(t), orig_render(t))[1]
        w._on_scrub_press()
        for v in range(100, 900, 50):            # 16개 틱 연속 발생
            w.scrub.setValue(v)
        self.assertEqual(len(renders), 0)        # 코얼레싱 중 동기 렌더 없음
        final_ms = int(850 * self.DURATION_S * 1000 / 999)
        self.assertEqual(w._scrub_pending_ms, final_ms)
        QTest.qWait(SCRUB_RENDER_COALESCE_MS + 40)
        _app.processEvents()
        self.assertEqual(len(renders), 1)        # 타이머가 최종 위치만 1회 플러시
        self.assertAlmostEqual(renders[0], final_ms / 1000.0, places=3)

    def test_release_flushes_seek_and_calm_resets_streaks(self):
        from PySide6.QtTest import QTest
        eng = _ScrubEngine()
        w = self._widget()
        w.attach_engine(eng)
        w.scrub.sliderPressed.emit()
        w.scrub.setValue(300)
        w.scrub.setValue(650)
        w.scrub.sliderReleased.emit()            # 즉시 플러시: 최종 위치만 시크
        self.assertEqual(eng.seeks, [int(650 * self.DURATION_S * 1000 / 999)])
        self.assertTrue(w._scrub_active)         # 쿨다운 중에는 아직 스크럽 상태
        QTest.qWait(SCRUB_CALM_MS + 60)
        _app.processEvents()
        self.assertFalse(w._scrub_active)
        self.assertEqual((w._slow_streak, w._fast_streak), (0, 0))

    def test_guard_frozen_during_scrub(self):
        """스크럽 중에는 느린 프레임이 해상도를 자극해 강하↔복구 펌핑을 만들면 안 된다."""
        from ui.mv_preview_widget import ADAPTIVE_SHRINK_STREAK
        w = self._widget()
        before = w._preview_short_side
        w._scrub_active = True
        for _ in range(ADAPTIVE_SHRINK_STREAK + 2):   # 예산 초과 연속 주입
            w._last_render_ms = 60.0
            w._adapt_resolution()
        self.assertEqual(w._preview_short_side, before)   # 동결: 강하 금지
        w._scrub_active = False
        for _ in range(ADAPTIVE_SHRINK_STREAK):
            w._last_render_ms = 60.0
            w._adapt_resolution()
        self.assertLess(w._preview_short_side, before)   # 종료 후엔 정상 동작


class MvTransportTest(unittest.TestCase):
    """MV 미리보기 탭의 재생/일시정지 토글 + 정지 버튼 (2026-12-14 요청)."""

    DURATION_S = 30.0

    def _widget(self):
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=self.DURATION_S)
        w = MvPreviewWidget()
        w.resize(1280, 720)
        w.show()
        _app.processEvents()
        w.set_render_context(scenes, duration_s=self.DURATION_S)
        return w

    def test_buttons_emit_signals(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        w = self._widget()
        events = []
        w.play_toggled.connect(lambda: events.append("toggle"))
        w.stop_clicked.connect(lambda: events.append("stop"))
        QTest.mouseClick(w.btn_play_toggle, Qt.LeftButton)
        QTest.mouseClick(w.btn_stop, Qt.LeftButton)
        self.assertEqual(events, ["toggle", "stop"])

    def test_set_transport_state_switches_text(self):
        w = self._widget()
        w.set_transport_state(True)
        self.assertEqual(w.btn_play_toggle.text(), "일시정지")
        w.set_transport_state(False)
        self.assertEqual(w.btn_play_toggle.text(), "재생")

    def test_current_seconds_and_reset_position(self):
        from PySide6.QtCore import Qt
        w = self._widget()
        w.scrub.setValue(500)
        _app.processEvents()
        self.assertAlmostEqual(w.current_seconds(), 15.0, places=1)
        w.reset_position()
        self.assertEqual(w._current_ms, 0)
        self.assertEqual(w.scrub.value(), 0)


class MvTransportGuiTest(unittest.TestCase):
    """MainWindow 배선: MV 탭 버튼이 공유 오디오 엔진을 메인탭과 동일 경로로 제어.

    MainWindow는 무겁고 오프스크린 종료 시 기존 크래시가 있어 테스트 간 창을
    공유한다(setUpClass). 실제 사용자 설정 복원(긴 LRC 길이 등)으로 스크럽
    위치가 왜곡되므로 각 테스트에서 결정적 렌더 컨텍스트를 재주입한다.
    """

    DURATION_S = 30.0
    _gui = None

    @classmethod
    def setUpClass(cls):
        import karaoke_gui
        cls._gui = karaoke_gui.MainWindow()
        cls._gui.resize(1400, 900)
        cls._gui.show()
        _app.processEvents()

    @classmethod
    def tearDownClass(cls):
        if cls._gui is not None:
            cls._gui.close()
            cls._gui.deleteLater()
            _app.processEvents()
            cls._gui = None

    def _fresh_preview(self):
        """사용자 설정 주입을 덮어써 결정적 30초 컨텍스트로 되돌린다."""
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=self.DURATION_S)
        w = self._gui.export_section.mv_preview
        w.set_render_context(scenes, duration_s=self.DURATION_S)
        _app.processEvents()
        return w

    def test_play_from_scrub_position_when_stopped(self):
        from unittest import mock
        gui = self._gui
        panel = gui.audio_editor_panel
        started = []
        orig_start = gui._start_integrated_playback
        gui._start_integrated_playback = lambda start_sec=None: started.append(start_sec)
        try:
            w = self._fresh_preview()
            w.scrub.setValue(500)   # ≈15초 지점
            _app.processEvents()
            with mock.patch.object(type(panel), "is_playing", False), \
                    mock.patch.object(type(panel), "is_paused", False):
                gui._on_mv_play_toggle()
        finally:
            gui._start_integrated_playback = orig_start
        self.assertEqual(len(started), 1)
        self.assertAlmostEqual(started[0], 15.0, places=1)

    def test_pause_and_resume_routing(self):
        from unittest import mock
        gui = self._gui
        panel = gui.audio_editor_panel
        calls = []
        orig_pause, orig_resume = panel.pause_playback, panel.resume_playback
        panel.pause_playback = lambda: calls.append("pause")
        panel.resume_playback = lambda: calls.append("resume")
        try:
            self._fresh_preview()
            with mock.patch.object(type(panel), "is_playing", True), \
                    mock.patch.object(type(panel), "is_paused", False):
                gui._on_mv_play_toggle()
            with mock.patch.object(type(panel), "is_playing", False), \
                    mock.patch.object(type(panel), "is_paused", True):
                gui._on_mv_play_toggle()
        finally:
            panel.pause_playback, panel.resume_playback = orig_pause, orig_resume
        self.assertEqual(calls, ["pause", "resume"])

    def test_stop_button_resets_canvas_and_main_preview(self):
        gui = self._gui
        w = self._fresh_preview()
        w.scrub.setValue(500)
        _app.processEvents()
        w.btn_stop.click()
        _app.processEvents()
        self.assertEqual(w._current_ms, 0)
        self.assertEqual(gui.preview_section.preview_time_label.text(), "0:00.00 / 0:00.00")


class MvEffectEditorTest(unittest.TestCase):
    """영상 효과 사용자 편집(2026-12-14 요청): EffectSettings + 모달 다이얼로그.

    기본값은 기존 하드코딩 상수와 동일해야 하며(회귀 방지), 설정 주입 시에만
    카메라 출력이 변해야 한다. 모달 위젯 ↔ EffectSettings 왕복도 검증한다.
    """

    def _scenes(self):
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=30.0)
        return scenes

    def test_defaults_match_legacy_constants(self):
        """기본 EffectSettings → 이전 상수 공식과 동일한 카메라 출력."""
        cam = CameraMachine(self._scenes(), None)   # effects=None → 기본값
        quarter = DRIFT_PERIOD_SEC / 4.0
        self.assertAlmostEqual(cam.drift_offset_x(quarter), DRIFT_RATIO, places=9)
        # 휘핑: Chorus 경계(15.0s) 직후 0.05s — 어택 램프 통과 후 ease-out 감쇠
        dt = 0.05
        decay = (1.0 - dt / PAN_DURATION_SEC) ** 3 * min(1.0, dt / PAN_ATTACK_SEC)
        expected = -PAN_SHIFT_RATIO * decay   # idx=1(Chorus) → 방향 -1
        self.assertAlmostEqual(cam.pan_offset_x(15.0 + dt), expected, places=9)
        # 줌: 온셋 없는 Verse 1 중간 지점 = 선형 푸시인만
        self.assertGreater(cam.zoom_at(10.0), 1.0)
        self.assertLessEqual(cam.zoom_at(10.0), ZOOM_MAX)

    def test_disable_effects_zeroes_output(self):
        fx = EffectSettings(drift_enabled=False, whip_enabled=False,
                            flash_enabled=False)
        cam = CameraMachine(self._scenes(), None, fx)
        for t in (7.3, 15.06, 22.1, 28.9):
            self.assertEqual(cam.drift_offset_x(t), 0.0)
            self.assertEqual(cam.pan_offset_x(t), 0.0)
        feats = FeatureTrack(fps=30, bass_energy=np.zeros(900),
                              total_energy=np.zeros(900), onsets=[15.0])
        cam_f = CameraMachine(self._scenes(), feats, fx)
        self.assertEqual(cam_f.flash_alpha(15.02), 0.0)

    def test_zoom_strength_and_snap_bump_scaling(self):
        scenes = []   # 장면 없음 → base=ZOOM_DEFAULT 상수, 스냅만 변동
        feats = FeatureTrack(fps=30, bass_energy=np.zeros(900),
                             total_energy=np.zeros(900), onsets=[10.0])
        dt = 0.03   # 어택 구간: env = dt/SNAP_ATTACK_SEC
        env = dt / SNAP_ATTACK_SEC
        base_fx = EffectSettings(zoom_strength_pct=0.0, snap_bump_pct=100.0)
        strong_fx = EffectSettings(zoom_strength_pct=0.0, snap_bump_pct=200.0)
        cam_a = CameraMachine(scenes, feats, base_fx)
        cam_b = CameraMachine(scenes, feats, strong_fx)
        t = 10.0 + dt
        self.assertAlmostEqual(cam_a.zoom_at(t), ZOOM_DEFAULT + SNAP_BUMP * env, places=9)
        self.assertAlmostEqual(cam_b.zoom_at(t),
                               ZOOM_DEFAULT + 2.0 * SNAP_BUMP * env, places=9)
        # 줌 강도 0% → 장면 내 푸시인 제거(온셋 없으므로 정확히 1.0)
        cam_c = CameraMachine(self._scenes(), None,
                              EffectSettings(zoom_strength_pct=0.0))
        self.assertEqual(cam_c.zoom_at(10.0), 1.0)

    def test_motion_speed_scales_time_axis(self):
        """모션 속도 배율 = 시간축 곱: speed 2배가 반 시간 후와 동일해야 한다."""
        scenes = self._scenes()
        cam_fast = CameraMachine(scenes, None, EffectSettings(motion_speed=2.0))
        cam_slow = CameraMachine(scenes, None, EffectSettings(motion_speed=1.0))
        for t in (7.3, 15.1, 22.4):
            self.assertAlmostEqual(cam_fast.drift_offset_x(t),
                                   cam_slow.drift_offset_x(t * 2.0), places=9)
        # 휘핑도 동일 시간축: 경계 직후 0.10s@2배 == 0.20s@1배 (스케일된 dt 모두 0.20)
        self.assertAlmostEqual(cam_fast.pan_offset_x(15.0 + 0.10),
                               cam_slow.pan_offset_x(15.0 + 0.20), places=9)

    def test_from_dict_clamps_and_ignores_bad_values(self):
        fx = EffectSettings.from_dict({
            "drift_amp_pct": 99.0,        # 상한 10으로 클램프
            "motion_speed": 5.0,         # 상한 2.0으로 클램프
            "whip_duration_ms": -3,      # 하한 80으로 클램프
            "drift_enabled": "yes",      # 타입 불일치 → 기본값 유지
            "unknown_key": 123,          # 무시
        })
        self.assertEqual(fx.drift_amp_pct, 10.0)
        self.assertEqual(fx.motion_speed, 2.0)
        self.assertEqual(fx.whip_duration_ms, 80)
        self.assertTrue(fx.drift_enabled)
        # 비딕셔너리 입력은 기본값
        self.assertEqual(EffectSettings.from_dict(None).to_dict(),
                         EffectSettings().to_dict())
        # to_dict → from_dict 왕복 무손실
        original = EffectSettings(drift_amp_pct=4.5, motion_speed=1.5)
        self.assertEqual(EffectSettings.from_dict(original.to_dict()).to_dict(),
                         original.to_dict())

    def test_dialog_widget_roundtrip(self):
        """모달 위젯 값 → get_effects()가 정확히 반영되어야 한다."""
        from ui.mv_effect_dialog import MvEffectDialog
        dlg = MvEffectDialog(EffectSettings(drift_amp_pct=3.0))
        self.assertAlmostEqual(dlg.get_effects().drift_amp_pct, 3.0, places=1)
        dlg.chk_drift.setChecked(False)
        dlg.sl_drift_period.setValue(120)      # 12.0초
        dlg.sl_whip_dur.setValue(400)
        fx = dlg.get_effects()
        self.assertFalse(fx.drift_enabled)
        self.assertAlmostEqual(fx.drift_period_sec, 12.0, places=1)
        self.assertEqual(fx.whip_duration_ms, 400)
        # 기본값 버튼 → 전체 복원
        dlg._on_reset_defaults()
        self.assertEqual(dlg.get_effects().to_dict(), EffectSettings().to_dict())

    def test_export_opts_passes_effects_through(self):
        """ExportOptions → CompositorOpts 패스스루(미리보기·내보내기 동일본 보장)."""
        from core.video_export import ExportOptions
        fx = EffectSettings(drift_amp_pct=6.0, motion_speed=1.5)
        opts = ExportOptions(audio_path="a.wav", out_path="b.mp4", scenes=[],
                             effects=fx).compositor_opts()
        self.assertEqual(opts.effects.to_dict(), fx.to_dict())


class MvEffectGuiTest(unittest.TestCase):
    """MainWindow 배선: 효과 편집 버튼 → 모달 → 적용 시 opts/저장 동기화."""

    DURATION_S = 30.0
    _gui = None

    @classmethod
    def setUpClass(cls):
        import karaoke_gui
        cls._gui = karaoke_gui.MainWindow()
        cls._gui.resize(1400, 900)
        cls._gui.show()
        QApplication.instance().processEvents()

    @classmethod
    def tearDownClass(cls):
        if cls._gui is not None:
            cls._gui.close()
            cls._gui.deleteLater()
            QApplication.instance().processEvents()
            cls._gui = None

    def test_button_opens_dialog_and_applies_effects(self):
        from unittest import mock
        from PySide6.QtWidgets import QDialog
        gui = self._gui
        gui._mv_effects = EffectSettings(drift_amp_pct=5.0)
        captured = {}
        import karaoke_gui
        orig_dialog_cls = karaoke_gui.MvEffectDialog

        class SpyDialog(orig_dialog_cls):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                captured["dlg"] = self

            def exec(self):
                return QDialog.DialogCode.Accepted

        saved_save = gui._save_settings
        gui._save_settings = lambda: None
        try:
            with mock.patch.object(karaoke_gui, "MvEffectDialog", SpyDialog):
                gui.export_section.mv_preview.btn_edit_effects.click()
                QApplication.instance().processEvents()
        finally:
            gui._save_settings = saved_save
        # 적용 결과: 미리보기 opts와 라벨 스타일 경로에 동일본 반영
        opts = gui._build_mv_render_opts()
        self.assertAlmostEqual(opts.effects.drift_amp_pct, 5.0, places=1)
        dlg = captured.get("dlg")
        self.assertIsNotNone(dlg)
        self.assertAlmostEqual(dlg.get_effects().drift_amp_pct, 5.0, places=1)

    def test_live_preview_flush_uses_pending_fx(self):
        gui = self._gui
        scenes, _ = parse_lrc_to_scenes(SECTIONED_LRC, audio_duration_s=self.DURATION_S)
        w = gui.export_section.mv_preview
        w.set_render_context(scenes, duration_s=self.DURATION_S)
        QApplication.instance().processEvents()
        gui._mv_fx_live = EffectSettings(drift_enabled=False, drift_amp_pct=9.0)
        gui._flush_fx_live_preview()
        applied = w._opts.effects
        self.assertFalse(applied.drift_enabled)
        self.assertEqual(applied.drift_amp_pct, 9.0)
        gui._mv_fx_live = None


class SubtitleStyleUnifyTest(unittest.TestCase):
    """메인탭 자막 라벨 ↔ MV 내보내기 미리보기 폰트·색 통일 (2026-12-14 요청).

    단일 소스: GUI _color_state → CompositorOpts(fill/unfilled/outline_color)와
    KaraokeLabel.set_subtitle_style이 같은 값을 받는다. 폰트는 MV 규칙
    (font_size × 짧은 변/1080)을 스트립 높이에 맞춰 환산한다.
    """

    def test_export_options_passthrough_colors(self):
        opts = ExportOptions(audio_path="a.wav", out_path="b.mp4", scenes=[],
                             fill_color="#ff0000", unfilled_color="#00ff00",
                             outline_color="#123456")
        copts = opts.compositor_opts()
        self.assertEqual(copts.fill_color, "#ff0000")
        self.assertEqual(copts.unfilled_color, "#00ff00")
        self.assertEqual(copts.outline_color, "#123456")

    def test_karaoke_label_defaults_match_mv_spec(self):
        from core.mv_compositor import (DEFAULT_FILL_COLOR, DEFAULT_OUTLINE_COLOR,
                                        DEFAULT_UNFILLED_COLOR)
        from ui.karaoke_label import KaraokeLabel
        lbl = KaraokeLabel()
        self.assertEqual(lbl._fill_a.name(), QColor(DEFAULT_FILL_COLOR).name())
        self.assertEqual(lbl._empty.name(), QColor(DEFAULT_UNFILLED_COLOR).name())
        self.assertEqual(lbl._outline.name(), QColor(DEFAULT_OUTLINE_COLOR).name())
        self.assertEqual(lbl._font_size_1080, CompositorOpts().font_size)

    def test_set_subtitle_style_and_font_formula(self):
        from ui.karaoke_label import STRIP_FONT_GAIN, SUB_FONT_MIN_PX, KaraokeLabel
        lbl = KaraokeLabel()
        lbl.resize(900, 80)
        lbl.set_subtitle_style(44, "#fbbf24", "#94a3b8", "#000000")
        self.assertEqual(lbl._font_size_1080, 44)
        self.assertEqual(lbl._fill_a.name(), QColor("#fbbf24").name())
        self.assertEqual(lbl._empty.name(), QColor("#94a3b8").name())
        # MV 규칙 환산: font_size × 높이/1080 × STRIP_FONT_GAIN, 하한 SUB_FONT_MIN_PX
        expected = max(SUB_FONT_MIN_PX, round(44 * 80 / 1080.0 * STRIP_FONT_GAIN))
        self.assertEqual(lbl._compute_font_px(), expected)
        # paintEvent가 크래시 없이 렌더되는지 (오프스크린 grab)
        lbl.set_karaoke_line([(0.0, 2.0, "안녕"), (2.0, 4.0, "하세요")], position=1.0)
        img = lbl.grab()
        self.assertGreater(img.height(), 0)

    def test_invalid_color_keeps_previous(self):
        from ui.karaoke_label import KaraokeLabel
        lbl = KaraokeLabel()
        before = lbl._fill_a.name()
        lbl.set_subtitle_style(44, "garbage-color", "#94a3b8", "#000000")
        self.assertEqual(lbl._fill_a.name(), before)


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
                capture_output=True, text=True, encoding="utf-8", check=True)
                # ffprobe JSON은 UTF-8인데 텍스트 모드가 로케일(cp949)로 디코딩하면
                # 한글 제목/경로 바이트에서 UnicodeDecodeError → stdout=None이 된다.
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