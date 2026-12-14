# -*- coding: utf-8 -*-
"""오디오 편집기 패널의 레이아웃 구성 (audio_editor/panel.py에서 분리).

모든 함수의 첫 인자는 AudioEditorPanel 인스턴스다. 위젯은 패널에 직접
생성하고 시그널은 패널 메서드에 연결하므로 동작은 기존 _build_ui와 동일하다.
본문은 HEAD(panel.py)에서 기계적으로 이동했으며 self -> p 치환만 적용했다.
"""
import pyqtgraph as pg
from PySide6.QtCore import Qt, QTimer
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton, QSlider,
    QProgressBar, QFrame, QComboBox, QCheckBox, QMenuBar, QWidget, QSizePolicy,
    QToolTip,
)

from .subtitle_lane import _SubtitleLane
from .waveform import _SelectablePlot


def build_ui(p):
    layout = QVBoxLayout(p)
    layout.setSpacing(6)
    layout.setContentsMargins(0, 0, 0, 0)

    # 두 트랙 함께 선택 체크박스 (메뉴바에서 참조하므로 먼저 생성)
    p.chk_link_selection = QCheckBox("두 트랙 함께 선택")
    p.chk_link_selection.setToolTip(
        "체크하면 한 트랙을 드래그할 때 반주와 보컬이 같은 구간으로 선택됩니다.")
    p.chk_link_selection.toggled.connect(p._on_link_toggled)

    # ── 메뉴바 (상단) ──
    menubar = QMenuBar(p)
    menubar.setStyleSheet(
        "QMenuBar { background: #F8FAFC; border-bottom: 1px solid #E2E8F0; padding: 2px; }"
        "QMenuBar::item { padding: 4px 12px; border-radius: 4px; }"
        "QMenuBar::item:selected { background-color: #E2E8F0; }"
        "QMenuBar::item:pressed { background-color: #CBD5E1; }"
        "QMenu { padding: 4px; }"
        "QMenu::item { padding: 6px 28px; margin: 2px 0; }"
        "QMenu::item:selected { background-color: #DBEAFE; color: #1E3A8A; }"
        "QMenu::item:pressed { background-color: #BFDBFE; }"
    )
    layout.addWidget(menubar)
    p.menu_bar = menubar

    # 파일 메뉴
    file_menu = menubar.addMenu("파일(F)")
    act_open1 = file_menu.addAction("보컬 열기(O)")
    act_open1.triggered.connect(lambda: p.open_track(1))
    act_open2 = file_menu.addAction("반주 열기(O)")
    act_open2.triggered.connect(lambda: p.open_track(2))
    file_menu.addSeparator()
    act_save1 = file_menu.addAction("보컬(1번) 저장(S)")
    act_save1.triggered.connect(lambda: p.save_track(1))
    act_save2 = file_menu.addAction("반주(2번) 저장(S)")
    act_save2.triggered.connect(lambda: p.save_track(2))
    act_save_both = file_menu.addAction("두 트랙 따로 저장(B)")
    act_save_both.triggered.connect(p.save_both_tracks)
    file_menu.addSeparator()
    act_exit = file_menu.addAction("종료(X)")
    act_exit.triggered.connect(p.close)

    # 편집 메뉴
    edit_menu = menubar.addMenu("편집(E)")
    act_copy = edit_menu.addAction("복사(C)")
    act_copy.setShortcut("Ctrl+C")
    act_copy.triggered.connect(p.copy_selection)
    act_paste = edit_menu.addAction("붙여넣기(V)")
    act_paste.setShortcut("Ctrl+V")
    act_paste.triggered.connect(p.paste_clipboard)
    act_cut = edit_menu.addAction("잘라내기(T)")
    act_cut.setShortcut("Ctrl+X")
    act_cut.triggered.connect(p.trim_delete)
    act_mute = edit_menu.addAction("음소거(Del)")
    act_mute.setShortcut("Del")
    act_mute.triggered.connect(p.delete_selection_silence)
    act_undo = edit_menu.addAction("되돌리기(Z)")
    act_undo.setShortcut("Ctrl+Z")
    act_undo.triggered.connect(p.undo)

    edit_menu.addSeparator()
    act_load_lrc = edit_menu.addAction("LRC 불러오기")
    act_load_lrc.triggered.connect(p.load_lrc)
    act_save_lrc = edit_menu.addAction("LRC 저장")
    act_save_lrc.triggered.connect(p.save_lrc)

    # 보기 메뉴
    view_menu = menubar.addMenu("보기(V)")
    act_link = view_menu.addAction("두 트랙 함께 선택(L)")
    act_link.setCheckable(True)
    act_link.setChecked(p.chk_link_selection.isChecked())
    act_link.triggered.connect(
        lambda checked: p.chk_link_selection.setChecked(checked)
    )

    # 도움말 메뉴
    help_menu = menubar.addMenu("도움말(H)")
    act_help = help_menu.addAction("사용 방법")
    act_help.setShortcut("F1")
    act_help.triggered.connect(p._show_help)

    # 상단 툴바
    p.toolbar_frame = QFrame()
    toolbar = QHBoxLayout(p.toolbar_frame)
    toolbar.setContentsMargins(0, 0, 0, 0)
    btn_open1 = QPushButton("보컬 열기")
    btn_open1.clicked.connect(lambda: p.open_track(1))
    btn_open1.setProperty("secondary", True)
    toolbar.addWidget(btn_open1)
    btn_open2 = QPushButton("반주 불러오기")
    btn_open2.clicked.connect(lambda: p.open_track(2))
    btn_open2.setProperty("secondary", True)
    toolbar.addWidget(btn_open2)
    p.btn_open_instrumental = btn_open2
    toolbar.addSpacing(12)
    btn_play = QPushButton("▶ 재생")
    btn_play.clicked.connect(lambda: p.play_current())
    btn_play.setProperty("success", True)
    toolbar.addWidget(btn_play)
    btn_stop = QPushButton("■ 정지")
    btn_stop.clicked.connect(p.stop_playback)
    btn_stop.setProperty("secondary", True)
    toolbar.addWidget(btn_stop)
    toolbar.addSpacing(12)

    # 편집 버튼들 (남기기 ~ 믹스 저장)을 상단 툴바로 이동
    p.progress = QProgressBar()
    p.progress.setRange(0, 0)
    p.progress.setFixedWidth(72)
    p.progress.setVisible(False)
    toolbar.addWidget(p.progress)

    btn_keep = QPushButton("선택 구간만 남기기")
    btn_keep.setToolTip("선택 구간만 남기기")
    btn_keep.clicked.connect(p.trim_keep)
    btn_keep.setProperty("success", True)
    btn_keep.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_keep.setMinimumWidth(30)
    toolbar.addWidget(btn_keep, 1)
    btn_export = QPushButton("구간 내보내기")
    btn_export.setToolTip("선택 구간을 새 오디오 파일로 내보내기")
    btn_export.clicked.connect(p.trim_export_selected)
    btn_export.setProperty("success", True)
    btn_export.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_export.setMinimumWidth(30)
    toolbar.addWidget(btn_export, 1)
    btn_norm = QPushButton("정규화")
    btn_norm.setToolTip("볼륨 최대치에 맞춰 정규화")
    btn_norm.clicked.connect(p.normalize_track)
    btn_norm.setProperty("success", True)
    btn_norm.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_norm.setMinimumWidth(30)
    toolbar.addWidget(btn_norm, 1)
    btn_fade = QPushButton("페이드")
    btn_fade.setToolTip("페이드 인/아웃 적용")
    btn_fade.clicked.connect(p.fade_in_out)
    btn_fade.setProperty("success", True)
    btn_fade.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_fade.setMinimumWidth(30)
    toolbar.addWidget(btn_fade, 1)
    btn_loop = QPushButton("구간 반복")
    btn_loop.setToolTip("선택 구간 반복 재생")
    btn_loop.clicked.connect(p.loop_play)
    btn_loop.setProperty("success", True)
    btn_loop.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_loop.setMinimumWidth(30)
    toolbar.addWidget(btn_loop, 1)
    btn_mix = QPushButton("믹스 미리보기")
    btn_mix.setToolTip("반주와 보컬 믹싱 미리보기")
    btn_mix.clicked.connect(p.mix_tracks)
    btn_mix.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_mix.setMinimumWidth(30)
    toolbar.addWidget(btn_mix, 1)

    btn_save_res = QPushButton("믹스 미리보기 저장")
    btn_save_res.setToolTip("미리듣기용 파일입니다. 반주/보컬은 위의 트랙별 저장 버튼을 사용하세요.")
    btn_save_res.clicked.connect(p.save_result)
    btn_save_res.setProperty("secondary", True)
    btn_save_res.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_save_res.setMinimumWidth(30)
    toolbar.addWidget(btn_save_res, 1)

    p.status = QLabel("")
    toolbar.addWidget(p.status)
    layout.addWidget(p.toolbar_frame)
    p._top_toolbar = toolbar
    p._compact_duplicate_controls = (btn_open1, btn_open2)
    p.btn_open_vocal = btn_open1

    # 재생 슬라이더와 시간 표기는 파형 그래프 아래로 이동 (아래에서 추가)
    p.time_label = QLabel("0.00 / 0.00")
    p.time_label.setProperty("textColor", "secondary")
    p.time_label.setStyleSheet("font-weight:700; font-size:14px;")
    p.play_slider = QSlider(Qt.Horizontal)
    p.play_slider.setRange(0, 1000)
    p.play_slider.setValue(0)
    p.play_slider.sliderMoved.connect(p._on_slider_moved)

    p._compact_transport_controls = (btn_play, btn_stop, p.time_label, p.status)
    p.trim_buttons = (
        btn_keep, btn_export, btn_norm, btn_fade, btn_loop,
        btn_mix, btn_save_res,
    )


