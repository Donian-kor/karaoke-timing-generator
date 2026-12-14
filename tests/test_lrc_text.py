# -*- coding: utf-8 -*-
"""audio_editor/lrc_text.py 분리 회귀 테스트."""

import unittest

from audio_editor.lrc_text import build_lrc_text, fmt_lrc_ts, parse_lrc


class ParseLrcTest(unittest.TestCase):
    def test_enhanced_lrc_parses_words(self):
        text = "[00:09.66]<00:09.66>첫 <00:11.06>가사\n[00:14.84]두 번째 줄"
        entries = parse_lrc(text)
        self.assertEqual(len(entries), 2)
        self.assertAlmostEqual(entries[0]["start"], 9.66)
        self.assertEqual([w["text"] for w in entries[0]["words"]], ["첫", "가사"])
        self.assertAlmostEqual(entries[0]["words"][1]["start"], 11.06)
        # 마지막 줄 종료 시각은 공유 폴백 상수(10초)를 사용한다.
        self.assertAlmostEqual(entries[1]["end"], 14.84 + 10.0)

    def test_lenient_timestamp_formats_accepted(self):
        """공유 정규식은 [mm:ss](분수 없음)와 콜론 분할 형식도 받는다."""
        text = "[00:30]분 단위만\n[01:02:50]콜론 분할"
        entries = parse_lrc(text)
        self.assertEqual(len(entries), 2)
        self.assertAlmostEqual(entries[0]["start"], 30.0)
        self.assertAlmostEqual(entries[1]["start"], 62.50)


class FmtLrcTsTest(unittest.TestCase):
    def test_centiseconds_capped_not_carried(self):
        # core.lrc_parser.fmt_ts는 01:00.00으로 올림하지만,
        # 자막 레인 표시는 기존 동작(00:59.99)을 보존한다.
        self.assertEqual(fmt_lrc_ts(59.999), "00:59.99")
        self.assertEqual(fmt_lrc_ts(-3.0), "00:00.00")


class BuildLrcTextTest(unittest.TestCase):
    def test_roundtrip_preserves_structure(self):
        text = "[00:09.66]<00:09.66>첫 <00:11.06>가사\n[00:14.84]두 번째 줄"
        rebuilt = build_lrc_text(parse_lrc(text))
        self.assertIn("<00:09.66>첫", rebuilt)
        self.assertIn("<00:11.06>가사", rebuilt)
        self.assertIn("[00:14.84]두 번째 줄", rebuilt)


if __name__ == "__main__":
    unittest.main()
