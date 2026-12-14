# -*- coding: utf-8 -*-
"""MV 프레임 합성기 (기획서 v2 §6.3).

렌더 시작 전 1회 사전 계산(NFR-7): 팔레트 지배색·커버 블러 베이스·그레인 타일·비네트.
프레임당 비용 = 카메라 변환 drawImage + 자막 텍스트 + 오버레이 몇 장.
카메라 상태 머신: 장면별 선형 푸시인 + 온셋 스냅 줌(감쇠 300ms, 클램프 1.0~1.12)
+ 장면 경계 휘핑 팬(250ms ease-out)과 화이트 플래시(2프레임, 알파 ≤0.15).
자막 채움 로직은 ui/karaoke_label.py의 _compute_fill_width와 동일 의미론을 유지한다.
UI 의존성은 PySide6 QPainter뿐이며 오프스크린 QImage으로도 동작한다(헤드리스 테스트 가능).
"""

import math
import random
from bisect import bisect_right
from dataclasses import dataclass

import numpy as np
from PySide6.QtCore import QRectF, QPointF, Qt
from PySide6.QtGui import (
    QColor, QFont, QFontMetrics, QImage, QLinearGradient, QPainter,
    QPainterPath, QPen, QRadialGradient,
)

from core.lrc_scene import flatten_lines, locate_line

# ── 카메라 상수 (NFR-9) ──────────────────────────────────────────────
ZOOM_VERSE = 1.06          # verse: 선형 푸시인 목표 배율
ZOOM_CHORUS = 1.14         # chorus: 강한 푸시인 (기능테스트 2026-12-14: 모션 미미 → 강화)
ZOOM_DEFAULT = 1.04        # 섹션명 없는 장면의 기본 푸시인
ZOOM_MAX = 1.24            # 스냅 줌 포함 총 클램프 상한(SNAP_BUMP↑에 따른 헤드룸)
SNAP_BUMP = 0.08           # 온셋 스냅 줌 추가량 (0.06→0.08: 비트감 강화)
SNAP_DECAY_SEC = 0.30      # 스냅 줌 감쇠 시간
SNAP_ATTACK_SEC = 0.05     # 스냅 줌 어택(lift) 시간 — 경계 점프 제거용
PAN_ATTACK_SEC = 0.04      # 휘핑 팬 어택 시간 — 경계 직후 수평 점프 제거용
PAN_SHIFT_RATIO = 0.08     # 휘핑 팬 수평 이동량(캔버스 너비 대비)
PAN_DURATION_SEC = 0.25    # 휘핑 팬 지속(ease-out)
FLASH_FRAMES = 2           # 장면 경계 화이트 플래시 프레임 수
FLASH_ALPHA = 0.15         # 플래시 알파 상한
DRIFT_RATIO = 0.02         # 켄번즈 연속 드리프트 팬 진폭(사인, 캔버스 너비 대비)
DRIFT_PERIOD_SEC = 9.0     # 드리프트 팬 주기(초) — 켄번즈 모션 가독성 확보

# ── 레터박스 상수 (기능테스트 2026-12-14: 미구현 발견 → 신규) ────────────
CINEMATIC_RATIO = 2.39          # 시네마틱 콘텐츠 화면비 목표(와이드스크린)
LETTERBOX_MAX_BAR_RATIO = 0.18  # 한쪽 바 높이 상한(캔버스 높이 대비) — 세로 화면 보호

# ── 효과 상수 ────────────────────────────────────────────────────────
COVER_MARGIN = 1.30        # 블러 베이스를 캔버스보다 크게 만들어 줌/팬 여백 확보
COVER_OPACITY = 0.88       # 블러 커버 불투명도(팔레트 그라데이션이 비치도록)
VIGNETTE_ALPHA = 0.35      # 비네트 가장자리 알파(기획서 0.3~0.4)
GRAIN_ALPHA = 0.04         # 그레인 알파(기획서 4%)
GRAIN_TILE_SIZE = 256
GRAIN_SEED = 42             # 결정론적 노이즈 시드