# (이하 _build_ui 계속: 파형 + 트랙 헤더 그리드)
    grid = QGridLayout()
    grid.setHorizontalSpacing(6)
    grid.setVerticalSpacing(4)
    grid.setColumnStretch(1, 1)

    p.plot1 = _SelectablePlot()
    p.plot1.setToolTip("클릭: 재생 위치 이동. 마우스 드래그: 구간 선택. Ctrl + 휠: 확대/축소")
    p.plot2 = _SelectablePlot()
    p.plot2.setToolTip("클릭: 재생 위치 이동. 마우스 드래그: 구간 선택. Ctrl + 휠: 확대/축소")
    p.plot3 = _SelectablePlot()
    p.plot3.setToolTip("클릭: 재생 위치 이동. 마우스 드래그: 구간 선택. Ctrl + 휠: 확대/축소")
    for plot in (p.plot1, p.plot2, p.plot3):
        plot.mouse_pressed_x.connect(p._on_mouse_pressed_x)
        plot.mouse_moved_x.connect(p._on_mouse_moved_x)
        plot.mouse_released.connect(p._on_mouse_released_x)
        plot.delete_requested.connect(p.delete_selection_silence)
        plot.undo_requested.connect(p.undo)
        plot.selection_adjust_requested.connect(
            lambda delta, adjust_end: (
                p._adjust_selection_end if adjust_end
                else p._adjust_selection_start
            )(delta)
        )
    # pyqtgraph의 setXLink는 두 플롯의 화면 위치 차이를 보정하며 범위를 밀어서
    # 시작점이 어긋나므로, X축 범위를 그대로 복사해 동기화한다.
    p._syncing_x = False
    for plot in (p.plot1, p.plot2, p.plot3):
        plot.getViewBox().sigXRangeChanged.connect(
            lambda *_, src=plot: p._sync_x_range(src)
        )

    p._setup_plot(p.plot1, "#99f6e4", "#0f172a")
    p._setup_plot(p.plot2, "#bfdbfe", "#0f172a")
    p._setup_plot(p.plot3, "#ddd6fe", "#0f172a")

    p.header1, p.vol1, p.mute1, p.solo1, p.info1, p.height1, _ = p._make_track_header(
        "보컬 (Track 1)", "#99f6e4", "#0f766e", show_info=False)
    p.header2, p.vol2, p.mute2, p.solo2, p.info2, p.height2, p.close2 = p._make_track_header(
        "반주 (Track 2)", "#bfdbfe", "#1d4ed8", show_info=False, closable=True)
    p.header3, p.vol3, p.mute3, p.solo3, p.info3, p.height3, p.close3 = p._make_track_header(
        "믹싱 미리보기", "#ddd6fe", "#6d28d9", closable=True)
    # 닫기 버트 연결
    if p.close2 is not None:
        p.close2.clicked.connect(lambda: p._close_track(2))
    if p.close3 is not None:
        p.close3.clicked.connect(lambda: p._close_track(3))
    p.vol3.setEnabled(False)
    p.mute3.setEnabled(False)
    p.solo3.setEnabled(False)

    # 트랙 높이 슬라이더와 플롯 높이 연결
    def _apply_plot_height(plot, v):
        plot.setFixedHeight(v)
        if hasattr(p, "_update_compact_panel_height"):
            p._update_compact_panel_height()
    p.height1.valueChanged.connect(lambda v: _apply_plot_height(p.plot1, v))
    p.height2.valueChanged.connect(lambda v: _apply_plot_height(p.plot2, v))
    p.height3.valueChanged.connect(lambda v: _apply_plot_height(p.plot3, v))
    # 슬라이더 기본값을 파형의 기본 높이로 적용한다.
    # (고정 높이: 창이 커져도 파형은 슬라이더 설정 높이대로 유지.)
    for plot, height in ((p.plot1, p.height1), (p.plot2, p.height2),
                         (p.plot3, p.height3)):
        plot.setFixedHeight(height.value())

    # 볼륨/M/S 변경 시 재생 중이면 현재 위치에서 다시 믹싱해 반영
    p._mix_timer = QTimer(p)
    p._mix_timer.setSingleShot(True)
    p._mix_timer.setInterval(250)
    p._mix_timer.timeout.connect(p._apply_live_mix)
    for w in (p.vol1, p.vol2):
        w.valueChanged.connect(lambda _: p._mix_timer.start())
    for w in (p.mute1, p.mute2, p.solo1, p.solo2):
        w.toggled.connect(lambda _: p._apply_live_mix())

    # 파형 아래 자막 레인 (LRC를 불러오면 표시)
    p.sub_lane = _SubtitleLane(p.plot1)
    p.sub_lane.changed = p._on_lrc_moved
    p.sub_lane.line_clicked.connect(p.subtitle_clicked.emit)

    # 드래그 중 메인 창 LRC 편집창으로 약 50ms 간격(throttle)으로 전달한다.
    import time
    p._lrc_live_last_emit = 0.0

    def _emit_lrc_live_throttled(*_):
        now = time.monotonic()
        if now - p._lrc_live_last_emit >= 0.05:
            p._lrc_live_last_emit = now
            p._emit_lrc_live()
    p.sub_lane.moved = _emit_lrc_live_throttled
    p.plot1.getViewBox().sigXRangeChanged.connect(lambda *_: p.sub_lane.update())

    grid.addWidget(p.header1, 0, 0)
    _c0 = QWidget()
    _v0 = QVBoxLayout(_c0)
    _v0.setContentsMargins(0, 0, 0, 0)
    _v0.setSpacing(2)
    _v0.addWidget(p.plot1, 1)
    _v0.addWidget(p.sub_lane, 0)
    grid.addWidget(_c0, 0, 1)
    grid.addWidget(p.header2, 1, 0)
    grid.addWidget(p.plot2, 1, 1)
    grid.addWidget(p.header3, 2, 0)
    grid.addWidget(p.plot3, 2, 1)
    grid.setRowStretch(0, 1)
    grid.setRowStretch(1, 1)
    grid.setRowStretch(2, 0)
    p._grid = grid
    layout.addLayout(grid, 1)
    p.plot3.setVisible(False)
    p.header3.setVisible(False)
    # 2번 트랙(반주)은 기본 숨김 — 데이터가 불러와질 때만 표시한다.
    p.plot2.setVisible(False)
    p.header2.setVisible(False)
    p._grid.setRowStretch(1, 0)

    # 재생 슬라이더와 시간 표기를 '두 트랙 함께 선택' 체크박스 우측에 배치한다.
    # (아래에서 target_row에 추가)

    # 선택 구간 (region)
    p.region1 = pg.LinearRegionItem([0, 1], brush=(59, 130, 246, 70), pen=pg.mkPen("#1d4ed8", width=1))
    p.region2 = pg.LinearRegionItem([0, 1], brush=(59, 130, 246, 70), pen=pg.mkPen("#1d4ed8", width=1))
    p.region3 = pg.LinearRegionItem([0, 1], brush=(59, 130, 246, 70), pen=pg.mkPen("#1d4ed8", width=1))
    p.plot1.addItem(p.region1)
    p.plot2.addItem(p.region2)
    p.plot3.addItem(p.region3)

    # 클릭 지점 세로선 (핀포인트 커서)
    p.cursor1 = pg.InfiniteLine(pos=0, angle=90, pen=pg.mkPen("#dc2626", width=2, style=Qt.DashLine),
                                   markers=[("^", 0, 10)])
    p.cursor2 = pg.InfiniteLine(pos=0, angle=90, pen=pg.mkPen("#dc2626", width=2, style=Qt.DashLine),
                                   markers=[("^", 0, 10)])
    p.cursor3 = pg.InfiniteLine(pos=0, angle=90, pen=pg.mkPen("#dc2626", width=2, style=Qt.DashLine),
                                   markers=[("^", 0, 10)])
    p.plot1.addItem(p.cursor1)
    p.plot2.addItem(p.cursor2)
    p.plot3.addItem(p.cursor3)

    # 재생 위치 세로선 (플레이헤드)
    p.playhead1 = pg.InfiniteLine(pos=0, angle=90, pen=pg.mkPen("#fbbf24", width=2),
                                     markers=[("^", 0, 12)])
    p.playhead2 = pg.InfiniteLine(pos=0, angle=90, pen=pg.mkPen("#fbbf24", width=2),
                                     markers=[("^", 0, 12)])
    p.playhead3 = pg.InfiniteLine(pos=0, angle=90, pen=pg.mkPen("#fbbf24", width=2),
                                     markers=[("^", 0, 12)])
    p.plot1.addItem(p.playhead1)
    p.plot2.addItem(p.playhead2)
    p.plot3.addItem(p.playhead3)

    # 파형 위에 항상 보이도록 그리기 순서를 올린다.
    for reg in (p.region1, p.region2, p.region3):
        reg.setZValue(5)
        reg.setMovable(False)  # 선택은 마우스 드래그 핸들러가 직접 처리
    for cur in (p.cursor1, p.cursor2, p.cursor3):
        cur.setZValue(20)
    for ph in (p.playhead1, p.playhead2, p.playhead3):
        ph.setZValue(30)

    p.region1.sigRegionChanged.connect(lambda: p._on_region_changed(p.region1))
    p.region2.sigRegionChanged.connect(lambda: p._on_region_changed(p.region2))
    p.region3.sigRegionChanged.connect(lambda: p._on_region_changed(p.region3))

    # 편집 대상 선택
    target_row = QHBoxLayout()
    # 편집 대상 트랙 선택 UI는 화면에서 숨기고,
    # 편집 대상은 파형을 클릭하거나 '두 트랙 함께 선택'으로 정한다.
    p._target_label = QLabel("편집 대상 트랙:")
    p._target_label.setVisible(False)
    target_row.addWidget(p._target_label)
    p.combo_target = QComboBox()
    p.combo_target.addItems(["보컬 (1번)", "반주 (2번)"])
    p.combo_target.currentIndexChanged.connect(p._on_target_changed)
    p.combo_target.setVisible(False)
    target_row.addWidget(p.combo_target)
    target_row.addWidget(p.chk_link_selection)
    target_row.addWidget(p.play_slider, 1)
    target_row.addWidget(p.time_label)
    p._target_row = target_row
    target_row.addStretch(1)
    p.lbl_selection = QLabel("선택 구간: 드래그로 선택하세요")
    p.lbl_selection.setProperty("accent", True)
    p.lbl_selection.setStyleSheet("font-size: 14px; font-weight: bold; padding: 4px;")
    p.lbl_selection.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    target_row.addWidget(p.lbl_selection)
    layout.addLayout(target_row)

    # (편집 버튼들은 상단 툴바로 이동됨)
    layout.addStretch(0)

    # 마우스로 파형 드래그 선택
    p._selecting = False
    p._sel_start = 0.0

    # 초기 편집 대상 트랙 강조
    p._update_target_highlight()




