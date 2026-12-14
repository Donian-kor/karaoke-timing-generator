# -*- coding: utf-8 -*-
"""잡음 제거 대화상자 UI (audio_denoise.py에서 분리).

엔진/프로세스/검증 로직은 audio_denoise 모듈에 두고 QDialog 계열만 여기에 둔다.
"""
from __future__ import annotations

import os

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSlider,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from audio_denoise import (
    DenoiseError,
    DenoiseOptions,
    find_ffmpeg,
    ffmpeg_license_warning,
    find_deepfilter,
    probe_audio,
    strength_to_nr,
    _same_path,
    _format_duration,
    _channel_label,
    DenoiseWorker,
    LICENSE_FILE,
    ENGINE_AFFTDN,
    ENGINE_DEEPFILTER,
    INPUT_FILTER,
    OUTPUT_FORMATS,
    DEFAULT_FORMAT,
)
class LicenseDialog(QDialog):
    """THIRD_PARTY_LICENSES.md를 보여주는 읽기 전용 창."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("서드파티 라이선스 고지")
        self.resize(760, 620)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        browser = QTextBrowser()
        browser.setOpenExternalLinks(True)
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), LICENSE_FILE)
        try:
            with open(path, encoding="utf-8") as handle:
                browser.setMarkdown(handle.read())
        except OSError:
            browser.setPlainText(
                f"{LICENSE_FILE} 파일을 찾을 수 없습니다.\n"
                "프로그램 폴더에 이 파일이 있는지 확인하세요."
            )
        layout.addWidget(browser, 1)

        row = QHBoxLayout()
        row.addStretch(1)
        btn_close = QPushButton("닫기")
        btn_close.setProperty("secondary", True)
        btn_close.clicked.connect(self.accept)
        row.addWidget(btn_close)
        layout.addLayout(row)


class DenoiseDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("잡음 제거 (오디오 파일)")
        self.resize(780, 700)

        self._worker: DenoiseWorker | None = None
        self._output_auto = True
        self._last_output = ""

        # 입력 경로가 바뀔 때마다 ffprobe 서브프로세스를 띄우지 않도록 디바운스한다.
        # (setText/붙여넣기로 글자 단위로 변경되는 경우에도 1회만 조회한다.)
        self._pending_probe_path = ""
        self._probe_timer = QTimer(self)
        self._probe_timer.setSingleShot(True)
        self._probe_timer.setInterval(400)
        self._probe_timer.timeout.connect(self._run_input_probe)

        self._player: QMediaPlayer | None = None
        self._audio_out: QAudioOutput | None = None

        self._build_ui()
        self._update_engine_hint()
        self._update_ffmpeg_license()
        self._update_strength_label()

    # ---------- UI 구성 ----------
    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(16, 16, 16, 16)

        title = QLabel("오디오 잡음 제거")
        title.setStyleSheet("font-size: 18px; font-weight: 800; color: #1E293B;")
        layout.addWidget(title)
        subtitle = QLabel(
            "파일 전체를 메모리에 올리지 않고 스트리밍으로 처리합니다. "
            "원본 파일은 수정되지 않습니다."
        )
        subtitle.setProperty("textColor", "secondary")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        # 설정 영역은 스크롤 가능하게 해 작은 화면에서도 버튼이 잘리지 않도록 한다.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(10)
        scroll.setWidget(content)
        layout.addWidget(scroll, 1)

        # 입력 파일
        input_frame = self._section("입력 파일")
        input_layout = input_frame.layout()
        input_row = QHBoxLayout()
        self.input_edit = QLineEdit()
        self.input_edit.setPlaceholderText("잡음 제거할 오디오 파일을 선택하세요.")
        self.input_edit.textChanged.connect(self._on_input_text_changed)
        input_row.addWidget(self.input_edit, 1)
        btn_input = QPushButton("찾기")
        btn_input.setProperty("secondary", True)
        btn_input.clicked.connect(self._browse_input)
        input_row.addWidget(btn_input)
        input_layout.addLayout(input_row)
        self.info_label = QLabel("파일을 선택하면 길이·샘플레이트·채널 정보가 표시됩니다.")
        self.info_label.setProperty("textColor", "secondary")
        self.info_label.setWordWrap(True)
        input_layout.addWidget(self.info_label)
        content_layout.addWidget(input_frame)

        # 처리 설정
        settings_frame = self._section("처리 설정")
        settings_layout = settings_frame.layout()
        engine_row = QHBoxLayout()
        engine_row.addWidget(QLabel("제거 엔진:"))
        self.engine_combo = QComboBox()
        self.engine_combo.addItem("FFmpeg afftdn — 일반 잡음·음악", ENGINE_AFFTDN)
        df_tool = find_deepfilter()
        df_label = "DeepFilterNet — 음성 전용"
        if df_tool is None:
            df_label += " (설치 안 됨)"
        self.engine_combo.addItem(df_label, ENGINE_DEEPFILTER)
        self.engine_combo.currentIndexChanged.connect(self._on_engine_changed)
        engine_row.addWidget(self.engine_combo, 1)
        settings_layout.addLayout(engine_row)

        self.engine_hint = QLabel("")
        self.engine_hint.setProperty("textColor", "secondary")
        self.engine_hint.setWordWrap(True)
        settings_layout.addWidget(self.engine_hint)

        self.license_label = QLabel("")
        self.license_label.setWordWrap(True)
        self.license_label.setStyleSheet("font-size: 11px; color: #B45309;")
        self.license_label.setVisible(False)
        settings_layout.addWidget(self.license_label)

        strength_row = QHBoxLayout()
        strength_row.addWidget(QLabel("제거 강도:"))
        self.strength_slider = QSlider(Qt.Horizontal)
        self.strength_slider.setRange(0, 100)
        self.strength_slider.setValue(50)
        self.strength_slider.setTickInterval(10)
        self.strength_slider.setTickPosition(QSlider.TicksBelow)
        self.strength_slider.valueChanged.connect(self._update_strength_label)
        strength_row.addWidget(self.strength_slider, 1)
        self.strength_label = QLabel("50%")
        self.strength_label.setMinimumWidth(150)
        self.strength_label.setStyleSheet("font-weight: 700; color: #2563EB;")
        strength_row.addWidget(self.strength_label)
        settings_layout.addLayout(strength_row)
        content_layout.addWidget(settings_frame)

        # 출력 설정
        output_frame = self._section("출력 설정")
        output_layout = output_frame.layout()
        output_row = QHBoxLayout()
        output_row.addWidget(QLabel("출력 파일:"))
        self.output_edit = QLineEdit()
        self.output_edit.setPlaceholderText("저장할 파일 경로를 선택하세요.")
        self.output_edit.textEdited.connect(self._on_output_edited)
        output_row.addWidget(self.output_edit, 1)
        btn_output = QPushButton("저장 위치")
        btn_output.setProperty("secondary", True)
        btn_output.clicked.connect(self._browse_output)
        output_row.addWidget(btn_output)
        output_layout.addLayout(output_row)

        format_row = QHBoxLayout()
        format_row.addWidget(QLabel("파일 형식:"))
        self.format_combo = QComboBox()
        for ext, (label, _args) in OUTPUT_FORMATS.items():
            self.format_combo.addItem(f"{label}  ({ext})", ext)
        self.format_combo.setCurrentIndex(list(OUTPUT_FORMATS).index(DEFAULT_FORMAT))
        self.format_combo.currentIndexChanged.connect(self._on_format_changed)
        format_row.addWidget(self.format_combo, 1)
        output_layout.addLayout(format_row)

        output_note = QLabel(
            "처리 결과는 임시 파일에서 채널·샘플레이트·길이·디코딩을 검증한 뒤 "
            "출력 경로로 이동합니다. 오류나 취소 시 임시 파일은 삭제됩니다."
        )
        output_note.setProperty("textColor", "secondary")
        output_note.setWordWrap(True)
        output_layout.addWidget(output_note)
        content_layout.addWidget(output_frame)

        # 미리 듣기
        preview_frame = self._section("미리 듣기")
        preview_layout = preview_frame.layout()
        preview_row = QHBoxLayout()
        self.btn_play_input = QPushButton("▶ 원본 듣기")
        self.btn_play_input.setProperty("secondary", True)
        self.btn_play_input.clicked.connect(self._play_input)
        preview_row.addWidget(self.btn_play_input)
        self.btn_play_result = QPushButton("▶ 결과 듣기")
        self.btn_play_result.setProperty("secondary", True)
        self.btn_play_result.setEnabled(False)
        self.btn_play_result.clicked.connect(self._play_result)
        preview_row.addWidget(self.btn_play_result)
        btn_stop_preview = QPushButton("■ 정지")
        btn_stop_preview.setProperty("secondary", True)
        btn_stop_preview.clicked.connect(self._stop_preview)
        preview_row.addWidget(btn_stop_preview)
        preview_row.addStretch(1)
        preview_layout.addLayout(preview_row)
        self.preview_label = QLabel("결과 파일은 처리가 끝난 뒤 미리 들을 수 있습니다.")
        self.preview_label.setProperty("textColor", "secondary")
        self.preview_label.setWordWrap(True)
        preview_layout.addWidget(self.preview_label)
        content_layout.addWidget(preview_frame)

        content_layout.addStretch(1)

        # 진행률/작업 버튼
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(True)
        layout.addWidget(self.progress)

        self.status_label = QLabel("대기 중")
        self.status_label.setProperty("textColor", "secondary")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)

        action_row = QHBoxLayout()
        self.btn_license = QPushButton("라이선스 고지")
        self.btn_license.setProperty("secondary", True)
        self.btn_license.clicked.connect(self._show_licenses)
        action_row.addWidget(self.btn_license)

        self.btn_help = QPushButton("도움말")
        self.btn_help.setProperty("secondary", True)
        self.btn_help.clicked.connect(self._show_help)
        action_row.addWidget(self.btn_help)
        action_row.addStretch(1)
        self.btn_start = QPushButton("잡음 제거 시작")
        self.btn_start.setProperty("success", True)
        self.btn_start.clicked.connect(self._start)
        action_row.addWidget(self.btn_start)
        self.btn_cancel = QPushButton("작업 취소")
        self.btn_cancel.setProperty("danger", True)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._cancel)
        action_row.addWidget(self.btn_cancel)
        layout.addLayout(action_row)

    @staticmethod
    def _section(title: str) -> QFrame:
        frame = QFrame()
        frame.setFrameShape(QFrame.StyledPanel)
        frame.setProperty("section", True)
        box = QVBoxLayout(frame)
        box.setContentsMargins(12, 10, 12, 10)
        box.setSpacing(6)
        label = QLabel(title)
        label.setStyleSheet("font-weight: 700; color: #1E293B;")
        box.addWidget(label)
        return frame

    # ---------- 입력/출력 ----------
    def set_input_path(self, path: str) -> None:
        self.input_edit.setText(path or "")

    def _on_input_text_changed(self, text: str) -> None:
        # 무거운 ffprobe 조회는 디바운스 타이머로 넘기고 여기서는 빠른 UI만 갱신한다.
        self.btn_play_result.setEnabled(False)
        self._pending_probe_path = text.strip()
        self._probe_timer.start()

    def _run_input_probe(self) -> None:
        path = self._pending_probe_path
        if not path:
            self.info_label.setText("파일을 선택하면 길이·샘플레이트·채널 정보가 표시됩니다.")
            return
        if not os.path.isfile(path):
            self.info_label.setText("파일을 찾을 수 없습니다.")
            return
        try:
            info = probe_audio(path)
        except Exception as exc:
            self.info_label.setText(f"오디오 정보를 읽을 수 없습니다: {exc}")
            return
        self.info_label.setText(
            f"길이 {_format_duration(info.duration)} · "
            f"{info.sample_rate / 1000:.1f} kHz · {_channel_label(info.channels)} · "
            f"{info.codec}"
        )
        if self._output_auto:
            self._set_default_output(path)

    def _set_default_output(self, input_path: str) -> None:
        ext = self.format_combo.currentData() or DEFAULT_FORMAT
        stem = os.path.splitext(os.path.basename(input_path))[0]
        default_name = f"{stem}_잡음제거{ext}"
        out_dir = os.path.dirname(os.path.abspath(input_path))
        output = os.path.join(out_dir, default_name)
        # 원본과 같은 경로가 되지 않도록 한 번 더 확인한다.
        if _same_path(input_path, output):
            default_name = f"{stem}_잡음제거_결과{ext}"
            output = os.path.join(out_dir, default_name)
        self.output_edit.setText(output)
        self._output_auto = True
        self.preview_label.setText("결과 파일은 처리가 끝난 뒤 미리 들을 수 있습니다.")

    def _browse_input(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "오디오 파일 선택", "", INPUT_FILTER)
        if path:
            self.input_edit.setText(path)

    def _browse_output(self) -> None:
        ext = self.format_combo.currentData() or DEFAULT_FORMAT
        current = self.output_edit.text().strip()
        default = current or os.path.join(
            os.path.dirname(os.path.abspath(self.input_edit.text().strip() or os.getcwd())),
            f"잡음제거{ext}",
        )
        path, _ = QFileDialog.getSaveFileName(
            self,
            "출력 파일 저장",
            default,
            f"오디오 파일 (*{ext})",
        )
        if path:
            if not os.path.splitext(path)[1]:
                path += ext
            self.output_edit.setText(path)
            self._output_auto = False

    def _on_output_edited(self, _text: str) -> None:
        self._output_auto = False

    def _on_format_changed(self, _index: int) -> None:
        ext = self.format_combo.currentData() or DEFAULT_FORMAT
        current = self.output_edit.text().strip()
        if current:
            base, _old_ext = os.path.splitext(current)
            new_path = base + ext
            self.output_edit.setText(new_path)
        elif self._output_auto and self.input_edit.text().strip():
            self._set_default_output(self.input_edit.text().strip())

    # ---------- 설정 ----------
    def _on_engine_changed(self, _index: int) -> None:
        self._update_engine_hint()
        self._update_ffmpeg_license()
        self._update_strength_label()

    def _update_engine_hint(self) -> None:
        engine = self.engine_combo.currentData()
        if engine == ENGINE_DEEPFILTER:
            tool = find_deepfilter()
            if tool is None:
                self.engine_hint.setText(
                    "DeepFilterNet이 설치되어 있지 않습니다. "
                    "'pip install deepfilternet'로 설치하거나 deep-filter 실행 파일을 PATH에 추가하세요. "
                    "FFmpeg afftdn 엔진은 설치 없이 바로 사용할 수 있습니다."
                )
                self.engine_hint.setStyleSheet("color: #B45309;")
            else:
                self.engine_hint.setText(
                    "음성 전용 엔진입니다. 48kHz로 변환해 채널별로 처리한 뒤 "
                    "원래 샘플레이트와 채널 수로 되돌립니다. 음악·반주에는 권장하지 않습니다. "
                    "DeepFilterNet 코드와 모델 가중치는 MIT/Apache-2.0 듀얼 라이선스입니다."
                )
                self.engine_hint.setStyleSheet("color: #64748B;")
        else:
            self.engine_hint.setText(
                "일반 잡음과 음악에 적합합니다. FFmpeg가 파일을 스트리밍으로 처리하므로 "
                "파일이 길어도 메모리 사용량이 일정하고, 스테레오 좌우 채널의 잡음 억제를 연동합니다"
                "(FFmpeg가 noise_link를 지원하는 경우)."
            )
            self.engine_hint.setStyleSheet("color: #64748B;")

    def _update_ffmpeg_license(self) -> None:
        """afftdn 엔진을 쓸 때 FFmpeg 빌드가 배포 가능한 구성인지 알린다."""
        if self.engine_combo.currentData() != ENGINE_AFFTDN:
            self.license_label.clear()
            self.license_label.setVisible(False)
            return
        try:
            warning = ffmpeg_license_warning(find_ffmpeg())
        except DenoiseError as exc:
            warning = str(exc)
        self.license_label.setText(f"라이선스 주의: {warning}" if warning else "")
        self.license_label.setVisible(bool(warning))

    def _update_strength_label(self) -> None:
        value = self.strength_slider.value()
        engine = self.engine_combo.currentData()
        if engine == ENGINE_DEEPFILTER:
            self.strength_label.setText(f"{value}% (원본과 혼합)")
        else:
            self.strength_label.setText(f"{value}% (약 {strength_to_nr(value):.0f} dB)")

    # ---------- 미리 듣기 ----------
    def _ensure_player(self) -> None:
        if self._player is None:
            self._player = QMediaPlayer(self)
            self._audio_out = QAudioOutput(self)
            self._player.setAudioOutput(self._audio_out)
            self._player.errorOccurred.connect(self._on_player_error)

    def _play_input(self) -> None:
        path = self.input_edit.text().strip()
        if not os.path.isfile(path):
            QMessageBox.warning(self, "경고", "먼저 오디오 파일을 선택하세요.")
            return
        self._play_file(path, "원본 재생 중...")

    def _play_result(self) -> None:
        path = self._last_output
        if not path or not os.path.isfile(path):
            QMessageBox.information(self, "정보", "아직 처리된 결과 파일이 없습니다.")
            return
        self._play_file(path, "결과 재생 중...")

    def _play_file(self, path: str, message: str) -> None:
        self._ensure_player()
        assert self._player is not None
        self._player.stop()
        self._player.setSource(QUrl.fromLocalFile(path))
        self._player.play()
        self.preview_label.setText(message)

    def _stop_preview(self) -> None:
        if self._player is not None:
            self._player.stop()
            # Windows에서 결과 파일을 덮어쓸 수 있도록 파일 잠금을 해제한다.
            self._player.setSource(QUrl())
        self.preview_label.setText("재생을 정지했습니다.")

    def _on_player_error(self, _error, error_string: str) -> None:
        if error_string:
            self.preview_label.setText(f"재생 오류: {error_string}")

    def _show_licenses(self) -> None:
        LicenseDialog(self).exec()

    def _show_help(self) -> None:
        from ui.help_dialog import HelpDialog
        HelpDialog(self).exec()

    # ---------- 작업 시작/취소 ----------
    def _start(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            return

        input_path = self.input_edit.text().strip()
        if not os.path.isfile(input_path):
            QMessageBox.warning(self, "경고", "먼저 오디오 파일을 선택하세요.")
            return

        output_path = self.output_edit.text().strip()
        if not output_path:
            self._browse_output()
            output_path = self.output_edit.text().strip()
            if not output_path:
                return
        ext = self.format_combo.currentData() or DEFAULT_FORMAT
        if os.path.splitext(output_path)[1].lower() != ext:
            output_path = os.path.splitext(output_path)[0] + ext
            self.output_edit.setText(output_path)

        if _same_path(input_path, output_path):
            QMessageBox.critical(
                self, "오류",
                "원본 파일과 같은 경로에는 저장할 수 없습니다.\n"
                "원본 보호를 위해 다른 출력 경로를 선택해 주세요."
            )
            return

        if os.path.exists(output_path):
            reply = QMessageBox.question(
                self, "덮어쓰기 확인",
                f"출력 파일이 이미 있습니다. 덮어쓸까요?\n\n{output_path}",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                return

        engine = self.engine_combo.currentData()
        if engine == ENGINE_DEEPFILTER and find_deepfilter() is None:
            QMessageBox.warning(
                self, "DeepFilterNet 없음",
                "DeepFilterNet이 설치되어 있지 않습니다.\n\n"
                "설치 방법:\n"
                "  pip install deepfilternet\n"
                "또는 deep-filter 실행 파일을 PATH에 추가하세요.\n\n"
                "FFmpeg afftdn 엔진은 설치 없이 바로 사용할 수 있습니다."
            )
            return

        try:
            probe_audio(input_path)
        except Exception as exc:
            QMessageBox.critical(self, "오류", str(exc))
            return

        self._stop_preview()
        self._last_output = ""
        self.btn_play_result.setEnabled(False)
        self.preview_label.setText("결과 파일은 처리가 끝난 뒤 미리 들을 수 있습니다.")

        options = DenoiseOptions(
            input_path=input_path,
            output_path=output_path,
            engine=engine,
            strength=self.strength_slider.value(),
        )
        self._set_running(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status_label.setText("작업 준비 중...")

        self._worker = DenoiseWorker(options, self)
        self._worker.progress.connect(self._on_progress)
        self._worker.succeeded.connect(self._on_succeeded)
        self._worker.failed.connect(self._on_failed)
        self._worker.cancelled.connect(self._on_cancelled)
        self._worker.finished.connect(self._on_thread_finished)
        self._worker.start()

    def _cancel(self) -> None:
        if self._worker is not None and self._worker.isRunning():
            self.status_label.setText("취소 중...")
            self.btn_cancel.setEnabled(False)
            self._worker.cancel()

    def _set_running(self, running: bool) -> None:
        self.btn_start.setEnabled(not running)
        self.btn_cancel.setEnabled(running)
        self.input_edit.setEnabled(not running)
        self.output_edit.setEnabled(not running)
        self.engine_combo.setEnabled(not running)
        self.strength_slider.setEnabled(not running)
        self.format_combo.setEnabled(not running)

    def _on_progress(self, pct: int, message: str) -> None:
        if pct == -2:
            if message:
                self.status_label.setText(message)
            return
        if pct < 0:
            self.progress.setRange(0, 0)
        else:
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 100)
            self.progress.setValue(max(0, min(100, pct)))
        if message:
            self.status_label.setText(message)

    def _on_succeeded(self, output_path: str) -> None:
        self._last_output = output_path
        self.btn_play_result.setEnabled(True)
        self.progress.setRange(0, 100)
        self.progress.setValue(100)
        self.status_label.setText(f"완료: {output_path}")
        self.preview_label.setText("결과 파일을 미리 들을 수 있습니다.")
        QMessageBox.information(
            self, "완료",
            "잡음 제거가 완료되었습니다.\n\n"
            f"출력 파일:\n{output_path}\n\n"
            "원본 파일은 수정되지 않았습니다."
        )

    def _on_failed(self, message: str) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status_label.setText("실패")
        QMessageBox.critical(self, "잡음 제거 실패", message)

    def _on_cancelled(self) -> None:
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.status_label.setText("취소됨")
        self.preview_label.setText("작업을 취소했습니다. 불완전한 출력 파일은 삭제되었습니다.")
        QMessageBox.information(
            self, "취소됨",
            "작업을 취소했습니다.\n불완전한 출력 파일과 임시 파일은 삭제되었습니다."
        )

    def _on_thread_finished(self) -> None:
        self._worker = None
        self._set_running(False)

    # ---------- 종료 ----------
    def closeEvent(self, event) -> None:
        if self._worker is not None and self._worker.isRunning():
            reply = QMessageBox.question(
                self, "확인",
                "잡음 제거 작업이 진행 중입니다.\n취소하고 창을 닫을까요?",
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            if reply != QMessageBox.Yes:
                event.ignore()
                return
            self._worker.cancel()
            if not self._worker.wait(8000):
                QMessageBox.warning(
                    self, "종료 대기",
                    "작업을 정리하는 중입니다. 잠시 후 다시 닫아 주세요."
                )
                event.ignore()
                return
        self._stop_preview()
        if self._player is not None:
            self._player.setSource(QUrl())
        super().closeEvent(event)
