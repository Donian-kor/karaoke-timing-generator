# -*- coding: utf-8 -*-
"""MV WYSIWYG 미리보기 위젯 (기획서 v2 §6.6).

핵심 원칙: 내보내기 파이프라인과 동일한 MvRenderer를 짧은 변 480으로 돌려
그리는 그대로(What You See Is What You Get) 보여준다(NFR-8). 자막을 캔버스에서
드래그하면 % 좌표(5~95 클램프)가 즉시 갱신·재렌더된다(YuE2 dragToMove 차용).
스크럽 바는 PlaybackEngine.seek와 양방향 동기화된다.
"""

from PySide6.QtCore import QRect, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QFont
from PySide6.QtWidgets import (
    QHBoxLayout, QLabel, QSlider, QVBoxLayout, QWidget,
)

import time

from core.mv_compositor import CompositorOpts, MvRenderer

# 미리보기 렌더 짧은 변: 캔버스 표시 크기(디바이스 픽셀)에 동적으로 맞춘다.
# 상한 2160: 측정 결과 렌더 비용은 화질에 비례해 선형(단변 2160에서 약 14ms/프레임,
# 전 효과 기준)이므로 고해상도 추종이 가능하다. 프레임 예산 초과 시에만 자동 강하한다.
PREVIEW_MIN_SHORT_SIDE = 270
PREVIEW_MAX_SHORT_SIDE = 2160
PREVIEW_SHORT_SIDE = 480   # 초기값(첫 리사이즈 전)
RESIZE_DEBOUNCE_MS = 200
ADAPTIVE_FRAME_BUDGET_MS = 45.0   # 이 초과 시 미리보기 해상도를 한 단계 강하

# 자막 드래그 히트 밴드: 기준선 Y ± 이 비율(캔버스 높이 대비 %).
# 7%는 폰트 크기/라인 오프셋을 못 잡는 경우가 있어 9%로 확대(2026-12-14 신고).
DRAG_BAND_RATIO = 9.0

SUB_MIN_PCT = 5.0
SUB_MAX_PCT = 95.0


