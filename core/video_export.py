# -*- coding: utf-8 -*-
"""MV 내보내기 파이프라인 (기획서 v2 §6.4).

오프스크린 QImage 루프 → rawvideo 파이프 → ffmpeg 단일 패스 인코딩.
자막은 컴포지터가 픽셀 단위로 그리므로 ASS 번인 불필요, 드래그 위치가
프레임 단위로 정확히 반영된다. 프레임 수 = 오디오 길이 × fps로 명시 계산하므로
-shortest 이슈도 없다. 취소 시 프로세스 킬 + 부분 파일 삭제(NFR-3)로 잔여물을 남기지 않는다.

ffmpeg 탐색은 audio_denoise.find_ffmpeg와 동일 전략(shutil.which → 프로젝트 폴더)을
쓰되, core 레이어를 UI 의존성 없이 유지하기 위해 경량 로컬 복제한다(의도적 중복).
"""

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

# soundfile은 _resolve_duration에서 지연 임포트한다(앱 시작 시간 절감).
from PySide6.QtGui import QImage

from core.mv_compositor import (
    DEFAULT_FILL_COLOR,
    DEFAULT_OUTLINE_COLOR,
    DEFAULT_UNFILLED_COLOR,
    CompositorOpts,
    EffectSettings,
    MvRenderer,
)

# 진행률 콜백 주기: 전체 프레임의 이 비율마다 1회(FR-7 프레임 기반)
PROGRESS_DIVISOR = 200


class ExportError(Exception):
    """내보내기 실패 사유(한국어 사용자 메시지)."""


@dataclass
class ExportOptions:
    """단일 내보내기 요청 전체. export_section 위젯 값에서 구성된다."""

    audio_path: str
    out_path: str
    scenes: list                              # core.lrc_scene.Scene 목록
    features: object = None                   # core.audio_features.FeatureTrack | None
    cover_path: str | None = None
    title: str = ""
    width: int = 1920
    height: int = 1080
    fps: int = 30
    duration_s: float = 0.0      # 0 이하이면 오디오 헤더에서 추정
    subs_on: bool = True
    sub_x: float = 50.0
    sub_y: float = 78.0
    font_size: int = 44
    grain: bool = True
    vignette: bool = True
    palette_gradient: bool = True
    letterbox: bool = False
    show_sections: bool = False
    # 자막 색: GUI가 _color_state에서 주입(메인 라벨·미리보기와 통일). 기본값은 기획서 자막색.
    fill_color: str = DEFAULT_FILL_COLOR
    unfilled_color: str = DEFAULT_UNFILLED_COLOR
    outline_color: str = DEFAULT_OUTLINE_COLOR
    # 카메라·시각 효과: 미리보기 '효과 편집' 모달 설정과 동일본(WYSIWYG 보장).
    effects: EffectSettings = field(default_factory=EffectSettings)

    def compositor_opts(self) -> CompositorOpts:
        return CompositorOpts(
            width=self.width, height=self.height, fps=self.fps,
            subs_on=self.subs_on, sub_x=self.sub_x, sub_y=self.sub_y,
            font_size=self.font_size, grain=self.grain, vignette=self.vignette,
            palette_gradient=self.palette_gradient, letterbox=self.letterbox,
            show_sections=self.show_sections,
            fill_color=self.fill_color, unfilled_color=self.unfilled_color,
            outline_color=self.outline_color,
            effects=self.effects,
        )


@dataclass
class ExportResult:
    """내보내기 결과. GUI는 이 값으로 리포트/폴더 열기 제안을 결정한다."""

    success: bool
    cancelled: bool = False
    out_path: str = ""
    error: str | None = None
    frames_rendered: int = 0
    duration_s: float = 0.0


def sanitize_title(title: str, max_len: int = 80) -> str:
    """메타데이터 title 값 정제: 개행·따옴표 제거, 길이 제한, 빈 값 폴백."""
    cleaned = re.sub(r'[\r\n"\']', " ", title or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:max_len].strip()
    return cleaned or "MV"


def build_ffmpeg_cmd(opts: ExportOptions, duration_s: float) -> list:
    """ffmpeg 인자 조립(기획서 §6.4). 테스트에서 실행 없이 검증한다.

    픽셀 포맷은 rgb24(RGB888 파이프)로 스펙 그대로 유지하고, 인코딩 시
    yuv420p로 변환해 호환성을 확보한다.
    """
    title = sanitize_title(opts.title)
    return [
        "ffmpeg", "-y",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "-s", f"{opts.width}x{opts.height}",
        "-r", str(opts.fps),
        "-i", "pipe:0",
        "-i", opts.audio_path,
        "-c:v", "libx264", "-preset", "medium", "-crf", "18",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k",
        "-t", f"{duration_s:.3f}",
        "-movflags", "+faststart",
        "-metadata", f"title={title}",
        opts.out_path,
    ]