def insert_denoise_before_keep(p, btn_denoise):
    """잡음 제거 버튼을 툴바에서 '선택 구간만 남기기' 버튼 앞에 배치한다."""
    from PySide6.QtWidgets import QSizePolicy
    btn_denoise.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
    btn_denoise.setMinimumWidth(30)
    idx = p._top_toolbar.indexOf(p.trim_buttons[0])  # btn_keep
    if idx < 0:
        idx = p._top_toolbar.count()
    p._top_toolbar.insertWidget(idx, btn_denoise, 1)



def set_waveforms_visible(p, visible):
    """파형 그래프(트랙)만 숨기고/표시한다. 툴바·target_row·체크박스는 항상 유지한다."""
    p._waveforms_visible = visible
    # 1번 트랙(보컬)은 파형 표시 ON 시 항상 표시
    p.plot1.setVisible(visible)
    p.header1.setVisible(visible)
    # 2번 트랙은 데이터가 불러와진 경우에만 표시
    if visible:
        p.plot2.setVisible(p.track2 is not None)
        p.header2.setVisible(p.track2 is not None)
    else:
        p.plot2.setVisible(False)
        p.header2.setVisible(False)
    # 3번 트랙은 믹싱 결과가 있는 경우에만 표시
    if visible:
        p.plot3.setVisible(p.result is not None)
        p.header3.setVisible(p.result is not None)
    else:
        p.plot3.setVisible(False)
        p.header3.setVisible(False)
    # 자막 레인도 파형과 함께 숨긴다.
    if hasattr(p, 'sub_lane'):
        p.sub_lane.setVisible(visible and p.sub_lane.isVisible())
    # 행 스트레치 조정
    p._grid.setRowStretch(0, 1 if visible else 0)
    p._grid.setRowStretch(1, 1 if (visible and p.track2 is not None) else 0)
    p._grid.setRowStretch(2, 0)
    if hasattr(p, "_update_compact_panel_height"):
        p._update_compact_panel_height()



