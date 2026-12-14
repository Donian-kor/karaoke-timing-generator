# -*- coding: utf-8 -*-
"""LRC 텍스트 ↔ 엔트리 변환 순수 함수 (audio_editor/panel.py에서 분리).

타임스탬프 정규식은 core.lrc_parser와 공유한다(LINE_TAG_RE, TS_FRAC_RE 등).
UI 의존성이 없으므로 단독 테스트가 가능하다.
"""
import re

from core.lrc_parser import (
    FALLBACK_LAST_LINE_SEC,
    LINE_TAG_RE,
    TS_FRAC_RE,
    frac_from_digits,
)

# 단어 태그 캡처: 다음 정상 형식 태그 또는 줄 끝까지의 텍스트를 캡처한다.
WORD_CAPTURE_RE = re.compile(
    r"<(\d+):(\d+)" + TS_FRAC_RE + r">(.*?)(?=<\d+:\d+(?:[.:]\d+)?>|$)")
WORD_STRIP_RE = re.compile(r"<\d+:\d+(?:[.:]\d+)?>")


def parse_lrc(text):
    """LRC/Enhanced LRC를 줄/단어 시간 정보가 담긴 목록으로 파싱한다."""
    lines = []
    for raw in text.splitlines():
        m = LINE_TAG_RE.match(raw)
        if not m:
            continue
        mm, ss, frac_s, rest = m.groups()
        line_start = int(mm) * 60 + int(ss) + frac_from_digits(frac_s)

        words = []
        first_tag_pos = None
        for wm in WORD_CAPTURE_RE.finditer(rest):
            if first_tag_pos is None:
                first_tag_pos = wm.start()
            wmm, wss, wfrac, wtext = wm.groups()
            wtext = re.sub(r"\s+", " ", wtext).strip()
            if wtext:
                words.append({
                    "start": int(wmm) * 60 + int(wss) + frac_from_digits(wfrac),
                    "text": wtext,
                })

        # 첫 단어 태그 앞의 일반 텍스트는 라운드트립 시 보존해야 한다.
        prefix = ""
        if first_tag_pos is not None:
            prefix = re.sub(r"\s+", " ", rest[:first_tag_pos]).strip()

        lyric = WORD_STRIP_RE.sub(" ", rest)
        lyric = re.sub(r"\s+", " ", lyric).strip()
        if not lyric:
            continue
        lines.append({"start": line_start, "text": lyric, "words": words, "prefix": prefix})

    entries = []
    for i, item in enumerate(lines):
        # 마지막 줄 종료 시각 기준은 core.lrc_parser와 공유한다.
        end = (lines[i + 1]["start"] if i + 1 < len(lines)
               else item["start"] + FALLBACK_LAST_LINE_SEC)
        if end <= item["start"]:
            end = item["start"] + 0.5
        entries.append({
            "start": item["start"],
            "end": end,
            "text": item["text"],
            "words": item["words"],
            "prefix": item.get("prefix", ""),
        })
    return entries


def fmt_lrc_ts(sec):
    """초를 MM:SS.cc로 변환한다. 밀리초는 99에서 상한 처리하고 분으로 올림하지 않는다.

    주의: core.lrc_parser.fmt_ts는 반올림으로 밀리초가 100이 되면 다음 분으로
    올림하므로 경계값에서 출력이 다르다. 기존 자막 레인 표시 동작을 보존하기
    위해 이 형식을 그대로 유지한다.
    """
    sec = max(0.0, sec)
    mm = int(sec // 60)
    ss = int(sec % 60)
    cs = int(round((sec % 1) * 100))
    if cs >= 100:
        cs = 99
    return f"{mm:02d}:{ss:02d}.{cs:02d}"


def build_lrc_text(entries):
    """현재 줄/단어 시간을 LRC 텍스트로 만든다."""
    out = []
    for e in entries:
        line_ts = fmt_lrc_ts(e["start"])
        words = e.get("words") or []
        if words:
            prefix = (e.get("prefix") or "").strip()
            lead = f"{prefix} " if prefix else ""
            body = "".join(
                f"<{fmt_lrc_ts(w['start'])}>{w['text']} " for w in words
            )
            out.append(f"[{line_ts}]{lead}{body}".rstrip())
        else:
            out.append(f"[{line_ts}]{e['text']}")
    return "\n".join(out) + ("\n" if out else "")