# ── 자막 기본색 (GUI 설정과 동기화 가능, opts로 오버라이드) ─────────
DEFAULT_FILL_COLOR = "#fbbf24"    # 채워진 단어(하이라이트)
DEFAULT_UNFILLED_COLOR = "#94a3b8"  # 미채움 단어
DEFAULT_OUTLINE_COLOR = "#000000"   # 외곽선 스트로크


@dataclass
class CompositorOpts:
    """렌더 옵션. export_section의 위젯 값에서 구성된다."""

    width: int = 1920
    height: int = 1080
    fps: int = 30
    subs_on: bool = True
    sub_x: float = 50.0        # 자막 중심 X(%), 5~95 클램프는 UI에서
    sub_y: float = 78.0        # 자막 기준선 Y(%)
    font_size: int = 44        # 1080p 기준 픽셀, 짧은 변/1080으로 스케일
    grain: bool = True
    vignette: bool = True
    palette_gradient: bool = True
    letterbox: bool = False
    show_sections: bool = False
    fill_color: str = DEFAULT_FILL_COLOR
    unfilled_color: str = DEFAULT_UNFILLED_COLOR
    outline_color: str = DEFAULT_OUTLINE_COLOR

    def short_side(self) -> int:
        return min(self.width, self.height)

    def font_px(self) -> int:
        scale = self.short_side() / 1080.0
        return max(12, int(round(self.font_size * scale)))


