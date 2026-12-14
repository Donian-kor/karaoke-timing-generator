# -*- coding: utf-8 -*-
"""MV 영상 효과 편집 모달 다이얼로그 (2026-12-14 요청).

미리보기 위쪽 '효과 편집' 버튼으로 메인 창 중앙에 열린다.
카메라·시각화 효과(켄번즈 드리프트, 휘핑 팬, 줌 푸시인, 비트 스냅 줌,
화이트 플래시, 전체 모션 속도)를 슬라이더/체크박스로 편집하고,
변경 즉시 on_change 콜백으로 미리보기에 반영한다(저장은 '적용' 시).
값 범위는 core.mv_compositor._FX_NUM_RANGES와 일치시킨다.
"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog, QCheckBox, QGridLayout, QGroupBox, QHBoxLayout, QLabel,
    QPushButton, QSlider, QVBoxLayout,
)

from core.mv_compositor import EffectSettings


def _slider_row(grid: QGridLayout, row: int, label_text: str,
                slider: QSlider, value_label: QLabel):
    """라벨 + 슬라이더 + 값 라벨 한 행을 그리드에 배치한다."""
    name = QLabel(label_text)
    name.setStyleSheet("color: #334155; font-size: 12px;")
    value_label.setStyleSheet("color: #0f172a; font-size: 12px; font-weight: 700;")
    value_label.setFixedWidth(52)
    grid.addWidget(name, row, 0)
    grid.addWidget(slider, row, 1)
    grid.addWidget(value_label, row, 2)


class MvEffectDialog(QDialog):
    """효과 설정 편집 모달. get_effects()로 클램프 완료된 값을 받는다."""

    def __init__(self, effects: EffectSettings, parent=None, on_change=None):
        super().__init__(parent)
        self.setWindowTitle("영상 효과 편집")
        self._on_change = on_change
        self._syncing = False          # 위젯 초기화 중 콜백 폭주 방지
        self._build_ui(effects)

    # ---------- UI 조립 ----------
    def _make_slider(self, lo: int, hi: int, value: int) -> QSlider:
        s = QSlider(Qt.Horizontal)
        s.setRange(lo, hi)
        s.setValue(int(value))
        s.valueChanged.connect(self._on_widget_changed)
        return s

    def _build_ui(self, fx: EffectSettings):
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 12)
        root.setSpacing(8)

        intro = QLabel("장면 전환·비트 기반 카메라 모션을 편집합니다. "
                        "변경 즉시 미리보기에 반영되고, '적용'해야 저장됩니다.")
        intro.setStyleSheet("color: #64748b; font-size: 11px;")
        intro.setWordWrap(True)
        root.addWidget(intro)

        # ── 1. 켄번즈 드리프트(상시 좌우 흔들림) ─────────────────────
        g_drift = QGroupBox("켄번즈 드리프트 — 상시 좌우 흔들림")
        g_drift.setStyleSheet("QGroupBox { font-weight: 700; color: #334155; }"
                              "QGroupBox::title { subcontrol-position: top left; }")
        gd = QGridLayout(g_drift)
        self.chk_drift = QCheckBox("사용")
        self.chk_drift.setChecked(bool(fx.drift_enabled))
        self.chk_drift.toggled.connect(self._on_widget_changed)
        gd.addWidget(self.chk_drift, 0, 0, 1, 3)
        self.sl_drift_amp = self._make_slider(0, 100, int(round(fx.drift_amp_pct * 10)))
        self.lb_drift_amp = QLabel()
        _slider_row(gd, 1, "진폭", self.sl_drift_amp, self.lb_drift_amp)
        self.sl_drift_period = self._make_slider(30, 200, int(round(fx.drift_period_sec * 10)))
        self.lb_drift_period = QLabel()
        _slider_row(gd, 2, "주기", self.sl_drift_period, self.lb_drift_period)
        root.addWidget(g_drift)

        # ── 2. 휘핑 팬(장면 경계 수평 쏠림) ─────────────────────────
        g_whip = QGroupBox("휘핑 팬 — 장면 전환 시 좌우 쏠림")
        g_whip.setStyleSheet(g_drift.styleSheet())
        gw = QGridLayout(g_whip)
        self.chk_whip = QCheckBox("사용")
        self.chk_whip.setChecked(bool(fx.whip_enabled))
        self.chk_whip.toggled.connect(self._on_widget_changed)
        gw.addWidget(self.chk_whip, 0, 0, 1, 3)
        self.sl_whip_shift = self._make_slider(0, 200, int(round(fx.whip_shift_pct * 10)))
        self.lb_whip_shift = QLabel()
        _slider_row(gw, 1, "이동량", self.sl_whip_shift, self.lb_whip_shift)
        self.sl_whip_dur = self._make_slider(80, 600, int(fx.whip_duration_ms))
        self.lb_whip_dur = QLabel()
        _slider_row(gw, 2, "지속시간", self.sl_whip_dur, self.lb_whip_dur)
        root.addWidget(g_whip)

        # ── 3. 줌 푸시인 + 비트 스냅 줌 ────────────────────────────
        g_zoom = QGroupBox("줌 — 점진 확대와 비트 감지 줌")
        g_zoom.setStyleSheet(g_drift.styleSheet())
        gz = QGridLayout(g_zoom)
        self.chk_zoom = QCheckBox("장면별 푸시인")
        self.chk_zoom.setChecked(bool(fx.zoom_enabled))
        self.chk_zoom.toggled.connect(self._on_widget_changed)
        gz.addWidget(self.chk_zoom, 0, 0, 1, 3)
        self.sl_zoom_strength = self._make_slider(0, 200, int(round(fx.zoom_strength_pct)))
        self.lb_zoom_strength = QLabel()
        _slider_row(gz, 1, "강도", self.sl_zoom_strength, self.lb_zoom_strength)
        self.chk_snap = QCheckBox("비트 온셋 스냅 줌")
        self.chk_snap.setChecked(bool(fx.snap_zoom_enabled))
        self.chk_snap.toggled.connect(self._on_widget_changed)
        gz.addWidget(self.chk_snap, 2, 0, 1, 3)
        self.sl_snap_bump = self._make_slider(0, 200, int(round(fx.snap_bump_pct)))
        self.lb_snap_bump = QLabel()
        _slider_row(gz, 3, "럼프량", self.sl_snap_bump, self.lb_snap_bump)
        root.addWidget(g_zoom)

        # ── 4. 화이트 플래시 + 전체 모션 속도 ───────────────────────
        g_misc = QGroupBox("플래시 · 전체 속도")
        g_misc.setStyleSheet(g_drift.styleSheet())
        gm = QGridLayout(g_misc)
        self.chk_flash = QCheckBox("장면 전환 화이트 플래시")
        self.chk_flash.setChecked(bool(fx.flash_enabled))
        self.chk_flash.toggled.connect(self._on_widget_changed)
        gm.addWidget(self.chk_flash, 0, 0, 1, 3)
        self.sl_flash_alpha = self._make_slider(0, 30, int(round(fx.flash_alpha * 100)))
        self.lb_flash_alpha = QLabel()
        _slider_row(gm, 1, "알파", self.sl_flash_alpha, self.lb_flash_alpha)
        self.sl_speed = self._make_slider(50, 200, int(round(fx.motion_speed * 100)))
        self.lb_speed = QLabel()
        _slider_row(gm, 2, "모션 속도", self.sl_speed, self.lb_speed)
        root.addWidget(g_misc)

        # ── 하단 버튼 행 ───────────────────────────────────────────
        btn_row = QHBoxLayout()
        btn_defaults = QPushButton("기본값")
        btn_defaults.setFixedSize(72, 30)
        btn_defaults.setStyleSheet(
            "QPushButton { background-color: #64748b; color: white; font-weight: 700;"
            " border: none; border-radius: 4px; }"
            "QPushButton:hover { background-color: #475569; }")
        btn_defaults.clicked.connect(self._on_reset_defaults)
        btn_cancel = QPushButton("취소")
        btn_cancel.setFixedSize(72, 30)
        btn_cancel.setStyleSheet(
            "QPushButton { background-color: #e2e8f0; color: #334155; font-weight: 700;"
            " border: none; border-radius: 4px; }"
            "QPushButton:hover { background-color: #cbd5e1; }")
        btn_cancel.clicked.connect(self.reject)
        btn_apply = QPushButton("적용")
        btn_apply.setFixedSize(72, 30)
        btn_apply.setStyleSheet(
            "QPushButton { background-color: #059669; color: white; font-weight: 700;"
            " border: none; border-radius: 4px; }"
            "QPushButton:hover { background-color: #047857; }")
        btn_apply.setDefault(True)
        btn_apply.clicked.connect(self.accept)
        btn_row.addStretch(1)
        btn_row.addWidget(btn_defaults)
        btn_row.addWidget(btn_cancel)
        btn_row.addWidget(btn_apply)
        root.addLayout(btn_row)

        self._syncing = False
        self._refresh_labels()

    # ---------- 값 왕복 ----------
    def _on_widget_changed(self, *_):
        if self._syncing:
            return
        self._refresh_labels()
        if self._on_change is not None:
            try:
                self._on_change(self.get_effects())
            except Exception:
                pass   # 라이브 미리보기 실패가 모달 조작을 막지 않게 한다

    def _on_reset_defaults(self):
        defaults = EffectSettings()
        self._syncing = True
        self.chk_drift.setChecked(defaults.drift_enabled)
        self.sl_drift_amp.setValue(int(round(defaults.drift_amp_pct * 10)))
        self.sl_drift_period.setValue(int(round(defaults.drift_period_sec * 10)))
        self.chk_whip.setChecked(defaults.whip_enabled)
        self.sl_whip_shift.setValue(int(round(defaults.whip_shift_pct * 10)))
        self.sl_whip_dur.setValue(int(defaults.whip_duration_ms))
        self.chk_zoom.setChecked(defaults.zoom_enabled)
        self.sl_zoom_strength.setValue(int(round(defaults.zoom_strength_pct)))
        self.chk_snap.setChecked(defaults.snap_zoom_enabled)
        self.sl_snap_bump.setValue(int(round(defaults.snap_bump_pct)))
        self.chk_flash.setChecked(defaults.flash_enabled)
        self.sl_flash_alpha.setValue(int(round(defaults.flash_alpha * 100)))
        self.sl_speed.setValue(int(round(defaults.motion_speed * 100)))
        self._syncing = False
        self._refresh_labels()
        if self._on_change is not None:
            try:
                self._on_change(self.get_effects())
            except Exception:
                pass

    def get_effects(self) -> EffectSettings:
        """위젯 현재값 → 클램프 완료된 EffectSettings."""
        fx = EffectSettings(
            drift_enabled=self.chk_drift.isChecked(),
            drift_amp_pct=self.sl_drift_amp.value() / 10.0,
            drift_period_sec=self.sl_drift_period.value() / 10.0,
            whip_enabled=self.chk_whip.isChecked(),
            whip_shift_pct=self.sl_whip_shift.value() / 10.0,
            whip_duration_ms=self.sl_whip_dur.value(),
            zoom_enabled=self.chk_zoom.isChecked(),
            zoom_strength_pct=float(self.sl_zoom_strength.value()),
            snap_zoom_enabled=self.chk_snap.isChecked(),
            snap_bump_pct=float(self.sl_snap_bump.value()),
            flash_alpha=self.sl_flash_alpha.value() / 100.0,
            motion_speed=self.sl_speed.value() / 100.0,
        )
        return EffectSettings.from_dict(fx.to_dict())   # 범위 재검증 통과본 반환

    def _refresh_labels(self):
        self.lb_drift_amp.setText(f"{self.sl_drift_amp.value() / 10.0:.1f}%")
        self.lb_drift_period.setText(f"{self.sl_drift_period.value() / 10.0:.1f}초")
        self.lb_whip_shift.setText(f"{self.sl_whip_shift.value() / 10.0:.1f}%")
        self.lb_whip_dur.setText(f"{self.sl_whip_dur.value()}ms")
        self.lb_zoom_strength.setText(f"{self.sl_zoom_strength.value()}%")
        self.lb_snap_bump.setText(f"{self.sl_snap_bump.value()}%")
        self.lb_flash_alpha.setText(f"{self.sl_flash_alpha.value()}%")
        self.lb_speed.setText(f"x{self.sl_speed.value() / 100.0:.2f}")

    # ---------- 중앙 정렬 ----------
    def showEvent(self, event):
        super().showEvent(event)
        parent = self.parentWidget()
        if parent is not None:
            geo = parent.frameGeometry()
            self.adjustSize()
            self.move(geo.center().x() - self.width() // 2,
                      geo.center().y() - self.height() // 2)
