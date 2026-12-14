# -*- coding: utf-8 -*-
"""PySide6 기반 간단 오디오 편집기 (멀티트랙 파형).

Audacity처럼 보컬/반주 파형을 위아래로 분리해 보여주며,
구간 자르기, 잡음 제거, 믹싱을 처리합니다.
"""
import os
import numpy as np
import soundfile as sf

from PySide6 import QtCore
from PySide6.QtCore import Qt, QSettings, Signal, Slot
from PySide6.QtGui import QKeySequence
from PySide6.QtWidgets import QFileDialog, QMessageBox, QWidget
from PySide6.QtMultimedia import QMediaPlayer

from .lrc_text import build_lrc_text, fmt_lrc_ts, parse_lrc
from .track_ops import (
    align_pair, apply_fade_in_out, delete_range, insert_at, mute_range,
    normalize_peak, slice_range, time_range_to_samples, write_audio,
)
from . import ui_layout
from ui.design_tokens import DESIGN_TOKENS, _build_design_qss, _apply_design_system
from .playback_engine import PlaybackEngine
from .track_worker import _LoadTrackWorker, _MixWorker

import pyqtgraph as pg

# pyqtgraph 우클릭 메뉴(영어)를 한국어로 표시하기 위한 번역 사전
_PG_TRANSLATIONS = {
    "ViewBox options": "보기 옵션",
    "View All": "전체 보기",
    "axis": "축",
    "Mouse Mode": "마우스 모드",
    "3 button": "3버튼 (이동)",
    "1 button": "1버튼 (확대/축소)",
    "Link Axis:": "축 연결:",
    "Auto": "자동",
    "Manual": "수동",
    "Invert Axis": "축 뒤집기",
    "Mouse Enabled": "마우스 조작 사용",
    "Visible Data Only": "보이는 데이터만",
    "Auto Pan Only": "자동 이동만",
    "%": "%",
    "0": "0",
}

# ─── 디자인 토큰은 ui.design_tokens 에서 가져온다 ───
_PG_HTML_TRANSLATIONS = {
    "Links this axis with another view. When linked, both views will display the same data range.":
        "이 축을 다른 보기와 연결합니다. 연결되면 두 보기가 같은 데이터 범위를 표시합니다.",
    "Percent of data to be visible when auto-scaling. It may be useful to decrease this value for data with spiky noise.":
        "자동 크기 조정 시 보일 데이터의 비율입니다. 뾰족한 잡음이 있는 데이터에서는 이 값을 줄이면 좋습니다.",
    "Automatically resize this axis whenever the displayed data is changed.":
        "표시되는 데이터가 바뀔 때마다 이 축의 크기를 자동으로 조정합니다.",
    "Set the range for this axis manually. This disables automatic scaling. ":
        "이 축의 범위를 수동으로 설정합니다. 자동 크기 조정이 비활성화됩니다.",
    "Minimum value to display for this axis.":
        "이 축에 표시할 최소값입니다.",
    "Maximum value to display for this axis.":
        "이 축에 표시할 최대값입니다.",
    "Inverts the display of this axis. (+y points downward instead of upward)":
        "이 축의 표시를 뒤집습니다. (+y가 위가 아닌 아래를 가리킵니다)",
    "Enables mouse interaction (panning, scaling) for this axis.":
        "이 축에서 마우스 조작(이동, 확대/축소)을 사용합니다.",
    "When checked, the axis will only auto-scale to data that is visible along the orthogonal axis.":
        "체크하면 직교 축을 따라 보이는 데이터에 대해서만 자동 크기 조정합니다.",
    "When checked, the axis will automatically pan to center on the current data, but the scale along this axis will not change.":
        "체크하면 현재 데이터를 중심으로 자동 이동하지만, 이 축의 배율은 바뀌지 않습니다.",
}


def _pg_translate(context, text, disambiguation=None, n=-1):
    # HTML 포함 문자열은 태그를 보존한 채 안쪽 문장만 번역한다.
    base = text
    if base in _PG_TRANSLATIONS:
        return _PG_TRANSLATIONS[base]
    for eng, kor in _PG_HTML_TRANSLATIONS.items():
        if eng in base:
            base = base.replace(eng, kor)
            if base != text:
                return base
    return _orig_pg_translate(context, text, disambiguation, n)


# 원본 translate 보관
try:
    import pyqtgraph.graphicsItems.ViewBox.ViewBoxMenu as _vbm
    _orig_pg_translate = _vbm.translate
    _vbm.translate = _pg_translate
except Exception:
    _orig_pg_translate = QtCore.QCoreApplication.translate

# axisCtrl 템플릿은 QtCore.QCoreApplication.translate를 직접 호출하므로 클래스 메서드를 감싼다.
try:
    _orig_qt_translate = QtCore.QCoreApplication.translate
    QtCore.QCoreApplication.translate = staticmethod(_pg_translate)
except Exception:
    pass


def _to_mono(data):
    if data is None:
        return None
    if np.ndim(data) == 1:
        return data
    return data.mean(axis=1)


