import os
import sys
import subprocess
import time
import difflib
import html
import sqlite3
import json
import shutil
import re
import ctypes
import glob
import numpy as np

from ui.design_tokens import DESIGN_TOKENS, _build_design_qss, _apply_design_system
from core.transcribe_worker import SERVER_URL, TranscribeWorker
from core.server_worker import ServerStartWorker, HealthCheckWorker
from core.lrc_parser import (
    fmt_ts, build_standard_lrc, build_enhanced_lrc,
    lrc_to_plain_text, parse_lrc_words, sync_plain_lrc_text,
)
from core.timing_offset import shift_ts, detect_audio_onset, get_first_word_timestamp
from core.ace_step_integration import load_ace_songs, get_lrc_for_song, apply_lrc_to_ace
from core.ace_step_mcp import is_studio_available
from core.system_monitor import SystemMonitorWorker
from core.lrc_scene import parse_lrc_to_scenes
from core.audio_features import compute_features
from core.mv_compositor import (
    DEFAULT_FILL_COLOR,
    DEFAULT_OUTLINE_COLOR,
    DEFAULT_UNFILLED_COLOR,
    CompositorOpts,
    EffectSettings,
)
from core.video_export import ExportOptions, sanitize_title
from core.export_worker import ExportWorker
# 무거운 UI 섹션 모듈(preview/settings/lyrics/export)은 각 _build_*_deferred에서
# 지연 임포트한다 — 셸-퍼스트 시작 경로를 단축하기 위함(시작 속도 개선 4차).
from ui.mv_effect_dialog import MvEffectDialog
from ui.lrc_highlighter import LrcHighlighter
from ui.help_dialog import HelpDialog
from ui.system_monitor_panel import SystemMonitorPanel


def _quiet_ffmpeg_noise():
    """Qt FFmpeg가 오디오 재생 시 띄우는 하드웨어 인코더 탐색 경고를 줄인다.

    AV1/H.264/HEVC MFT를 찾지 못했다는 메시지는 오디오 재생과 무관한
    경고이므로, 치명적 오류(AV_LOG_FATAL)만 콘솔에 남긴다.
    """
    if sys.platform != "win32":
        return
    try:
        import PySide6
        base = os.path.dirname(PySide6.__file__)
        for pattern in ("avutil-*.dll", "libavutil-*.dll"):
            matches = glob.glob(os.path.join(base, pattern))
            if matches:
                lib = ctypes.CDLL(matches[0])
                lib.av_log_set_level(8)  # AV_LOG_FATAL
                break
    except Exception:
        # 로그 수준 조정 실패는 앱 동작에 영향을 주지 않는다.
        pass


_quiet_ffmpeg_noise()

# requests/soundfile/AudioEditorPanel(pyqtgraph 체인)은 사용 시점에 지연 임포트한다:
# 앱 시작 크리티컬 패스에서 약 580ms를 차지했기 때문(2026-12-14 측정).
from PySide6.QtCore import QThread, Signal, Qt, QTimer, QEvent, QRegularExpression
from PySide6.QtWidgets import (
    QApplication, QWidget, QVBoxLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QFileDialog, QTextEdit, QProgressBar, QComboBox, QCheckBox, QMessageBox,
    QDialog, QSplitter, QColorDialog, QSpinBox, QSlider, QFrame, QMenuBar,
    QStackedWidget,
)
from PySide6.QtGui import QColor, QImage, QSyntaxHighlighter, QTextCharFormat, QTextCursor, QFont, QWheelEvent, QShortcut, QKeySequence
# AudioEditorPanel(pyqtgraph ~230ms 임포트 체인)은 _build_workspace_deferred에서 지연 임포트한다.

YUE_DATA_DIR = os.path.join(os.environ.get("LOCALAPPDATA", ""), "YuE2 Studio", "data")
YUE_MEDIA_DIR = os.path.join(YUE_DATA_DIR, "media")
SETTINGS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "settings.json")


