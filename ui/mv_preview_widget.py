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
    QHBoxLayout, QLabel, QPushButton, QSlider, QVBoxLayout, QWidget,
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
# 적응형 해상도 가드(히스테리시스): 한 프레임만 느려서 강하하면 컨텍스트 주입마다
# ×0.7 연쇄 강하가 발생해 저해상도에 고착된다(2026-12-14 신고). 연속 스텔릭으로 판단한다.
ADAPTIVE_FRAME_BUDGET_MS = 45.0   # 이 초과면 느린 프레임으로 카운트
ADAPTIVE_SHRINK_STREAK = 3        # 연속 3프레임 초과 시에만 강하
ADAPTIVE_RESTORE_STREAK = 10      # 연속 10프레임 예산 절반 미만이면 복구 시도
# 강하로 증명된 해상도(무조건 복귀 금지): 캔버스 기대값이 이 값의 1.15배를
# 넘어야만 복구한다. 네이티브가 계속 느린 머신에서 1.00↔강하 진동을 막는다.
ADAPTIVE_RESTORE_GROWTH_MARGIN = 1.15

# 스크럽 흔들림 방지(2026-12-14 신고): 슬라이더 틱마다 동기 전체 렌더하면
# UI 스레드가 포화돼 캔버스가 진동한다. 코얼레싱으로 최대 25fps만 그리고,
# 종료 후 쿨다운 동안 적응형 가드를 동결해 강하↔복구 펌핑을 막는다.
SCRUB_RENDER_COALESCE_MS = 40    # 스크럽 중 렌더+시크 주기
SCRUB_CALM_MS = 500              # 스크럽 종료 후 가드 정적 시간

# 자막 드래그 히트 밴드: 기준선 Y ± 이 비율(캔버스 높이 대비 %).
# 7%는 폰트 크기/라인 오프셋을 못 잡는 경우가 있어 9%로 확대(2026-12-14 신고).
DRAG_BAND_RATIO = 9.0

SUB_MIN_PCT = 5.0
SUB_MAX_PCT = 95.0

# 트랜스포트 버튼 스타일 — 메인탭 재생 버튼(karaoke_gui._update_play_btn) 팔레트와 통일.
_BTN_GREEN = ("QPushButton { background-color: #059669; color: white; font-weight: 700; "
              "border: none; border-radius: 4px; }"
              "QPushButton:hover { background-color: #047857; }")
_BTN_AMBER = ("QPushButton { background-color: #D97706; color: white; font-weight: 700; "
              "border: none; border-radius: 4px; }"
              "QPushButton:hover { background-color: #B45309; }")
_BTN_SLATE = ("QPushButton { background-color: #475569; color: white; font-weight: 700; "
              "border: none; border-radius: 4px; }"
              "QPushButton:hover { background-color: #334155; }")
