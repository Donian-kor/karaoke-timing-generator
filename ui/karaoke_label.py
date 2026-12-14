# -*- coding: utf-8 -*-
"""노래방 자막 라벨 — 좌에서 우로 채워지는 진행형 채우기.

Enhanced LRC의 <시간> 태그에 맞춰 현재 단어까지의 텍스트를
그라데이션 색으로 채우는 커스텀 페인터 위젯이다.
"""

from PySide6.QtCore import Qt, QRectF, QPointF
from PySide6.QtGui import QColor, QFont, QFontMetricsF, QLinearGradient, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QWidget

# MV 내보내기 미리보기(mv_compositor._draw_subtitles)와 폰트·색 통일 — 2026-12-14 요청.
# MV 규칙: 폰트 픽셀 = font_size(1080 기준) × 짧은 변/1080. 스트립(높이 ~60~110px)에는
# 이 값이 너무 작아 컨텍스트 증폭 계수를 곱하고 가독성 하한을 둔다.
STRIP_FONT_GAIN = 8.0
SUB_FONT_MIN_PX = 16


class KaraokeLabel(QWidget):
    """LRC 단어 타이밍에 따라 텍스트를 좌→우로 채우는 자막 위젯."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumHeight(80)
        self.setFocusPolicy(Qt.NoFocus)
        self._words = []          # [(wstart, wend, wtext), ...]
        self._full = "자막 미리보기"  # 표시할 전체 텍스트 (기본 placeholder)
        self._position = 0.0      # 재생 위치 (초)
        # 기본값은 MV 기획서 자막색(mv_compositor DEFAULT_*)과 동일하게 통일
        self._fill_a = QColor("#fbbf24")    # 채워진 단어 (하이라이트 앰버)
        self._fill_b = QColor("#fbbf24")    # 그라데이션 제거 후 호환용 미사용
        self._empty = QColor("#94a3b8")     # 채우지 않은 단어 (슬레이트)
        self._outline = QColor("#000000")   # 외곽선 스트로크 (검정)
        self._font_size_1080 = 44          # CompositorOpts.font_size 기본값과 동일 기준
        self._placeholder = "자막 미리보기"
        self._background = QColor("#FFFFFF")
        self._border = QColor("#C7C4D7")

    # ---------- 외부 인터페이스 ----------
    def set_karaoke_line(self, words, full=None, position=None):
        """현재 줄의 단어 타이밍을 설정한다.

        words: [(wstart, wend, wtext), ...]
        full: 표시할 전체 텍스트 (None이면 words에서 생성)
        position: 재생 위치 (초). None이면 기존 위치 유지.
        """
        self._words = words or []
        self._full = full if full is not None else " ".join(w[2] for w in self._words)
        if position is not None:
            self._position = position
        self.update()

    def set_position(self, position: float) -> None:
        self._position = position
        self.update()

    def set_placeholder(self) -> None:
        self._words = []
        self._full = self._placeholder
        self.update()

    def setText(self, text: str) -> None:  # 하위호환
        self._words = []
        self._full = text or self._placeholder
        self.update()

    def text(self) -> str:  # 하위호환
        return self._full

    def set_fill_colors(self, color_a: str, color_b: str) -> None:
        self._fill_a = QColor(color_a)
        self._fill_b = QColor(color_b)
        self.update()

    def set_empty_color(self, color: str) -> None:
        self._empty = QColor(color)
        self.update()

    def set_subtitle_style(self, font_size_1080: int, fill_color: str,
                           unfilled_color: str, outline_color: str) -> None:
        """MV 내보내기 미리보기(CompositorOpts)와 동일한 폰트 크기·색을 적용한다.

        font_size_1080은 1080p 기준 픽셀값(MV 규칙: 짧은 변/1080으로 스케일).
        유효하지 않은 색은 기존 값을 유지한다.
        """
        self._font_size_1080 = max(1, int(font_size_1080))
        for attr, col in (("_fill_a", fill_color), ("_empty", unfilled_color),
                          ("_outline", outline_color)):
            c = QColor(col)
            if c.isValid():
                setattr(self, attr, c)
        self._fill_b = QColor(self._fill_a)   # 구형 인터페이스 호환 동기화
        self.update()

    # ---------- 페인팅 ----------
    def _compute_font_px(self) -> int:
        """MV 폰트 규칙을 라벨 스트립 높이에 맞춰 환산한다.

        MV는 font_px = font_size × 짧은 변/1080이지만, 메인탭 라벨은
        높이가 60~110px 수준이라 그대로 쓰면 3~5px로 안 보인다.
        STRIP_FONT_GAIN으로 증폭하고 SUB_FONT_MIN_PX 이상을 보장한다.
        """
        scale = max(self.height(), 1) / 1080.0
        px = int(round(self._font_size_1080 * scale * STRIP_FONT_GAIN))
        return max(SUB_FONT_MIN_PX, px)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.fillRect(self.rect(), self._background)
        # 카드형 테두리 (라이트 테마) — 배경 카드는 라벨 컨텍스트용, 텍스트 스타일은 MV와 통일
        p.setPen(QPen(self._border, 1))
        p.drawRect(self.rect().adjusted(0, 0, -1, -1))

        if not self._full:
            p.end()
            return

        # mv_compositor._draw_subtitles와 동일 규칙: 기본 폰트 볼드 + 픽셀 크기,
        # 외곽선 스트로크 → 미채움 색 채움 → 진행분 클립 채움 순서로 그린다.
        font_px = self._compute_font_px()
        font = QFont()
        font.setPixelSize(font_px)
        font.setBold(True)
        fm = QFontMetricsF(font)
        text_w = fm.horizontalAdvance(self._full)
        x = (self.width() - text_w) / 2
        baseline_y = (self.height() + fm.ascent() - fm.descent()) / 2

        path = QPainterPath()
        path.addText(QPointF(x, baseline_y), font, self._full)

        outline_pen = QPen(self._outline, max(2, round(font_px * 0.05)))
        outline_pen.setJoinStyle(Qt.RoundJoin)
        p.strokePath(path, outline_pen)
        p.fillPath(path, self._empty)

        fill_w = self._compute_fill_width(fm, text_w)
        if fill_w > 0:
            p.save()
            p.setClipRect(QRectF(x - font_px, baseline_y - fm.ascent() - 4,
                                 max(1.0, fill_w + font_px * 0.2), fm.height() + 8))
            p.fillPath(path, self._fill_a)
            p.restore()

        p.end()

    def _compute_fill_width(self, fm, text_w: float) -> float:
        if not self._words:
            # 단어 타이밍이 없으면 선형 진행으로 폴백
            return 0.0
        # 단어별 문자 범위 계산
        ranges = []
        char_pos = 0
        for wstart, wend, wtext in self._words:
            i = self._full.find(wtext, char_pos)
            if i < 0:
                i = char_pos
            ranges.append((i, i + len(wtext), wstart, wend, wtext))
            char_pos = i + len(wtext)

        fill = 0.0
        for i, j, wstart, wend, wtext in ranges:
            if self._position >= wend:
                fill = fm.horizontalAdvance(self._full[:j])
                continue
            if self._position >= wstart:
                frac = (self._position - wstart) / max(1e-6, wend - wstart)
                fill = fm.horizontalAdvance(self._full[:i]) + \
                    fm.horizontalAdvance(wtext) * frac
                return fill
            fill = fm.horizontalAdvance(self._full[:i])
            return fill
        return text_w
