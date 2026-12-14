# -*- coding: utf-8 -*-
"""LRC를 MV 장면(Scene) 구조로 변환하는 순수 함수 모듈.

core.lrc_parser.parse_lrc_words(줄 단위 타임스탬프 파싱)를 재사용하고,
[Verse 1]/[Chorus] 같은 섹션 태그로 장면을 분할한다. 태그가 없으면
무음 구간(silence_gaps) 폴백, 그것도 없으면 단일 장면으로 만든다.
UI 의존성이 없으므로 단독 테스트가 가능하다.

기획서: docs/karaoke_video_export_spec.md §6.1 (v2)
"""

import re
from dataclasses import dataclass, field

from core.lrc_parser import FALLBACK_LAST_LINE_SEC, parse_lrc_words

# 섹션 태그: [Verse 1], [Chorus] 등 — 타임스탬프 태그(\[\d+:\d+...\])와 구분되게
# 문자로 시작하는 태그만 인정한다. 메타데이터([ar:...])는 콜론이 있어 제외된다.
SECTION_TAG_RE = re.compile(r"^\[([A-Za-z][A-Za-z0-9 \-]*)\]$")

# 가장 긴 자막 줄이 이 초를 넘으면 싱크 아티팩트(stable-ts 늘어짐 등) 의심 경고.
LONG_LINE_WARN_SEC = 10.0

# 마지막 줄 종료 시각 추정: 마지막 단어 종료 + 이 초(오디오 길이로 클램프).
LAST_LINE_TAIL_SEC = 2.0

# 줄 역전 보정: 끝 < 시작이면 시작 + 이 초.
REVERSED_LINE_MIN_SEC = 0.5

# 무음 골짜기 분할 기준: 이 초 이상인 무음 구간 경계를 장면 경계로 삼는다.
MIN_SILENCE_GAP_SEC = 3.0


@dataclass
class Word:
    """단어 하나와 그 발성 구간(초)."""

    text: str
    start_s: float
    end_s: float


@dataclass
class Line:
    """자막 한 줄. words가 비어 있으면 줄 전체가 단일 Word다."""

    words: list = field(default_factory=list)  # list[Word]
    start_s: float = 0.0
    end_s: float = 0.0
    section: str | None = None
    full_text: str = ""


@dataclass
class Scene:
    """섹션 태그 또는 무음 골짜기로 나눈 장면. 카메라 Treatment의 단위다."""

    name: str | None = None
    start_s: float = 0.0
    end_s: float = 0.0
    lines: list = field(default_factory=list)  # list[Line]


def _clamp_ts(value: float) -> float:
    """음수 타임스탬프는 0으로 클램프한다."""
    return max(0.0, value)


def _split_by_section_tags(lrc_text: str):
    """원본 줄을 순서대로 훑으며 섹션 태그 기준으로 그룹핑한다.

    반환: [(section_name|None, [원본 줄, ...]), ...]
    태그 없는 첫 그룹은 None 섹션으로 남는다.
    """
    groups = []
    current_name = None
    current_lines = []
    for raw in (lrc_text or "").splitlines():
        stripped = raw.strip()
        if not stripped:
            continue
        m = SECTION_TAG_RE.match(stripped)
        if m and not re.match(r"^\[\d", stripped):
            if current_lines:
                groups.append((current_name, current_lines))
            current_name = m.group(1).strip()
            current_lines = []
            continue
        current_lines.append(raw)
    if current_lines:
        groups.append((current_name, current_lines))
    return groups


def _build_lines(entries, audio_duration_s: float, section: str | None):
    """parse_lrc_words 결과를 Line 리스트로 변환하고 종료 시각을 보정한다.

    보정 규칙(v1 기획서 계승):
    - 시작 시각 음수 → 0 클램프
    - 끝 < 시작 → 끝 = 시작 + REVERSED_LINE_MIN_SEC
    - 마지막 줄 끝 = min(마지막 단어 끝 + LAST_LINE_TAIL_SEC, 오디오 길이)
      (오디오 길이를 모르면 기존 폴백: 시작 + FALLBACK_LAST_LINE_SEC)
    """
    lines = []
    for i, (start, next_start, words, full) in enumerate(entries):
        start = _clamp_ts(start)
        word_objs = [
            Word(text=w[2], start_s=_clamp_ts(w[0]), end_s=_clamp_ts(w[1]))
            for w in words
        ]
        if i == len(entries) - 1:
            # 마지막 줄: 단어 최종 종료 + 꼬리, 오디오 길이로 상한
            last_end = word_objs[-1].end_s if word_objs else start
            if audio_duration_s and audio_duration_s > 0:
                end = min(last_end + LAST_LINE_TAIL_SEC, audio_duration_s)
            else:
                end = start + FALLBACK_LAST_LINE_SEC
        else:
            end = max(_clamp_ts(next_start), start + REVERSED_LINE_MIN_SEC)
        if end < start:
            end = start + REVERSED_LINE_MIN_SEC
        lines.append(Line(
            words=word_objs,
            start_s=start,
            end_s=end,
            section=section,
            full_text=full or " ".join(w.text for w in word_objs),
        ))
    return lines