_BTN_VIOLET = ("QPushButton { background-color: #7C3AED; color: white; font-weight: 700; "
               "border: none; border-radius: 4px; }"
               "QPushButton:hover { background-color: #6D28D9; }")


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
        self._diag = None           # 우상단 진단 텍스트(렌더 해상도·배율·비용)
        self.setMinimumHeight(180)
        self.setCursor(Qt.CrossCursor)

    def resizeEvent(self, ev):
        super().resizeEvent(ev)
        if self.on_resize:
            self.on_resize(self.width(), self.height())

    def set_frame(self, img, diag: str = None):
        self._frame = img
        self._diag = diag
        self.update()

    def _paint_diag(self, p: QPainter):
        """우상단에 렌더 진단(해상도·업스케일 배율·렌더 비용)을 그린다.

        미리보기 흐림 신고 시 원인이 업스케일인지 효과 블러인지 즉시 구분할 수
        있게 한다(배율 1.00이면 네이티브 1:1)."""
        if not self._diag:
            return
        f = QFont()
        f.setPixelSize(11)
        p.setFont(f)
        fm = p.fontMetrics()
        tw = fm.horizontalAdvance(self._diag)
        p.setPen(QColor("#94a3b8"))
        p.drawText(self.width() - tw - 8, 16, self._diag)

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
        self._paint_diag(p)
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
    play_toggled = Signal()      # 재생/일시정지 토글 요청(GUI가 공유 엔진으로 중계)
    stop_clicked = Signal()      # 정지 요청(공유 엔진 스톱 + 캔버스 0 초기화)
    edit_effects_clicked = Signal()   # 효과 편집 모달 요청(카메라·시각화 효과)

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
        self._slow_streak = 0           # 연속 예산 초과 프레임 수
        self._fast_streak = 0           # 연속 예산 절반 미만 프레임 수
        self._no_restore_above = None   # 강하로 느림이 증명된 해상도(복구 상한)
        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.setInterval(RESIZE_DEBOUNCE_MS)
        self._resize_timer.timeout.connect(self._apply_pending_short_side)
        # 스크럽 코얼레싱/쿨다운 타이머(위 상단 SCRUB_* 참조)
        self._scrub_active = False
        self._scrub_pending_ms = None
        self._scrub_render_timer = QTimer(self)
        self._scrub_render_timer.setSingleShot(True)
        self._scrub_render_timer.setInterval(SCRUB_RENDER_COALESCE_MS)
        self._scrub_render_timer.timeout.connect(self._flush_scrub_render)
        self._scrub_calm_timer = QTimer(self)
        self._scrub_calm_timer.setSingleShot(True)
        self._scrub_calm_timer.setInterval(SCRUB_CALM_MS)
        self._scrub_calm_timer.timeout.connect(self._end_scrub_calm)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)

        # 상단 툴바(2026-12-14 요청): 효과 편집 모달 진입 버튼.
        toolbar_row = QHBoxLayout()
        self.btn_edit_effects = QPushButton("🎬 효과 편집", self)
        self.btn_edit_effects.setFixedSize(96, 28)
        self.btn_edit_effects.setToolTip(
            "영상 시각화 효과(좌우 흔들림·줌·플래시·속도)를 편집합니다")
        self.btn_edit_effects.setStyleSheet(_BTN_VIOLET)
        self.btn_edit_effects.clicked.connect(lambda _=False: self.edit_effects_clicked.emit())
        toolbar_row.addWidget(self.btn_edit_effects)
        toolbar_row.addStretch(1)
        layout.addLayout(toolbar_row)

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
        # 트랜스포트 버튼(2026-12-14 요청): 공유 오디오 엔진을 메인탭과 동일하게 제어한다.
        self.btn_play_toggle = QPushButton("재생", self)
        self.btn_play_toggle.setFixedSize(72, 28)   # 상태별 텍스트 길이와 무관하게 동일 크기 유지
        self.btn_play_toggle.setToolTip("재생/일시정지 토글 (현재 스크럽 위치부터 재생)")
        self.btn_play_toggle.setStyleSheet(_BTN_GREEN)
        self.btn_play_toggle.clicked.connect(lambda _=False: self.play_toggled.emit())
        self.btn_stop = QPushButton("정지", self)
        self.btn_stop.setFixedSize(52, 28)
        self.btn_stop.setToolTip("정지하고 시작 위치로 되돌린다")
        self.btn_stop.setStyleSheet(_BTN_SLATE)
        self.btn_stop.clicked.connect(lambda _=False: self.stop_clicked.emit())
        self.scrub = QSlider(Qt.Horizontal, self)
        self.scrub.setRange(0, 1000)
        self.scrub.setPageStep(50)
        self.scrub.valueChanged.connect(self._on_scrub_changed)
        self.scrub.sliderPressed.connect(self._on_scrub_press)
        self.scrub.sliderReleased.connect(self._on_scrub_release)
        self.time_label = QLabel("00:00 / 00:00")
        self.time_label.setStyleSheet("color: #334155; font-size: 12px;")
        scrub_row.addWidget(self.btn_play_toggle)
        scrub_row.addWidget(self.btn_stop)
        scrub_row.addWidget(self.scrub, 1)
        scrub_row.addWidget(self.time_label)
        layout.addLayout(scrub_row)

    # ---------- 컨텍스트 주입 ----------
    def get_sub_position(self):
        """드래그로 확정된 자막 좌표(%). export_section이 옵션 조립 시 사용한다."""
        return float(self._opts.sub_x), float(self._opts.sub_y)

    def set_sub_position(self, x_pct: float, y_pct: float, rebuild: bool = True):
        """저장된 좌표 복원용. 5~95 클램프 후 즉시 재렌더한다.

        rebuild=False: 시작 시 설정 복원처럼 곧바로 _mv_apply_opts가
        재렌더를 수행하는 경로에서 중복 렌더를 막는다(시작 속도 개선).
        """
        self._opts.sub_x = max(SUB_MIN_PCT, min(SUB_MAX_PCT, float(x_pct)))
        self._opts.sub_y = max(SUB_MIN_PCT, min(SUB_MAX_PCT, float(y_pct)))
        if rebuild:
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
        self._reset_adaptive()
        self._no_restore_above = None   # 새 컨텍스트로 네이티브 재시도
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

    # ---------- 트랜스포트 ----------
    def current_seconds(self) -> float:
        """현재 스크럽 위치(초). GUI가 재생 시작점 전달에 사용한다."""
        return self._current_ms / 1000.0

    def reset_position(self):
        """정지 시 캔버스·스크럽·시간 라벨을 시작 위치로 되돌린다."""
        self._current_ms = 0
        self._render_current()

    def set_transport_state(self, is_playing: bool):
        """공유 엔진의 재생 상태에 따라 토글 버튼 텍스트·색을 갱신한다."""
        if is_playing:
            self.btn_play_toggle.setText("일시정지")
            self.btn_play_toggle.setStyleSheet(_BTN_AMBER)
        else:
            self.btn_play_toggle.setText("재생")
            self.btn_play_toggle.setStyleSheet(_BTN_GREEN)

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
        self._reset_adaptive()
        self._rebuild_renderer()

    def _reset_adaptive(self):
        self._slow_streak = 0
        self._fast_streak = 0

    def _adapt_resolution(self):
        """렌더 비용 스텔릭으로 해상도를 강하/복구한다(히스테리시스).

        강하는 연속 3프레임 예산 초과 시에만, 복구는 연속 10프레임 예산 절반
        미만일 때 캔버스 기대값으로 되돌린다. 단 강하로 느림이 증명된 레벨
        (_no_restore_above)은 캔버스 기대값이 그 1.15배를 넘어야만 복구해
        네이티브가 지속해서 느린 머신에서의 1.00↔강하 진동을 막는다.
        스크럽 중에는 동결한다(드래그 프레임 비용이 해상도를 자극하지 않게).
        """
        if self._scrub_active:
            return
        ms = self._last_render_ms
        if ms is None:
            return
        if ms > ADAPTIVE_FRAME_BUDGET_MS:
            self._slow_streak += 1
            self._fast_streak = 0
        elif ms < ADAPTIVE_FRAME_BUDGET_MS / 2.0:
            self._fast_streak += 1
            self._slow_streak = 0
        else:
            self._slow_streak = 0
            self._fast_streak = 0
        if (self._slow_streak >= ADAPTIVE_SHRINK_STREAK
                and self._preview_short_side > PREVIEW_MIN_SHORT_SIDE * 1.5):
            self._no_restore_above = self._preview_short_side   # 이 레벨은 느림 증명
            self._reset_adaptive()
            self._preview_short_side = max(
                PREVIEW_MIN_SHORT_SIDE, int(self._preview_short_side * 0.75))
            self._rebuild_renderer()
        elif self._fast_streak >= ADAPTIVE_RESTORE_STREAK:
            if self.canvas.width() > 1 and self.canvas.height() > 1:
                desired = self._desired_short_side(self.canvas.width(), self.canvas.height())
                ceiling = self._no_restore_above
                if (desired > self._preview_short_side
                        and (ceiling is None
                             or desired > ceiling * ADAPTIVE_RESTORE_GROWTH_MARGIN)):
                    self._reset_adaptive()
                    self._no_restore_above = None
                    self._preview_short_side = desired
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
        self._adapt_resolution()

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
            # 진단 오버레이: 배율 > 1.00 이면 업스케일(흐림 원인), 1.00이면 네이티브.
            diag = f"렌더 {img.width()}x{img.height()}"
            if self._last_render_ms is not None:
                diag += f" · {self._last_render_ms:.0f}ms"
            cw, ch = self.canvas.width(), self.canvas.height()
            if cw > 1 and ch > 1:
                scale = min(cw / max(1, img.width()), ch / max(1, img.height()))
                diag += f" · 배율 {scale:.2f}"
            self.canvas.set_frame(img, diag)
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

    def _on_scrub_press(self):
        """스크럽 시작: 코얼레싱 모드 진입, 이전 쿨다운 타이머 취소."""
        self._scrub_active = True
        self._scrub_calm_timer.stop()

    def _on_scrub_release(self):
        """스크럽 종료: 최종 위치를 즉시 렌더하고 쿨다운을 시작한다."""
        self._scrub_render_timer.stop()
        self._flush_scrub_render()
        self._scrub_calm_timer.start()

    def _flush_scrub_render(self):
        """코얼레싱된 마지막 위치 1회를 엔진에 시크하고 렌더한다."""
        ms = self._scrub_pending_ms
        self._scrub_pending_ms = None
        if ms is None:
            return
        self._seek_engine(ms)
        self._render_current()

    def _end_scrub_calm(self):
        """쿨다운 종료: 스크럽 상태 해제 + 스트릭 리셋(드래그 비용 반영 방지)."""
        self._scrub_active = False
        self._reset_adaptive()

    def _seek_engine(self, ms: int):
        if self._engine is not None:
            try:
                self._engine.seek(ms)
            except Exception:
                pass

    def _on_scrub_changed(self, value):
        if self._slider_syncing:
            return
        total_ms = int(self._duration_s * 1000)
        if total_ms <= 0:
            return
        ms = int(value * total_ms / 999)
        self._current_ms = ms
        if self._scrub_active:
            # 틱마다 동기 렌더하면 UI 스레드가 포화돼 화면이 흔들린다.
            # 마지막 위치만 40ms 주기로 코얼레싱 렌더한다.
            self._scrub_pending_ms = ms
            self._scrub_render_timer.start()
            return
        self._seek_engine(ms)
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
