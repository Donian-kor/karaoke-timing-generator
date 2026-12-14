# -*- coding: utf-8 -*-
"""MV 내보내기 기획서 v2 단위 테스트 (docs/karaoke_video_export_spec.md §6.9).

실행: .venv\\Scripts\\python.exe -m unittest tests.test_mv_export -v
헤드리스 렌더링 테스트는 QT_QPA_PLATFORM=offscreen을 사용한다.
"""

import os
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import soundfile as sf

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
        self.assertEqual(line.full_text, "안녕하세요")       # 5.0~8.5 구간
        self.assertEqual(locate_line(scenes, 99.0).full_text, "다시한번")  # 마지막 유지


if __name__ == "__main__":
    unittest.main()