def _find_ffmpeg() -> str:
    """PATH → 프로젝트 폴더 순으로 ffmpeg 실행파일을 찾는다."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    project_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for name in ("ffmpeg.exe", "ffmpeg"):
        candidate = os.path.join(project_dir, name)
        if os.path.isfile(candidate):
            return candidate
    raise ExportError(
        "FFmpeg를 찾을 수 없습니다.\n"
        "FFmpeg를 설치한 뒤 PATH에 추가하거나, 같은 폴더에 ffmpeg.exe를 두세요."
    )


def _resolve_duration(opts: ExportOptions) -> float:
    """오디오 길이(초). opts에 없으면 헤더 읽기로 추정한다."""
    if opts.duration_s and opts.duration_s > 0:
        return float(opts.duration_s)
    try:
        import soundfile as sf   # 앱 시작 시간 절감을 위해 지연 임포트
        info = sf.info(opts.audio_path)
        if info.duration <= 0:
            raise ExportError("오디오 길이가 0입니다.")
        return float(info.duration)
    except ExportError:
        raise
    except Exception as e:
        raise ExportError(f"오디오 길이를 읽을 수 없습니다: {e}")


def _read_stderr_tail(path: str, limit: int = 2000) -> str:
    try:
        with open(path, "rb") as f:
            data = f.read()
        tail = data[-limit:].decode("utf-8", errors="replace")
        return tail.strip()
    except Exception:
        return ""


def export_video(opts: ExportOptions, on_progress=None, should_cancel=None) -> ExportResult:
    """렌더→파이프→인코딩 단일 패스 내보내기.

    파라미터:
        on_progress(percent:int, status:str): 프레임 기반 진행률 콜백.
        should_cancel() -> bool: 매 프레임 폴링. True면 즉시 킬+부분파일 삭제.

    반환: ExportResult. 실패 시 error에 한국어 사유, 취소 시 cancelled=True.
    """
    if not opts.audio_path or not os.path.isfile(opts.audio_path):
        raise ExportError("오디오 파일이 없습니다. 오디오를 먼저 설정하세요.")
    if not opts.scenes:
        raise ExportError("자막(LRC)이 비어 있어 내보낼 수 없습니다.")

    duration_s = _resolve_duration(opts)
    total_frames = max(1, int(round(duration_s * opts.fps)))
    renderer = MvRenderer(
        scenes=opts.scenes, features=opts.features,
        cover_img=_load_cover(opts.cover_path), opts=opts.compositor_opts(),
    )
    ffmpeg = _find_ffmpeg()
    cmd = build_ffmpeg_cmd(opts, duration_s)
    cmd[0] = ffmpeg  # 탐색된 절대 경로로 교체

    stderr_path = None
    proc = None
    try:
        stderr_file = tempfile.NamedTemporaryFile(
            prefix="mv_export_", suffix=".log", delete=False)
        stderr_path = stderr_file.name
        stderr_file.close()
        with open(stderr_path, "wb") as err_fh:
            proc = subprocess.Popen(
                cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=err_fh,
            )
            progress_step = max(1, total_frames // PROGRESS_DIVISOR)
            frame_bytes_w = opts.width * 3
            rendered = 0
            for frame_idx in range(total_frames):
                if should_cancel is not None and should_cancel():
                    _kill_and_cleanup(proc, opts.out_path)
                    return ExportResult(
                        success=False, cancelled=True, out_path=opts.out_path,
                        error="사용자 취소", frames_rendered=rendered,
                        duration_s=duration_s,
                    )
                t = frame_idx / opts.fps
                img = renderer.render_frame(t)
                rgb = img.convertToFormat(QImage.Format_RGB888)
                bpl = rgb.bytesPerLine()
                raw = bytes(rgb.constBits())
                stdin = proc.stdin
                for y in range(opts.height):
                    start = y * bpl
                    stdin.write(raw[start:start + frame_bytes_w])
                rendered += 1
                if on_progress and (frame_idx % progress_step == 0 or frame_idx == total_frames - 1):
                    pct = int((frame_idx + 1) * 100 / total_frames)
                    on_progress(pct, f"프레임 렌더링·인코딩 중 {pct}%")
            try:
                stdin.close()
            except Exception:
                pass
            rc = proc.wait()
        if rc != 0:
            tail = _read_stderr_tail(stderr_path)
            raise ExportError(
                "ffmpeg 인코딩 실패(종료 코드 {0}).\n{1}".format(rc, tail[-600:] or "로그 없음")
            )
        return ExportResult(
            success=True, out_path=opts.out_path, frames_rendered=rendered,
            duration_s=duration_s,
        )
    except ExportError:
        _kill_and_cleanup(proc, opts.out_path)
        raise
    except BrokenPipeError:
        _kill_and_cleanup(proc, opts.out_path)
        tail = _read_stderr_tail(stderr_path) if stderr_path else ""
        raise ExportError(f"파이프 끊김(인코더 조기 종료).\n{tail[-600:] or '로그 없음'}")
    except OSError as e:
        _kill_and_cleanup(proc, opts.out_path)
        raise ExportError(f"프로세스 실행 실패: {e}")
    finally:
        if stderr_path and os.path.isfile(stderr_path):
            try:
                os.remove(stderr_path)
            except Exception:
                pass


def _load_cover(cover_path):
    """커버 이미지를 로드한다. 경로 없거나 손상 시 None(팔레트 폴백)."""
    if not cover_path:
        return None
    img = QImage(cover_path)
    return img if not img.isNull() else None


def _kill_and_cleanup(proc, out_path):
    """취소/실패 시 프로세스 종료 + 부분 출력 파일 삭제(NFR-3 잔여물 금지)."""
    if proc is not None:
        try:
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except Exception:
            pass
    if out_path and os.path.isfile(out_path):
        try:
            os.remove(out_path)
        except Exception:
            pass
