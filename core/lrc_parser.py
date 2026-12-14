# -*- coding: utf-8 -*-
"""LRC 파싱/빌딩 유틸리티 (karaoke_gui.py에서 분리).

LRC 텍스트를 파싱하거나, 전사 세그먼트를 LRC로 변환하는 순수 함수 모듈이다.
UI 의존성이 없으므로 단독 테스트가 가능하다.
"""

import re

# 마지막 줄의 종료 시각을 추정할 때 쓰는 기본 길이(초).
# 오디오 편집기 자막 레인(audio_editor/panel.py)과 같은 기준을 공유한다.
FALLBACK_LAST_LINE_SEC = 10.0

# ── 타임스탬프 공유 정규식 (이 모듈과 audio_editor/lrc_text.py가 함께 사용) ──
# 관대한 형식 지원: [mm:ss.cc], [mm:ss:cc], [mm:ss] / <mm:ss.cc>, <mm:ss:cc>
TS_FRAC_RE = r"(?:[.:](\d+))?"
LINE_TAG_RE = re.compile(r"\s*\[(\d+):(\d+)" + TS_FRAC_RE + r"\](.*)")
WORD_TAG_RE = re.compile(r"<(\d+):(\d+)" + TS_FRAC_RE + r">([^<]*)")
WORD_TAG_DETECT_RE = re.compile(r"<\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?>")
STAMP_PREFIX_RE = re.compile(r"^\s*\[(\d+):(\d+)" + TS_FRAC_RE + r"\]")


def frac_from_digits(digits):
    """1~3자리 분수 문자열을 초로 변환한다 ('66'→0.66, '966'→0.966, None/''→0.0)."""
    if not digits:
        return 0.0
    return int(digits) / (1000.0 if len(digits) >= 3 else 100.0)


def strip_word_tags(lyric: str) -> str:
    """Enhanced LRC의 단어 태그를 공백으로 치환하고 연속 공백을 접는다.

    전사 생성 LRC는 단어 태그 사이 공백 없이 붙어 있다(<t>안녕<t>하세요).
    태그를 그냥 제거하면 "안녕하세요"가 붙어 보이므로 공백으로 치환해
    표시/렌더 단계에서 띄어쓰기를 보장한다. 원본 공백이 있는 경우 접기로 보존.
    """
    # 단어 태그 형식만 매칭한다(WORD_TAG_RE는 단어 텍스트까지 캡처하므로 치환 시
    # 가사 자체가 사라진다). 태그 위치를 공백으로 바꾼 뒤 연속 공백을 접는다.
    spaced = WORD_TAG_DETECT_RE.sub(" ", lyric or "")
    return re.sub(r"\s+", " ", spaced).strip()


def fmt_ts(seconds: float) -> str:
    """초 단위 시간을 LRC 타임스탬프 형식(MM:SS.cc)으로 변환한다."""
    if seconds < 0:
        seconds = 0.0
    total_cs = int(round(seconds * 100))
    minutes, remainder_cs = divmod(total_cs, 6_000)
    seconds, centiseconds = divmod(remainder_cs, 100)
    return f"{minutes:02d}:{seconds:02d}.{centiseconds:02d}"


def build_standard_lrc(segments):
    """전사 세그먼트를 표준 LRC 형식으로 변환한다."""
    lines = []
    for seg in segments:
        ts = fmt_ts(seg.get("start", 0.0))
        text = (seg.get("text") or "").strip()
        if text:
            lines.append(f"[{ts}]{text}")
    return "\n".join(lines) + ("\n" if lines else "")


def build_enhanced_lrc(segments):
    """전사 세그먼트를 Enhanced LRC 형식(단어별 타임스탬프)으로 변환한다."""
    lines = []
    for seg in segments:
        ts = fmt_ts(seg.get("start", 0.0))
        words = seg.get("words") or []
        if not words:
            text = (seg.get("text") or "").strip()
            if text:
                lines.append(f"[{ts}]{text}")
            continue
        parts = []
        for w in words:
            wts = fmt_ts(w.get("start", 0.0))
            word = (w.get("word") or "").strip()
            if word:
                parts.append(f"<{wts}>{word}")
        # 단어 태그 사이에 공백을 넣어 붙어쓰기 방지(렌더/표시 단계와 동일 기준).
        lines.append(f"[{ts}]" + " ".join(parts))
    return "\n".join(lines) + ("\n" if lines else "")


