# -*- coding: utf-8 -*-
"""MV 내보내기 섹션 위젯 (기획서 v2 §6.5/§6.7).

사이드 탭 'MV 내보내기'에 배치된다. WYSIWYG 미리보기(mv_preview_widget)와
내보내기 설정(화면비/해상도/폰트/효과/커버)을 한 화면에 묶고,
설정 변경마다 settings_changed로 GUI에 알린다.

값 수집은 build_compositor_opts(sub_x, sub_y)가 담당하며, 자막 좌표는
미리보기에서 드래그된 값을 인자로 받는다(단일 진실 공급원: 미리보기 위젯).
"""

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QProgressBar, QPushButton, QSlider, QVBoxLayout, QWidget,
)

from core.mv_compositor import CompositorOpts
from ui.mv_preview_widget import MvPreviewWidget

# 화면비 프리셋 → (가로비, 세로비). 기본 16:9(기획서 FR-4).
ASPECT_PRESETS = (("16:9", 16, 9), ("9:16", 9, 16), ("1:1", 1, 1), ("4:5", 4, 5))

# 짧은 변 해상도 사다리(기획서 FR-4): 기본 1080.
RESOLUTION_LADDER = ((360, "360p"), (480, "480p"), (720, "720p"), (1080, "1080p"))

FONT_MIN, FONT_MAX, FONT_DEFAULT = 24, 72, 44   # 기획서 FR-5 (1920 기준 픽셀)

_COMBO_STYLE = (
    "QComboBox QAbstractItemView { background-color: #FFFFFF; color: #212121; "
    "selection-background-color: #DBEAFE; selection-color: #1E3A8A; border: none; }"
)