def _split_by_silence_gaps(lines, silence_gaps):
    """섹션 태그가 없을 때 무음 골짜기 중간을 장면 경계로 삼아 나눈다."""
    scenes = []
    boundaries = []
    for gap_start, gap_end in (silence_gaps or []):
        if gap_end - gap_start >= MIN_SILENCE_GAP_SEC and lines:
            mid = (gap_start + gap_end) / 2.0
            # 경계에 가장 가까운 줄의 시작보다 뒤에서만 분할한다
            candidates = [ln.start_s for ln in lines if ln.start_s > mid]
            if candidates:
                boundaries.append(min(candidates))
    boundaries = sorted(set(boundaries))
    if not boundaries:
        return [Scene(name=None, start_s=lines[0].start_s if lines else 0.0,
                      end_s=lines[-1].end_s if lines else 0.0, lines=lines)]
    cuts = [lines[0].start_s] + boundaries
    for i, cut in enumerate(cuts):
        seg_lines = [ln for ln in lines if ln.start_s >= cut
                     and (i + 1 >= len(cuts) or ln.start_s < cuts[i + 1])]
        if not seg_lines:
            continue
        seg_end = cuts[i + 1] if i + 1 < len(cuts) else (
            lines[-1].end_s)
        scenes.append(Scene(name=None, start_s=cut, end_s=seg_end,
                             lines=seg_lines))
    return scenes or [Scene(name=None, start_s=0.0, end_s=0.0, lines=lines)]


def parse_lrc_to_scenes(lrc_text: str, audio_duration_s: float = 0.0,
                        silence_gaps=None):
    """LRC 전문을 (장면 목록, 경고 목록)으로 변환한다.

    파라미터:
        lrc_text: 미리보기 에디터의 LRC 전문(오프셋·수정편집 결과 그대로).
        audio_duration_s: 오디오 길이(초). 0이면 마지막 줄 폴백 길이 사용.
        silence_gaps: [(시작, 끝), ...] 무음 구간. 섹션 태그가 없을 때만 사용.

    반환: (scenes: list[Scene], warnings: list[str])
    자막이 하나도 없으면 ([], ["자막(LRC)이 비어 있습니다."]) — GUI는 이 경우
    내보내기를 차단한다(FR-1).
    """
    groups = _split_by_section_tags(lrc_text)
    all_scenes = []
    flat_lines = []
    for name, raw_group in groups:
        entries = parse_lrc_words("\n".join(raw_group))
        if not entries:
            continue
        lines = _build_lines(entries, audio_duration_s, name)
        flat_lines.extend(lines)
        all_scenes.append(Scene(name=name, start_s=lines[0].start_s,
                                end_s=lines[-1].end_s, lines=lines))

    if not flat_lines:
        return [], ["자막(LRC)이 비어 있습니다."]

    # 전역 시간순 정렬 후 줄 종료 시각 재계산(다음 줄 시작 = 이번 줄 끝)
    flat_lines.sort(key=lambda ln: ln.start_s)
    for i in range(len(flat_lines) - 1):
        flat_lines[i].end_s = max(flat_lines[i + 1].start_s,
                                  flat_lines[i].start_s + REVERSED_LINE_MIN_SEC)
    last = flat_lines[-1]
    if audio_duration_s and audio_duration_s > 0:
        last_end = last.words[-1].end_s if last.words else last.start_s
        last.end_s = min(last_end + LAST_LINE_TAIL_SEC, audio_duration_s)
        if last.end_s < last.start_s:
            last.end_s = last.start_s + REVERSED_LINE_MIN_SEC

    has_tags = any(s.name is not None for s in all_scenes)
    if has_tags:
        scenes = all_scenes
    elif silence_gaps:
        scenes = _split_by_silence_gaps(flat_lines, silence_gaps)
    else:
        scenes = [Scene(name=None, start_s=flat_lines[0].start_s,
                        end_s=flat_lines[-1].end_s, lines=flat_lines)]

    # 장면 경계 정합성: 다음 장면 시작 전까지가 이번 장면
    for i in range(len(scenes) - 1):
        scenes[i].end_s = max(scenes[i + 1].start_s, scenes[i].start_s)
    warnings = check_lrc_warnings(scenes, audio_duration_s)
    return scenes, warnings


def check_lrc_warnings(scenes, audio_duration_s: float = 0.0):
    """싱크 아티팩트 의심 경고 문구 목록을 반환한다(진행은 허용)."""
    warnings = []
    longest = 0.0
    longest_text = ""
    for scene in scenes:
        for line in scene.lines:
            dur = line.end_s - line.start_s
            if dur > longest:
                longest = dur
                longest_text = line.full_text[:30]
    if longest > LONG_LINE_WARN_SEC:
        warnings.append(
            f"가장 긴 자막 줄이 {longest:.1f}초('{longest_text}...') — "
            "싱크 아티팩트 의심. 타이밍 편집을 권장합니다."
        )
    return warnings


def flatten_lines(scenes):
    """모든 장면을 시간순 단일 줄 리스트로 편다."""
    lines = []
    for scene in scenes:
        lines.extend(scene.lines)
    lines.sort(key=lambda ln: ln.start_s)
    return lines


def locate_line(scenes, t: float):
    """시각 t에 표시할 줄을 찾는다(이진 탐색). 첫 줄 이전이면 None.

    t가 마지막 줄 시작 이후면 마지막 줄을 반환한다(줄 끝 이후 노출 정책은
    컴포지터에서 결정 — 여기서는 위치만 반환).
    """
    from bisect import bisect_right

    lines = flatten_lines(scenes)
    if not lines:
        return None
    idx = bisect_right([ln.start_s for ln in lines], t) - 1
    return lines[idx] if idx >= 0 else None