def _fmt_ms(ms: int) -> str:
    total_s = max(0, ms // 1000)
    return f"{total_s // 60:02d}:{total_s % 60:02d}"


class PreviewCanvas(QWidget):
    """렌더된 QImage를 비율 유지하며 중앙에 그리는 캔버스. 마우스 이벤트는 위임."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._frame = None          # 최신 QImage | None
        self._placeholder = "미리보기: 오디오와 가사를 설정하면 이 화면과 동일한 MP4가 나옵니다."
        self.on_press = None        # (x_ratio, y_ratio) 0~1
        self.on_move = None
        self.on_release = None
        self.on_resize = None       # (w, h) 위젯 크기 변경 통지
        self.setMinimumHeight(180)
        self.setCursor(Qt.CrossCursor)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if self.on_resize:
            self.on_resize(self.width(), self.height())

    def set_frame(self, img):
        self._frame = img
        self.update()

    def set_placeholder(self, text):
        self._placeholder = text
        self._frame = None
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor("#0f172a"))
        if self._frame is None:
            p.setPen(QColor("#94a3b8"))
            f = QFont()
            f.setPixelSize(13)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignCenter, self._placeholder)
            p.end()
            return
        # 비율 유지 패딩 렌더(WYSIWYG 왜곡 방지)
        # drawImage(x, y, img)는 원본 크기로 그려지므로 대상 사각형을 반드시 지정해야 한다.
        fw, fh = self._frame.width(), self._frame.height()
        scale = min(self.width() / fw, self.height() / fh)
        dw, dh = max(1, int(fw * scale)), max(1, int(fh * scale))
        x = (self.width() - dw) // 2
        y = (self.height() - dh) // 2
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(QRect(x, y, dw, dh), self._frame)
        p.end()

    def mousePressEvent(self, ev):
        if self.on_press and self._frame is not None:
            rect = self._content_rect()
            rx = (ev.position().x() - rect.x()) / max(1, rect.width())
            ry = (ev.position().y() - rect.y()) / max(1, rect.height())
            self.on_press(max(0.0, min(1.0, rx)), max(0.0, min(1.0, ry)))

    def mouseMoveEvent(self, ev):
        if self.on_move and self._frame is not None:
            rect = self._content_rect()
            rx = (ev.position().x() - rect.x()) / max(1, rect.width())
            ry = (ev.position().y() - rect.y()) / max(1, rect.height())
            self.on_move(max(0.0, min(1.0, rx)), max(0.0, min(1.0, ry)))

    def mouseReleaseEvent(self, ev):
        if self.on_release:
            self.on_release()

    def _content_rect(self):
        """캔버스 내 실제 이미지 영역(패딩 제외) 사각형."""
        if self._frame is None:
            return self.rect()
        fw, fh = self._frame.width(), self._frame.height()
        scale = min(self.width() / fw, self.height() / fh)
        dw, dh = int(fw * scale), int(fh * scale)
        return QRect((self.width() - dw) // 2, (self.height() - dh) // 2, dw, dh)


class MvPreviewWidget(QWidget):
    """미리보기 캔버스 + 스크럽 바 + 드래그 힌트를 묶은 섹션 위젯."""

    sub_position_changed = Signal(float, float)   # (sub_x%, sub_y%) — 저장/내보내기 동기화용

    def __init__(self, parent=None):
        super().__init__(parent)
        self._renderer = None
        self._opts = CompositorOpts(width=854, height=PREVIEW_SHORT_SIDE)
        self._scenes = []
        self._features = None
        self._cover_img = None
        self._duration_s = 0.0
        self._current_ms = 0
        self._dragging = False
        self._slider_syncing = False
        self._engine = None   # attach_engine으로 주입된 PlaybackEngine
        self._preview_short_side = PREVIEW_SHORT_SIDE
        self._pending_short_side = None
        self._last_render_ms = None      # 직전 프레임 렌더 비용(적응형 강하 판단용)
        self._adaptive_shrunk = False    # 리사이즈 이벤트당 1회 강하 가드
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(RESIZE_DEBOUNCE_MS)
        self._resize_timer.timeout.connect(self._apply_pending_short_side)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        self.canvas = PreviewCanvas(self)
        self.canvas.on_press = self._on_canvas_press
        self.canvas.on_move = self._on_canvas_move
        self.canvas.on_release = self._on_canvas_release
        self.canvas.on_resize = self._on_canvas_resized
        layout.addWidget(self.canvas, 1)

        hint_row = QHBoxLayout()
        self.hint_label = QLabel("🖱 자막을 드래그해 위치를 조절하세요")
        self.hint_label.setStyleSheet("color: #64748b; font-size: 12px;")
        hint_row.addWidget(self.hint_label)
        hint_row.addStretch(1)
        layout.addLayout(hint_row)

        scrub_row = QHBoxLayout()
        self.scrub = QSlider(Qt.Horizontal, self)
        self.scrub.setRange(0, 1000)
        self.scrub.setPageStep(50)
        self.scrub.valueChanged.connect(self._on_scrub_changed)
        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setStyleSheet("color: #334155; font-size: 12px;")
        scrub_row.addWidget(self.scrub, 1)
        scrub_row.addWidget(self.time_label)
        layout.addLayout(scrub_row)

    # ---------- 컨텍스트 주입 ----------
    def get_sub_position(self):
        """드래그로 확정된 자막 좌표(%). export_section이 옵션 조립 시 사용한다."""
        return float(self._opts.sub_x), float(self._opts.sub_y)

    def set_sub_position(self, x_pct: float, y_pct: float):
        """저장된 좌표 복원용. 5~95 클램프 후 즉시 재렌더한다."""
        self._opts.sub_x = max(SUB_MIN_PCT, min(SUB_MAX_PCT, float(x_pct)))
        self._opts.sub_y = max(SUB_MIN_PCT, min(SUB_MAX_PCT, float(y_pct)))
        self._rebuild_renderer()

    def set_render_context(self, scenes, features=None, cover_img=None,
                           duration_s=0.0, opts: CompositorOpts = None):
        """렌더 입력 전체를 교체하고 즉시 현재 위치 프레임으로 재렌더한다."""
        self._scenes = list(scenes or [])
        self._features = features
        self._cover_img = cover_img
        self._duration_s = float(duration_s or 0.0)
        if opts is not None:
            self._opts = opts
        # 컨텍스트 주입 시점에 캔버스 크기를 즉시 반영한다(디바운스 대기 중
        # 저해상도로 보이는 창을 없애기 위해).
        if self.canvas.width() > 1 and self.canvas.height() > 1:
            self._preview_short_side = self._desired_short_side(
                self.canvas.width(), self.canvas.height())
            self._adaptive_shrunk = False
        self._rebuild_renderer()

    def apply_opts(self, opts: CompositorOpts):
        """export_section의 위젯 값(폰트/효과 등)을 주입해 재렌더한다."""
        self._opts = opts
        self._rebuild_renderer()

    def attach_engine(self, engine):
        """PlaybackEngine과 양방향 동기화: 위치 수신 + 스크럽 시 seek 송신."""
        if engine is None:
            return
        import warnings
        # 미연결 상태 disconnect는 libpyside가 RuntimeWarning을 찍으므로 무시한다.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            try:
                engine.position_changed.disconnect(self._on_engine_position)
            except Exception:
                pass
        engine.position_changed.connect(self._on_engine_position)
        self._engine = engine

    # ---------- 내부 ----------
    def _desired_short_side(self, canvas_w: int, canvas_h: int) -> int:
        """캔버스 표시 크기에 맞는 미리보기 렌더 짧은 변(디바이스 픽셀, 클램프)."""
        ow = max(1, self._opts.width)
        oh = max(1, self._opts.height)
        aspect = ow / oh
        content_w = min(float(canvas_w), float(canvas_h) * aspect)
        content_h = content_w / aspect
        short_disp = min(content_w, content_h) * float(self.canvas.devicePixelRatioF())
        return max(PREVIEW_MIN_SHORT_SIDE,
                   min(PREVIEW_MAX_SHORT_SIDE, int(round(short_disp))))

    def _on_canvas_resized(self, w: int, h: int):
        desired = self._desired_short_side(w, h)
        # 현재 값과 비슷하면 재렌더 생략(드래그 중 연속 리사이즈 폭주 방지)
        if abs(desired - self._preview_short_side) <= max(8, self._preview_short_side * 0.08):
            return
        self._pending_short_side = desired
        self._resize_timer.start()

    def _apply_pending_short_side(self):
        desired = self._pending_short_side
        self._pending_short_side = None
        if desired is None or desired == self._preview_short_side:
            return
        self._preview_short_side = desired
        self._adaptive_shrunk = False
        self._rebuild_renderer()

    def _rebuild_renderer(self):
        ow = max(1, self._opts.width)
        oh = max(1, self._opts.height)
        short = max(2, self._preview_short_side)
        if ow >= oh:
            w, h = int(round(short * ow / oh)), short
        else:
            w, h = short, int(round(short * oh / ow))
        w, h = max(2, w // 2 * 2), max(2, h // 2 * 2)   # 짝수 치수 유지
        preview_opts = CompositorOpts(
            width=max(2, w), height=max(2, h), fps=self._opts.fps,
            subs_on=self._opts.subs_on, sub_x=self._opts.sub_x, sub_y=self._opts.sub_y,
            font_size=self._opts.font_size, grain=self._opts.grain,
            vignette=self._opts.vignette, palette_gradient=self._opts.palette_gradient,
            letterbox=self._opts.letterbox, show_sections=self._opts.show_sections,
            fill_color=self._opts.fill_color, unfilled_color=self._opts.unfilled_color,
            outline_color=self._opts.outline_color,
        )
        try:
            self._renderer = MvRenderer(
                scenes=self._scenes, features=self._features,
                cover_img=self._cover_img, opts=preview_opts)
        except Exception:
            self._renderer = None
        self._render_current()
        # 프레임 예산 초과 시에만 해상도를 한 단계 강하한다(이벤트당 1회, 재귀 가드).
        if (self._last_render_ms is not None
                and self._last_render_ms > ADAPTIVE_FRAME_BUDGET_MS
                and self._preview_short_side > PREVIEW_MIN_SHORT_SIDE * 1.5
                and not self._adaptive_shrunk):
            self._adaptive_shrunk = True
            self._preview_short_side = max(
                PREVIEW_MIN_SHORT_SIDE, int(self._preview_short_side * 0.7))
            self._rebuild_renderer()

    def _render_current(self):
        t_ms = self._current_ms
        total_ms = int(self._duration_s * 1000)
        if total_ms > 0:
            self.scrub.blockSignals(True)
            self.scrub.setValue(int(t_ms * 999 / total_ms))
            self.scrub.blockSignals(False)
            self.time_label.setText(f"{_fmt_ms(t_ms)} / {_fmt_ms(total_ms)}")
        if self._renderer is None or not self._scenes:
            self.canvas.set_placeholder(
                "미리보기: 오디오와 가사(LRC)를 설정하면 이 화면과 동일한 MP4가 나옵니다.")
            return
        t = t_ms / 1000.0
        try:
            t0 = time.perf_counter()
            img = self._renderer.render_frame(t)
            self._last_render_ms = (time.perf_counter() - t0) * 1000.0
            self.canvas.set_frame(img)
        except Exception as e:
            self.canvas.set_placeholder(f"렌더 오류: {e}")

    def _on_engine_position(self, position_ms: int):
        """재생 위치(ms) → 캔버스 동기화(스크럽은 블록 상태로 갱신)."""
        self._current_ms = int(position_ms)
        self._slider_syncing = True
        total_ms = int(self._duration_s * 1000)
        if total_ms > 0:
            self.scrub.setValue(int(self._current_ms * 999 / total_ms))
        self._slider_syncing = False
        self._render_current()

    def _on_scrub_changed(self, value):
        if self._slider_syncing:
            return
        total_ms = int(self._duration_s * 1000)
        if total_ms <= 0:
            return
        ms = int(value * total_ms / 999)
        self._current_ms = ms
        if self._engine is not None:
            try:
                self._engine.seek(ms)
            except Exception:
                pass
        self._render_current()

    # ---------- 자막 드래그 ----------
    def _in_sub_band(self, ry: float) -> bool:
        band = DRAG_BAND_RATIO / 100.0
        return abs(ry - self._opts.sub_y / 100.0) <= band

    def _on_canvas_press(self, rx: float, ry: float):
        if self._in_sub_band(ry):
            self._dragging = True
            self.canvas.setCursor(Qt.SizeVerCursor)
            self._apply_drag(rx, ry)

    def _on_canvas_move(self, rx: float, ry: float):
        if self._dragging:
            self._apply_drag(rx, ry)
        else:
            # 밴드 위에서 커서를 세로 화살표로 바꿔 드래그 가능 위치를 안내한다.
            want = Qt.SizeVerCursor if self._in_sub_band(ry) else Qt.CrossCursor
            if self.canvas.cursor().shape() != want:
                self.canvas.setCursor(want)

    def _on_canvas_release(self):
        self._dragging = False
        self.canvas.setCursor(Qt.CrossCursor)

    def _apply_drag(self, rx: float, ry: float):
        new_x = max(SUB_MIN_PCT, min(SUB_MAX_PCT, rx * 100.0))
        new_y = max(SUB_MIN_PCT, min(SUB_MAX_PCT, ry * 100.0))
        if abs(new_x - self._opts.sub_x) < 0.05 and abs(new_y - self._opts.sub_y) < 0.05:
            return
        self._opts.sub_x = round(new_x, 1)
        self._opts.sub_y = round(new_y, 1)
        # 라이브 렌더러는 리빌드 시점 opts 사본을 들고 있으므로 좌표를 함께 갱신한다.
        # (없으면 드래그가 미리보기에 즉시 반영되지 않아 위치 변경이 안 되는 것처럼 보인다.)
        if self._renderer is not None:
            self._renderer.opts.sub_x = self._opts.sub_x
            self._renderer.opts.sub_y = self._opts.sub_y
        self.sub_position_changed.emit(self._opts.sub_x, self._opts.sub_y)
        self._render_current()   # 즉시 재렌더(WYSIWYG)