class MainWindow(QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("로컬 노래방 타이밍 생성기 (stable-ts)")
        self.resize(1280, 840)
        self.server_proc = None
        self.worker = None
        self.result = None
        self._pending_generate = False
        self._last_standard = ""
        self._last_enhanced = ""
        self._pending_preview_path = None
        self._pending_play_start_sec = None   # 트랙 로드 대기 중 재생 시작점(MV 탭 스크럽 위치)
        # MV 영상 효과 설정(효과 편집 모달). 기본값=기존 상수 동작, settings.json에 저장.
        self._mv_effects = EffectSettings()
        self._mv_fx_live = None              # 모달 라이브 미리보기용 작업 사본
        self._gen_timer = None
        self._gen_start_time = None
        self._settings = self._load_settings()
        self._preview_parsed = []
        self._slider_dragging = False
        self._is_syncing = False
        self._lyrics_syncing = False
        self._loading_song = False
        self._last_highlight_block = None
        self._last_highlight_idx = -1
        self._server_stop_suppress = False
        self._restoring_mv = False   # MV 설정 복원 중 신호 연쇄 emit 가드
        self._lrc_before_edit = ""
        # LRC 미리보기 되돌리기/다시 실행 히스토리
        self._preview_undo_stack = []
        self._preview_redo_stack = []
        self._preview_last_text = ""
        self._preview_history_updating = False
        self._preview_history_timer = None
        # 자막 색 단일 진실 공급원: 메인 라벨·MV 미리보기·내보내기 MP4가 함께 읽는다.
        # 기본값은 MV 기획서 자막색(DEFAULT_*)과 동일하게 통일(2026-12-14 요청).
        self._color_state = self._settings.get("colors", {
            "current": DEFAULT_FILL_COLOR,
            "past": DEFAULT_FILL_COLOR,       # 채워진 단어(하이라이트) → MV fill_color
            "future": DEFAULT_UNFILLED_COLOR, # 미채움 단어 → MV unfilled_color
        })
        self._font_sizes = self._settings.get("font_sizes", {"lyrics": 13, "preview": 13})
        self._build_ui()
        # 전역 단축키: Ctrl+Space로 재생/일시정지 (텍스트 입력 중에도 동작)
        QShortcut(QKeySequence("Ctrl+Space"), self, self._on_play_toggle)
        # _load_ace_songs는 song_combo(가사 섹션 위젯)를 채우므로
        # _build_lyrics_section_deferred에서 호출한다.
        self._apply_settings_to_ui()

    def _load_settings(self):
        try:
            if os.path.exists(SETTINGS_PATH):
                with open(SETTINGS_PATH, encoding="utf-8") as f:
                    return json.load(f)
        except Exception:
            pass
        return {}

    def _save_settings(self):
        try:
            # MV 섹션은 _build_ui 후반에 생성되므로 hasattr 가드로 보호한다.
            mv_data = {}
            if hasattr(self, "export_section"):
                sub_x, sub_y = self.export_section.mv_preview.get_sub_position()
                mv_data = {**self.export_section.collect_settings(),
                           "sub_x": sub_x, "sub_y": sub_y,
                           "effects": self._mv_effects.to_dict()}
            data = {
                "transcription_engine": self.engine_combo.currentText(),
                "timing_engine": self.timing_combo.currentText(),
                "model": self.model_combo.currentText(),
                "compute_type": self.compute_combo.currentText().split()[0],
                "language": self.lang_combo.currentData(),
                "colors": dict(self._color_state),
                "font_sizes": dict(self._font_sizes),
                "window_size": [self.width(), self.height()],
                "splitter_sizes": self.vsplitter.sizes(),
                "waveform_visible": self.chk_waveform_visible.isChecked(),
                "audio_path": self.audio_edit.text().strip(),
                "lyrics_text": self.preview.toPlainText(),
                "mv": mv_data,
            }
            with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    _VRAM = {
        "tiny":     {"int8": 1, "float16": 1, "float32": 2},
        "base":     {"int8": 1, "float16": 1, "float32": 2},
        "small":    {"int8": 2, "float16": 3, "float32": 5},
        "medium":   {"int8": 3, "float16": 5, "float32": 8},
        "large-v3": {"int8": 6, "float16": 10, "float32": 20},
    }

    def _update_model_combo(self):
        engine = self.engine_combo.currentText()
        timing = self.timing_combo.currentText()
        prev_model = self.model_combo.currentText()
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        if engine == "Faster-Whisper":
            items = ["tiny", "base", "small", "medium", "large-v3"]
            self.model_combo.addItems(items)
            if prev_model in items:
                self.model_combo.setCurrentText(prev_model)
            else:
                self.model_combo.setCurrentText("large-v3")
            self.model_combo.setEnabled(True)
        elif engine.startswith("없음"):
            # 타이밍 엔진이 stable-ts면 Whisper 모델이 필요하다.
            if timing.startswith("stable"):
                items = ["tiny", "base", "small", "medium", "large-v3"]
                self.model_combo.addItems(items)
                if prev_model in items:
                    self.model_combo.setCurrentText(prev_model)
                else:
                    self.model_combo.setCurrentText("base")
                self.model_combo.setEnabled(True)
            else:
                # Qwen ForcedAligner는 고정 모델을 사용한다.
                self.model_combo.addItem("Qwen/Qwen3-ForcedAligner-0.6B")
                self.model_combo.setCurrentText("Qwen/Qwen3-ForcedAligner-0.6B")
                self.model_combo.setEnabled(False)
        else:
            items = ["Qwen/Qwen3-ASR-1.7B", "Qwen/Qwen3-ASR-0.6B"]
            self.model_combo.addItems(items)
            if prev_model in items:
                self.model_combo.setCurrentText(prev_model)
            else:
                self.model_combo.setCurrentText("Qwen/Qwen3-ASR-1.7B")
            self.model_combo.setEnabled(True)
        self.model_combo.blockSignals(False)
        self._update_compute_combo()

    def _update_compute_combo(self):
        model = self.model_combo.currentText()
        engine = self.engine_combo.currentText()
        timing = self.timing_combo.currentText()
        prev = self.compute_combo.currentText().split()[0] if self.compute_combo.currentText() else "float16"
        self.compute_combo.blockSignals(True)
        self.compute_combo.clear()
        if timing.startswith("stable") or engine == "Faster-Whisper":
            vram = self._VRAM.get(model, self._VRAM["large-v3"])
            for ct in ["int8", "float16", "float32"]:
                self.compute_combo.addItem(f"{ct} (VRAM ~{vram[ct]}GB)")
        else:
            for ct in ["float16", "float32", "bfloat16"]:
                self.compute_combo.addItem(ct)
        for i in range(self.compute_combo.count()):
            if self.compute_combo.itemText(i).startswith(prev):
                self.compute_combo.setCurrentIndex(i)
                break
        if self.compute_combo.currentIndex() < 0 and self.compute_combo.count():
            self.compute_combo.setCurrentIndex(0)
        fm = self.compute_combo.fontMetrics()
        need = max(fm.horizontalAdvance(self.compute_combo.itemText(i))
                   for i in range(self.compute_combo.count()))
        self.compute_combo.setFixedWidth(need + 44)
        self.compute_combo.blockSignals(False)

    @staticmethod
    def _engine_key(label):
        if label.startswith("Faster"):
            return "faster-whisper"
        if label.startswith("없음"):
            return "none"
        return "qwen-asr"

    @staticmethod
    def _timing_key(label):
        return "stable-ts" if label.startswith("stable") else "qwen-forced-aligner"

    def _apply_settings_to_ui(self):
        try:
            # 가사/LRC 입력창 복원은 가사 섹션과 함께 지연 조립한다
            # (_build_lyrics_section_deferred의 lyrics_text 복원 참조).
            window_size = self._settings.get("window_size")
            if isinstance(window_size, list) and len(window_size) == 2:
                self.resize(*window_size)
        except Exception:
            pass

    def _apply_mv_settings_deferred(self):
        """MV 내보내기 설정 복원(FR-9) + 초기 미리보기 갱신.

        export_section·audio_edit·preview가 모두 지연 조립된 뒤(_deferred_ui_setup
        말미)에 호출된다. 복원 중 콤보·슬라이더·체크박스 신호가 연쇄 emit되어
        렌더러가 매번 재구성되던 것을 차단하기 위해 _restoring_mv 가드로 묶고
        갱신을 1회로 통합한다(시작 시 _rebuild_renderer 최대 9회 → 1회).
        """
        mv = self._settings.get("mv")
        if isinstance(mv, dict):
            self._restoring_mv = True
            try:
                self.export_section.load_settings(mv)
                # 효과 편집 설정 복원(키 없으면 기본값 유지)
                self._mv_effects = EffectSettings.from_dict(mv.get("effects"))
                sub_x, sub_y = mv.get("sub_x"), mv.get("sub_y")
                if isinstance(sub_x, (int, float)) and isinstance(sub_y, (int, float)):
                    self.export_section.mv_preview.set_sub_position(
                        float(sub_x), float(sub_y), rebuild=False)
            finally:
                self._restoring_mv = False
        # 초기 미리보기 갱신 — 지연 조립 위젯이 모두 준비된 시점이라 안전하다.
        self._mv_initial_apply()

    def _apply_settings_section(self):
        """저장된 설정의 SettingsSection 위젯 부분 복원(_deferred_ui_setup에서 호출).

        셸-퍼스트 분리로 인해 설정 섹션이 첫 페인트 후 만들어지므로, 엔진/모델/
        언어/오디오 경로/스플리터 복원도 그 시점으로 이동한다(기존 순서 유지).
        """
        try:
            if "transcription_engine" in self._settings:
                self.engine_combo.setCurrentText(self._settings["transcription_engine"])
            if "timing_engine" in self._settings:
                self.timing_combo.setCurrentText(self._settings["timing_engine"])
            self._update_model_combo()
            if "model" in self._settings:
                self.model_combo.setCurrentText(self._settings["model"])
            self._update_compute_combo()
            if "compute_type" in self._settings:
                # 예전 설정에 "(VRAM ~10GB)"가 붙어 있어도 앞부분만 사용한다.
                ct = self._settings["compute_type"].split()[0]
                for i in range(self.compute_combo.count()):
                    if self.compute_combo.itemText(i).startswith(ct):
                        self.compute_combo.setCurrentIndex(i)
                        break
            if "language" in self._settings:
                idx = self.lang_combo.findData(self._settings["language"])
                if idx >= 0:
                    self.lang_combo.setCurrentIndex(idx)
            # 불러온 오디오 파일 경로 복원 (textChanged → _on_audio_path_changed → 자동 로드)
            audio_path = self._settings.get("audio_path")
            if isinstance(audio_path, str) and audio_path.strip():
                self.audio_edit.setText(audio_path.strip())
            splitter_sizes = self._settings.get("splitter_sizes")
            if isinstance(splitter_sizes, list) and len(splitter_sizes) == self.vsplitter.count():
                # 워크스페이스는 자연 높이를 넘지 않게 클램프 (여유는 가사 섹션으로)
                sizes = list(splitter_sizes)
                if sizes and isinstance(sizes[0], (int, float)) and sizes[0] > 0:
                    sizes[0] = min(int(sizes[0]), self._workspace_natural_height())
                self.vsplitter.setSizes(sizes)
        except Exception:
            pass

    def _build_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ── 메뉴바 ──
        menubar = QMenuBar(self)
        self.menu_bar = menubar

        file_menu = menubar.addMenu("파일(&F)")
        act_open = file_menu.addAction("보컬 열기", self.browse_audio)
        act_open.setShortcut("Ctrl+O")
        act_open2 = file_menu.addAction(
            "반주 열기", lambda: self.audio_editor_panel.open_track(2)
        )
        act_open2.setShortcut("Ctrl+Shift+O")
        file_menu.addSeparator()
        act_save1 = file_menu.addAction("보컬 저장", self._panel_action("save_track", 1))
        act_save1.setShortcut("Ctrl+S")
        act_save2 = file_menu.addAction("반주 저장", self._panel_action("save_track", 2))
        act_save2.setShortcut("Ctrl+Shift+S")
        act_save_both = file_menu.addAction(
            "분리 저장", self._panel_action("save_both_tracks")
        )
        act_save_both.setShortcut("Ctrl+Alt+S")
        act_save_res = file_menu.addAction("믹스 저장", self._panel_action("save_result"))
        act_save_res.setShortcut("Ctrl+M")
        file_menu.addSeparator()
        act_load_lrc = file_menu.addAction("LRC 불러오기", self._panel_action("load_lrc"))
        act_load_lrc.setShortcut("Ctrl+L")
        act_save_lrc = file_menu.addAction("LRC 저장", self._panel_action("save_lrc"))
        act_save_lrc.setShortcut("Ctrl+Shift+L")
        file_menu.addSeparator()
        act_exit = file_menu.addAction("종료", self.close)
        act_exit.setShortcut("Ctrl+Q")

        edit_menu = menubar.addMenu("편집(&E)")
        act_copy = edit_menu.addAction("복사", self._panel_action("copy_selection"))
        act_copy.setShortcut("Ctrl+C")
        act_paste = edit_menu.addAction("붙여넣기", self._panel_action("paste_clipboard"))
        act_paste.setShortcut("Ctrl+V")
        act_cut = edit_menu.addAction("잘라내기", self._panel_action("trim_delete"))
        act_cut.setShortcut("Ctrl+X")
        act_mute = edit_menu.addAction("선택 구간 음소거", self._panel_action("delete_selection_silence"))
        act_mute.setShortcut("Del")
        act_undo = edit_menu.addAction("되돌리기", self._panel_action("undo"))
        act_undo.setShortcut("Ctrl+Z")

        view_menu = menubar.addMenu("보기(&V)")
        self.action_link_tracks = view_menu.addAction("두 트랙 함께 선택")
        self.action_link_tracks.setCheckable(True)
        self.action_waveform_visible = view_menu.addAction("파형 표시")
        self.action_waveform_visible.setCheckable(True)

        tools_menu = menubar.addMenu("도구(&T)")
        tools_menu.addAction("선택 구간만 남기기", self._panel_action("trim_keep"))
        tools_menu.addAction("선택 구간 내보내기", self._panel_action("trim_export_selected"))
        tools_menu.addAction("정규화", self._panel_action("normalize_track"))
        tools_menu.addAction("페이드 인/아웃", self._panel_action("fade_in_out"))
        tools_menu.addAction("선택 구간 반복 재생", self._panel_action("loop_play"))
        tools_menu.addAction("믹싱 미리보기", self._panel_action("mix_tracks"))
        tools_menu.addAction("파일 잡음 제거", self._panel_action("open_denoise_dialog"))

        help_menu = menubar.addMenu("도움말(&H)")
        act_help = help_menu.addAction("사용 방법")
        act_help.setShortcut("F1")
        act_help.triggered.connect(self._show_help)
        # 메뉴바 스타일은 앱 전역 QSS(_build_design_qss)에서 적용한다.
        # 위젯 단위 setStyleSheet는 시작 시 트리 전체 재폴리시로 400ms+를 잡아먹었다(2026-12-14 측정).
        main_layout.addWidget(menubar)

        main_layout.setContentsMargins(4, 4, 4, 4)
        main_layout.setSpacing(4)

        # 설정 섹션(SettingsSection)과 오디오 편집기 패널은 첫 페인트 후로 미룬다:
        # SettingsSection 단일이 시작 비용의 60-80%(콜드 ~0.7-1.2s, 첫 QLineEdit
        # 네이티브 초기화 포함)를 흡수해 창 표시를 블로킹했기 때문(2026-12-14 측정).
        # 조립은 _deferred_ui_setup에서 수행한다.

        # 가사/LRC 섹션(LyricsSection, 콜드 ~900-1007ms), PreviewSection(~895ms),
        # ExportSection, AudioEditorPanel(pyqtgraph 임포트 ~0.4s 포함)과 워크스페이스
        # 껍데기·사이드 메뉴·스플리터는 모두 첫 페인트 후 _deferred_ui_setup에서
        # 조립한다(시작 속도 개선 3~4차 셸-퍼스트). _build_ui에는 메뉴바와 상태
        # 라벨만 남는다 — vsplitter.addWidget가 트리 전체의 첫 스타일/레이아웃 폴리를
        # 강제해 ~900ms를 흡수했기 때문(2026-12-14 줄 단위 트레이스 측정).
        self._body_layout = QHBoxLayout()
        self._body_layout.setContentsMargins(0, 0, 0, 0)
        self._body_layout.setSpacing(0)
        main_layout.addLayout(self._body_layout, 1)

        # _update_compute_combo는 설정 섹션 위젯이 필요한 만큼 _deferred_ui_setup에서 호출한다.
        self.status_label = QLabel("")
        main_layout.addWidget(self.status_label)

        # 서버 상태 확인은 백그라운드에서 수행해 UI 블로킹/시작 지연을 막습니다.
        self._health_worker = HealthCheckWorker()
        self._health_worker.finished.connect(self._on_health_checked)
        self._health_worker.start()

        # 무거운 섹션 조립 + 초기 레이아웃 보정을 첫 페인트 이후로 미룬다(셸-퍼스트).
        # nvidia-smi 서브프로세스(~1.8s)와 DLL 로딩이 생성 경로와 경합하지 않도록 한다.
        QTimer.singleShot(0, self._deferred_ui_setup)
        QTimer.singleShot(1500, self._start_system_monitor)

    def _deferred_ui_setup(self):
        """첫 페인트 후: 셸 조립 → 무거운 섹션 조립 → 설정 복원 → 레이아웃 보정.

        셸-퍼스트 전략(2026-12-14 시작 속도 개선 3~4차): MainWindow()는 메뉴바와
        상태 라벨만 만들고 즉시 반환되어 창이 먼저 그려진다. 이후 첫 이벤트 루프에서
        본문 셸(스플리터·사이드메뉴), 가사 섹션(~900ms 콜드), 워크스페이스 패널
        (pyqtgraph ~0.4s 포함), 설정 섹션(~0.7-1.2s 콜드), MV 내보내기 섹션을
        채우고 설정을 복원한다. 각 청크는 예외가 격리되어 한 단계 실패가
        나머지를 죽이지 않는다.
        """
        # ── 0) 본문 셸: 워크스페이스 껍데기·스플리터·사이드 메뉴·시스템 패널 ──
        try:
            self._build_shell_deferred()
        except Exception as e:
            print(f"[시작] 셸 조립 실패: {e}", file=sys.stderr)
        # ── 1) 가사/LRC 섹션 — 메인 탭 가시 영역이므로 가장 먼저 채운다 ──
        # (워크스페이스 조립의 take_denoise가 이 섹션을 참조하므로 순서 보장)
        try:
            self._build_lyrics_section_deferred()
        except Exception as e:
            print(f"[시작] 가사 섹션 조립 실패: {e}", file=sys.stderr)
        # ── 2) 오디오 편집기 패널 + 워크스페이스 조립 ──────────────────
        try:
            self._build_workspace_deferred()
        except Exception as e:
            print(f"[시작] 워크스페이스 조립 실패: {e}", file=sys.stderr)
        # ── 3) 설정 섹션 (SettingsSection) — 왼쪽 '오디오 파일 설정' 탭 ──
        try:
            self._build_settings_section_deferred()
        except Exception as e:
            print(f"[시작] 설정 섹션 조립 실패: {e}", file=sys.stderr)
        # ── 4) MV 내보내기 섹션 (ExportSection) — 사이드 탭 2번(숨은 탭) ──
        try:
            self._build_export_section_deferred()
        except Exception as e:
            print(f"[시작] MV 내보내기 섹션 조립 실패: {e}", file=sys.stderr)

        # ── 5) 설정 복원(설정 섹션 부분) + 레이아웃 보정 ────────────────
        self._apply_settings_section()
        if getattr(self, "chk_waveform_visible", None) is not None:
            self._deferred_layout_setup()

        # ── 6) MV 설정 복원 + 초기 미리보기 갱신 — 모든 지연 위젯 준비 완료 후 ──
        try:
            self._apply_mv_settings_deferred()
        except Exception as e:
            print(f"[시작] MV 초기화 실패: {e}", file=sys.stderr)

    def _build_shell_deferred(self):
        """본문 셸 조립(페이즈 B-0): 워크스페이스 껍데기·스플리터·사이드 메뉴.

        첫 페인트 직후 가장 먼저 수행한다. vsplitter.addWidget가 트리 전체의 첫
        스타일/레이아웃 폴리를 강제하는 지점(~900ms 콜드)이므로, 이 시점부터
        이후 청크들이 그 비용을 분할 흡수한다.
        """
        # 워크스페이스 껍데기 — 내용물(패널/툴바)은 _build_workspace_deferred가 채운다.
        self.audio_workspace = QFrame(self)
        self.audio_workspace.setProperty("section", True)
        self.workspace_layout = QVBoxLayout(self.audio_workspace)
        self.workspace_layout.setContentsMargins(6, 4, 6, 4)
        self.workspace_layout.setSpacing(2)

        # ── 배치: 왼쪽 탭(Main / 오디오 파일 설정) ────────────
        # 세로 여유분은 가사/LRC 섹션만 흡수한다. 워크스페이스(툴바/미리보기/파형)는
        # 콘텐츠 자연 높이만큼만 차지하고, 창이 커져도 늘어나지 않는다.
        self.vsplitter = QSplitter(Qt.Vertical)
        self.vsplitter.addWidget(self.audio_workspace)
        # 가사 섹션은 다음 청크에서 이 자리에 삽입된다(_build_lyrics_section_deferred).
        self._lyrics_placeholder = QLabel("가사 / LRC 편집 불러오는 중…")
        self._lyrics_placeholder.setProperty("section", True)
        self._lyrics_placeholder.setAlignment(Qt.AlignCenter)
        self.vsplitter.addWidget(self._lyrics_placeholder)
        # setSizes/시그널 배선은 _deferred_layout_setup에서 첫 페인트 후 수행한다
        # (생성 중 sizeHint 강제 계산은 전체 트리 레이아웃 패스를 두 번 유발했다).

        # 탭 위젯 대신 왼쪽 사이드 메뉴 + 스택을 써서 한글 라벨이 가로로 보이게 한다.
        # 사이드 탭 순서: 0=Main(vsplitter), 1=설정(_build_settings_section_deferred에서 insert),
        # 2=MV 내보내기(_build_export_section_deferred에서 교체).
        self.side_stack = QStackedWidget()
        self.side_stack.addWidget(self.vsplitter)
        self._export_placeholder = QLabel("MV 내보내기 불러오는 중…")
        self._export_placeholder.setAlignment(Qt.AlignCenter)
        self.side_stack.addWidget(self._export_placeholder)

        self.side_menu = QFrame()
        self.side_menu.setObjectName("sideMenu")
        self.side_menu.setFixedWidth(200)
        self.side_menu.setStyleSheet("QFrame { background-color: #EEF2F7; border: none; border-right: 1px solid #BDBDBD; }")
        side_layout = QVBoxLayout(self.side_menu)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(0)
        self.side_buttons = []
        for index, text in enumerate(("Main", "오디오 파일 설정", "MV 내보내기")):
            btn = QPushButton(text)
            btn.setObjectName("sideMenuButton")
            btn.setCheckable(True)
            btn.setCursor(Qt.PointingHandCursor)
            btn.setStyleSheet(
                "QPushButton { background-color: transparent; color: #334155; "
                "border: none; border-left: 3px solid transparent; "
                "padding: 13px 10px; text-align: left; font-weight: 600; }"
                "QPushButton:hover { background-color: #E2E8F0; }"
                "QPushButton:checked { background-color: #FFFFFF; color: #1976D2; "
                "border-left: 3px solid #1976D2; font-weight: 800; }"
            )
            btn.clicked.connect(
                lambda _checked=False, i=index: self.set_side_tab(i)
            )
            side_layout.addWidget(btn)
            self.side_buttons.append(btn)
        side_layout.addStretch(1)

        # 사이드바 하단 시스템 사용량(CPU/RAM/GPU/VRAM/전력) 패널
        side_footer = QWidget()
        footer_layout = QVBoxLayout(side_footer)
        footer_layout.setContentsMargins(8, 8, 8, 8)
        footer_layout.setSpacing(0)
        self.system_panel = SystemMonitorPanel()
        footer_layout.addWidget(self.system_panel)
        side_layout.addWidget(side_footer)

        self._body_layout.addWidget(self.side_menu)
        self._body_layout.addWidget(self.side_stack, 1)

    def _build_lyrics_section_deferred(self):
        """가사/LRC 섹션 조립(페이즈 B-0): 위젯 생성·별칭 노출·시그널 배선.

        첫 페인트 후 가장 먼저 수행한다. 기존 _build_ui의 가사 블록과 동일하며,
        플레이스홀더를 실제 섹션으로 교체하고 저장된 가사 텍스트를 복원한다.
        """
        from ui.lyrics_section import LyricsSection
        self.lyrics_section = LyricsSection()
        self.progress = self.lyrics_section.progress
        self.elapsed_label = self.lyrics_section.elapsed_label
        self.apply_result_label = self.lyrics_section.apply_result_label
        self.song_combo = self.lyrics_section.song_combo
        self.lyrics_section.song_selected.connect(self._on_song_selected)
        self.lyrics_section.song_refresh_clicked.connect(self._load_ace_songs)
        # 하위 호환: 기존 코드에서 self.xxx 로 접근 가능하도록 노출
        self.lyrics_edit = self.lyrics_section.lyrics_edit
        self.preview = self.lyrics_section.preview
        self.preview.textChanged.connect(self._refresh_preview_parsed)
        # QTextEdit.textChanged()는 인자가 없으므로 가변 인자 람다로 받는다(구버전: 0개 시그널에
        # lambda _ 연결로 매 변경마다 TypeError가 났음).
        self.preview.textChanged.connect(lambda *_: self._mv_schedule_refresh())
        self.lyrics_edit = self.lyrics_section.lyrics_edit
        self.lyrics_edit.textChanged.connect(self._sync_lrc_from_lyrics)
        # LRC 미리보기 되돌리기/다시 실행 단축키
        QShortcut(QKeySequence.Undo, self.preview).activated.connect(self.undo_preview)
        QShortcut(QKeySequence.Redo, self.preview).activated.connect(self.redo_preview)
        self.preview.viewport().installEventFilter(self)
        self.preview.installEventFilter(self)
        self.btn_apply = self.lyrics_section.btn_apply
        self.btn_compare = self.lyrics_section.btn_compare
        self.btn_revert = self.lyrics_section.btn_revert
        self.btn_auto_offset = self.lyrics_section.btn_auto_offset
        self.line_offset_spin = self.lyrics_section.line_offset_spin
        self.btn_line_offset = self.lyrics_section.btn_line_offset
        self.offset_spin = self.lyrics_section.offset_spin
        self.btn_offset = self.lyrics_section.btn_offset
        self._highlighter = LrcHighlighter(self.lyrics_section.preview.document())
        self.btn_gen = self.lyrics_section.btn_gen
        self.btn_denoise = self.lyrics_section.btn_denoise

        # LyricsSection 시그널 연결
        self.lyrics_section.apply_clicked.connect(self.apply_to_ace)
        self.lyrics_section.compare_clicked.connect(self.compare_lrc)
        self.lyrics_section.revert_clicked.connect(self.revert_lrc)
        self.lyrics_section.undo_clicked.connect(self.undo_preview)
        self.lyrics_section.redo_clicked.connect(self.redo_preview)
        self.lyrics_section.auto_offset_clicked.connect(self.apply_auto_offset)
        self.lyrics_section.line_offset_clicked.connect(self.apply_line_offset)
        self.lyrics_section.offset_clicked.connect(self.apply_offset)
        self.lyrics_section.gen_clicked.connect(self.on_gen_toggle)
        self.lyrics_section.denoise_clicked.connect(self.open_denoise)

        # 플레이스홀더를 실제 섹션으로 교체(워크스페이스 다음 자리 = 인덱스 1).
        idx = self.vsplitter.indexOf(self._lyrics_placeholder)
        self.vsplitter.insertWidget(idx if idx >= 0 else 1, self.lyrics_section)
        self._lyrics_placeholder.deleteLater()

        # 저장된 가사/LRC 텍스트 복원(_apply_settings_to_ui에서 이동).
        lyrics_text = self._settings.get("lyrics_text")
        if isinstance(lyrics_text, str) and lyrics_text.strip():
            self._preview_set_text(lyrics_text)
        # 곡 목록 로드(song_combo 채움 — 지연 조립된 위젯이 필요로 함).
        self._load_ace_songs()

    def _build_workspace_deferred(self):
        """워크스페이스 조립(페이즈 B-1): 미리보기 섹션·패널 생성, 신호 연결, 툴바 재배치."""
        # ── 재생 미리보기 섹션 (PreviewSection) — 콜드 ~895ms를 흡수해
        # 첫 페인트를 블로킹했기 위해 이 시점으로 이동했다(시작 속도 개선 4차).
        from ui.preview_section import PreviewSection
        self.preview_section = PreviewSection()
        self.preview_section.set_compact_mode()
        # 자막 미리보기 라벨 스타일 초기 적용(MV 내보내기 미리보기와 통일).
        # export_section은 아직 없으므로 _apply_lyric_label_style의 getattr 가드가
        # 기본 폰트 크기를 사용한다 — MV 초기화(_apply_mv_settings_deferred)에서
        # 실제 값으로 재적용된다.
        self._apply_lyric_label_style()
        # 색상 콤보박스 항목에 실제 색상 스와치/글자색 적용
        self.preview_section.update_color_combo_colors(
            self._color_state["past"], self._color_state["future"])
        # 하위 호환: 기존 코드에서 self.xxx 로 접근 가능하도록 노출
        self.preview_lyric_label = self.preview_section.preview_lyric_label
        self.preview_time_label = self.preview_section.preview_time_label
        self.preview_slider = self.preview_section.preview_slider
        self.btn_play_toggle = self.preview_section.btn_play_toggle
        self.btn_stop = self.preview_section.btn_stop
        self.speed_combo = self.preview_section.speed_combo
        self.color_combo = self.preview_section.color_combo

        # PreviewSection 시그널 연결
        self.preview_section.play_toggled.connect(self._on_play_toggle)
        self.preview_section.stop_clicked.connect(self._stop_integrated_playback)
        self.preview_section.slider_moved.connect(self._on_slider_moved)
        self.preview_slider.sliderPressed.connect(self._on_slider_pressed)
        self.preview_slider.sliderReleased.connect(self._on_slider_released)
        self.preview_section.speed_changed.connect(self._on_speed_changed)
        self.preview_section.color_changed.connect(self._on_color_changed)

        from audio_editor import AudioEditorPanel
        self.audio_editor_panel = AudioEditorPanel(self)
        self.audio_editor_panel.set_compact_mode()
        self.action_link_tracks.setChecked(
            self.audio_editor_panel.chk_link_selection.isChecked()
        )
        self.action_link_tracks.toggled.connect(
            self.audio_editor_panel.chk_link_selection.setChecked
        )
        self.audio_editor_panel.chk_link_selection.toggled.connect(
            self.action_link_tracks.setChecked
        )
        self.audio_editor_panel.position_changed.connect(self._on_integrated_position_changed)
        self.audio_editor_panel.lrc_updated.connect(self._apply_lrc_from_editor)
        self.audio_editor_panel.track_loaded.connect(self._on_audio_track_loaded)
        self.audio_editor_panel.track_load_failed.connect(self._on_audio_track_load_failed)
        self.audio_editor_panel.subtitle_clicked.connect(self._on_subtitle_clicked)
        self.audio_editor_panel.playback_state_changed.connect(lambda _: self._update_play_btn())

        workspace_toolbar = QHBoxLayout()
        workspace_toolbar.setContentsMargins(4, 0, 4, 0)
        workspace_toolbar.setSpacing(6)
        # 설정 패널의 '찾기' 버튼은 그대로 두고, 툴바에는 별도 '오디오 열기' 버튼을 둔다.
        self.btn_audio_open = QPushButton("보컬 불러오기")
        self.btn_audio_open.setProperty("secondary", True)
        self.btn_audio_open.clicked.connect(self.browse_audio)
        workspace_toolbar.addWidget(self.btn_audio_open)
        workspace_toolbar.addWidget(
            self.audio_editor_panel.take_instrumental_open_button()
        )
        self.preview_section.move_controls_to(workspace_toolbar)
        # 재생/정지/구간 반복 버튼을 재생 슬라이더 왼쪽에 순서대로 배치
        btn_play_toggle, btn_stop = self.preview_section.take_play_stop_controls()
        self.audio_editor_panel.insert_play_stop_controls(
            btn_play_toggle, btn_stop, self.audio_editor_panel.trim_buttons[4]
        )
        # 속도/색상 컨트롤을 재생 슬라이더 우측(target_row)으로 이동
        speed_label, speed_combo, color_label, color_combo = self.preview_section.take_speed_color_controls()
        self.audio_editor_panel.insert_speed_color_controls(speed_label, speed_combo, color_label, color_combo)
        # 잡음 제거 버튼을 툴바의 '선택 구간만 남기기' 앞으로 이동
        btn_denoise = self.lyrics_section.take_denoise()
        self.audio_editor_panel.insert_denoise_before_keep(btn_denoise)
        self.workspace_layout.addLayout(workspace_toolbar)

        # '파형 표시' 체크박스를 패널의 '두 트랙 함께 선택' 왼쪽으로 이동
        self.chk_waveform_visible = QCheckBox("파형 표시")
        # 기본값은 항상 체크됨 (V 표시)
        self.chk_waveform_visible.setChecked(True)
        # 체크/해제 상태에 따라 글자 색상을 다르게 표시
        self.chk_waveform_visible.setStyleSheet(
            "QCheckBox { font-weight: 600; spacing: 6px; padding: 4px 2px; }"
            "QCheckBox:checked { color: #0F766E; font-weight: 800; }"
            "QCheckBox:unchecked { color: #94A3B8; }"
        )
        self.action_waveform_visible.setChecked(
            self.chk_waveform_visible.isChecked()
        )
        self.audio_editor_panel.insert_waveform_checkbox(self.chk_waveform_visible)

        # 오디오 편집기 툴바를 재생 미리보기 위로 이동
        self.audio_toolbar = self.audio_editor_panel.take_toolbar()
        self.audio_toolbar.setVisible(True)
        self.workspace_layout.addWidget(self.audio_toolbar)
        self.workspace_layout.addWidget(self.preview_section)
        self.workspace_layout.addWidget(self.audio_editor_panel, 1)

        # MV 미리보기 ↔ 공유 오디오 엔진 동기화(스크럽↔재생 위치 양방향)
        try:
            self.export_section.mv_preview.attach_engine(
                self.audio_editor_panel._playback_engine)
        except Exception:
            pass

    def _build_settings_section_deferred(self):
        """설정 섹션 조립(페이즈 B-2): SettingsSection 생성·별칭 노출·신호 연결."""
        from ui.settings_section import SettingsSection
        # ── 설정 섹션 (SettingsSection) — 왼쪽 '오디오 파일 설정' 탭 ──
        self.settings_section = SettingsSection()
        # 하위 호환: 기존 코드에서 self.xxx 로 접근 가능하도록 노출
        self.server_status = self.settings_section.server_status
        self.btn_server_toggle = self.settings_section.btn_server_toggle
        self.btn_health = self.settings_section.btn_health
        self.audio_edit = self.settings_section.audio_edit
        self.lang_combo = self.settings_section.lang_combo
        self.model_combo = self.settings_section.model_combo
        self.compute_combo = self.settings_section.compute_combo
        self.engine_combo = self.settings_section.engine_combo
        self.timing_combo = self.settings_section.timing_combo

        # SettingsSection 시그널 연결
        self.settings_section.server_toggle_clicked.connect(self._on_server_toggle)
        self.settings_section.health_check_clicked.connect(self.check_health)
        self.settings_section.audio_browse_clicked.connect(self.browse_audio)
        self.settings_section.settings_changed.connect(self._save_settings)
        self.lang_combo.currentTextChanged.connect(lambda _: self._save_settings())
        self.model_combo.currentTextChanged.connect(lambda _: self._save_settings())
        self.compute_combo.currentTextChanged.connect(lambda _: self._save_settings())
        self.model_combo.currentTextChanged.connect(lambda _: self._update_compute_combo())
        self.engine_combo.currentTextChanged.connect(lambda _: self._update_model_combo())
        self.engine_combo.currentTextChanged.connect(lambda _: self._save_settings())
        self.timing_combo.currentTextChanged.connect(lambda _: self._update_model_combo())
        self.timing_combo.currentTextChanged.connect(lambda _: self._save_settings())
        self.audio_edit.textChanged.connect(self._on_audio_path_changed)
        self.audio_edit.textChanged.connect(lambda _: self._mv_schedule_refresh())
        # 사이드 탭 순서 유지: 0=Main, 1=설정, 2=MV 내보내기
        self.side_stack.insertWidget(1, self.settings_section)

    def _build_export_section_deferred(self):
        """MV 내보내기 섹션 조립(페이즈 B-3): ExportSection 생성·시그널 연결·탭 교체."""
        from ui.export_section import ExportSection
        self.export_section = ExportSection()
        self.export_section.export_clicked.connect(self.on_export_clicked)
        self.export_section.cancel_clicked.connect(self._on_export_cancel)
        self.export_section.cover_browse_clicked.connect(self._browse_cover_image)
        self.export_section.clear_cover_clicked.connect(self._clear_cover_image)
        self.export_section.settings_changed.connect(self._mv_settings_changed)
        # 재생 엔진과 미리보기 동기화(스크럽↔재생 위치 양방향)는
        # 워크스페이스 청크에서 패널 생성 후 연결한다.
        # MV 탭 트랜스포트 버튼 → 공유 오디오 엔진 제어(메인탭과 동일 경로)
        self.export_section.mv_preview.play_toggled.connect(self._on_mv_play_toggle)
        self.export_section.mv_preview.stop_clicked.connect(self._stop_integrated_playback)
        # 효과 편집 모달(메인 창 중앙) — 카메라·시각화 효과 사용자 편집 진입점
        self.export_section.mv_preview.edit_effects_clicked.connect(
            self._on_edit_effects_clicked)
        # 자막 드래그 좌표를 즉시 설정에 저장해 재실행 시에도 위치가 유지되게 한다.
        self.export_section.mv_preview.sub_position_changed.connect(
            lambda _x, _y: self._save_settings())
        # LRC/오디오 변경 → 디바운스 후 미리보기 갱신(타이핑마다 재렌더 방지).
        # 단어 단위 타이밍(<mm:ss.xx>)은 preview(Enhanced LRC)가 진실 공급원이므로
        # lyrics_edit(평문 가사)가 아니라 preview.textChanged를 관찰한다.
        self._mv_refresh_timer = QTimer(self)
        self._mv_refresh_timer.setSingleShot(True)
        self._mv_refresh_timer.setInterval(500)
        self._mv_refresh_timer.timeout.connect(self._mv_refresh_scenes)
        # 효과 모달 라이브 미리보기 디바운스(슬라이더 드래그마다 재렌더 방지)
        self._mv_fx_preview_timer = QTimer(self)
        self._mv_fx_preview_timer.setSingleShot(True)
        self._mv_fx_preview_timer.setInterval(150)
        self._mv_fx_preview_timer.timeout.connect(self._flush_fx_live_preview)

        # 사이드 탭 2번의 플레이스홀더를 실제 섹션으로 교체(순서 유지: 0=Main, 1=설정, 2=MV).
        idx = self.side_stack.indexOf(self._export_placeholder)
        self.side_stack.insertWidget(idx if idx >= 0 else 2, self.export_section)
        self._export_placeholder.deleteLater()

    def _deferred_layout_setup(self):
        """첫 페인트 후: 사이드 탭 초기화 + 파형 표시 동기화 + 스플리터 크기 보정."""
        self.set_side_tab(0)
        self.chk_waveform_visible.toggled.connect(
            self._on_waveform_visibility_changed
        )
        self.chk_waveform_visible.toggled.connect(
            self.action_waveform_visible.setChecked
        )
        self.action_waveform_visible.toggled.connect(
            self.chk_waveform_visible.setChecked
        )
        self.vsplitter.setSizes([self._workspace_natural_height(), 336])
        self.vsplitter.setStretchFactor(0, 0)
        self.vsplitter.setStretchFactor(1, 1)
        self._on_waveform_visibility_changed(
            self.chk_waveform_visible.isChecked()
        )

    def _start_system_monitor(self):
        """지연 시작: 시스템 사용량 모니터 스레드(nvidia-smi 서브프로세스).

        QTimer.singleShot(1500, 바인딩 메서드)는 close() 이후에도 도착할 수 있다.
        closeEvent가 워커 정리를 먼저 수행한 뒤 단일샷이 발화하면, 정리된 창에
        새 QThread가 만들어지고 직후 deleteLater로 창이 파괴되면서 실행 중인
        스레드와 함께 네이티브 크래시(0xC0000409)가 난다. 따라서:
        1) _closing 플래그로 종료 후 지연 생성을 차단하고,
        2) C++ 객체/패널 유효성을 이중 검사한다(shiboken6).
        """
        if getattr(self, "_closing", False):
            return
        try:
            import shiboken6
            if not shiboken6.isValid(self):
                return
            panel = getattr(self, "system_panel", None)
            if panel is None or not shiboken6.isValid(panel):
                return
        except Exception:
            return
        try:
            self._system_monitor = SystemMonitorWorker(self)
            self._system_monitor.sample_ready.connect(self.system_panel.update_sample)
            self._system_monitor.start()
            # 창을 닫지 않고 프로세스가 종료되는 경로(예: qApp.quit())에서도
            # 실행 중 QThread가 창 C++ 파괴와 함께 abort되지 않도록 안전망 연결.
            qapp = QApplication.instance()
            if qapp is not None:
                qapp.aboutToQuit.connect(self._stop_system_monitor)
        except Exception as e:
            print(f"[시작] 시스템 모니터 시작 실패: {e}", file=sys.stderr)

    def _stop_system_monitor(self):
        """시스템 모니터 스레드를 정리한다. 멱등(여러 번 호출 가능)."""
        mon = getattr(self, "_system_monitor", None)
        self._system_monitor = None
        if mon is None:
            return
        try:
            if mon.isRunning():
                mon.stop()
                # nvidia-smi 조회가 진행 중일 수 있으므로 최대 조회 시간보다 길게 기다린다.
                mon.wait(5000)
        except Exception:
            pass

    def _panel_action(self, method_name, *args):
        def _run():
            # 패널은 첫 페인트 후 생성되므로 클릭 시점에 없으면 무시한다.
            panel = getattr(self, "audio_editor_panel", None)
            if panel is None:
                return
            getattr(panel, method_name)(*args)
        return _run

    def set_side_tab(self, index: int) -> None:
        """왼쪽 사이드 메뉴에서 선택한 화면으로 전환한다."""
        self.side_stack.setCurrentIndex(index)
        for i, btn in enumerate(self.side_buttons):
            btn.setChecked(i == index)

    def _workspace_natural_height(self) -> int:
        """워크스페이스(툴바+미리보기+파형 패널)의 콘텐츠 자연 높이."""
        lay = self.audio_workspace.layout()
        h = lay.sizeHint().height() if lay is not None else self.audio_workspace.sizeHint().height()
        return max(1, int(h))

    def _on_waveform_visibility_changed(self, visible):
        self.audio_editor_panel.set_waveforms_visible(visible)
        workspace_height = self._workspace_natural_height()
        lyrics_height = 336 if visible else 710
        self.vsplitter.setSizes([workspace_height, lyrics_height])

    def _on_health_checked(self, ok, model, compute_type, transcription_engine="", timing_engine=""):
        if ok:
            self._set_server_status(f"서버 상태: 실행 중 ({model}, {compute_type})")
        else:
            self._set_server_status("서버 상태: 중지됨")

    def _load_ace_songs(self):
        """Yue2 Studio 라이브러리에서 곡 목록을 읽어 콤보박스에 채웁니다."""
        self.song_combo.blockSignals(True)
        self.song_combo.clear()
        self.song_combo.addItem("(직접 입력)", "")
        db_path = os.path.join(YUE_DATA_DIR, "library.sqlite")
        if not os.path.exists(db_path):
            self.song_combo.addItem("Yue2 Studio 미설치", "")
            self.song_combo.blockSignals(False)
            return
        try:
            rows = load_ace_songs(db_path)
            if not rows:
                self.song_combo.addItem("Yue2 Studio 미설치", "")
            for sid, title in rows:
                label = f"{title}  ({sid[:8]}...)"
                self.song_combo.addItem(label, sid)
        except Exception as e:
            self.song_combo.addItem(f"DB 읽기 실패: {e}", "")
        self.song_combo.blockSignals(False)

    def _on_song_selected(self, idx):
        # 곡을 고르면 저장된 원본 가사와 이미 생성된 LRC를 함께 불러온다.
        self._loading_song = True
        if not hasattr(self, "lyrics_edit"):
            self._loading_song = False
            return
        song_id = self.song_combo.currentData()
        if not song_id:
            self._loading_song = False
            return
        db_path = os.path.join(YUE_DATA_DIR, "library.sqlite")
        if not os.path.exists(db_path):
            self._loading_song = False
            return
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5)
            row = conn.execute(
                "SELECT lyrics, metadata_json FROM songs WHERE id=?", (song_id,)
            ).fetchone()
            conn.close()
        except Exception:
            self._loading_song = False
            return
        if row is None:
            self._loading_song = False
            return

        lyrics, meta_json = row
        plain = (lyrics or "").strip()
        lrc = get_lrc_for_song(song_id, meta_json, YUE_MEDIA_DIR)
        restored_from_lrc = False
        if not plain and lrc:
            # 원본 가사가 비어 있으면 기존 LRC에서 타임코드만 제거해 복원한다.
            plain = lrc_to_plain_text(lrc)
            restored_from_lrc = bool(plain)

        # 곡을 바꾸면 이전 곡의 생성 결과가 섞이지 않도록 초기화한다.
        self.result = None
        self._last_enhanced = lrc
        self._last_standard = lrc
        self._lrc_before_edit = lrc
        if lrc:
            self._preview_set_text(lrc)
        else:
            self.preview.clear()

        if plain:
            self.lyrics_edit.setPlainText(plain)
        else:
            self.lyrics_edit.clear()

        if hasattr(self, "status_label"):
            title = self.song_combo.currentText()
            if plain and lrc:
                if restored_from_lrc:
                    self.status_label.setText(
                        f"기존 LRC에서 가사를 복원하고 LRC도 불러왔습니다: {title}"
                    )
                else:
                    self.status_label.setText(f"가사와 기존 LRC를 불러왔습니다: {title}")
            elif plain:
                self.status_label.setText(f"가사를 불러왔습니다: {title}")
            elif lrc:
                self.status_label.setText(f"기존 LRC를 불러왔습니다: {title}")
            else:
                self.status_label.setText("이 곡에는 저장된 가사/LRC가 없습니다. 직접 입력하세요.")
        self._loading_song = False

    def browse_audio(self):
        path, _ = QFileDialog.getOpenFileName(self, "오디오 파일 선택", "", "Audio Files (*.wav *.mp3 *.flac *.m4a *.ogg);;All Files (*)")
        if path:
            self.audio_edit.setText(path)
            # 오디오 파일을 새로 불러오면 이전 곡의 가사/LRC 결과를 초기화한다.
            self.result = None
            self._last_enhanced = ""
            self._last_standard = ""
            self._lrc_before_edit = ""
            self.lyrics_edit.clear()
            self.preview.clear()
            self.preview_section.clear()
            if hasattr(self, "status_label"):
                self.status_label.setText("오디오 파일이 변경되었습니다. 타이밍을 생성하세요.")

    def _on_server_toggle(self):
        """서버 시작/중지 토글."""
        if self.server_proc is not None and self.server_proc.poll() is None:
            self.stop_server()
        else:
            self.start_server()
        self._update_server_btn()

    def _update_server_btn(self):
        """서버 상태에 따라 토글 버튼 텍스트와 스타일을 업데이트한다."""
        running = self.server_proc is not None and self.server_proc.poll() is None
        if running:
            self.btn_server_toggle.setText("서버 중지")
            self.btn_server_toggle.setProperty("danger", True)
            self.btn_server_toggle.setProperty("success", False)
        else:
            self.btn_server_toggle.setText("서버 시작")
            self.btn_server_toggle.setProperty("success", True)
            self.btn_server_toggle.setProperty("danger", False)
        self.btn_server_toggle.style().unpolish(self.btn_server_toggle)
        self.btn_server_toggle.style().polish(self.btn_server_toggle)

    def start_server(self):
        if self.server_proc is not None and self.server_proc.poll() is None:
            # 모델 변경 반영을 위해 기존 서버 종료 후 재시작
            try:
                self.server_proc.terminate()
                self.server_proc.wait(timeout=10)
            except Exception:
                try:
                    self.server_proc.kill()
                except Exception:
                    pass
            self.server_proc = None

        # 이미 실행 중인 서버는 이 앱이 소유한 프로세스인지 확인할 수 없으므로 종료하지 않는다.
        if self.check_health():
            self.status_label.setText(
                "포트 8002에서 서버가 이미 실행 중입니다. 기존 서버를 종료하지 않았습니다."
            )
            self._update_server_btn()
            if self._pending_generate:
                self._pending_generate = False
                self.lyrics_section.set_generating(False)
                QTimer.singleShot(0, self.generate)
            return

        script_dir = os.path.dirname(os.path.abspath(__file__))
        self.status_label.setText("서버 시작 중... (모델 로딩에 시간이 걸릴 수 있습니다)")
        self.btn_server_toggle.setEnabled(False)
        self.btn_server_toggle.setText("서버 시작 중...")

        self._start_worker = ServerStartWorker(
            sys.executable, script_dir,
            self.model_combo.currentText(), self.compute_combo.currentText().split()[0],
            self._engine_key(self.engine_combo.currentText()),
            self._timing_key(self.timing_combo.currentText()),
        )
        self._start_worker.finished.connect(self._on_server_started)
        self._start_worker.start()

    def _on_server_started(self, ok, msg):
        self.btn_server_toggle.setEnabled(True)
        worker = getattr(self, "_start_worker", None)
        if ok and worker is not None and worker.proc is not None:
            self.server_proc = worker.proc
            self.check_health()
            self.status_label.setText("서버 준비 완료")
            if self._pending_generate:
                # 서버가 준비된 뒤 자동으로 타이밍 생성을 이어간다.
                self._pending_generate = False
                QTimer.singleShot(0, self.generate)
        else:
            suppressed = getattr(self, "_server_stop_suppress", False)
            self._server_stop_suppress = False
            pending_generate = self._pending_generate
            self._pending_generate = False
            self.server_proc = None
            if pending_generate:
                self._stop_gen_timer()
                self.progress.setVisible(False)
                self.lyrics_section.set_generating(False)
            if suppressed:
                # 사용자가 직접 중지한 서버의 종료 알림 — 경고를 띄우지 않는다.
                pass
            elif msg:
                self.status_label.setText(msg)
                QMessageBox.warning(self, "서버", msg)
            elif pending_generate:
                self.status_label.setText("서버 시작에 실패해 타이밍 생성을 취소했습니다.")
        self._update_server_btn()

    def stop_server(self):
        pending_generate = self._pending_generate
        self._pending_generate = False
        if pending_generate:
            self.progress.setVisible(False)
            self.lyrics_section.set_generating(False)
        # 워커가 실행 중이면 종료
        if hasattr(self, "_start_worker") and self._start_worker is not None and self._start_worker.isRunning():
            # 의도된 종료이므로 시작 실패 경고 다이얼로그를 띄우지 않는다.
            self._server_stop_suppress = True
            try:
                if self._start_worker.proc is not None and self._start_worker.proc.poll() is None:
                    self._start_worker.proc.terminate()
                    self._start_worker.proc.wait(timeout=5)
            except Exception:
                try:
                    if self._start_worker.proc is not None:
                        self._start_worker.proc.kill()
                except Exception:
                    pass
            # 참조만 끊으면 워커 스레드가 프로세스 종료를 감지한 뒤 스푸리어스
            # 경고를 띄울 수 있으므로 스레드 종료를 먼저 기다린다.
            try:
                self._start_worker.wait(5000)
            except Exception:
                pass
            self._start_worker = None
        # GUI가 관리하는 서버 종료
        if self.server_proc is not None and self.server_proc.poll() is None:
            try:
                self.server_proc.terminate()
                self.server_proc.wait(timeout=10)
            except Exception:
                try:
                    self.server_proc.kill()
                except Exception:
                    pass
            self.server_proc = None
        server_running = self.check_health()
        if server_running:
            self.status_label.setText(
                "포트 8002의 서버가 계속 응답 중입니다. 이 앱에서 시작하지 않은 서버는 종료하지 않았습니다."
            )
        else:
            self.status_label.setText("서버가 중지되었습니다.")
        self._update_server_btn()

    def _set_server_status(self, text):
        """서버 상태 라벨 갱신. 설정 섹션은 첫 페인트 후 만들어지므로 hasattr 가드로 보호한다."""
        st = getattr(self, "server_status", None)
        if st is not None:
            st.setText(text)

    def check_health(self):
        import requests
        try:
            r = requests.get(f"{SERVER_URL}/health", timeout=3)
            if r.status_code == 200:
                info = r.json()
                self._set_server_status(
                    f"서버 상태: 실행 중 ({info.get('model','')}, {info.get('compute_type','')})")
                return True
        except Exception:
            pass
        self._set_server_status("서버 상태: 중지됨")
        return False

    def generate(self):
        audio_path = self.audio_edit.text().strip()
        if not audio_path or not os.path.exists(audio_path):
            QMessageBox.warning(self, "경고", "오디오 파일을 선택하세요.")
            return
        if self.worker is not None and self.worker.isRunning():
            QMessageBox.information(self, "정보", "이미 생성 중입니다.")
            return

        # GUI에서 선택한 모델이 서버에 떠 있는 모델과 다르면 서버를 (재)시작
        selected_model = self.model_combo.currentText()
        selected_compute = self.compute_combo.currentText().split()[0]
        selected_engine = self._engine_key(self.engine_combo.currentText())
        selected_timing = self._timing_key(self.timing_combo.currentText())

        self._start_gen_timer()

        # 이미 서버를 시작하는 중이면, 준비가 끝난 뒤 자동으로 생성을 이어간다.
        if getattr(self, "_start_worker", None) is not None and self._start_worker.isRunning():
            self._pending_generate = True
            self.status_label.setText("서버 준비 중... 완료되면 자동으로 타이밍을 생성합니다.")
            return

        try:
            import requests
            r = requests.get(f"{SERVER_URL}/health", timeout=3)
            info = r.json() if r.status_code == 200 else None
        except Exception:
            info = None

        if info is None:
            # 서버가 꺼져 있으면 자동으로 시작하고, 준비된 뒤 생성을 이어간다.
            self._pending_generate = True
            self.lyrics_section.set_generating(True)  # 서버 시작 중에는 중복 실행 방지
            self.status_label.setText("서버가 실행 중이 아닙니다. 서버를 시작하는 중입니다...")
            self.start_server()
            return

        if (info.get("model") != selected_model or info.get("compute_type") != selected_compute
                or info.get("transcription_engine") != selected_engine
                or info.get("timing_engine") != selected_timing):
            if self.server_proc is None or self.server_proc.poll() is not None:
                QMessageBox.warning(
                    self, "설정 불일치",
                    f"서버가 '{info.get('model')} / {info.get('compute_type')}' 로 실행 중입니다.\n"
                    f"선택한 '{selected_model} / {selected_compute}' 로 생성하려면 외부 서버(run_server.bat)를 "
                    f"종료한 뒤 GUI의 '서버 시작' 버튼을 눌러주세요.",
                )
                return
            # GUI가 관리하는 서버라면 재시작 후 자동으로 생성한다.
            self._pending_generate = True
            self.status_label.setText("선택한 모델로 서버를 재시작합니다...")
            self.start_server()
            return

        self.progress.setVisible(True)
        self.lyrics_section.set_generating(True)
        self.status_label.setText("타이밍 생성 중...")

        # 미리보기(LRC)의 가사를 우선 사용하고, 비어 있으면 lyrics_edit 사용.
        # preview를 지운 뒤에 읽으면 항상 빈 문자열이 되므로 먼저 읽는다.
        lrc_text = self.preview.toPlainText().strip()
        if lrc_text:
            lyrics_for_gen = lrc_to_plain_text(lrc_text)
        else:
            lyrics_for_gen = self.lyrics_edit.toPlainText().strip()
        self.preview.clear()
        self.worker = TranscribeWorker(
            audio_path,
            self.lang_combo.currentData(),
            lyrics_for_gen,
            refine_timing=self.lyrics_section.is_refine_timing_enabled(),
        )
        self.worker.progress.connect(lambda m: self.status_label.setText(m))
        self.worker.finished.connect(self.on_finished)
        self.worker.failed.connect(self.on_failed)
        self.worker.start()

    def on_gen_toggle(self):
        """생성/취소 토글 버튼 클릭 시 호출된다."""
        if self.worker is not None and self.worker.isRunning():
            self.cancel_generation()
        elif self._pending_generate:
            self._pending_generate = False
            self._stop_gen_timer()
            self.progress.setVisible(False)
            self.lyrics_section.set_generating(False)
            self.status_label.setText("생성 취소됨")
        else:
            self.generate()

    def cancel_generation(self):
        self._stop_gen_timer()
        if self.worker is not None and self.worker.isRunning():
            try:
                self.worker.terminate()
                self.worker.wait(timeout=5)
            except Exception:
                try:
                    self.worker.kill()
                except Exception:
                    pass
            self.worker = None
        self.progress.setVisible(False)
        self.lyrics_section.set_generating(False)
        self.status_label.setText("생성 취소됨")

    def _start_gen_timer(self):
        self._gen_start_time = time.monotonic()
        if self._gen_timer is None:
            self._gen_timer = QTimer(self)
            self._gen_timer.timeout.connect(self._update_elapsed_label)
        self.elapsed_label.setText("00분00초")
        self._gen_timer.start(1000)
        self._update_elapsed_label()

    def _stop_gen_timer(self):
        if self._gen_timer is not None:
            self._gen_timer.stop()
        self._gen_start_time = None

    def _update_elapsed_label(self):
        if self._gen_start_time is None:
            return
        elapsed = int(time.monotonic() - self._gen_start_time)
        m, s = divmod(elapsed, 60)
        self.elapsed_label.setText(f"{m:02d}분{s:02d}초")

    def on_finished(self, result):
        self._stop_gen_timer()
        self.progress.setVisible(False)
        self.lyrics_section.set_generating(False)
        self.result = result
        std = build_standard_lrc(result.get("segments", []))
        enh = build_enhanced_lrc(result.get("segments", []))
        # Yue2 Studio는 metadata_json의 "lrc" 필드(Enhanced LRC)를 사용합니다.
        self._preview_set_text(enh)
        self._last_standard = std
        self._last_enhanced = enh
        seg_count = len(result.get("segments", []))
        word_count = sum(len(s.get("words", [])) for s in result.get("segments", []))
        self.status_label.setText(f"생성 완료: {seg_count}개 세그먼트, {word_count}개 단어")

    def on_failed(self, msg):
        self._stop_gen_timer()
        self.progress.setVisible(False)
        self.lyrics_section.set_generating(False)
        self.status_label.setText("생성 실패")
        QMessageBox.critical(self, "오류", msg)

    def _current_lrc(self):
        if self.result is None and not self.preview.toPlainText().strip():
            return None
        txt = self.preview.toPlainText()
        if txt.strip():
            return txt
        return self._last_enhanced or self._last_standard

    def save_lrc(self):
        lrc = self._current_lrc()
        if not lrc:
            QMessageBox.warning(self, "경고", "먼저 타이밍을 생성하세요.")
            return
        default_name = os.path.splitext(os.path.basename(self.audio_edit.text()))[0] + ".lrc"
        path, _ = QFileDialog.getSaveFileName(self, "LRC 저장", default_name, "LRC Files (*.lrc)")
        if path:
            try:
                with open(path, "w", encoding="utf-8") as f:
                    f.write(lrc)
                self.status_label.setText(f"저장 완료: {path}")
            except Exception as e:
                QMessageBox.critical(self, "오류", str(e))

    def compare_lrc(self):
        orig_path, _ = QFileDialog.getOpenFileName(
            self, "원본 LRC 파일 선택", "", "LRC Files (*.lrc);;All Files (*)"
        )
        if not orig_path:
            return
        try:
            with open(orig_path, encoding="utf-8") as f:
                orig_text = f.read()
        except Exception as e:
            QMessageBox.critical(self, "오류", str(e))
            return

        mod_text = None
        if self._last_enhanced or self._last_standard:
            reply = QMessageBox.question(
                self, "수정본 선택",
                "현재 생성된 LRC를 수정본으로 사용하시겠습니까?\n(아니오를 누르면 파일을 선택합니다.)",
                QMessageBox.Yes | QMessageBox.No,
            )
            if reply == QMessageBox.Yes:
                mod_text = self._last_enhanced or self._last_standard

        if mod_text is None:
            mod_path, _ = QFileDialog.getOpenFileName(
                self, "수정된 LRC 파일 선택", "", "LRC Files (*.lrc);;All Files (*)"
            )
            if not mod_path:
                return
            try:
                with open(mod_path, encoding="utf-8") as f:
                    mod_text = f.read()
            except Exception as e:
                QMessageBox.critical(self, "오류", str(e))
                return

        dlg = QDialog(self)
        dlg.setWindowTitle("LRC 비교 (원본 vs 수정)")
        dlg.resize(960, 640)
        v = QVBoxLayout(dlg)

        splitter = QSplitter(Qt.Horizontal)
        left = QTextEdit()
        left.setReadOnly(True)
        left.setPlainText(orig_text)
        left.setPlaceholderText("원본 LRC")
        right = QTextEdit()
        right.setReadOnly(True)
        right.setPlainText(mod_text)
        right.setPlaceholderText("수정된 LRC")
        splitter.addWidget(left)
        splitter.addWidget(right)
        splitter.setSizes([480, 480])
        v.addWidget(splitter, 3)

        v.addWidget(QLabel("차이 (unified diff):"))
        diff_lines = list(difflib.unified_diff(
            orig_text.splitlines(), mod_text.splitlines(),
            fromfile="원본", tofile="수정", lineterm="",
        ))
        diff_edit = QTextEdit()
        diff_edit.setReadOnly(True)
        diff_edit.setPlainText("\n".join(diff_lines) if diff_lines else "(차이 없음)")
        v.addWidget(diff_edit, 2)

        dlg.exec()

    def revert_lrc(self):
        if not self._preview_history_updating:
            self._preview_undo_stack.append(self.preview.toPlainText())
            self._preview_redo_stack.clear()
        if self._last_enhanced and self.result is not None:
            self._preview_set_text(self._last_enhanced)
            self.status_label.setText("원본 생성 결과로 복원했습니다.")
        elif self._last_standard:
            self._preview_set_text(self._last_standard)
            self.status_label.setText("원본 생성 결과로 복원했습니다.")
        else:
            QMessageBox.information(self, "정보", "복원할 생성 결과가 없습니다.")

    def open_audio_editor(self):
        audio_path = self.audio_edit.text().strip()
        self.audio_editor_panel.set_lrc_text(self.preview.toPlainText().strip())
        self.chk_waveform_visible.setChecked(True)
        self._on_audio_path_changed(audio_path)
        self.vsplitter.setSizes([self._workspace_natural_height(), 336])

    def open_denoise(self):
        """파일 전체를 스트리밍으로 처리하는 잡음 제거 창을 연다."""
        try:
            from audio_denoise import DenoiseDialog
        except Exception as e:
            QMessageBox.critical(self, "오류", f"잡음 제거 모듈을 불러올 수 없습니다:\n{e}")
            return
        dlg = DenoiseDialog(self)
        audio_path = self.audio_edit.text().strip()
        if audio_path and os.path.exists(audio_path):
            dlg.set_input_path(audio_path)
        dlg.exec()

    def _on_audio_path_changed(self, path):
        path = path.strip()
        if not path or not os.path.isfile(path):
            return
        if self.audio_editor_panel.path1 == path:
            return
        self._pending_preview_path = None
        self.audio_editor_panel.stop_playback()
        self.audio_editor_panel.open_track(1, path)

    def _on_audio_track_loaded(self, which, path):
        if which == 1 and self._pending_preview_path == path:
            self._pending_preview_path = None
            start_sec = self._pending_play_start_sec
            self._pending_play_start_sec = None
            self.audio_editor_panel.play_current(start_sec=start_sec)
            self._update_play_btn()

    def _on_audio_track_load_failed(self, which, path):
        if which == 1:
            self._pending_preview_path = None

    # ── MV 내보내기 오케스트레이션 (기획서 v2 §6.5) ─────────────────────

    def _mv_schedule_refresh(self):
        """LRC/오디오 변경을 500ms 디바운스로 묶어 미리보기 갱신을 예약한다."""
        if hasattr(self, "_mv_refresh_timer"):
            self._mv_refresh_timer.start()

    def _mv_refresh_scenes(self):
        """현재 LRC+오디오로 씬 파싱/피처 계산 후 미리보기 컨텍스트를 교체한다."""
        audio_path = self.audio_edit.text().strip()
        lrc = self.preview.toPlainText().strip()   # Enhanced LRC(단어 태그 포함)
        preview_w = self.export_section.mv_preview
        if not audio_path or not os.path.isfile(audio_path) or not lrc:
            preview_w.set_render_context([], duration_s=0.0)
            self.export_section.set_warnings([])
            return
        try:
            import soundfile as sf   # 시작 시간 절감을 위해 지연 임포트
            duration_s = max(0.0, float(sf.info(audio_path).duration))
        except Exception:
            duration_s = 0.0
        try:
            scenes, warnings = parse_lrc_to_scenes(lrc, audio_duration_s=duration_s)
        except Exception as e:
            self.export_section.set_warnings([f"LRC 파싱 실패: {e}"])
            return
        features = None
        try:
            features = compute_features(audio_path, fps=30)
        except Exception:
            features = None   # 비트 카메라 없이 폴백(미리보기는 유지)
        cover_img = None
        cover_path = self.export_section.get_cover_path()
        if cover_path and os.path.isfile(cover_path):
            img = QImage(cover_path)
            cover_img = img if not img.isNull() else None
        preview_w.set_render_context(
            scenes, features=features, cover_img=cover_img, duration_s=duration_s)
        self.export_section.set_warnings(warnings)
        self._mv_apply_opts()

    def _build_mv_render_opts(self) -> CompositorOpts:
        """ExportSection 위젯 값 + 드래그 자막 좌표 + 통일된 자막색으로 렌더 opts 조립.

        미리보기와 내보내기가 동일 소스(_color_state)를 쓰도록 색 오버라이드를 여기서 한다.
        """
        sub_x, sub_y = self.export_section.mv_preview.get_sub_position()
        opts = self.export_section.build_compositor_opts(sub_x, sub_y)
        opts.fill_color = self._color_state.get("past") or DEFAULT_FILL_COLOR
        opts.unfilled_color = self._color_state.get("future") or DEFAULT_UNFILLED_COLOR
        # 효과 편집 모달 설정 주입 — 미리보기·MP4 내보내기가 동일본을 쓴다(WYSIWYG).
        opts.effects = self._mv_effects
        return opts

    def _apply_lyric_label_style(self):
        """메인탭 KaraokeLabel에 MV 미리보기와 동일한 폰트·색을 적용한다(2026-12-14 요청)."""
        es = getattr(self, "export_section", None)
        font_size = es.font_slider.value() if es is not None else CompositorOpts().font_size
        self.preview_section.preview_lyric_label.set_subtitle_style(
            font_size,
            self._color_state.get("past") or DEFAULT_FILL_COLOR,
            self._color_state.get("future") or DEFAULT_UNFILLED_COLOR,
            DEFAULT_OUTLINE_COLOR)

    def _mv_apply_opts(self):
        """옵션 재조립 → MV 미리보기 + 메인 자막 라벨 스타일 동시 반영."""
        opts = self._build_mv_render_opts()
        self._mv_last_opts = opts
        self.export_section.mv_preview.apply_opts(opts)
        self._apply_lyric_label_style()

    # ── 영상 효과 편집 모달 (2026-12-14 요청) ────────────────────────

    def _on_edit_effects_clicked(self):
        """'효과 편집' 버튼 → 메인 창 중앙 모달. 적용 시 저장+미리보기+내보내기 동기화."""
        dlg = MvEffectDialog(self._mv_effects, parent=self,
                             on_change=self._on_fx_live_preview)
        accepted = dlg.exec() == QDialog.DialogCode.Accepted
        self._mv_fx_live = None
        if accepted:
            self._mv_effects = dlg.get_effects()
            self._save_settings()
        self._mv_apply_opts()

    def _on_fx_live_preview(self, fx: EffectSettings):
        """모달 위젯 변경 즉시 미리보기에 반영(저장은 '적용' 버튼까지 대기)."""
        self._mv_fx_live = fx
        self._mv_fx_preview_timer.start()

    def _flush_fx_live_preview(self):
        if self._mv_fx_live is None:
            return
        opts = self._build_mv_render_opts()
        opts.effects = self._mv_fx_live
        self.export_section.mv_preview.apply_opts(opts)

    def _mv_settings_changed(self):
        if getattr(self, "_restoring_mv", False):
            return  # 복원 중 연쇄 emit 무시 → 첫 페인트 후 _mv_initial_apply 1회로 통합
        self._save_settings()
        self._mv_apply_opts()

    def _mv_initial_apply(self):
        """첫 페인트 후 MV 옵션을 1회 적용하고 씬 갱신을 예약한다.

        시작 시점에 설정 복원이 위젯 신호를 연쇄 발화시켜 렌더러 재구성이
        중복되던 것을 단일화한다(시작 속도 개선, 2026-12-14 측정).
        """
        self._mv_apply_opts()
        self._mv_schedule_refresh()

    def _browse_cover_image(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "커버 이미지 선택", "", "이미지 (*.png *.jpg *.jpeg *.webp *.bmp)")
        if path:
            self.export_section.set_cover_path(path)
            self._save_settings()
            self._mv_refresh_scenes()

    def _clear_cover_image(self):
        self.export_section.set_cover_path("")
        self._save_settings()
        self._mv_refresh_scenes()

    @staticmethod
    def _unique_out_path(base: str) -> str:
        """동일 이름 파일이 있으면 _1, _2... 접미사로 충돌을 피한다(YuE2 차용)."""
        if not os.path.exists(base):
            return base
        stem, ext = os.path.splitext(base)
        i = 1
        while os.path.exists(f"{stem}_{i}{ext}"):
            i += 1
        return f"{stem}_{i}{ext}"

    def on_export_clicked(self):
        """MV 내보내기 원클릭: 검증 → 옵션 조립 → 저장 경로 → 워커 시작."""
        audio_path = self.audio_edit.text().strip()
        if not audio_path or not os.path.isfile(audio_path):
            QMessageBox.warning(self, "MV 내보내기", "오디오 파일을 먼저 설정하세요.")
            return
        lrc = self.preview.toPlainText().strip()   # Enhanced LRC(단어 태그 포함)
        if not lrc:
            QMessageBox.warning(
                self, "MV 내보내기",
                "가사(LRC)가 비어 있습니다.\n타이밍 생성 후 다시 시도하세요.")
            return
        try:
            import soundfile as sf   # 시작 시간 절감을 위해 지연 임포트
            duration_s = max(0.0, float(sf.info(audio_path).duration))
        except Exception:
            duration_s = 0.0
        try:
            scenes, warnings = parse_lrc_to_scenes(lrc, audio_duration_s=duration_s)
        except Exception as e:
            QMessageBox.critical(self, "MV 내보내기", f"LRC 파싱 실패:\n{e}")
            return
        if not scenes:
            QMessageBox.warning(self, "MV 내보내기", "LRC에서 자막 라인을 찾지 못했습니다.")
            return
        self.export_section.set_warnings(warnings)

        # 저장 경로 기본값: 오디오 폴더의 '<곡이름>_MV.mp4'
        title = self.export_section.get_title() or os.path.splitext(
            os.path.basename(audio_path))[0]
        safe_stem = re.sub(r'[\\/:*?"<>|\r\n]', "_", sanitize_title(title)).strip() or "MV"
        default_out = os.path.join(os.path.dirname(audio_path), f"{safe_stem}_MV.mp4")
        out_path, _ = QFileDialog.getSaveFileName(
            self, "MP4 저장", default_out, "MP4 파일 (*.mp4)")
        if not out_path:
            return
        out_path = self._unique_out_path(out_path)

        r_opts = self._build_mv_render_opts()   # 미리보기와 동일한 opts(색 통일 포함)
        features = None
        try:
            features = compute_features(audio_path, fps=r_opts.fps)
        except Exception as e:
            QMessageBox.warning(
                self, "MV 내보내기",
                f"오디오 피처 분석 실패 — 비트 카메라 없이 진행합니다:\n{e}")
        export_opts = ExportOptions(
            audio_path=audio_path, out_path=out_path, scenes=scenes,
            features=features,
            cover_path=self.export_section.get_cover_path() or None,
            title=title, duration_s=duration_s,
            **{f: getattr(r_opts, f) for f in (
                "width", "height", "fps", "subs_on", "sub_x", "sub_y",
                "font_size", "grain", "vignette", "palette_gradient",
                "letterbox", "show_sections",
                "fill_color", "unfilled_color", "outline_color",
                "effects")},
        )
        self._export_worker = ExportWorker(export_opts, self)
        self._export_worker.progress.connect(self.export_section.set_progress)
        self._export_worker.finished.connect(self._on_export_finished)
        self._export_worker.failed.connect(self._on_export_failed)
        self.export_section.set_exporting(True)
        self.export_section.set_progress(0, "내보내기 시작...")
        self._export_worker.start()

    def _on_export_cancel(self):
        if hasattr(self, "_export_worker") and self._export_worker is not None:
            self._export_worker.request_cancel()
            self.export_section.set_progress(
                self.export_section.progress_bar.value(), "취소 요청됨 — 정리 중...")

    def _on_export_finished(self, payload):
        self.export_section.set_exporting(False)
        if payload.get("cancelled"):
            self.export_section.set_progress(0, "취소됨 — 부분 파일은 삭제되었습니다.")
            return
        out_path = payload.get("out_path") or ""
        frames = payload.get("frames_rendered", 0)
        dur = payload.get("duration_s", 0.0)
        box = QMessageBox(self)
        box.setWindowTitle("MV 내보내기 완료")
        box.setText(f"MP4 저장 완료:\n{out_path}\n\n렌더 {frames:,}프레임 / {dur:.1f}초")
        btn_open = box.addButton("폴더 열기", QMessageBox.AcceptRole)
        box.addButton(QMessageBox.Ok)
        box.exec()
        if box.clickedButton() is btn_open and out_path and os.path.isfile(out_path):
            try:
                subprocess.Popen(["explorer", "/select,", os.path.normpath(out_path)])
            except Exception:
                pass

    def _on_export_failed(self, message):
        self.export_section.set_exporting(False)
        QMessageBox.critical(self, "MV 내보내기 실패", message)

    def _on_integrated_position_changed(self, position_sec, total_sec):
        self._update_preview_lyric(position_sec, total_sec)

    def _on_lrc_line_clicked(self, line_text):
        if self._is_syncing:
            return
        line_timing = parse_lrc_words(line_text)
        if not line_timing:
            return
        start = line_timing[0][0]
        self._is_syncing = True
        try:
            self.audio_editor_panel.seek_to(start)
            # source가 로드되기 전에도 파형 핀포인트/커서/자막은 직접 이동한다
            for ph in (self.audio_editor_panel.playhead1,
                       self.audio_editor_panel.playhead2,
                       self.audio_editor_panel.playhead3):
                ph.setPos(start)
            for cur in (self.audio_editor_panel.cursor1,
                        self.audio_editor_panel.cursor2,
                        self.audio_editor_panel.cursor3):
                cur.setPos(start)
            self.audio_editor_panel._update_subtitles(start)
            total = (self.audio_editor_panel._timeline_total_sec
                     or self.audio_editor_panel._play_total_sec)
            self._update_preview_lyric(start, total)
        finally:
            self._is_syncing = False

    def _on_subtitle_clicked(self, index, start_sec):
        if self._is_syncing:
            return
        block = self.preview.document().firstBlock()
        while block.isValid():
            line_timing = parse_lrc_words(block.text())
            if line_timing and abs(line_timing[0][0] - start_sec) < 0.02:
                cursor = QTextCursor(block)
                cursor.select(QTextCursor.SelectionType.BlockUnderCursor)
                self._is_syncing = True
                self.preview.setTextCursor(cursor)
                self.preview.ensureCursorVisible()
                self.audio_editor_panel.seek_to(start_sec)
                self._is_syncing = False
                return
            block = block.next()

    def _apply_lrc_from_editor(self, text):
        """오디오 편집기에서 자막을 드래그하는 동안 LRC 편집창을 실시간 갱신한다."""
        if not text or text == self.preview.toPlainText():
            return
        scroll = self.preview.verticalScrollBar().value()
        was_syncing = self._is_syncing
        self._is_syncing = True
        try:
            self._preview_set_text(text)
        finally:
            self._is_syncing = was_syncing
        self.preview.verticalScrollBar().setValue(scroll)

    def _refresh_preview_parsed(self):
        """LRC 편집 내용이 변경되면 재생 파싱 결과를 갱신한다."""
        if not self._is_syncing and not self._preview_history_updating:
            if self._preview_history_timer is None:
                self._preview_history_timer = QTimer(self)
                self._preview_history_timer.setSingleShot(True)
                self._preview_history_timer.timeout.connect(self._commit_preview_history)
            self._preview_history_timer.start(800)
        try:
            self._preview_parsed = parse_lrc_words(self.preview.toPlainText())
        except Exception:
            pass
        if not self._is_syncing and hasattr(self, "audio_editor_panel"):
            self.audio_editor_panel.set_lrc_text(self.preview.toPlainText())

    def _sync_lrc_from_lyrics(self):
        """원본 가사 편집 시 단순 LRC의 가사만 안전하게 갱신한다.

        Enhanced LRC(단어 태그 포함)는 생성된 타이밍 결과이므로 절대 덮어쓰지 않는다.
        """
        if self._lyrics_syncing or self._is_syncing or self._loading_song:
            return
        self._lyrics_syncing = True
        try:
            new_lyrics = [
                line.strip() for line in self.lyrics_edit.toPlainText().splitlines()
                if line.strip()
            ]
            current = self.preview.toPlainText()
            updated = sync_plain_lrc_text(current, new_lyrics)
            if updated != current:
                self._preview_set_text(updated)
        except Exception:
            pass
        finally:
            self._lyrics_syncing = False

    def _update_preview_lyric(self, position_sec=None, total_sec=None):
        if position_sec is None:
            if not hasattr(self, "audio_editor_panel"):
                return
            position_sec = self.audio_editor_panel.position_seconds
        if total_sec is None:
            total_sec = self.audio_editor_panel._play_total_sec
        if total_sec < 0:
            return
        pos = position_sec
        total = total_sec
        # 시간 표시는 타이밍 유무와 관계없이 항상 갱신
        def fmt(t):
            m = int(t // 60); s = t % 60
            return f"{m}:{s:05.2f}"
        self.preview_section.preview_time_label.setText(f"현재 {fmt(pos)}  /  전체 {fmt(total)}")
        # 슬라이더 동기화
        total_ms = int(total * 1000)
        if total_ms > 0 and self.preview_section.preview_slider.maximum() != total_ms:
            self.preview_section.preview_slider.setRange(0, total_ms)
        if not self._slider_dragging and not self.preview_section.preview_slider.isSliderDown():
            self.preview_section.preview_slider.blockSignals(True)
            self.preview_section.preview_slider.setValue(int(pos * 1000))
            self.preview_section.preview_slider.blockSignals(False)
        if not self._preview_parsed:
            return
        idx = -1
        for i, (start, end, words, full) in enumerate(self._preview_parsed):
            if start <= pos:
                idx = i
            else:
                break
        if idx < 0 or pos < self._preview_parsed[0][0]:
            self.preview_section.show_placeholder()
            self._clear_preview_highlight()
        else:
            self._highlight_preview_line(idx)
            start, end, words, full = self._preview_parsed[idx]
            # 현재 줄을 좌→우로 채우는 노래방 방식으로 표시한다.
            self.preview_section.preview_lyric_label.set_karaoke_line(words, full, pos)

    def _highlight_preview_line(self, line_index):
        """preview QTextEdit에서 해당 줄을 하이라이트하고 스크롤한다."""
        if line_index < 0:
            return
        # 같은 줄에 매 재생 틱(~33Hz)마다 mergeCharFormat을 반복하면
        # textChanged → 전체 LRC 재파싱이 연쇄 발생한다. 같은 줄이면 건너뛴다.
        # (문서 교체로 블록이 무효화된 경우는 정상 진행으로 간주하고 다시 그린다)
        if (line_index == self._last_highlight_idx
                and self._last_highlight_block is not None
                and self._last_highlight_block.isValid()):
            return
        doc = self.preview.document()
        block = doc.firstBlock()
        for i in range(line_index):
            block = block.next()
            if not block.isValid():
                return
        # 이전 하이라이트 제거 (빈 포맷 merge는 배경색을 지우지 못하므로 투명 배경으로 덮어쓴다)
        if self._last_highlight_block is not None and self._last_highlight_block.isValid():
            prev_cursor = QTextCursor(self._last_highlight_block)
            prev_cursor.select(QTextCursor.BlockUnderCursor)
            clear_fmt = QTextCharFormat()
            clear_fmt.setBackground(QColor(0, 0, 0, 0))
            prev_cursor.mergeCharFormat(clear_fmt)
        # 현재 블록 하이라이트
        cursor = QTextCursor(block)
        cursor.select(QTextCursor.BlockUnderCursor)
        fmt = QTextCharFormat()
        fmt.setBackground(QColor(self._color_state.get("current", "#fbbf24")).lighter(180))
        cursor.mergeCharFormat(fmt)
        self._last_highlight_block = block
        self._last_highlight_idx = line_index
        # 재생 중일 때만 커서 이동 및 자동 스크롤 (일시정지/정지 시 사용자 선택 유지)
        if self.audio_editor_panel.is_playing:
            self.preview.setTextCursor(cursor)
            self.preview.ensureCursorVisible()

    def _clear_preview_highlight(self):
        if self._last_highlight_block is not None and self._last_highlight_block.isValid():
            cursor = QTextCursor(self._last_highlight_block)
            cursor.select(QTextCursor.BlockUnderCursor)
            clear_fmt = QTextCharFormat()
            clear_fmt.setBackground(QColor(0, 0, 0, 0))
            cursor.mergeCharFormat(clear_fmt)
            self._last_highlight_block = None
            self._last_highlight_idx = -1

    def _on_play_toggle(self):
        """재생/일시정지 토글."""
        if self.audio_editor_panel.is_playing:
            self.audio_editor_panel.pause_playback()
            self._clear_preview_highlight()
        elif self.audio_editor_panel.is_paused:
            self.audio_editor_panel.resume_playback()
        else:
            self._start_integrated_playback()
        self._update_play_btn()

    def _update_play_btn(self):
        """재생 상태에 따라 토글 버튼 텍스트와 스타일을 업데이트한다.

        MV 미리보기 탭의 토글 버튼도 같은 엔진 상태를 반영한다(2026-12-14 요청).
        """
        try:
            self.export_section.mv_preview.set_transport_state(
                self.audio_editor_panel.is_playing)
        except Exception:
            pass   # UI 조립 중 초기 호출 등 — 다음 상태 변경 시 갱신된다
        btn = self.preview_section.btn_play_toggle
        if self.audio_editor_panel.is_playing:
            btn.setText("일시정지")
            btn.setStyleSheet(
                "QPushButton { background-color: #D97706; color: white; font-weight: 700; "
                "border: none; border-radius: 4px; padding: 6px 16px; min-height: 28px; }"
                "QPushButton:hover { background-color: #B45309; }"
                "QPushButton:pressed { background-color: #92400E; padding-top: 7px; padding-bottom: 5px; }")
        elif self.audio_editor_panel.is_paused:
            btn.setText("재생")
            btn.setStyleSheet(
                "QPushButton { background-color: #059669; color: white; font-weight: 700; "
                "border: none; border-radius: 4px; padding: 6px 16px; min-height: 28px; }"
                "QPushButton:hover { background-color: #047857; }"
                "QPushButton:pressed { background-color: #065F46; padding-top: 7px; padding-bottom: 5px; }")
        else:
            btn.setText("재생")
            btn.setStyleSheet(
                "QPushButton { background-color: #059669; color: white; font-weight: 700; "
                "border: none; border-radius: 4px; padding: 6px 16px; min-height: 28px; }"
                "QPushButton:hover { background-color: #047857; }"
                "QPushButton:pressed { background-color: #065F46; padding-top: 7px; padding-bottom: 5px; }")

    def _on_color_changed(self, text):
        """색상 콤보박스 변경 시 해당 위치 색상을 수정한다."""
        key_map = {"지난": "past", "다가올": "future"}
        key = key_map.get(text, "past")
        c = QColorDialog.getColor(QColor(self._color_state[key]), self, f"{text} 색상")
        if c.isValid():
            self._color_state[key] = c.name()
            self._save_settings()
            # 메인 라벨 + MV 미리보기 색상 즉시 반영(_mv_apply_opts가 라벨 스타일까지 동시 갱신)
            self._mv_apply_opts()
            # 색상 콤보박스 스와치/글자색 갱신
            self.preview_section.update_color_combo_colors(
                self._color_state["past"], self._color_state["future"])

    def _start_integrated_playback(self, start_sec=None):
        audio_path = self.audio_edit.text().strip()
        if not audio_path or not os.path.exists(audio_path):
            QMessageBox.warning(self, "경고", "오디오 파일을 선택하세요.")
            return
        lrc_text = self.preview.toPlainText()
        self._preview_parsed = parse_lrc_words(lrc_text) if lrc_text.strip() else []
        self.audio_editor_panel.set_lrc_text(lrc_text)
        if self.audio_editor_panel.path1 != audio_path or self.audio_editor_panel.track1 is None:
            self._pending_preview_path = audio_path
            # MV 탭에서 시작 위치가 지정됐으면 트랙 로드 후 이어서 재생한다.
            self._pending_play_start_sec = start_sec
            self.audio_editor_panel.open_track(1, audio_path)
            return
        self._pending_play_start_sec = None
        self.audio_editor_panel.play_current(start_sec=start_sec)
        self._update_play_btn()

    def _stop_integrated_playback(self):
        self.audio_editor_panel.stop_playback()
        self.preview_section.show_placeholder()
        self.preview_section.preview_time_label.setText("0:00.00 / 0:00.00")
        self._clear_preview_highlight()
        self._update_play_btn()
        # MV 미리보기 캔버스도 시작 위치로 초기화(엔진 위치 이벤트 누락 보완).
        try:
            self.export_section.mv_preview.reset_position()
        except Exception:
            pass

    def _on_mv_play_toggle(self):
        """MV 미리보기 탭의 재생/일시정지 토글 — 공유 엔진을 메인탭과 동일하게 제어한다.

        정지 상태에서 재생 시 현재 스크럽 위치부터 시작한다(비디오 미리보기 관행).
        """
        panel = self.audio_editor_panel
        if panel.is_playing:
            panel.pause_playback()
        elif panel.is_paused:
            panel.resume_playback()
        else:
            start_sec = self.export_section.mv_preview.current_seconds()
            self._start_integrated_playback(start_sec=start_sec)
        self._update_play_btn()

    def _on_speed_changed(self, text):
        rate = float(text.replace("x", ""))
        self.audio_editor_panel.set_playback_rate(rate)

    def apply_offset(self):
        ms = self.offset_spin.value()
        if ms == 0:
            QMessageBox.information(self, "정보", "오프셋이 0ms입니다.")
            return
        if not self._preview_history_updating:
            self._preview_undo_stack.append(self.preview.toPlainText())
            self._preview_redo_stack.clear()
        txt = self.preview.toPlainText()
        if not txt.strip():
            QMessageBox.warning(self, "경고", "편집할 LRC 내용이 없습니다.")
            return
        # 음수 이동으로 가장 앞 타임스탬프가 0 이하가 되면 00:00.000에 고정되어
        # 곡 앞부분의 상대 타이밍이 뭉개진다. 시프트 전에 알린다(되돌리기는 가능).
        first_sec = get_first_word_timestamp(txt)
        if ms < 0 and first_sec is not None and first_sec * 1000 + ms < 0:
            QMessageBox.warning(
                self, "경고",
                f"{ms:+d}ms 이동 시 가장 앞의 타임스탬프가 00:00.000으로 고정됩니다.\n"
                "곡 앞부분의 타이밍이 뭉개질 수 있습니다.",
            )
        new_txt = shift_ts(txt, ms)
        self._preview_set_text(new_txt)
        self._last_enhanced = new_txt
        self._last_standard = new_txt
        self.offset_spin.setValue(0)
        self.status_label.setText(f"타이밍을 {ms:+d}ms 조정했습니다.")

    def apply_line_offset(self):
        """편집창에서 커서가 있는 줄(또는 선택한 줄)의 시간만 개별로 맞춘다."""
        ms = self.line_offset_spin.value()
        if ms == 0:
            QMessageBox.information(self, "정보", "조정할 시간이 0ms입니다.")
            return
        if not self._preview_history_updating:
            self._preview_undo_stack.append(self.preview.toPlainText())
            self._preview_redo_stack.clear()
        txt = self.preview.toPlainText()
        if not txt.strip():
            QMessageBox.warning(self, "경고", "편집할 LRC 내용이 없습니다.")
            return
        cursor = self.preview.textCursor()
        lines = txt.splitlines(keepends=True)
        if cursor.hasSelection():
            start_pos = cursor.selectionStart()
            end_pos = cursor.selectionEnd()
            char_count = 0
            start_line = 0
            end_line = len(lines) - 1
            for i, line in enumerate(lines):
                line_len = len(line)
                if char_count <= start_pos < char_count + line_len:
                    start_line = i
                if char_count < end_pos <= char_count + line_len:
                    end_line = i
                char_count += line_len
        else:
            block = cursor.block()
            start_line = block.blockNumber()
            end_line = start_line
        new_lines = []
        for i, line in enumerate(lines):
            if start_line <= i <= end_line:
                new_lines.append(shift_ts(line, ms))
            else:
                new_lines.append(line)
        new_txt = "".join(new_lines)
        self._preview_set_text(new_txt)
        self._last_enhanced = new_txt
        self._last_standard = new_txt
        self.line_offset_spin.setValue(0)
        self.status_label.setText(
            f"{start_line + 1}번 줄부터 {end_line + 1}번 줄까지 {ms:+d}ms 조정했습니다.")

    def apply_auto_offset(self):
        """오디오 첫 발화 지점을 분석해 오프셋을 자동으로 맞춘다."""
        audio_path = self.audio_edit.text().strip()
        if not audio_path or not os.path.exists(audio_path):
            QMessageBox.warning(self, "경고", "오디오 파일을 선택하세요.")
            return
        lrc_text = self.preview.toPlainText()
        if not lrc_text.strip():
            QMessageBox.warning(self, "경고", "편집할 LRC 내용이 없습니다.")
            return
        onset_sec = detect_audio_onset(audio_path)
        first_word_sec = get_first_word_timestamp(lrc_text)
        if first_word_sec is None:
            QMessageBox.warning(self, "경고", "LRC에 타임스탬프가 없습니다.")
            return
        if onset_sec is None:
            QMessageBox.warning(
                self, "경고",
                "오디오에서 첫 발화 지점을 감지하지 못했습니다.\n오프셋을 수동으로 입력하세요."
            )
            return
        # 오프셋 = 첫 발화 시간 - 첫 LRC 단어 시간 (발화가 빠르면 양수)
        offset_ms = int(round((onset_sec - first_word_sec) * 1000))
        offset_ms = max(-5000, min(5000, offset_ms))
        self.offset_spin.setValue(offset_ms)
        self.apply_offset()
        self.status_label.setText(
            f"노래 시작 자동 맞춤: {offset_ms:+d}ms "
            f"(노래 시작 {onset_sec:.2f}초, 첫 가사 {first_word_sec:.2f}초)"
        )

    def eventFilter(self, obj, event):
        preview = getattr(self, "preview", None)
        try:
            preview_viewport = preview.viewport() if preview is not None else None
        except RuntimeError:
            # 종료 중 위젯 C++ 객체가 파괴된 뒤 큐에 남아 있던 이벤트가 도달한다.
            return False
        lyrics_edit = getattr(self, "lyrics_edit", None)
        if obj is preview_viewport and event.type() == QEvent.MouseButtonRelease:
            if event.button() == Qt.LeftButton:
                cursor = preview.cursorForPosition(event.position().toPoint())
                self._on_lrc_line_clicked(cursor.block().text())
        if obj in (preview, preview_viewport, lyrics_edit) and obj is not None:
            if event.type() == QEvent.FocusIn:
                if obj in (preview, preview_viewport):
                    self._lrc_before_edit = self.preview.toPlainText()
            elif event.type() == QEvent.FocusOut:
                if obj in (preview, preview_viewport):
                    self._normalize_lrc_line_timing()
            elif event.type() == QEvent.Wheel:
                if event.modifiers() & Qt.ControlModifier:
                    key = "lyrics" if obj is self.lyrics_edit else "preview"
                    delta = 1 if event.angleDelta().y() > 0 else -1
                    new_size = max(8, min(32, self._font_sizes.get(key, 13) + delta))
                    self._font_sizes[key] = new_size
                    obj.setStyleSheet(f"font-size: {new_size}px;")
                    self._save_settings()
                    event.accept()
                    return True
        return super().eventFilter(obj, event)

    def _preview_set_text(self, text):
        self._preview_history_updating = True
        try:
            cursor = self.preview.textCursor()
            cursor.beginEditBlock()
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.insertText(text)
            cursor.endEditBlock()
        finally:
            self._preview_history_updating = False
        self._preview_last_text = text

    def _commit_preview_history(self):
        if self._preview_history_updating or self._is_syncing:
            return
        current = self.preview.toPlainText()
        if not self._preview_undo_stack and not self._preview_last_text:
            self._preview_last_text = current
            return
        if current != self._preview_last_text:
            self._preview_undo_stack.append(self._preview_last_text)
            self._preview_redo_stack.clear()
            self._preview_last_text = current

    def undo_preview(self):
        self.preview.undo()
        self.status_label.setText("되돌리기 완료")

    def redo_preview(self):
        self.preview.redo()
        self.status_label.setText("다시 실행 완료")

    def _normalize_lrc_line_timing(self):
        import re
        original_text = getattr(self, "_lrc_before_edit", "")
        edited_text = self.preview.toPlainText()
        if original_text == edited_text or not edited_text.strip():
            self._lrc_before_edit = edited_text
            return
        if not self._preview_history_updating:
            self._preview_undo_stack.append(original_text)
            self._preview_redo_stack.clear()
        old_lines = original_text.splitlines()
        new_lines = edited_text.splitlines()
        line_pattern = re.compile(r"^\s*\[(\d+):(\d+)\.(\d+)\](.*)$")
        old_entries = []
        new_entries = []
        for index, line in enumerate(old_lines):
            match = line_pattern.match(line)
            if match:
                old_entries.append((index, match))
        for index, line in enumerate(new_lines):
            match = line_pattern.match(line)
            if match:
                new_entries.append((index, match))

        old_bodies = [match.group(4) for _, match in old_entries]
        new_bodies = [match.group(4) for _, match in new_entries]
        matching = difflib.SequenceMatcher(
            a=old_bodies, b=new_bodies, autojunk=False
        )
        matched_old = {}
        for tag, old_start, old_end, new_start, new_end in matching.get_opcodes():
            if tag == "equal":
                for offset in range(old_end - old_start):
                    matched_old[new_entries[new_start + offset][0]] = (
                        old_entries[old_start + offset][1]
                    )

        result_lines = list(new_lines)
        changed_pivots = []
        for index, new_match in new_entries:
            old_match = matched_old.get(index)
            if old_match is None:
                continue

            def to_ms(match):
                mm, ss, fraction = match.groups()[:3]
                fraction_ms = (
                    int(fraction)
                    if len(fraction) >= 3
                    else int(fraction) * 10
                )
                return (int(mm) * 60 + int(ss)) * 1000 + fraction_ms

            delta_ms = to_ms(new_match) - to_ms(old_match)
            if delta_ms:
                changed_pivots.append((index, delta_ms))
                result_lines[index] = re.sub(
                    r"<(\d+):(\d+)\.(\d+)>",
                    lambda match: shift_ts(
                        f"<{match.group(1)}:{match.group(2)}."
                        f"{match.group(3)}>",
                        delta_ms,
                    ),
                    result_lines[index],
                )

        # 특정 [시간] 블록 하나가 이동한 경우, 그 뒤의 블록들도 함께 이동(ripple)
        if len(changed_pivots) == 1:
            pivot_index, delta_ms = changed_pivots[0]
            pivot_pos = next(
                (p for p, (li, _) in enumerate(new_entries) if li == pivot_index), None
            )
            if pivot_pos is not None:
                for pos in range(pivot_pos + 1, len(new_entries)):
                    target_line = new_entries[pos][0]
                    result_lines[target_line] = shift_ts(
                        result_lines[target_line], delta_ms
                    )
        new_text = "\n".join(result_lines)
        if new_text != edited_text:
            self._preview_set_text(new_text)
        self._lrc_before_edit = self.preview.toPlainText()
        # 수동 편집 결과도 적용 대상으로 유지
        self._last_enhanced = self.preview.toPlainText()

    def _on_slider_pressed(self):
        self._slider_dragging = True

    def _on_slider_released(self):
        self._slider_dragging = False
        self.audio_editor_panel.seek_to(self.preview_slider.value() / 1000.0)
        self._update_preview_lyric()

    def _on_slider_moved(self, value):
        self.audio_editor_panel.seek_to(value / 1000.0)

    def keyPressEvent(self, event):
        if (event.key() == Qt.Key.Key_Space
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            self._on_play_toggle()
            event.accept()
            return
        if isinstance(self.focusWidget(), QTextEdit):
            super().keyPressEvent(event)
            return
        key = event.key()
        if key == Qt.Key_Space:
            self._on_play_toggle()
            event.accept()
            return
        if key == Qt.Key_Left:
            if self.audio_editor_panel.track1 is not None:
                self.audio_editor_panel.seek_to(max(0, self.audio_editor_panel.position_seconds - 5))
                self._update_preview_lyric()
            event.accept()
            return
        if key == Qt.Key_Right:
            if self.audio_editor_panel.track1 is not None:
                self.audio_editor_panel.seek_to(self.audio_editor_panel.position_seconds + 5)
                self._update_preview_lyric()
            event.accept()
            return
        super().keyPressEvent(event)


    def apply_to_ace(self):
        # 미리보기(편집 결과)를 우선 사용하고, 없으면 생성된 LRC를 사용합니다.
        lrc = self.preview.toPlainText().strip() or self._last_enhanced or self._current_lrc()
        if not lrc:
            QMessageBox.warning(self, "경고", "먼저 타이밍을 생성하세요.")
            return
        song_id = self.song_combo.currentData()
        if not song_id:
            QMessageBox.warning(self, "경고", "Yue2 Studio 곡을 선택하세요. (목록 새로고침)")
            return

        song_title = self.song_combo.currentText()
        track_info = f"트랙 ID: {song_id}\n트랙 제목: {song_title}"

        use_mcp = is_studio_available()
        if use_mcp:
            detail = (
                f"{track_info}\n\n"
                "Yue2 Studio의 공식 가사편집 기능으로 적용합니다.\n"
                "Studio를 종료하거나 재시작할 필요가 없습니다."
            )
        else:
            if not os.path.isdir(YUE_MEDIA_DIR):
                QMessageBox.critical(self, "오류", f"Yue2 Studio 데이터 폴더를 찾을 수 없습니다:\n{YUE_MEDIA_DIR}")
                return
            target = os.path.join(YUE_MEDIA_DIR, f"{song_id}.lrc")
            detail = (
                f"{track_info}\n\n"
                "Yue2 Studio가 실행 중이 아니어서 기존 방식으로 적용합니다.\n"
                f"다음 파일과 DB를 직접 덮어씁니다: {target}\n"
                "Studio가 종료되어 있는지 확인하세요."
            )
        reply = QMessageBox.question(
            self, "적용 확인", detail + "\n\n계속하시겠습니까?",
            QMessageBox.Yes | QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        try:
            db_path = os.path.join(YUE_DATA_DIR, "library.sqlite")
            lyrics_text = self.lyrics_edit.toPlainText()
            apply_lrc_to_ace(
                song_id, lrc, lyrics_text, YUE_MEDIA_DIR, db_path, prefer_mcp=use_mcp
            )
            done_msg = f"{song_id} , {song_title} 에 노래방타이밍 생성이 저장 됐습니다."
            self.apply_result_label.setText(done_msg)
            self.status_label.setText(done_msg)
        except Exception as e:
            QMessageBox.critical(self, "오류", str(e))

    def _show_help(self):
        """도움말 다이얼로그를 표시한다."""
        HelpDialog(self).exec()

    def closeEvent(self, event):
        # 종료 시작 표시: 지연 단일샷(_start_system_monitor)이 close 이후에
        # 도착해 정리된 창에 새 워커 스레드를 만들지 못하게 한다.
        self._closing = True
        self._save_settings()
        # 타이밍 생성 워커(QThread)를 정리한다. 실행 중 스레드가 그대로 소멸하면
        # 프로세스가 abort되므로 terminate 후 종료를 기다린다.
        if self.worker is not None and self.worker.isRunning():
            try:
                self.worker.terminate()
                self.worker.wait(timeout=5)
            except Exception:
                try:
                    self.worker.kill()
                except Exception:
                    pass
        self.worker = None
        # 서버 시작 워커도 동일하게 정리한다. 의도된 종료이므로 경고는 띄우지 않는다.
        self._server_stop_suppress = True
        start_worker = getattr(self, "_start_worker", None)
        if start_worker is not None and start_worker.isRunning():
            try:
                if start_worker.proc is not None and start_worker.proc.poll() is None:
                    start_worker.proc.terminate()
                    start_worker.proc.wait(timeout=5)
            except Exception:
                try:
                    if start_worker.proc is not None:
                        start_worker.proc.kill()
                except Exception:
                    pass
            try:
                start_worker.wait(5000)
            except Exception:
                pass
        self._start_worker = None
        # 서버 상태 확인 워커(HealthCheckWorker)도 실행 중 소멸되면 프로세스가
        # abort된다. 요청 timeout이 2초라 보통은 짧게 끝나므로 wait 후 종료를 강제한다.
        health_worker = getattr(self, "_health_worker", None)
        if health_worker is not None:
            if health_worker.isRunning():
                try:
                    health_worker.wait(4000)
                except Exception:
                    pass
                if health_worker.isRunning():
                    try:
                        health_worker.terminate()
                        health_worker.wait(2000)
                    except Exception:
                        try:
                            health_worker.kill()
                        except Exception:
                            pass
            self._health_worker = None
        self._stop_system_monitor()
        # 설치한 두 필터(뷰포트/위젯)를 모두 제거한다. 하나만 지우면
        # 위젯 C++ 객체 파괴 직후 이벤트가 도달해 RuntimeError가 난다.
        try:
            self.preview.viewport().removeEventFilter(self)
        except RuntimeError:
            pass
        try:
            self.preview.removeEventFilter(self)
        except RuntimeError:
            pass
        self.audio_editor_panel.shutdown()
        if self.server_proc is not None and self.server_proc.poll() is None:
            try:
                self.server_proc.terminate()
            except Exception:
                pass
        event.accept()


def main():
    app = QApplication(sys.argv)
    # 중복 실행 방지: 이미 실행 중이면 메시지를 띄우고 종료
    from PySide6.QtCore import QLockFile
    import tempfile
    lock_path = os.path.join(tempfile.gettempdir(), "karaoke-timing-generator.lock")
    _instance_lock = QLockFile(lock_path)
    # 이전에 비정상 종료된 경우 남은 잠금 파일 제거
    _instance_lock.removeStaleLockFile()
    if not _instance_lock.tryLock(100):
        from PySide6.QtWidgets import QMessageBox
        QMessageBox.warning(None, "이미 실행 중", "프로그램이 이미 실행 중입니다.")
        sys.exit(0)
    # 락 객체가 가비지 컬렉션되지 않도록 보관
    app._instance_lock = _instance_lock

    # 셸-퍼스트 시작(시작 속도 개선 5차, 2026-12-14 매트릭스 측정): 앱 전역 QSS를
    # show() 전에 적용하면 첫 창 표시가 캐스케이드에 블로킹돼 986-1340ms가 걸린다
    # (QSS 없는 베어 창 458-784ms 대비 +600-700ms). 창을 먼저 표시해 체감 대기 시간을
    # 단축하고, 표시 직후 이벤트 루프 진입 전에 스타일·폰트를 적용한다.
    w = MainWindow()
    w.show()

    _apply_design_system(app)
    # ACE-Step Studio와 동일한 Inter 폰트 로드
    font_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", "Inter[opsz,wght].ttf")
    if os.path.exists(font_path):
        from PySide6.QtGui import QFontDatabase
        fid = QFontDatabase.addApplicationFont(font_path)
        if fid != -1:
            families = QFontDatabase.applicationFontFamilies(fid)
            if families:
                app.setFont(QFont(families[0], 10))

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