class AudioEditorPanel(QWidget):
    position_changed = Signal(float, float)
    lrc_updated = Signal(str)
    track_loaded = Signal(int, str)
    track_load_failed = Signal(int, str)
    playback_state_changed = Signal(object)
    subtitle_clicked = Signal(int, float)

    def __init__(self, parent=None):
        super().__init__(parent)

        # 트랙 데이터
        self.track1 = None   # 보컬
        self.sr1 = None
        self.path1 = None
        self.track2 = None   # 반주
        self.sr2 = None
        self.path2 = None
        self.result = None   # 믹싱 결과
        self.result_sr = None
        self._waveforms_visible = True
        self._curves = {}    # 플롯별 파형 커브 (clear() 대신 이것만 제거)

        self.history = []    # (which, data, sr)
        self._load_workers = {}
        self._load_request_ids = {1: 0, 2: 0}
        self._shutting_down = False
        self._playback_engine = PlaybackEngine(self)
        self._player = self._playback_engine.player
        self._playback_engine.position_changed.connect(self._on_position_changed)
        self._playback_engine.media_status_changed.connect(self._on_media_status)
        self._playback_engine.playback_state_changed.connect(
            lambda state: self.playback_state_changed.emit(state)
        )
        self._playback_engine.error_occurred.connect(
            lambda message: QMessageBox.critical(self, "오류", f"재생 준비 실패:\n{message}")
        )
        self._settings = QSettings("KaraokeTimingGenerator", "AudioEditor")
        self._syncing_region = False
        self._play_total_sec = 0.0
        self._timeline_total_sec = 0.0
        # 선택 영역을 트랙별로 관리한다.
        self._edit_track = 1      # 편집 대상 트랙 (1/2)
        self._play_track = 1      # 재생 시작점을 가져올 트랙 (1/2/3)

        # LRC 자막 데이터
        self.lrc_entries = []     # [{"start":초, "end":초, "text":자막}, ...]
        self.lrc_live_callback = None   # 드래그 중 메인 창 LRC 갱신용 콜백
        self._sel_track = 1       # 현재 드래그 중인 트랙
        self._clipboard = None    # 구간 복사/붙여넣기 클립보드
        self._loop_mode = False   # 선택 구간 반복 재생 모드
        self._loop_start = 0.0    # 반복 재생 구간 시작 위치 (원본 좌표)

        self.setStyleSheet(_build_design_qss() + "\n" + """
        QMenu { padding: 4px; }
        QMenu::item { padding: 6px 28px; margin: 2px 0; }
        QMenu::item:selected { background-color: #DBEAFE; color: #1E3A8A; }
        QMenu::item:pressed { background-color: #BFDBFE; }
        """)
        self._build_ui()

    # ---------- UI ----------
    def _build_ui(self):
        ui_layout.build_ui(self)

    def insert_denoise_before_keep(self, btn_denoise):
        return ui_layout.insert_denoise_before_keep(self, btn_denoise)

    def set_waveforms_visible(self, visible):
        ui_layout.set_waveforms_visible(self, visible)

    def insert_waveform_checkbox(self, chk_waveform_visible):
        ui_layout.insert_waveform_checkbox(self, chk_waveform_visible)

    def insert_play_stop_controls(self, btn_play_toggle, btn_stop, btn_loop):
        ui_layout.insert_play_stop_controls(self, btn_play_toggle, btn_stop, btn_loop)

    def insert_speed_color_controls(self, speed_label, speed_combo, color_label, color_combo):
        ui_layout.insert_speed_color_controls(self, speed_label, speed_combo, color_label, color_combo)

    def take_toolbar(self):
        return ui_layout.take_toolbar(self)

    def _setup_plot(self, plot, bg, wave_pen):
        ui_layout.setup_plot(self, plot, bg, wave_pen)

    def _make_track_header(self, title, bg, accent, show_info=True, closable=False):
        return ui_layout.make_track_header(self, title, bg, accent, show_info=show_info, closable=closable)

    def _show_help(self):
        ui_layout.show_help(self)

    # ---------- 내부 헬퍼 ----------
    def _region_for_track(self, track):
        if track == 1:
            return self.region1
        if track == 2:
            return self.region2
        return self.region3

    def _sync_regions(self, src):
        """'두 트랙 함께 선택'이 켜져 있을 때만 모든 트랙을 같게 맞춘다."""
        if self._syncing_region:
            return
        self._syncing_region = True
        r = src.getRegion()
        for reg in (self.region1, self.region2, self.region3):
            if reg is not src:
                reg.setRegion(r)
        self._syncing_region = False
        self._region_to_spins()

    def _on_region_changed(self, region):
        if self._syncing_region:
            return
        if self.chk_link_selection.isChecked():
            self._sync_regions(region)
        elif region is self._region_for_track(self._edit_track):
            self._region_to_spins()

    def _on_target_changed(self, idx):
        self._edit_track = 1 if idx == 0 else 2
        self._play_track = self._edit_track
        self._update_spin_ranges()
        self._region_to_spins()
        self._update_target_highlight()

    def _update_compact_panel_height(self):
        """compact 모드에서 패널 높이를 현재 콘텐츠 크기만큼으로 제한한다.

        파형 높이는 고정값이라 창이 커져도 늘어나지 않으며, 트랙 로딩/표시
        전환 때 호출하면 상한이 콘텐츠에 맞게 다시 잡힌다.
        """
        if not getattr(self, "_compact_mode", False):
            return
        lay = self.layout()
        if lay is None:
            return
        hint_h = lay.sizeHint().height()
        if hint_h > 0:
            self.setMaximumHeight(hint_h)
        self.updateGeometry()
        # 메인 화면 워크스페이스(상위)도 콘텐츠 크기만큼만 허용한다.
        # 세로 여유는 아래 가사/LRC 섹션이 흡수해야 하므로 상한을 함께 갱신한다.
        # (compact 호출 시점엔 패널이 메인 윈도우 직속일 수 있어 section 위젯만 허용)
        parent = self.parentWidget()
        if (parent is not None and parent.layout() is not None
                and parent.property("section")):
            parent_h = parent.layout().sizeHint().height()
            if parent_h > 0:
                parent.setMaximumHeight(parent_h)
            parent.updateGeometry()

    def set_compact_mode(self, compact=True):
        self._compact_mode = compact
        if not compact:
            self.setMaximumHeight(16777215)  # QWIDGETSIZE_MAX: 제한 해제
        self.menu_bar.setVisible(not compact)
        self.toolbar_frame.setVisible(not compact)
        self.play_slider.setVisible(True)
        self.time_label.setVisible(True)
        # 재생/정지/상태 라벨은 메인 툴바와 중복되므로 숨긴다.
        for control in (x for x in self._compact_transport_controls
                        if x not in (self.play_slider, self.time_label)):
            control.setVisible(not compact)
        for control in self._compact_duplicate_controls:
            control.setVisible(not compact)
        self._update_compact_panel_height()

    def take_vocal_open_button(self):
        return ui_layout.take_vocal_open_button(self)

    def take_instrumental_open_button(self):
        return ui_layout.take_instrumental_open_button(self)

    def _close_track(self, track):
        """트랙 2/3을 닫아(숨겨) 화면에서 제거한다."""
        if track == 2:
            self.track2 = None
            self.sr2 = None
            self.path2 = None
            if self.info2 is not None:
                self.info2.setText("(없음)")
            self.plot2.setVisible(False)
            self.header2.setVisible(False)
            self._grid.setRowStretch(1, 0)
            self.status.setText("2번 트랙을 닫았습니다.")
        elif track == 3:
            self.result = None
            self.result_sr = None
            self.plot3.setVisible(False)
            self.header3.setVisible(False)
            self._grid.setRowStretch(2, 0)
            self.status.setText("3번 트랙(믹싱 미리보기)을 닫았습니다.")
        self._update_compact_panel_height()

    def _update_target_highlight(self):
        """현재 편집 대상 트랙의 파형에 강조 테두리를 입힌다."""
        if self._edit_track == 1:
            self.plot1.setStyleSheet("border: 3px solid #EF4444; border-radius: 4px;")
            self.plot2.setStyleSheet("border: 3px solid #E2E8F0; border-radius: 4px;")
        else:
            self.plot1.setStyleSheet("border: 3px solid #E2E8F0; border-radius: 4px;")
            self.plot2.setStyleSheet("border: 3px solid #EF4444; border-radius: 4px;")
        self.plot1.style().unpolish(self.plot1)
        self.plot1.style().polish(self.plot1)
        self.plot2.style().unpolish(self.plot2)
        self.plot2.style().polish(self.plot2)

    def _on_link_toggled(self, checked):
        # 켜는 순간 현재 편집 트랙의 선택 구간을 두 트랙에 복사한다.
        if checked:
            self._sync_regions(self._region_for_track(self._edit_track))

    def _region_to_spins(self):
        r = self._region_for_track(self._edit_track).getRegion()
        self.lbl_selection.setText(f"{r[0]:.3f} ~ {r[1]:.3f} 초")

    def _current_track(self):
        idx = self.combo_target.currentIndex()  # 0: track1, 1: track2
        if idx == 0:
            return 1, self.track1, self.sr1
        return 2, self.track2, self.sr2

    def _set_track(self, which, data, sr, msg=""):
        if which == 1:
            self.track1 = np.asarray(data) if data is not None else None
            self.sr1 = int(sr) if sr is not None else None
            title = "보컬 (Track 1)"
            if self.path1:
                title = f"{os.path.basename(self.path1)}  —  {title}"
            self._plot_track(self.plot1, self.track1, self.sr1, title)
            if self.track1 is not None:
                dur = len(self.track1) / self.sr1
                self.region1.setRegion((0, min(1.0, dur)))
        else:
            self.track2 = np.asarray(data) if data is not None else None
            self.sr2 = int(sr) if sr is not None else None
            title = "반주 (Track 2)"
            if self.path2:
                title = f"{os.path.basename(self.path2)}  —  {title}"
            self._plot_track(self.plot2, self.track2, self.sr2, title)
            if self.track2 is not None:
                dur = len(self.track2) / self.sr2
                self.region2.setRegion((0, min(1.0, dur)))
                if self._waveforms_visible:
                    self.plot2.setVisible(True)
                    self.header2.setVisible(True)
                self._grid.setRowStretch(1, 1 if (self._waveforms_visible and self.track2 is not None) else 0)
            else:
                self.plot2.setVisible(False)
                self.header2.setVisible(False)
                self._grid.setRowStretch(1, 0)
        if msg:
            self.status.setText(msg)
        # 스핀박스 값이 실제 선택 영역과 일치하도록 맞춘다.
        self._region_to_spins()
        self._align_track_view()
        self._update_compact_panel_height()

    def _sync_x_range(self, src):
        """한 파형의 X축 범위를 나머지 파형 플롯에 그대로 복사한다."""
        if self._syncing_x:
            return
        x_min, x_max = src.getViewBox().viewRange()[0]
        self._syncing_x = True
        try:
            for plot in (self.plot1, self.plot2, self.plot3):
                if plot is src:
                    continue
                vb = plot.getViewBox()
                vb.enableAutoRange(axis="x", enable=False)
                vb.setXRange(x_min, x_max, padding=0)
        finally:
            self._syncing_x = False

    def _align_track_view(self):
        """두 파형 트랙이 같은 시작점(0초)에서 보이도록 X축을 전체 길이로 맞춘다."""
        total = 0.0
        for data, sr in ((self.track1, self.sr1), (self.track2, self.sr2)):
            if data is not None and sr:
                total = max(total, len(data) / sr)
        if total <= 0:
            return
        for plot in (self.plot1, self.plot2, self.plot3):
            plot.getViewBox().enableAutoRange(axis="x", enable=False)
        self.plot1.getViewBox().setXRange(0, total, padding=0)

    def _plot_track(self, plot, data, sr, title):
        # plot.clear()를 쓰면 핀포인트/선택 영역까지 지워지므로,
        # 이전 파형 커브만 골라서 제거한다.
        old = self._curves.pop(plot, None)
        if old is not None:
            plot.removeItem(old)
        if data is None:
            return
        y = _to_mono(data)
        n = len(y)
        if n > 200000:
            step = n // 200000
            y = y[::step]
            t = np.arange(len(y)) * step / sr
        else:
            t = np.arange(n) / sr
        curve = plot.plot(t, y, pen=pg.mkPen("#60a5fa", width=1))
        self._curves[plot] = curve
        plot.setTitle(title)

    def _update_spin_ranges(self):
        # 잡음 제거 구간 입력칸이 삭제되어 사용하지 않음
        pass

    def _push_history(self, which, data, sr):
        self.history.append((which, data.copy() if data is not None else None, sr))
        if len(self.history) > 20:
            self.history.pop(0)

    # ---------- 파일 ----------
    def open_track(self, which, path=None):
        if self._shutting_down:
            return
        if not path:
            last_dir = self._settings.value("last_open_dir", "")
            start = last_dir if last_dir else ""
            path, _ = QFileDialog.getOpenFileName(
                self, "오디오 파일 선택", start, "Audio Files (*.wav *.mp3 *.flac *.ogg *.m4a);;All Files (*)")
        if not path:
            return
        if path == getattr(self, f"path{which}"):
            return
        if path == getattr(self, f"_loading_path_{which}", None):
            return
        self._load_request_ids[which] += 1
        request_id = self._load_request_ids[which]
        setattr(self, f"_loading_path_{which}", path)
        if os.path.isdir(os.path.dirname(path)):
            self._settings.setValue("last_open_dir", os.path.dirname(path))
        self.progress.setVisible(True)
        worker = _LoadTrackWorker(path, which, request_id)
        self._load_workers[worker] = (which, request_id)
        worker.loaded.connect(self._on_track_loaded)
        worker.failed.connect(self._on_track_load_failed)
        worker.finished.connect(self._on_load_worker_finished)
        worker.start()

    @Slot(object, object, str, int, int)
    def _on_track_loaded(self, data, sr, path, which, request_id):
        if self._shutting_down or request_id != self._load_request_ids[which]:
            return
        setattr(self, f"_loading_path_{which}", None)
        if which == 1:
            self.path1 = path
        else:
            self.path2 = path
        self._set_track(which, data, sr, f"불러옴: {os.path.basename(path)}")
        self.track_loaded.emit(which, path)

    @Slot(str, int, int)
    def _on_track_load_failed(self, msg, which, request_id):
        if self._shutting_down or request_id != self._load_request_ids[which]:
            return
        setattr(self, f"_loading_path_{which}", None)
        self.track_load_failed.emit(which, msg)
        QMessageBox.critical(self, "오류", f"파일을 열 수 없습니다:\n{msg}")

    @Slot()
    def _on_load_worker_finished(self):
        self._load_workers.pop(self.sender(), None)
        self.progress.setVisible(bool(self._load_workers))

    def save_track(self, which):
        """1번(보컬) 또는 2번(반주) 트랙을 그대로 따로 저장한다."""
        if which == 1:
            data, sr, src_path, name = self.track1, self.sr1, self.path1, "보컬"
        else:
            data, sr, src_path, name = self.track2, self.sr2, self.path2, "반주"
        if data is None:
            QMessageBox.warning(self, "경고", f"{which}번 트랙({name})이 비어 있습니다.")
            return
        # 원본 파일명이 있으면 그것을 기준으로 기본 이름을 만든다.
        if src_path:
            base = os.path.splitext(os.path.basename(src_path))[0]
            default = f"{base}_편집.wav"
        else:
            default = f"{name}_편집.wav"
        last_dir = self._settings.value("last_save_dir", "")
        start_dir = last_dir if last_dir else (os.path.dirname(src_path) if src_path else "")
        start_path = os.path.join(start_dir, default) if start_dir else default
        path, _ = QFileDialog.getSaveFileName(
            self, f"{which}번 트랙({name}) 저장", start_path,
            "WAV (*.wav);;FLAC (*.flac);;MP3 (*.mp3);;OGG (*.ogg)")
        if not path:
            return
        if os.path.isdir(os.path.dirname(path)):
            self._settings.setValue("last_save_dir", os.path.dirname(path))
        try:
            write_audio(path, data, sr)
            self.status.setText(f"{which}번 트랙({name}) 저장 완료: {path}")
        except Exception as e:
            QMessageBox.critical(self, "오류", f"저장 실패:\n{e}")

    def save_both_tracks(self):
        """반주와 보컬을 하나로 합치지 않고 각각 별도 파일로 저장한다."""
        if self.track1 is None or self.track2 is None:
            QMessageBox.warning(self, "경고", "반주와 보컬을 모두 불러오세요.")
            return
        last_dir = self._settings.value("last_save_dir", "")
        folder = QFileDialog.getExistingDirectory(self, "두 트랙을 저장할 폴더 선택", last_dir)
        if not folder:
            return
        if os.path.isdir(folder):
            self._settings.setValue("last_save_dir", folder)
        targets = [
            (os.path.join(folder, "보컬_편집.wav"), self.track1, self.sr1),
            (os.path.join(folder, "반주_편집.wav"), self.track2, self.sr2),
        ]
        existing = [p for p, _, _ in targets if os.path.exists(p)]
        if existing:
            ret = QMessageBox.question(
                self, "덮어쓰기 확인",
                "같은 이름의 파일이 이미 있습니다. 덮어쓸까요?\n\n" + "\n".join(existing))
            if ret != QMessageBox.StandardButton.Yes:
                return
        try:
            for p, data, sr in targets:
                write_audio(p, data, sr)
        except Exception as e:
            QMessageBox.critical(self, "오류", f"저장 실패:\n{e}")
            return
        self.status.setText(f"두 트랙을 따로 저장했습니다: {folder}")
        QMessageBox.information(
            self, "완료",
            "반주와 보컬을 하나로 합치지 않고 각각 저장했습니다.\n\n"
            + "\n".join(p for p, _, _ in targets))

    def save_result(self):
        if self.result is None:
            QMessageBox.warning(self, "경고", "믹싱 미리보기가 없습니다. 먼저 '믹싱 미리보기 (1+2)'를 눌러주세요.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "믹스 미리보기 저장", "믹스_미리보기.wav", "WAV (*.wav);;FLAC (*.flac);;MP3 (*.mp3);;OGG (*.ogg)")
        if not path:
            return
        ext = os.path.splitext(path)[1].lower()
        if ext in (".mp3", ".ogg"):
            ret = QMessageBox.question(
                self, "손실 포맷 경고",
                "MP3/OGG는 손실 압축 포맷입니다. 음질 보존을 위해 WAV 또는 FLAC을 권장합니다.\n\n계속하시겠습니까?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
            if ret != QMessageBox.StandardButton.Yes:
                return
        try:
            write_audio(path, self.result, self.result_sr)
            self.status.setText(f"믹스 미리보기 저장 완료: {path}")
        except Exception as e:
            QMessageBox.critical(self, "오류", f"저장 실패:\n{e}")

    # ---------- 재생 ----------
    def _align_pair(self, d1, sr1, d2, sr2):
        """두 트랙의 샘플레이트/채널/길이를 맞춘다 (track_ops.align_pair 위임)."""
        return align_pair(d1, sr1, d2, sr2)

    def _build_playback_data(self):
        """현재 트랙 상태(볼륨/M/S 포함)로 재생용 오디오를 만든다.

        '두 트랙 함께 선택' 체크박스가 체크되어 있으면 두 트랙을 믹싱하고,
        체크 해제 시 선택된 트랙만 재생한다.
        """
        link = getattr(self, "chk_link_selection", None)
        mix_both = link is not None and link.isChecked()

        if mix_both and self.track1 is not None and self.track2 is not None:
            d1, d2, sr = self._align_pair(self.track1, self.sr1, self.track2, self.sr2)
            solo1 = self.solo1.isChecked()
            solo2 = self.solo2.isChecked()
            v1 = 0.0 if (self.mute1.isChecked() or (solo2 and not solo1)) else self.vol1.value() / 100.0
            v2 = 0.0 if (self.mute2.isChecked() or (solo1 and not solo2)) else self.vol2.value() / 100.0
            mixed = d1 * v1 + d2 * v2
            peak = np.max(np.abs(mixed)) if mixed.size else 1.0
            if peak > 0.99:
                mixed = mixed * (0.99 / peak)
            return mixed.astype(np.float32), sr

        # 체크 해제 시: 선택된 트랙만 재생
        which = getattr(self, "_edit_track", 1)
        if which == 1 and self.track1 is not None:
            v = 0.0 if self.mute1.isChecked() else self.vol1.value() / 100.0
            return (self.track1 * v).astype(np.float32), self.sr1
        if which == 2 and self.track2 is not None:
            v = 0.0 if self.mute2.isChecked() else self.vol2.value() / 100.0
            return (self.track2 * v).astype(np.float32), self.sr2

        # fallback: 로드된 트랙 중 하나
        if self.track1 is not None:
            v = 0.0 if self.mute1.isChecked() else self.vol1.value() / 100.0
            return (self.track1 * v).astype(np.float32), self.sr1
        if self.track2 is not None:
            v = 0.0 if self.mute2.isChecked() else self.vol2.value() / 100.0
            return (self.track2 * v).astype(np.float32), self.sr2
        if self.result is not None:
            return self.result, self.result_sr
        return None, None

    def play_current(self, start_sec=None):
        data, sr = self._build_playback_data()
        if data is None:
            QMessageBox.information(self, "정보", "재생할 트랙이 없습니다.")
            return
        self._loop_mode = False
        self._loop_start = 0.0
        self._play_total_sec = len(data) / sr
        self._timeline_total_sec = self._play_total_sec
        # 선택 구간이 있으면 그 시작점에서, 없으면 핀포인트 위치에서 재생 시작
        r = self._region_for_track(self._play_track).getRegion()
        if start_sec is not None:
            start = float(start_sec)
        elif r[1] - r[0] > 0.05:
            start = float(r[0])
        else:
            start = float(self.cursor1.pos().x())
        start = max(0.0, min(start, max(0.0, self._play_total_sec - 0.01)))
        self._playback_engine.play(data, sr, start)
        self.status.setText(f"재생 중... ({start:.2f}초부터)")

    def _apply_live_mix(self):
        """재생 중 볼륨/M/S가 바뀌면 현재 위치에서 다시 재생한다."""
        if self._player is None:
            return
        from PySide6.QtMultimedia import QMediaPlayer
        if self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            pos = self._player.position() / 1000.0
            if self._loop_mode:
                self.loop_play(start_sec=pos)
            else:
                self.play_current(start_sec=pos)

    def set_lrc_text(self, text):
        """메인 창에서 넘겨준 LRC 텍스트를 자막 레인에 표시한다."""
        self._set_lrc_entries(parse_lrc(text))

    def _set_lrc_entries(self, entries):
        self.lrc_entries = entries
        if hasattr(self, "sub_lane"):
            self.sub_lane.set_entries(entries)
            self._update_subtitles()

    def load_lrc(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "LRC 파일 불러오기", "", "LRC Files (*.lrc);;All Files (*)")
        if not path:
            return
        try:
            with open(path, encoding="utf-8") as f:
                text = f.read()
        except Exception as e:
            QMessageBox.warning(self, "오류", f"LRC 파일을 읽을 수 없습니다:\n{e}")
            return
        self._set_lrc_entries(parse_lrc(text))
        self.lrc_updated.emit(text)
        self.status.setText(f"LRC 로드: {len(self.lrc_entries)}개 자막")

    def _emit_lrc_live(self):
        """드래그 중 바뀐 LRC를 메인 창에 실시간으로 넘긴다."""
        text = build_lrc_text(self.lrc_entries)
        if text:
            self.lrc_updated.emit(text)
            if callable(self.lrc_live_callback):
                self.lrc_live_callback(text)

    def save_lrc(self):
        if not self.lrc_entries:
            QMessageBox.information(self, "정보", "저장할 LRC가 없습니다.")
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "LRC 파일 저장", "", "LRC Files (*.lrc);;All Files (*)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(build_lrc_text(self.lrc_entries))
            QMessageBox.information(self, "완료", f"LRC가 저장되었습니다:\n{path}")
        except Exception as e:
            QMessageBox.warning(self, "오류", f"저장 실패:\n{e}")

    def _update_subtitles(self, position_sec=None):
        """현재 재생 위치를 자막 레인에 반영한다."""
        if not hasattr(self, "sub_lane"):
            return
        if position_sec is None:
            position_sec = self._player.position() / 1000.0 if self._player else 0.0
            if self._loop_mode:
                position_sec += self._loop_start
        self.sub_lane.set_playhead(float(position_sec))

    def _on_lrc_moved(self, index, word_index=-1):
        """자막 줄/단어를 드래그해 시간이 바뀌면 상태 표시줄에 알린다."""
        if not (0 <= index < len(self.lrc_entries)):
            return
        e = self.lrc_entries[index]
        words = e.get("words") or []
        if 0 <= word_index < len(words):
            w = words[word_index]
            self.status.setText(f"단어 이동: {w['start']:.2f}초  {w['text']}")
        else:
            self.status.setText(f"자막 줄 이동: {e['start']:.2f}초  {e['text']}")
        self._emit_lrc_live()

    def _on_position_changed(self, pos_ms):
        if self._play_total_sec <= 0:
            return
        position_sec = pos_ms / 1000.0
        if self._loop_mode:
            position_sec += self._loop_start
        timeline_total_sec = self._timeline_total_sec or self._play_total_sec
        # 슬라이더 갱신 (사용자가 드래그 중이 아닐 때)
        if not self.play_slider.isSliderDown():
            slider_value = int(position_sec / timeline_total_sec * 1000)
            self.play_slider.blockSignals(True)
            self.play_slider.setValue(max(0, min(1000, slider_value)))
            self.play_slider.blockSignals(False)
        # 플레이헤드 갱신
        for ph in (self.playhead1, self.playhead2, self.playhead3):
            ph.setPos(position_sec)
        # 플레이헤드가 화면 밖으로 나가면 파형을 자동으로 따라간다 (auto-pan)
        try:
            vb = self.plot1.getViewBox()
            x_min, x_max = vb.viewRange()[0]
            if position_sec < x_min or position_sec > x_max:
                span = x_max - x_min
                new_min = max(0.0, position_sec - span * 0.3)
                vb.setXRange(new_min, new_min + span, padding=0)
        except Exception:
            pass
        self._update_subtitles(position_sec)
        # 시간 라벨 (LRC 편집과 동일한 mm:ss.cc 형식)
        self.time_label.setText(
            f"{fmt_lrc_ts(position_sec)} / {fmt_lrc_ts(timeline_total_sec)}"
        )
        self.position_changed.emit(position_sec, timeline_total_sec)

    def _on_media_status(self, status):
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self._loop_mode:
                self._player.setPosition(0)
                self._player.play()
            else:
                self.stop_playback()
                self.status.setText("재생 완료")

    def _on_slider_moved(self, value):
        timeline_total_sec = self._timeline_total_sec or self._play_total_sec
        if self._player is None or self._play_total_sec <= 0 or timeline_total_sec <= 0:
            return
        self.seek_to(value / 1000.0 * timeline_total_sec)

    @property
    def is_playing(self):
        return self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState

    @property
    def is_paused(self):
        return self._player.playbackState() == QMediaPlayer.PlaybackState.PausedState

    @property
    def position_seconds(self):
        position_sec = self._player.position() / 1000.0
        return position_sec + self._loop_start if self._loop_mode else position_sec

    def pause_playback(self):
        self._playback_engine.pause()

    def resume_playback(self):
        self._player.play()

    def seek_to(self, position_sec):
        target_sec = float(position_sec)
        if self._loop_mode:
            loop_end = self._loop_start + self._play_total_sec
            target_sec = min(max(self._loop_start, target_sec), loop_end)
            player_sec = target_sec - self._loop_start
        else:
            target_sec = min(max(0.0, target_sec), self._play_total_sec)
            player_sec = target_sec
        self._playback_engine.seek(player_sec * 1000.0)
        timeline_total_sec = self._timeline_total_sec or self._play_total_sec
        if timeline_total_sec > 0:
            slider_value = int(target_sec / timeline_total_sec * 1000)
            self.play_slider.blockSignals(True)
            self.play_slider.setValue(max(0, min(1000, slider_value)))
            self.play_slider.blockSignals(False)

    def set_playback_rate(self, rate):
        self._playback_engine.set_playback_rate(rate)

    def stop_playback(self):
        self._loop_mode = False
        self._loop_start = 0.0
        self._playback_engine.stop()
        self.play_slider.setValue(0)
        for ph in (self.playhead1, self.playhead2, self.playhead3):
            ph.setPos(0)
        timeline_total_sec = self._timeline_total_sec or self._play_total_sec
        zero = fmt_lrc_ts(0.0)
        self.time_label.setText(
            f"{zero} / {fmt_lrc_ts(timeline_total_sec)}" if timeline_total_sec
            else f"{zero} / {zero}"
        )
        self.status.setText("정지")
        self._update_subtitles(0.0)
        self.position_changed.emit(0.0, timeline_total_sec)

    # ---------- 마우스 선택 ----------
    def _track_for_plot(self, plot):
        if plot is self.plot1:
            return 1
        if plot is self.plot2:
            return 2
        return 3

    def _view_x_from_event(self, event):
        try:
            pos = event.pos() if hasattr(event, "pos") else None
            if pos is None:
                return None
            vb = self.plot1.getViewBox()
            pt = vb.mapSceneToView(pos)
            return float(pt.x())
        except Exception:
            return None

    def _on_mouse_pressed_x(self, x, plot=None):
        track = self._track_for_plot(plot) if plot is not None else self._edit_track
        
        # 불러오지 않은 트랙은 선택할 수 없다.
        if track == 1 and self.track1 is None:
            return
        if track == 2 and self.track2 is None:
            return
        
        self._sel_track = track
        self._selecting = True
        self._sel_start = x
        # 핀포인트(재생 시작 위치)는 모든 트랙에 표시한다.
        for c in (self.cursor1, self.cursor2, self.cursor3):
            c.setPos(x)
        duration = self._track_duration(track)
        playback_active = self.is_playing or self.is_paused
        if duration > 0 and not playback_active:
            if not self._loop_mode:
                self._timeline_total_sec = duration
            self._set_slider_position(x, self._timeline_total_sec or duration)
        if playback_active:
            self.seek_to(x)

        if track in (1, 2):
            # 드래그한 트랙을 편집 대상으로 맞춘다.
            self._edit_track = track
            self._play_track = track
            idx = 0 if track == 1 else 1
            if self.combo_target.currentIndex() != idx:
                self.combo_target.blockSignals(True)
                self.combo_target.setCurrentIndex(idx)
                self.combo_target.blockSignals(False)
                self._update_spin_ranges()
            self._update_target_highlight()
        else:
            self._play_track = 3

        # 선택 영역은 드래그한 트랙에만 만든다.
        region = self._region_for_track(track)
        region.setRegion((x, x))
        if self.chk_link_selection.isChecked():
            self._sync_regions(region)
        if track in (1, 2):
            self._region_to_spins()

    def _track_duration(self, track):
        if track in (1, 2) and self.chk_link_selection.isChecked():
            durations = [
                len(data) / sr
                for data, sr in ((self.track1, self.sr1), (self.track2, self.sr2))
                if data is not None and sr
            ]
            return max(durations, default=0.0)
        if track == 1 and self.track1 is not None and self.sr1:
            return len(self.track1) / self.sr1
        if track == 2 and self.track2 is not None and self.sr2:
            return len(self.track2) / self.sr2
        if track == 3 and self.result is not None and self.result_sr:
            return len(self.result) / self.result_sr
        return 0.0

    def _set_slider_position(self, position_sec, duration_sec):
        if duration_sec <= 0:
            return
        position_sec = max(0.0, min(float(position_sec), duration_sec))
        value = int(position_sec / duration_sec * 1000)
        self.play_slider.blockSignals(True)
        self.play_slider.setValue(max(0, min(1000, value)))
        self.play_slider.blockSignals(False)

    def _on_mouse_moved_x(self, x):
        if not self._selecting:
            return
        # X축은 가장 긴 트랙 기준으로 그려지므로, 짧은 트랙으로 드래그하면
        # 그 트랙 길이로 클램프한다 (빈 구간 선택 → 편집 시 트랙 통째 소실 방지).
        dur = self._track_duration(self._sel_track)
        if dur > 0:
            x = max(0.0, min(float(x), dur))
            self._sel_start = max(0.0, min(float(self._sel_start), dur))
        # 드래그 중에도 커서가 마우스를 따라간다.
        for c in (self.cursor1, self.cursor2, self.cursor3):
            c.setPos(x)
        lo = min(self._sel_start, x)
        hi = max(self._sel_start, x)
        # 드래그를 시작한 트랙의 선택 영역만 갱신한다.
        self._region_for_track(self._sel_track).setRegion((lo, hi))

    def _on_mouse_released_x(self):
        if not self._selecting:
            return
        self._selecting = False
        if self._sel_track in (1, 2):
            self._region_to_spins()

    # ---------- 편집 ----------
    def delete_selection_silence(self):
        """선택 구간을 음소거(0)로 바꾼다. 트랙 전체 길이는 그대로 유지한다."""
        # "두 트랙 함께 선택"이 켜져 있으면 반주/보컬 모두 음소거한다.
        targets = [1, 2] if self.chk_link_selection.isChecked() else [self.combo_target.currentIndex() + 1]
        r = self._region_for_track(targets[0]).getRegion()
        s, e = float(r[0]), float(r[1])
        if e <= s:
            QMessageBox.warning(self, "경고", "끝 시간이 시작 시간보다 커야 합니다.")
            return
        for which in targets:
            data = self.track1 if which == 1 else self.track2
            sr = self.sr1 if which == 1 else self.sr2
            if data is None:
                continue
            self._push_history(which, data, sr)
            i0, i1 = time_range_to_samples(s, e, sr, len(data))
            if i1 <= i0:
                continue
            new_data = mute_range(data, i0, i1)
            name = "보컬" if which == 1 else "반주"
            self._set_track(which, new_data, sr, f"{name} 구간 {s:.3f}~{e:.3f}초 음소거 (길이 {len(data)/sr:.2f}초 유지)")
        for which in targets:
            self._region_for_track(which).setRegion((s, e))
        self._region_to_spins()

    def trim_keep(self):
        which, data, sr = self._current_track()
        if data is None:
            return
        r = self._region_for_track(which).getRegion()
        s, e = float(r[0]), float(r[1])
        if e <= s:
            QMessageBox.warning(self, "경고", "끝 시간이 시작 시간보다 커야 합니다.")
            return
        i0, i1 = time_range_to_samples(s, e, sr, len(data))
        if i1 <= i0:
            # X축은 가장 긴 트랙 기준으로 그려지므로 선택이 이 트랙을 벗어날 수 있다.
            QMessageBox.warning(
                self, "경고",
                f"선택 구간이 현재 트랙 길이({len(data) / sr:.2f}초)를 벗어나 빈 결과가 됩니다.\n"
                "구간을 다시 지정하세요."
            )
            return
        self._push_history(which, data, sr)
        new_data = slice_range(data, i0, i1)
        self._set_track(which, new_data, sr, f"구간 {s:.3f}~{e:.3f}초만 남김")

    def trim_delete(self):
        which, data, sr = self._current_track()
        if data is None:
            return
        r = self._region_for_track(which).getRegion()
        s, e = float(r[0]), float(r[1])
        if e <= s:
            QMessageBox.warning(self, "경고", "끝 시간이 시작 시간보다 커야 합니다.")
            return
        self._push_history(which, data, sr)
        i0, i1 = time_range_to_samples(s, e, sr, len(data))
        if i1 <= i0:
            return
        # 잘라내기는 삭제하면서 선택 구간을 클립보드에도 복사한다.
        segment = slice_range(data, i0, i1)
        self._clipboard = (which, segment.copy(), sr)
        new_data = delete_range(data, i0, i1)
        self._set_track(which, new_data, sr, f"구간 {s:.3f}~{e:.3f}초 삭제 (클립보드에 복사됨)")

    def trim_export_selected(self):
        """선택 구간을 별도 오디오 파일로 내보낸다."""
        which, data, sr = self._current_track()
        if data is None:
            return
        r = self._region_for_track(which).getRegion()
        s, e = float(r[0]), float(r[1])
        if e <= s:
            QMessageBox.warning(self, "경고", "끝 시간이 시작 시간보다 커야 합니다.")
            return
        i0, i1 = time_range_to_samples(s, e, sr, len(data))
        if i1 <= i0:
            return
        segment = slice_range(data, i0, i1)
        # 원본 파일명 기준으로 기본 이름 생성
        src_path = self.path1 if which == 1 else self.path2
        name = "보컬" if which == 1 else "반주"
        if src_path:
            base = os.path.splitext(os.path.basename(src_path))[0]
            default = f"{base}_{name}_선택구간_{s:.3f}~{e:.3f}초.wav"
        else:
            default = f"{name}_선택구간_{s:.3f}~{e:.3f}초.wav"
        last_dir = self._settings.value("last_save_dir", "")
        start_path = os.path.join(last_dir, default) if last_dir else default
        path, _ = QFileDialog.getSaveFileName(
            self, "선택 구간 내보내기", start_path,
            "WAV (*.wav);;FLAC (*.flac);;MP3 (*.mp3);;OGG (*.ogg)")
        if not path:
            return
        if os.path.isdir(os.path.dirname(path)):
            self._settings.setValue("last_save_dir", os.path.dirname(path))
        try:
            sf.write(path, segment, sr)
            self.status.setText(f"선택 구간 내보내기 완료: {path} ({e-s:.3f}초)")
        except Exception as e:
            QMessageBox.critical(self, "오류", f"내보내기 실패:\n{e}")

    def normalize_track(self):
        """선택된 트랙의 전체 볼륨을 최대치가 0dB(1.0)에 가깝게 맞춘다."""
        which, data, sr = self._current_track()
        if data is None:
            return
        normalized, peak = normalize_peak(data)
        if peak <= 0 or peak >= 1.0:
            self.status.setText("정규화 필요 없음 (이미 무음 또는 최대치 도달)")
            return
        self._push_history(which, data, sr)
        self._set_track(which, normalized, sr, f"정규화 완료 (최대 볼륨 0dB로 맞춤)")

    def fade_in_out(self):
        """선택된 트랙 전체에 페이드 인(처음 1초)과 페이드 아웃(마지막 1초)을 적용한다."""
        which, data, sr = self._current_track()
        if data is None:
            return
        fade_sec = 1.0
        reason, faded = apply_fade_in_out(data, sr, fade_sec)
        if reason == "no_samples":
            return
        if reason == "too_short":
            QMessageBox.warning(self, "경고", "오디오가 너무 짧아 페이드를 적용할 수 없습니다.")
            return
        self._push_history(which, data, sr)
        self._set_track(which, faded, sr, f"페이드 인/아웃 완료 (각 {fade_sec}초)")

    def copy_selection(self):
        """선택 구간 데이터를 클립보드에 복사한다."""
        which, data, sr = self._current_track()
        if data is None:
            return
        r = self._region_for_track(which).getRegion()
        s, e = float(r[0]), float(r[1])
        if e <= s:
            QMessageBox.warning(self, "경고", "복사할 구간을 선택하세요.")
            return
        i0, i1 = time_range_to_samples(s, e, sr, len(data))
        if i1 <= i0:
            return
        segment = slice_range(data, i0, i1)
        self._clipboard = (which, segment.copy(), sr)
        name = "보컬" if which == 1 else "반주"
        self.status.setText(f"클립보드 복사: {name} {s:.3f}~{e:.3f}초 ({i1-i0} 샘플)")

    def paste_clipboard(self):
        """클립보드 데이터를 현재 선택 시작 위치에 삽입한다."""
        if self._clipboard is None:
            QMessageBox.warning(self, "경고", "클립보드에 복사한 구간이 없습니다.")
            return
        _, segment, sr = self._clipboard
        which, data, track_sr = self._current_track()
        if data is None:
            return
        if track_sr != sr:
            QMessageBox.warning(self, "경고", "샘플레이트가 달라 붙여넣을 수 없습니다.")
            return
        if np.ndim(data) != np.ndim(segment) or (
            np.ndim(data) == 2 and data.shape[1] != segment.shape[1]
        ):
            QMessageBox.warning(self, "경고", "채널 수가 달라 붙여넣을 수 없습니다.")
            return
        r = self._region_for_track(which).getRegion()
        insert_pos = float(r[0])
        i0 = max(0, min(int(round(insert_pos * track_sr)), len(data)))
        self._push_history(which, data, track_sr)
        new_data = insert_at(data, i0, segment)
        self._set_track(which, new_data, track_sr, f"클립보드 붙여넣기 ({len(segment)} 샘플 삽입)")

    def loop_play(self, start_sec=None):
        """선택 구간을 반복 재생한다 (두 트랙 동시 재생)."""
        which = self.combo_target.currentIndex() + 1
        # 두 트랙을 믹싱한 전체 재생 데이터를 먼저 만든다
        data, sr = self._build_playback_data()
        if data is None:
            QMessageBox.information(self, "정보", "반복 재생할 트랙이 없습니다.")
            return
        # 선택 구간은 대상 트랙의 타임라인을 기준으로 한다
        target_data = self.track1 if which == 1 else self.track2
        if target_data is None:
            QMessageBox.information(self, "정보", "반복 재생할 트랙이 없습니다.")
            return
        r = self._region_for_track(which).getRegion()
        s, e = float(r[0]), float(r[1])
        if e <= s:
            QMessageBox.warning(self, "경고", "반복 재생할 구간을 선택하세요.")
            return
        i0, i1 = time_range_to_samples(s, e, sr, len(data))
        if i1 <= i0:
            return
        segment = slice_range(data, i0, i1)
        self._loop_mode = True
        self._loop_start = s
        self._timeline_total_sec = len(data) / sr
        self._play_total_sec = len(segment) / sr
        segment_start = 0.0 if start_sec is None else float(start_sec)
        segment_start = min(max(0.0, segment_start), max(0.0, self._play_total_sec - 0.01))
        if not self._playback_engine.play(segment, sr, segment_start):
            self._loop_mode = False
            self._loop_start = 0.0
            return
        # 재생 시작 전 플레이헤드를 구간 시작 위치로 설정
        for ph in (self.playhead1, self.playhead2, self.playhead3):
            ph.setPos(s)
        self.status.setText(f"선택 구간 반복 재생 중... ({s:.3f}~{e:.3f}초)")

    def _adjust_selection_start(self, delta):
        """선택 구간 시작점을 delta초만큼 조정한다."""
        which = self.combo_target.currentIndex() + 1
        data = self.track1 if which == 1 else self.track2
        if data is None:
            return
        r = self._region_for_track(which).getRegion()
        s, e = float(r[0]), float(r[1])
        new_s = max(0.0, s + delta)
        if new_s >= e:
            return
        self._region_for_track(which).setRegion((new_s, e))
        self._region_to_spins()

    def _adjust_selection_end(self, delta):
        """선택 구간 끝점을 delta초만큼 조정한다."""
        which = self.combo_target.currentIndex() + 1
        data = self.track1 if which == 1 else self.track2
        sr = self.sr1 if which == 1 else self.sr2
        if data is None:
            return
        dur = len(data) / sr
        r = self._region_for_track(which).getRegion()
        s, e = float(r[0]), float(r[1])
        new_e = min(dur, e + delta)
        if new_e <= s:
            return
        self._region_for_track(which).setRegion((s, new_e))
        self._region_to_spins()

    def undo(self):
        if not self.history:
            self.status.setText("되돌릴 작업이 없습니다.")
            return
        which, data, sr = self.history.pop()
        self._set_track(which, data, sr, "되돌리기 완료")

    def open_denoise_dialog(self):
        """현재 트랙의 원본 파일을 대상으로 파일 기반 잡음 제거 창을 연다."""
        try:
            from audio_denoise import DenoiseDialog
        except Exception as e:
            QMessageBox.critical(self, "오류", f"잡음 제거 모듈을 불러올 수 없습니다:\n{e}")
            return
        dlg = DenoiseDialog(self)
        path = self.path1 if self._edit_track == 1 else self.path2
        if not path:
            path = self.path1 or self.path2
        if path and os.path.exists(path):
            dlg.set_input_path(path)
        dlg.exec()

    # ---------- 믹싱 ----------
    def mix_tracks(self):
        if self.track1 is None or self.track2 is None:
            QMessageBox.warning(self, "경고", "반주와 보 vocal을 모두 불러오세요.")
            return
        # 이미 믹싱 중이면 무시
        if getattr(self, "_mix_worker", None) is not None and self._mix_worker.isRunning():
            return
        # 볼륨/M/S 반영 (솔로가 켜져 있으면 반대 트랙은 묵음)
        solo1 = self.solo1.isChecked()
        solo2 = self.solo2.isChecked()
        v1 = 0.0 if (self.mute1.isChecked() or (solo2 and not solo1)) else self.vol1.value() / 100.0
        v2 = 0.0 if (self.mute2.isChecked() or (solo1 and not solo2)) else self.vol2.value() / 100.0
        self.status.setText("믹싱 중...")
        self.progress.setVisible(True)
        self._mix_worker = _MixWorker(self.track1, self.sr1, self.track2, self.sr2, v1, v2)
        self._mix_worker.finished.connect(self._on_mix_finished)
        self._mix_worker.failed.connect(self._on_mix_failed)
        self._mix_worker.start()

    def _on_mix_finished(self, mixed, sr):
        self.progress.setVisible(False)
        self.result = mixed
        self.result_sr = sr
        # 결과 플롯 표시 (미리보기 전용: 원본 track1/track2는 변경하지 않는다)
        self._plot_track(self.plot3, mixed, self.result_sr, "믹싱 미리보기 (저장용 아님)")
        self.plot3.setVisible(self._waveforms_visible)
        self.header3.setVisible(self._waveforms_visible)
        self._grid.setRowStretch(2, 1)
        self.info3.setText(f"길이 {len(mixed)/self.result_sr:.2f}초")
        self.status.setText("믹싱 완료 — 미리보기일 뿐, 원본 트랙은 그대로 유지됩니다")
        self._mix_worker = None

    def _on_mix_failed(self, msg):
        self.progress.setVisible(False)
        self.status.setText(f"믹싱 실패: {msg}")
        self._mix_worker = None

    def keyPressEvent(self, ev):
        """다이얼로그에 포커스가 있을 때도 Del/Ctrl+Z가 동작하도록 한다."""
        if ev.key() in (Qt.Key_Delete, Qt.Key_Backspace):
            self.delete_selection_silence()
            ev.accept()
            return
        if ev.matches(QKeySequence.StandardKey.Undo):
            self.undo()
            ev.accept()
            return
        super().keyPressEvent(ev)

    def shutdown(self):
        if self._shutting_down:
            return
        self._shutting_down = True
        for which in (1, 2):
            self._load_request_ids[which] += 1
            setattr(self, f"_loading_path_{which}", None)
        workers = list(self._load_workers)
        for worker in workers:
            worker.wait()
        self._load_workers.clear()
        # 믹싱 워커도 정리한다.
        mw = getattr(self, "_mix_worker", None)
        if mw is not None:
            mw.wait(5000)
            self._mix_worker = None
        self.progress.setVisible(False)
        self._playback_engine.cleanup()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
        event.accept()