def lrc_to_plain_text(lrc):
    """LRC/Enhanced LRC에서 타임코드를 제거해 일반 가사만 남긴다."""
    lines = []
    for raw in (lrc or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        # [ar:...], [ti:...] 같은 메타데이터 줄은 건너뛴다.
        if re.match(r"^\[[A-Za-z]+:.*\]$", line):
            continue
        # 줄 시작 타임스탬프 제거
        line = re.sub(r"^(?:\[\d{1,3}:\d{1,2}(?:\.\d{1,3})?\])+\s*", "", line)
        # 단어 타임스탬프는 공백으로 바꿔 단어가 붙지 않게 한다.
        line = re.sub(r"<\d{1,3}:\d{1,2}(?:\.\d{1,3})?>", " ", line)
        line = re.sub(r"\s+", " ", line).strip()
        if line:
            lines.append(line)
    return "\n".join(lines)


def sync_plain_lrc_text(lrc_text: str, new_lyrics) -> str:
    """단순 LRC의 가사만 새 가사로 교체한다 (타임코드는 유지).

    Enhanced LRC(단어 태그 포함)는 생성된 타이밍 편집 결과이므로 그대로 돌려준다.
    가사 줄 수와 LRC 줄 수가 다르면 대응 관계가 깨지므로 아무것도 바꾸지 않는다.
    """
    if not lrc_text or not lrc_text.strip():
        return lrc_text

    # 단어 태그가 있으면 사용자가 편집한 타이밍 결과이므로 보존한다.
    # '<' 문자 하나만 보면 가사에 리터럴 '<'(예: "a<b", "<3")가 있을 때 오탐하므로
    # 공유 정규식 WORD_TAG_DETECT_RE로 실제 단어 태그 형식을 확인한다.
    if WORD_TAG_DETECT_RE.search(lrc_text):
        return lrc_text

    lyrics = [line.strip() for line in new_lyrics if line and line.strip()]
    if not lyrics:
        return lrc_text

    stamps = []
    for raw in lrc_text.splitlines():
        m = STAMP_PREFIX_RE.match(raw)
        if m:
            stamps.append(m.group(0).strip())

    if len(stamps) != len(lyrics):
        return lrc_text

    return "\n".join(f"{ts} {text}" for ts, text in zip(stamps, lyrics))


def parse_lrc(text):
    """LRC 텍스트를 (start, display, lyric) 튜플 리스트로 파싱한다."""
    lines = []
    for raw in text.splitlines():
        m = LINE_TAG_RE.match(raw)
        if not m:
            continue
        mm, ss, cc, lyric = m.groups()
        start = int(mm) * 60 + int(ss) + frac_from_digits(cc)
        lyric = lyric.strip()
        # Enhanced LRC: 단어 태그를 공백 치환해 띄어쓰기를 보장한다.
        display = strip_word_tags(lyric)
        if not display:
            display = lyric
        lines.append((start, display, lyric))
    lines.sort(key=lambda x: x[0])
    return lines


def parse_lrc_words(text):
    """LRC 텍스트를 단어별 타임스탬프가 포함된 구조로 파싱한다."""
    raw_lines = text.splitlines()
    # first pass: parse line starts
    entries = []
    for raw in raw_lines:
        m = LINE_TAG_RE.match(raw)
        if not m:
            continue
        mm, ss, cc, lyric = m.groups()
        start = int(mm) * 60 + int(ss) + frac_from_digits(cc)
        entries.append((start, lyric.strip()))
    entries.sort(key=lambda x: x[0])
    # build word-level data
    result = []
    for i, (start, lyric) in enumerate(entries):
        next_start = entries[i + 1][0] if i + 1 < len(entries) else start + FALLBACK_LAST_LINE_SEC
        # find word tags <mm:ss.cc>word
        word_matches = list(WORD_TAG_RE.finditer(lyric))
        words = []
        if word_matches:
            for j, wm in enumerate(word_matches):
                mm, ss, cc, wtext = wm.groups()
                wstart = int(mm) * 60 + int(ss) + frac_from_digits(cc)
                # end = 다음 단어 시작 시각 또는 줄 끝
                if j + 1 < len(word_matches):
                    nm = word_matches[j + 1]
                    wend = (int(nm.group(1)) * 60 + int(nm.group(2))
                            + frac_from_digits(nm.group(3)))
                else:
                    wend = next_start
                wtext = wtext.strip()
                if wtext:
                    words.append((wstart, wend, wtext))
        if not words:
            # fallback: whole line as one word
            display = strip_word_tags(lyric)
            if display:
                words = [(start, next_start, display)]
        # full display text: 태그를 공백 치환해 단어 간 띄어쓰기 보장
        full = strip_word_tags(lyric)
        result.append((start, next_start, words, full))
    return result