class ExportSection(QFrame):
    """MV 내보내기 섹션.

    시그널:
        export_clicked: MP4 내보내기 버튼 클릭
        cancel_clicked: 취소 버튼 클릭
        cover_browse_clicked: 커버 이미지 찾기 클릭
        clear_cover_clicked: 커버 제거 클릭
        settings_changed: 설정 위젯 값 변경(저장·미리보기 동기화 트리거)
    """

    export_clicked = Signal()
    cancel_clicked = Signal()
    cover_browse_clicked = Signal()
    clear_cover_clicked = Signal()
    settings_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("exportSection")
        self.setProperty("section", True)
        self._build_ui()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(8)

        # 경고 배너(LRC 싱크 아티팩트 의심 등). 기본 숨김.
        self.warning_label = QLabel("")
        self.warning_label.setWordWrap(True)
        self.warning_label.setVisible(False)
        self.warning_label.setStyleSheet(
            "background-color: #FEF3C7; color: #92400E; border: 1px solid #F59E0B; "
            "border-radius: 4px; padding: 6px 8px;")
        layout.addWidget(self.warning_label)

        # WYSIWYG 미리보기(상단, 최대 공간)
        self.mv_preview = MvPreviewWidget(self)
        layout.addWidget(self.mv_preview, 1)

        content = QWidget()
        content.setStyleSheet("background-color: transparent;")
        cl = QVBoxLayout(content)
        cl.setContentsMargins(0, 0, 0, 0)
        cl.setSpacing(8)

        # 행 1: 화면비 / 해상도 / 자막 폰트
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("화면비:"))
        self.aspect_combo = QComboBox()
        self.aspect_combo.setStyleSheet(_COMBO_STYLE)
        for label, _w, _h in ASPECT_PRESETS:
            self.aspect_combo.addItem(label)
        self.aspect_combo.setCurrentText("16:9")
        self.aspect_combo.setFixedWidth(80)
        self.aspect_combo.currentTextChanged.connect(lambda _: self.settings_changed.emit())
        row.addWidget(self.aspect_combo)

        row.addWidget(QLabel("해상도:"))
        self.resolution_combo = QComboBox()
        self.resolution_combo.setStyleSheet(_COMBO_STYLE)
        for short_side, label in RESOLUTION_LADDER:
            self.resolution_combo.addItem(label, short_side)
        self.resolution_combo.setCurrentText("1080p")
        self.resolution_combo.setFixedWidth(90)
        self.resolution_combo.currentIndexChanged.connect(lambda _: self.settings_changed.emit())
        row.addWidget(self.resolution_combo)

        row.addWidget(QLabel("자막 크기:"))
        self.font_slider = QSlider(Qt.Horizontal)
        self.font_slider.setRange(FONT_MIN, FONT_MAX)
        self.font_slider.setValue(FONT_DEFAULT)
        self.font_slider.setFixedWidth(140)
        self.font_slider.valueChanged.connect(self._on_font_changed)
        row.addWidget(self.font_slider)
        self.font_label = QLabel(f"{FONT_DEFAULT}px")
        self.font_label.setStyleSheet("color: #334155; font-size: 12px;")
        row.addWidget(self.font_label)
        row.addStretch(1)
        cl.addLayout(row)

        # 행 2: 효과 토글 (기본값 기획서 FR-6: 그레인/비네트/팔레트 ON, 레터박스 OFF)
        row = QHBoxLayout()
        row.setSpacing(12)
        self.chk_subs = QCheckBox("자막 표시")
        self.chk_subs.setChecked(True)
        self.chk_grain = QCheckBox("필름 그레인")
        self.chk_grain.setChecked(True)
        self.chk_vignette = QCheckBox("비네트")
        self.chk_vignette.setChecked(True)
        self.chk_palette = QCheckBox("팔레트 그라데이션")
        self.chk_palette.setChecked(True)
        self.chk_letterbox = QCheckBox("레터박스")
        self.chk_letterbox.setChecked(False)
        self.chk_sections = QCheckBox("장면 태그 표시")
        self.chk_sections.setChecked(False)
        for chk in (self.chk_subs, self.chk_grain, self.chk_vignette,
                    self.chk_palette, self.chk_letterbox, self.chk_sections):
            chk.toggled.connect(lambda _: self.settings_changed.emit())
            row.addWidget(chk)
        row.addStretch(1)
        cl.addLayout(row)

        # 행 3: 커버 이미지 + 메타데이터 제목
        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("커버 이미지:"))
        self.cover_edit = QLineEdit()
        self.cover_edit.setReadOnly(True)
        self.cover_edit.setPlaceholderText("없으면 팔레트 폴백(무채색 그라데이션) 사용")
        row.addWidget(self.cover_edit, 1)
        btn_cover_browse = QPushButton("찾기")
        btn_cover_browse.setProperty("secondary", True)
        btn_cover_browse.clicked.connect(lambda: self.cover_browse_clicked.emit())
        row.addWidget(btn_cover_browse)
        btn_cover_clear = QPushButton("지우기")
        btn_cover_clear.setProperty("secondary", True)
        btn_cover_clear.clicked.connect(lambda: self.clear_cover_clicked.emit())
        row.addWidget(btn_cover_clear)
        cl.addLayout(row)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("영상 제목:"))
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("비워두면 곡 이름 사용(MP4 메타데이터)")
        row.addWidget(self.title_edit, 1)
        cl.addLayout(row)

        # 행 4: 내보내기/취소 + 진행률
        row = QHBoxLayout()
        row.setSpacing(8)
        self.btn_export = QPushButton("🎬 MP4 내보내기")
        self.btn_export.setProperty("success", True)
        self.btn_export.setStyleSheet(
            "color: #111827; font-weight: 700; "
            "border: 1px solid #BDBDBD; border-radius: 4px; padding: 6px 14px;")
        self.btn_export.clicked.connect(lambda: self.export_clicked.emit())
        row.addWidget(self.btn_export)
        self.btn_cancel = QPushButton("취소")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setProperty("secondary", True)
        self.btn_cancel.clicked.connect(lambda: self.cancel_clicked.emit())
        row.addWidget(self.btn_cancel)
        row.addStretch(1)
        cl.addLayout(row)

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setVisible(False)
        cl.addWidget(self.progress_bar)
        self.status_label = QLabel("")
        self.status_label.setProperty("textColor", "secondary")
        self.status_label.setStyleSheet("color: #64748B; font-size: 12px;")
        cl.addWidget(self.status_label)

        layout.addWidget(content)

    def _on_font_changed(self, value: int):
        self.font_label.setText(f"{value}px")
        self.settings_changed.emit()

    # ---------- 값 수집/주입 ----------

    def build_compositor_opts(self, sub_x: float, sub_y: float) -> CompositorOpts:
        """현재 위젯 값 + 드래그된 자막 좌표로 렌더 옵션을 조립한다."""
        aspect_key = self.aspect_combo.currentText()
        short_side = self.resolution_combo.currentData() or 1080
        ratio = next(((w, h) for k, w, h in ASPECT_PRESETS if k == aspect_key), (16, 9))
        w_ratio, h_ratio = ratio
        if w_ratio >= h_ratio:
            width = max(2, round(short_side * w_ratio / h_ratio))
            height = short_side
        else:
            width = short_side
            height = max(2, round(short_side * h_ratio / w_ratio))
        return CompositorOpts(
            width=width, height=height, fps=30,
            subs_on=self.chk_subs.isChecked(),
            sub_x=float(sub_x), sub_y=float(sub_y),
            font_size=self.font_slider.value(),
            grain=self.chk_grain.isChecked(),
            vignette=self.chk_vignette.isChecked(),
            palette_gradient=self.chk_palette.isChecked(),
            letterbox=self.chk_letterbox.isChecked(),
            show_sections=self.chk_sections.isChecked(),
        )

    def get_cover_path(self) -> str:
        return self.cover_edit.text().strip()

    def set_cover_path(self, path: str) -> None:
        self.cover_edit.setText(path or "")

    def get_title(self) -> str:
        return self.title_edit.text().strip()

    def set_warnings(self, warnings) -> None:
        """LRC 경고 목록을 배너에 표시한다. 빈 목록이면 숨긴다."""
        if warnings:
            self.warning_label.setText("⚠ " + "\n".join(warnings))
            self.warning_label.setVisible(True)
        else:
            self.warning_label.setVisible(False)

    def set_progress(self, percent: int, status: str = "") -> None:
        self.progress_bar.setValue(max(0, min(100, int(percent))))
        if status:
            self.status_label.setText(status)

    def set_exporting(self, exporting: bool) -> None:
        self.btn_export.setEnabled(not exporting)
        self.btn_cancel.setEnabled(exporting)
        self.progress_bar.setVisible(exporting)
        if not exporting:
            self.progress_bar.setValue(0)

    def load_settings(self, data: dict) -> None:
        """저장된 설정(FR-9) 복원. 키 없으면 기본값 유지."""
        try:
            aspect = data.get("aspect")
            if aspect in {k for k, _w, _h in ASPECT_PRESETS}:
                self.aspect_combo.setCurrentText(aspect)
            short_side = data.get("short_side")
            idx = self.resolution_combo.findData(short_side)
            if idx >= 0:
                self.resolution_combo.setCurrentIndex(idx)
            font_size = data.get("font_size")
            if isinstance(font_size, int) and FONT_MIN <= font_size <= FONT_MAX:
                self.font_slider.setValue(font_size)
            for key, chk in (("subs_on", self.chk_subs), ("grain", self.chk_grain),
                             ("vignette", self.chk_vignette), ("palette_gradient", self.chk_palette),
                             ("letterbox", self.chk_letterbox), ("show_sections", self.chk_sections)):
                if key in data:
                    chk.setChecked(bool(data[key]))
            cover = data.get("cover_path")
            if isinstance(cover, str):
                self.set_cover_path(cover)
            title = data.get("title")
            if isinstance(title, str):
                self.title_edit.setText(title)
        except Exception:
            pass

    def collect_settings(self) -> dict:
        """저장용 현재 값. karaoke_gui._save_settings에 병합된다."""
        return {
            "aspect": self.aspect_combo.currentText(),
            "short_side": self.resolution_combo.currentData(),
            "font_size": self.font_slider.value(),
            "subs_on": self.chk_subs.isChecked(),
            "grain": self.chk_grain.isChecked(),
            "vignette": self.chk_vignette.isChecked(),
            "palette_gradient": self.chk_palette.isChecked(),
            "letterbox": self.chk_letterbox.isChecked(),
            "show_sections": self.chk_sections.isChecked(),
            "cover_path": self.get_cover_path(),
            "title": self.get_title(),
        }