def extract_palette(img: QImage, n_colors: int = 2):
    """커버 이미지에서 지배색 n개를 추출한다(히스토그램 양자화, 결정론적).

    64×64로 다운스케일 후 채널별 4비트 양자화 빈도 상위 버킷의 평균색을 쓴다.
    동일 입력 → 동일 출력(기획서 §6.9 항목 9).
    """
    if img is None or img.isNull():
        return []
    small = img.scaled(64, 64, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    small = small.convertToFormat(QImage.Format_RGB888)
    w, h = small.width(), small.height()
    raw = bytes(small.constBits())[:w * h * 3]
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(h, w, 3).astype(np.int32)
    packed = arr[..., 0] * 256 + arr[..., 1] * 16 + (arr[..., 2] >> 4)
    flat = packed.ravel()
    keys, counts = np.unique(flat, return_counts=True)
    order = np.argsort(-counts)[:n_colors]
    colors = []
    for k in order:
        key = int(keys[k])
        rb = key // 256
        gb = (key // 16) % 16
        bb = key % 16
        mask = packed == key
        mean = arr[mask].mean(axis=0)
        colors.append(QColor(
            int(round(mean[0])) | (rb << 4),
            int(round(mean[1])) | (gb << 4),
            int(round(mean[2])) | (bb << 4),
        ))
    return colors


class CameraMachine:
    """장면·온셋 피처로부터 프레임별 줌/팬/플래시 상태를 계산한다."""

    def __init__(self, scenes, features):
        self.scenes = scenes or []
        self.features = features
        self._starts = [s.start_s for s in self.scenes]
        self._onsets = list(getattr(features, "onsets", []) or [])

    def _scene_at(self, t: float):
        idx = bisect_right(self._starts, t) - 1
        if idx < 0:
            return None
        return self.scenes[idx]

    def zoom_at(self, t: float) -> float:
        """장면별 선형 푸시인 + 최근 온셋 스냅 줌. 클램프 [1.0, ZOOM_MAX]."""
        scene = self._scene_at(t)
        if scene is None:
            base = ZOOM_DEFAULT
        else:
            span = max(1e-6, scene.end_s - scene.start_s)
            prog = min(1.0, max(0.0, (t - scene.start_s) / span))
            name = (scene.name or "").lower()
            target = ZOOM_CHORUS if "chorus" in name else (
                ZOOM_VERSE if scene.name else ZOOM_DEFAULT)
            base = 1.0 + (target - 1.0) * prog
        # 온셋 스냅: 어택(0~50ms 램프) 후 디케이 감쇠의 연속 엔벨로프를 쓴다.
        # 기존 즉각 점프는 스크럽 시 커버가 8%씩 튈 원인이었다(2026-12-14 신고).
        bump = 0.0
        for o in self._onsets:
            dt = t - o
            if 0.0 <= dt < SNAP_ATTACK_SEC + SNAP_DECAY_SEC:
                if dt < SNAP_ATTACK_SEC:
                    env = dt / SNAP_ATTACK_SEC
                else:
                    env = max(0.0, 1.0 - (dt - SNAP_ATTACK_SEC) / SNAP_DECAY_SEC)
                bump = max(bump, SNAP_BUMP * env)
        return min(ZOOM_MAX, max(1.0, base + bump))

    def pan_offset_x(self, t: float) -> float:
        """장면 경계 직후 250ms ease-out 수평 오프셋. 경계 없으면 0."""
        idx = bisect_right(self._starts, t) - 1
        if idx <= 0:
            return 0.0
        boundary = self.scenes[idx].start_s
        dt = t - boundary
        if not (0.0 <= dt < PAN_DURATION_SEC):
            return 0.0
        frac = dt / PAN_DURATION_SEC
        decay = (1.0 - frac) ** 3                # ease-out: 경계에서 최대 → 0 감쇠
        # 어택 램프: 경계 직후 즉각 수평 점프(캔버스 너비의 8%)를 막는다.
        decay *= min(1.0, dt / PAN_ATTACK_SEC)
        direction = 1.0 if idx % 2 == 0 else -1.0
        return direction * PAN_SHIFT_RATIO * decay

    def drift_offset_x(self, t: float) -> float:
        """켄번즈 연속 드리프트 팬: 사인 기반 수평 오프셋(캔버스 너비 비율).

        휘핑 팬(경계 이벤트)과 분리된 상시 모션으로 켄번즈 가독성을 확보한다.
        COVER_MARGIN(1.30)의 좌우 여백보다 항상 작아 가장자리 노출 없음.
        """
        return DRIFT_RATIO * math.sin(2.0 * math.pi * t / DRIFT_PERIOD_SEC)

    def flash_alpha(self, t: float) -> float:
        """장면 경계 직후 FLASH_FRAMES 프레임 화이트 플래시 알파."""
        idx = bisect_right(self._starts, t) - 1
        if idx <= 0 or not self.features:
            return 0.0
        boundary = self.scenes[idx].start_s
        frame_w = 1.0 / max(1, getattr(self.features, "fps", 30))
        return FLASH_ALPHA if 0.0 <= t - boundary < FLASH_FRAMES * frame_w else 0.0


def compute_fill_width(fm, full_text: str, words, position: float) -> float:
    """KaraokeLabel._compute_fill_width와 동일 의미론의 단어별 부분 채움 너비.

    words: [(wstart, wend, wtext), ...]. 타이밍 없으면 0.0(전부 미채움).
    현재 단어 진행률은 선형 보간한다.
    """
    if not words or not full_text:
        return 0.0
    ranges = []
    char_pos = 0
    for wstart, wend, wtext in words:
        i = full_text.find(wtext, char_pos)
        if i < 0:
            i = char_pos
        ranges.append((i, i + len(wtext), wstart, wend, wtext))
        char_pos = i + len(wtext)
    fill = 0.0
    for i, j, wstart, wend, wtext in ranges:
        if position >= wend:
            fill = fm.horizontalAdvance(full_text[:j])
            continue
        if position >= wstart:
            frac = (position - wstart) / max(1e-6, wend - wstart)
            return fm.horizontalAdvance(full_text[:i]) + \
                fm.horizontalAdvance(wtext) * frac
        return fm.horizontalAdvance(full_text[:i])
    return fm.horizontalAdvance(full_text)


def split_two_lines(text: str):
    """긴 자막 줄을 공백 기준 중간 지점에서 두 줄로 나눈다.

    나눌 공백이 없으면 [text] 반환. 렌더에서 한 줄에 압축돼 붙어 보이는 것을 막는다.
    """
    if " " not in text:
        return [text]
    mid = len(text) // 2
    lo = text.rfind(" ", 0, mid)
    hi = text.find(" ", mid)
    cands = [p for p in (lo, hi) if p >= 0]
    if not cands:
        return [text]
    cut = min(cands, key=lambda pos: abs(pos - mid))
    first = text[:cut].rstrip()
    second = text[cut + 1:].lstrip()
    return [first, second] if first and second else [text]


class MvRenderer:
    """사전 계산 자산을 보유하며 프레임마다 QImage를 반환하는 합성기."""

    def __init__(self, scenes, features=None, cover_img=None, opts=None):
        self.opts = opts or CompositorOpts()
        self.scenes = list(scenes or [])
        self.features = features
        self.camera = CameraMachine(self.scenes, features)
        self._lines = flatten_lines(self.scenes)
        self._line_starts = [ln.start_s for ln in self._lines]
        self.palette = extract_palette(cover_img) if cover_img is not None else []
        self._blur_pix = self._build_blur_cover(cover_img)
        self._grain_tile = self._build_grain_tile()
        self._vignette_pix = self._build_vignette()

    # ---------- 사전 계산 ----------
    def _build_blur_cover(self, cover_img):
        if cover_img is None or cover_img.isNull():
            return None
        w = max(1, int(self.opts.width * COVER_MARGIN))
        h = max(1, int(self.opts.height * COVER_MARGIN))
        big = cover_img.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        small = big.scaled(max(1, w // 8), max(1, h // 8),
                           Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
        return small.scaled(w, h, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)

    def _build_grain_tile(self):
        rng = random.Random(GRAIN_SEED)
        arr = np.frombuffer(bytes(rng.getrandbits(8)
                                  for _ in range(GRAIN_TILE_SIZE ** 2)),
                            dtype=np.uint8).reshape(GRAIN_TILE_SIZE, GRAIN_TILE_SIZE)
        img = QImage(arr.tobytes(), GRAIN_TILE_SIZE, GRAIN_TILE_SIZE,
                     QImage.Format_Grayscale8)
        return img.copy()  # 버퍼 수명 분리

    def _build_vignette(self):
        w, h = self.opts.width, self.opts.height
        pix = QImage(w, h, QImage.Format_ARGB32_Premultiplied)
        pix.fill(Qt.transparent)
        p = QPainter(pix)
        grad = QRadialGradient(w / 2, h / 2, max(w, h) * 0.72)
        c = QColor(0, 0, 0)
        grad.setColorAt(0.55, QColor(c.red(), c.green(), c.blue(), 0))
        grad.setColorAt(1.0, QColor(c.red(), c.green(), c.blue(), int(255 * VIGNETTE_ALPHA)))
        p.setBrush(grad)
        p.setPen(Qt.NoPen)
        p.drawRect(0, 0, w, h)
        p.end()
        return pix

    # ---------- 프레임 렌더 ----------
    def render_frame(self, t: float) -> QImage:
        o = self.opts
        img = QImage(o.width, o.height, QImage.Format_RGB32)
        img.fill(QColor(15, 23, 42))  # 팔레트 실패 시 폴백 딥슬레이트
        p = QPainter(img)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.TextAntialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)

        self._draw_background(p, t)
        self._draw_cover(p, t)
        if o.subs_on:
            self._draw_subtitles(p, t)
        if o.vignette and self._vignette_pix is not None:
            p.drawImage(0, 0, self._vignette_pix)
        if o.grain and self._grain_tile is not None:
            self._draw_grain(p, int(t * o.fps))
        flash = self.camera.flash_alpha(t)
        if flash > 0:
            p.fillRect(0, 0, o.width, o.height,
                       QColor(255, 255, 255, int(255 * min(flash, FLASH_ALPHA))))
        # 레터박스: 그레인/플래시 위에 그려 순검정 유지 (WYSIWYG 일관성)
        if o.letterbox:
            bar_h = self._letterbox_bar_height()
            if bar_h > 0:
                black = QColor(0, 0, 0)
                p.fillRect(0, 0, o.width, bar_h, black)
                p.fillRect(0, o.height - bar_h, o.width, bar_h, black)
        p.end()
        return img

    def _letterbox_bar_height(self) -> int:
        """시네마틱(2.39:1) 콘텐츠 기준 상·하단 바 높이. 한쪽 상한 LETTERBOX_MAX_BAR_RATIO."""
        o = self.opts
        target = int(round(o.width / CINEMATIC_RATIO))
        spare = o.height - target
        if spare <= 0:
            return 0
        return min(spare // 2, int(o.height * LETTERBOX_MAX_BAR_RATIO))

    def _draw_background(self, p: QPainter, t: float):
        o = self.opts
        if o.palette_gradient and len(self.palette) >= 1:
            grad = QLinearGradient(0, 0, 0, o.height)
            grad.setColorAt(0.0, self.palette[0])
            grad.setColorAt(1.0, self.palette[-1].darker(130))
            p.fillRect(0, 0, o.width, o.height, grad)
        elif len(self.palette) == 1:
            p.fillRect(0, 0, o.width, o.height, self.palette[0].darker(120))

    def _draw_cover(self, p: QPainter, t: float):
        if self._blur_pix is None:
            return
        o = self.opts
        zoom = self.camera.zoom_at(t)
        pan_dx = self.camera.pan_offset_x(t) * o.width
        drift_dx = self.camera.drift_offset_x(t) * o.width
        bw, bh = self._blur_pix.width(), self._blur_pix.height()
        x = (o.width - bw) / 2 + pan_dx + drift_dx
        y = (o.height - bh) / 2
        p.save()
        p.setOpacity(COVER_OPACITY)
        p.translate(o.width / 2, o.height / 2)
        p.scale(zoom, zoom)
        p.translate(-o.width / 2, -o.height / 2)
        p.drawImage(QRectF(x, y, bw, bh), self._blur_pix)
        p.restore()

    def _draw_subtitles(self, p: QPainter, t: float):
        o = self.opts
        line = locate_line(self.scenes, t)
        if line is None or not line.full_text:
            return
        font_px = o.font_px()
        font = QFont()
        font.setPixelSize(font_px)
        font.setBold(True)
        fm = QFontMetrics(font)
        text_w = fm.horizontalAdvance(line.full_text)
        cx = o.width * max(5.0, min(95.0, o.sub_x)) / 100.0
        baseline_y = o.height * max(5.0, min(95.0, o.sub_y)) / 100.0 + fm.ascent() / 2
        left = cx - text_w / 2

        # 직전 줄: 상단 축소 + 디밍(불투명도 40%)
        idx = bisect_right(self._line_starts, t) - 1
        if idx > 0:
            prev = self._lines[idx - 1]
            if prev.full_text:
                pf = QFont()
                pf.setPixelSize(max(10, int(font_px * 0.6)))
                pf.setBold(False)
                pfm = QFontMetrics(pf)
                pw = pfm.horizontalAdvance(prev.full_text)
                # 레터박스 ON이면 상단 바 아래로 내려 가림 방지
                top_safe = self._letterbox_bar_height() if o.letterbox else 0
                py = max(o.height * 0.10, top_safe + o.height * 0.05) + pfm.ascent() / 2
                p.save()
                p.setOpacity(0.4)
                p.setPen(QColor(226, 232, 240))
                p.drawText(QRectF(o.width / 2 - pw / 2, py - pfm.height(), pw, pfm.height()),
                           Qt.AlignCenter, prev.full_text)
                p.restore()

        # 현재 줄: 외곽선 스트로크 → 미채움 색 → 채워진 부분 클립 채움.
        # 캔버스 너비의 92%를 넘는 줄은 공백 기준 두 줄로 나눠 붙어보이지 않게 한다.
        lines_txt = [line.full_text]
        if text_w > o.width * 0.92:
            split = split_two_lines(line.full_text)
            if len(split) == 2:
                lines_txt = split
        H = fm.height()
        if len(lines_txt) == 2 and baseline_y + int(H * 0.6) + fm.descent() > o.height:
            baseline_y -= int(H * 0.45)   # 하단 오버플로 방지
        left = cx - fm.horizontalAdvance(line.full_text) / 2   # 단일 줄 폴백용
        baselines, lefts = [], []
        for i, txt in enumerate(lines_txt):
            w_i = fm.horizontalAdvance(txt)
            lefts.append(cx - w_i / 2)
            if len(lines_txt) == 1:
                baselines.append(baseline_y)
            else:
                baselines.append(baseline_y - int(H * 0.5) if i == 0
                                 else baseline_y + int(H * 0.6))
        outline_pen = QPen(QColor(o.outline_color), max(2, round(font_px * 0.05)))
        outline_pen.setJoinStyle(Qt.RoundJoin)
        paths = []
        for txt, lx, by in zip(lines_txt, lefts, baselines):
            path = QPainterPath()
            path.addText(QPointF(lx, by), font, txt)
            p.strokePath(path, outline_pen)
            p.fillPath(path, QColor(o.unfilled_color))
            paths.append((path, lx, by))
        words = [(w.start_s, w.end_s, w.text) for w in line.words]
        fill_w = compute_fill_width(fm, line.full_text, words, t)
        if fill_w > 0:
            adv1 = fm.horizontalAdvance(lines_txt[0] + " ") if len(lines_txt) == 2 else 0
            idx_line = 1 if (len(paths) == 2 and fill_w > adv1) else 0
            path, lx, by = paths[idx_line]
            off = fill_w - adv1 if idx_line == 1 else fill_w
            p.save()
            p.setClipRect(QRectF(lx - font_px, by - fm.ascent() - 4,
                                 max(1.0, off + font_px * 0.2), fm.height() + 8))
            p.fillPath(path, QColor(o.fill_color))
            p.restore()

        # 섹션 배지(토글 시만): 장면 이름 좌상단 표시
        scene = self.camera._scene_at(t)
        if o.show_sections and scene and scene.name:
            sf = QFont()
            sf.setPixelSize(max(12, int(font_px * 0.45)))
            p.setFont(sf)
            p.setPen(QColor(255, 255, 255, 160))
            # 레터박스 ON이면 상단 바 아래로 내려 가림 방지
            badge_y = max(o.height * 0.04,
                          (self._letterbox_bar_height() if o.letterbox else 0) + o.height * 0.02)
            p.drawText(QRectF(o.width * 0.03, badge_y, o.width * 0.3, font_px),
                       Qt.AlignLeft | Qt.AlignVCenter, scene.name)

    def _draw_grain(self, p: QPainter, frame_idx: int):
        o = self.opts
        ox = (frame_idx * 37) % GRAIN_TILE_SIZE
        oy = (frame_idx * 53) % GRAIN_TILE_SIZE
        p.save()
        p.setOpacity(GRAIN_ALPHA)
        p.translate(-ox, -oy)
        tile = QImage(self._grain_tile)
        for yy in range(0, o.height + GRAIN_TILE_SIZE, GRAIN_TILE_SIZE):
            for xx in range(0, o.width + GRAIN_TILE_SIZE, GRAIN_TILE_SIZE):
                p.drawImage(xx, yy, tile)
        p.restore()


def render_frame(t: float, scenes, features=None, cover_img=None,
                 opts: CompositorOpts = None) -> QImage:
    """기획서 §6.3 시그니처의 단발 렌더 헬퍼(매 프레임 사전계산 오버헤드 회피용은 MvRenderer)."""
    return MvRenderer(scenes, features, cover_img, opts).render_frame(t)