def insert_waveform_checkbox(p, chk_waveform_visible):
    """'파형 표시' 체크박스를 '두 트랙 함께 선택' 바로 왼쪽에 배치한다."""
    idx = p._target_row.indexOf(p.chk_link_selection)
    if idx < 0:
        idx = p._target_row.count()
    p._target_row.insertWidget(idx, chk_waveform_visible)



def insert_play_stop_controls(p, btn_play_toggle, btn_stop, btn_loop):
    """재생/정지/구간 반복 버튼을 슬라이더 왼쪽에 순서대로 배치한다."""
    p._top_toolbar.removeWidget(btn_loop)
    idx = p._target_row.indexOf(p.play_slider)
    if idx < 0:
        idx = p._target_row.count()
    p._target_row.insertWidget(idx, btn_play_toggle)
    p._target_row.insertWidget(idx + 1, btn_stop)
    p._target_row.insertWidget(idx + 2, btn_loop)



def insert_speed_color_controls(p, speed_label, speed_combo, color_label, color_combo):
    """속도/색상 컨트롤을 target_row의 스트레치 앞(슬라이더/시간 라벨 우측)에 배치한다."""
    # lbl_selection(선택 구간 라벨) 바로 앞에 삽입한다.
    idx = p._target_row.indexOf(p.lbl_selection)
    if idx < 0:
        idx = p._target_row.count()
    for widget in (speed_label, speed_combo, color_label, color_combo):
        p._target_row.insertWidget(idx, widget)
        idx += 1



def take_toolbar(p):
    """툴바 프레임을 패널에서 분리하여 반환한다 (karaoke_gui에서 상단에 배치용)."""
    if p.toolbar_frame is not None and p.toolbar_frame.parent() is not None:
        parent_layout = p.toolbar_frame.parent().layout()
        if parent_layout is not None:
            parent_layout.removeWidget(p.toolbar_frame)
    p.toolbar_frame.setParent(None)
    return p.toolbar_frame



def setup_plot(p, plot, bg, wave_pen):
    plot.setBackground(bg)
    plot.showGrid(x=True, y=True, alpha=0.25)
    plot.setMinimumHeight(40)
    # 마우스 왼쪽 드래그는 화면 이동(pan)이 아니라 구간 선택에만 쓴다.
    plot.setMouseEnabled(x=False, y=False)
    plot.wave_pen = wave_pen
    plot.getAxis("left").setPen(pg.mkPen("#334155"))
    plot.getAxis("bottom").setPen(pg.mkPen("#334155"))



def make_track_header(p, title, bg, accent, show_info=True, closable=False):
    frame = QFrame()
    frame.setStyleSheet(
        f"QFrame {{ background: {bg}; border: 1px solid {accent}; border-radius: 6px; }}")
    frame.setFixedWidth(119)
    v = QVBoxLayout(frame)
    v.setContentsMargins(6, 6, 6, 6)
    v.setSpacing(3)

    # 제목 행 (제목 + 닫기 버튼)
    title_row = QHBoxLayout()
    title_row.setContentsMargins(0, 0, 0, 0)
    name = QLabel(title)
    name.setStyleSheet(f"color: {accent}; font-weight: 700; border: none;")
    title_row.addWidget(name)
    title_row.addStretch(1)
    close_btn = None
    if closable:
        close_btn = QPushButton("✕")
        close_btn.setFixedSize(20, 20)
        close_btn.setToolTip("이 트랙 닫기 (숨기기)")
        close_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #64748B; font-weight: 700; "
            "border: none; padding: 0; min-height: 20px; }"
            "QPushButton:hover { color: #DC2626; background: #FEE2E2; border-radius: 4px; }"
        )
        title_row.addWidget(close_btn)
        p._close_buttons = getattr(p, "_close_buttons", {})
        p._close_buttons[title] = close_btn
    v.addLayout(title_row)

    buttons_row = QHBoxLayout()
    buttons_row.setSpacing(4)
    mute = QPushButton("M")
    mute.setCheckable(True)
    mute.setFixedSize(28, 24)
    mute.setToolTip("M: 이 트랙 음소거")
    mute.setStyleSheet(
        "QPushButton { background: #E5E7EB; color: #111827; font-weight: 700; "
        "border: none; padding: 0; min-height: 24px; }"
        "QPushButton:checked { background: #DC2626; color: white; }"
        "QPushButton:hover { background: #D1D5DB; }"
    )
    buttons_row.addWidget(mute)
    solo = QPushButton("S")
    solo.setCheckable(True)
    solo.setFixedSize(28, 24)
    solo.setToolTip("S: 이 트랙만 재생 (다른 트랙 음소거)")
    solo.setStyleSheet(
        "QPushButton { background: #E5E7EB; color: #111827; font-weight: 700; "
        "border: none; padding: 0; min-height: 24px; }"
        "QPushButton:checked { background: #F59E0B; color: #111827; }"
        "QPushButton:hover { background: #D1D5DB; }"
    )
    buttons_row.addWidget(solo)
    buttons_row.addStretch(1)
    v.addLayout(buttons_row)

    volume_row = QHBoxLayout()
    volume_row.setSpacing(4)
    icon = QLabel("🔊")
    icon.setStyleSheet("border: none;")
    volume_row.addWidget(icon)
    vol = QSlider(Qt.Horizontal)
    vol.setObjectName("trackVolumeSlider")
    vol.setRange(0, 100)
    vol.setValue(100)
    vol.setFixedHeight(20)
    vol.setAccessibleName(f"{title} 볼륨")
    vol.setToolTip(str(vol.value()))

    def update_volume_tooltip(value):
        vol.setToolTip(str(value))
        if vol.isSliderDown() or vol.hasFocus():
            QToolTip.showText(QCursor.pos(), str(value), vol)

    vol.valueChanged.connect(update_volume_tooltip)
    vol.sliderMoved.connect(update_volume_tooltip)
    vol.sliderReleased.connect(QToolTip.hideText)
    volume_row.addWidget(vol, 1)
    v.addLayout(volume_row)

    height_row = QHBoxLayout()
    height_row.setSpacing(4)
    height_label = QLabel("높이")
    height_label.setStyleSheet("border: none;")
    height_row.addWidget(height_label)
    # 트랙 높이 조절 슬라이더
    height = QSlider(Qt.Horizontal)
    height.setObjectName("trackHeightSlider")
    height.setRange(50, 400)
    height.setValue(140)
    height.setFixedHeight(20)
    height.setToolTip("트랙 높이 조절")
    height.setAccessibleName(f"{title} 트랙 높이")
    height_row.addWidget(height, 1)
    v.addLayout(height_row)

    info = None
    if show_info:
        info = QLabel("(없음)")
        info.setProperty("textColor", "secondary")
        v.addWidget(info)
    close_btn = close_btn if closable else None
    return frame, vol, mute, solo, info, height, close_btn



def show_help(p):
    """도움말 다이얼로그를 표시한다."""
    from ui.help_dialog import HelpDialog
    HelpDialog(p).exec()

# ---------- 내부 헬퍼 ----------


def take_vocal_open_button(p):
    p._top_toolbar.removeWidget(p.btn_open_vocal)
    p.btn_open_vocal.setVisible(True)
    return p.btn_open_vocal



def take_instrumental_open_button(p):
    p._top_toolbar.removeWidget(p.btn_open_instrumental)
    p.btn_open_instrumental.setVisible(True)
    return p.btn_open_instrumental
