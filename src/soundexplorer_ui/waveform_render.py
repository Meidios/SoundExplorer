"""Cached sample layer and frame-based overlays for the preview canvas."""

import numpy as np
from PySide6.QtCore import QPointF, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap, QPolygonF

from . import motion, signal_graphics, theme
from .i18n import tr
from .timeline import timecode


def _waveform_arrays(values):
    if isinstance(values, dict):
        positive = np.asarray(values.get("positive", []), dtype=np.float32)
        negative = np.asarray(values.get("negative", []), dtype=np.float32)
        count = min(len(positive), len(negative))
        amplitude = np.maximum(np.abs(positive[:count]), np.abs(negative[:count]))
        return amplitude, -amplitude
    array = np.asarray(values if values is not None else [], dtype=np.float32)
    if array.ndim == 2 and array.shape[1] >= 2:
        amplitude = np.maximum(np.abs(array[:, 0]), np.abs(array[:, 1]))
        return amplitude, -amplitude
    if array.ndim == 1:
        amplitude = np.abs(array)
        return amplitude, -amplitude
    return np.empty(0, dtype=np.float32), np.empty(0, dtype=np.float32)


def _waveform_channel_arrays(values):
    if isinstance(values, dict) and "channels" in values:
        values = values["channels"]
    array = np.asarray(values if values is not None else [], dtype=np.float32)
    if array.ndim == 3 and array.shape[2] >= 2:
        channels = []
        for channel in array:
            amplitude = np.maximum(np.abs(channel[:, 0]), np.abs(channel[:, 1]))
            channels.append((amplitude, -amplitude))
        return channels
    positive, negative = _waveform_arrays(values)
    return [(positive, negative)] if len(positive) else []


def _waveform_amplitude_for_pixels(positive, negative, target):
    """Return a symmetric pixel envelope, preserving peaks while reducing."""
    count = min(len(positive), len(negative))
    target = max(0, int(target))
    if count <= 0 or target <= 0:
        return np.empty(0, dtype=np.float32)
    amplitude = np.maximum(
        np.abs(np.asarray(positive[:count], dtype=np.float32)), np.abs(np.asarray(negative[:count], dtype=np.float32))
    )
    if count == target:
        return amplitude
    if count < target:
        source_x = np.arange(count, dtype=np.float32)
        target_x = np.linspace(0, count - 1, target, dtype=np.float32)
        return np.interp(target_x, source_x, amplitude).astype(np.float32)
    edges = np.linspace(0, count, target + 1, dtype=np.int64)
    return np.maximum.reduceat(amplitude, edges[:-1])


def _waveform_colors_for_pixels(colors, target):
    target = max(0, int(target))
    if target <= 0:
        return np.empty((0, 3), dtype=np.float32)
    array = np.asarray(colors if colors is not None and len(colors) else [(70, 70, 70)], dtype=np.float32)
    if array.ndim != 2 or array.shape[1] < 3:
        array = np.asarray([(70, 70, 70)], dtype=np.float32)
    array = array[:, :3]
    if len(array) == target:
        return array
    if len(array) == 1:
        return np.repeat(array, target, axis=0)
    source_x = np.arange(len(array), dtype=np.float32)
    target_x = np.linspace(0, len(array) - 1, target, dtype=np.float32)
    return np.column_stack([np.interp(target_x, source_x, array[:, channel]) for channel in range(3)]).astype(
        np.float32
    )


def _visible(values, timeline):
    n = len(values)
    first = timeline.start * n // timeline.frames
    last = (timeline.end * n + timeline.frames - 1) // timeline.frames
    return values[first:last]


def render_layer(wave):
    timeline = wave.timeline
    dpr = wave.devicePixelRatioF()
    width = max(1, round(wave.width() * dpr))
    height = max(1, round(wave.plot_height * dpr))
    rgba = np.zeros((height, width, 4), dtype=np.uint8)
    colors = _waveform_colors_for_pixels(_visible(wave._colors, timeline), width)
    if theme.signal:
        # Preserve the spectral palette. Only neutral bins get the new sample ink.
        neutral = np.ptp(colors, axis=1) == 0
        # At 1:1 the resampler returns a view of the original (possibly read-only) analysis.
        colors = colors.copy()
        colors[neutral] = QColor(theme.SIGNAL_SAMPLES).getRgb()[:3]
        wave._signal_spectral = not neutral.all()
    if theme.graphite:
        # Only spectral analysis contributes hue. Unanalysed and silent bins stay neutral.
        gray = QColor(theme.GRAPHITE_WAVE_INK).red()
        chroma = np.ptp(colors, axis=1, keepdims=True) / 255
        colors = gray + (colors - gray) * chroma
    if wave.detail is not None:
        lanes = [(a, -a) for a in wave.detail]
    else:
        lanes = [(_visible(upper, timeline), _visible(lower, timeline)) for upper, lower in wave._channel_envelopes]
    for i, (upper, lower) in enumerate(lanes):
        if wave.detail is not None and len(upper) < width:
            # A frame occupies its own interval when zoomed past one pixel per sample.
            amp = upper[np.arange(width) * len(upper) // width] * wave.vzoom
        else:
            amp = _waveform_amplitude_for_pixels(upper, lower, width) * wave.vzoom
        top = i * height // len(lanes)
        bottom = (i + 1) * height // len(lanes)
        mid = (bottom + top) / 2
        channel = rgba[top:bottom]
        channel[:, :, :3] = np.clip(colors * np.minimum(1, 0.65 + amp[:, None] * 1.2), 0, 255)
        distances = np.abs(np.arange(top, bottom, dtype=np.float32) + 0.5 - mid)
        alpha = 72 if len(lanes) == 2 and wave.channel_buttons[i].isChecked() else 255
        channel[:, :, 3] = np.where(distances[:, None] <= np.maximum(0.5, amp * (bottom - top) * 0.46), alpha, 0)
    image = QImage(rgba.data, width, height, width * 4, QImage.Format_RGBA8888)
    layer = QPixmap.fromImage(image)
    layer.setDevicePixelRatio(dpr)
    return layer


def _draw_signal_layer(wave, painter, layer, rect):
    # Selection drags and playhead ticks reuse the same alpha mask, including muted lanes.
    if wave._signal_tint is None:
        tinted = QPixmap(layer)
        with QPainter(tinted) as tint:
            tint.setCompositionMode(QPainter.CompositionMode_SourceAtop)
            tint.setOpacity(0.24 if wave._signal_spectral else 0.97)
            tint.fillRect(layer.rect(), QColor(theme.highlight))
        wave._signal_tint = tinted
    # Paint each sample once so muted channels retain their original opacity.
    for strip, pixmap in (
        (QRect(0, rect.top(), rect.left(), rect.height()), layer),
        (rect, wave._signal_tint),
        (QRect(rect.right() + 1, rect.top(), wave.width() - rect.right() - 1, rect.height()), layer),
    ):
        if strip.isValid():
            painter.save()
            painter.setClipRect(strip, Qt.IntersectClip)
            painter.drawPixmap(0, wave.ruler_height, pixmap)
            painter.restore()


def badge(p, rect, text, color, *, active=False):
    if active and theme.signal:
        p.fillRect(rect, QColor(theme.highlight))
        p.setPen(QColor(theme.SIGNAL_INK))
        p.drawText(rect, Qt.AlignCenter, text)
        return
    p.fillRect(rect, QColor(theme.CANVAS))
    p.setPen(color)
    p.drawText(rect, Qt.AlignCenter, text)


def _draw_layer(wave, painter, top, pos, selected):
    layer = wave._render_waveform_layer()
    if selected.isValid():
        _draw_signal_layer(wave, painter, layer, selected)
        return
    if not theme.graphite or pos <= 0:
        painter.drawPixmap(0, top, layer)
        return
    # Progress changes only the clip and opacity, never the cached sample layer.
    split = min(pos, wave.width())
    painter.save()
    painter.setClipRect(0, top, split, wave.plot_height)
    painter.setOpacity(0.57)
    painter.drawPixmap(0, top, layer)
    if split < wave.width():
        painter.setClipRect(split, top, wave.width() - split, wave.plot_height)
        painter.setOpacity(1)
        painter.drawPixmap(0, top, layer)
    painter.restore()


def _draw_hints(wave, p, top, h):
    view, width = wave.timeline, wave.width()

    def pixel(frame):
        return view.pixel(frame, width)

    def span(pair):
        left, right = map(pixel, pair)
        return max(0, left), min(width, max(left + 1, right))

    edit = wave.edit_hint.level
    if edit:
        for pair in wave.edit_ranges:
            a, b = span(pair)
            if b > a:
                p.fillRect(a, top, b - a, h - top, motion.accent(.13 * edit))
        for f in wave.edit_edges:
            x = pixel(f)
            if 0 <= x <= width:
                p.fillRect(x - 1, top, 3, h - top, motion.accent(.95 * edit))
                if theme.signal:
                    p.fillRect(x - 5, top, 11, 4, motion.accent(edit))
                    p.fillRect(x - 5, h - 4, 11, 4, motion.accent(edit))
        for f in wave.removed_edges:
            x = pixel(f)
            if 0 <= x <= width:
                p.setPen(QPen(motion.accent(.75 * edit), 1, Qt.DashLine))
                p.drawLine(x, top, x, h)
    if wave.edge_hint.level and wave.hint_edge and view.selection:
        left = wave.hint_edge == "left"
        x = pixel(view.selection[0 if left else 1])
        if 0 <= x <= width:
            p.fillRect(x - 2, top, 5, h - top, motion.accent(.4 * wave.edge_hint.level))
            p.fillRect(x - (2 if left else 9), top, 12, 13, motion.accent(.5 * wave.edge_hint.level))
    if wave.drag_hint.level and wave.hint_range:
        a, b = span(wave.hint_range)
        if b <= a:
            return
        level = wave.drag_hint.level
        if wave.drag_phase in ("pressed", "preparing", "ready"):
            p.fillRect(a, top, b - a, h - top, motion.accent(.12 * level))
        if wave.drag_phase == "preparing":
            p.setPen(QPen(motion.accent(level), 2, Qt.DashLine))
            p.drawLine(a, h - 3, b - 1, h - 3)
        else:
            height = 4 if wave.drag_phase == "ready" else 2
            p.fillRect(a, h - height - 1, b - a, height, motion.accent(level))


def draw_waveform(wave, p):
    view = wave.timeline
    w, h = wave.width(), wave.height()
    p.fillRect(wave.rect(), QColor(theme.CANVAS))
    if not view.frames:
        p.setPen(QColor(theme.WAVE_TEXT))
        if wave.retry.isHidden():
            p.drawText(wave.rect(), Qt.AlignCenter, tr("No audio loaded"))
        return
    p.setFont(theme.numeric_font(wave))
    fm = p.fontMetrics()
    top = wave.ruler_height
    label_h = fm.height() + 4
    h = top + wave.plot_height
    accent = QColor(theme.highlight if theme.graphite or theme.signal else theme.DEFAULT_ACCENT)
    text = QColor(theme.WAVE_TEXT)
    p.fillRect(0, 0, w, top, QColor(theme.RULER))
    ruler_label = getattr(wave, "ruler_label", timecode)
    precise = view.span / view.rate < 0.1 and ruler_label is timecode
    sample = ruler_label(view.end, view.rate, precise)
    label_width = fm.horizontalAdvance(sample) + 14
    zoom = f"{wave.vzoom:.1f}×" if wave.vzoom > 1 else ""
    zoom_width = fm.horizontalAdvance(zoom) + 10 if zoom else 0
    hover_rect = QRect()
    pos = view.pixel(round(wave._pos * view.frames), w)
    cursor_rect = QRect()
    if (theme.graphite or theme.signal) and 0 <= pos <= w:
        # Keep the tip centred on the two-pixel playhead, even at the viewport edges.
        tip_x = min(w - 2, pos) + 1
        cursor_rect = QRect(tip_x - 7, top - 11, 14, 10).intersected(wave.rect())
    if 0 <= wave._hx < w:
        x = wave._hx
        value = view.frame(x, w)
        label = ruler_label(value, view.rate, precise)
        if precise:
            label += f"  {value:,} fr"
        width = fm.horizontalAdvance(label) + 12
        left = x + 10 if x + 10 + width < w - zoom_width else max(0, x - width - 10)
        hover_rect = QRect(left, 0, width, top)
    selected = QRect()
    if theme.signal and view.selection:
        left, right = (view.pixel(frame, w) for frame in view.selection)
        left, right = max(0, left), min(w, right)
        if left < w and left <= right:
            selected = QRect(left, top, max(1, right - left), h - top)
            p.fillRect(selected, QColor(theme.signal_region))
    for x, frame, step in view.ticks(w, label_width):
        p.setPen(QColor(theme.WAVE_GRID))
        p.drawLine(x, top - 4, x, top)
        if theme.signal:
            p.setPen(QColor("#1a2020"))
            p.drawLine(x, top, x, h)
        p.setPen(text)
        stamp = ruler_label(frame, view.rate, precise)
        if step >= view.rate and frame % view.rate == 0 and ruler_label is timecode:
            stamp = stamp.split(".")[0]
        stamp_rect = QRect(x + 4, 0, fm.horizontalAdvance(stamp), top)
        if (stamp_rect.right() < w - zoom_width and not hover_rect.intersects(stamp_rect)
                and not cursor_rect.intersects(stamp_rect)):
            p.drawText(x + 4, fm.ascent() + 2, stamp)
    lanes = len(wave.detail) if wave.detail is not None else wave.channel_count
    lane = (h - top) / max(1, lanes)
    for i in range(lanes):
        y = top + round(lane * i)
        p.setPen(QColor(theme.WAVE_GRID))
        p.drawLine(0, y, w, y)
        if lanes > 2 and lane >= label_h:
            name = f"{i + 1}"
            badge(p, QRect(1, y + 1, fm.horizontalAdvance(name) + 8, label_h), name, text)
    take_labels = []
    for index, (a, b) in enumerate(wave.auto_regions):
        start, end = round(a * view.frames), round(b * view.frames)
        if start >= view.end or end <= view.start:
            continue
        x, y = view.pixel(start, w), view.pixel(end, w)
        hovered = wave.take_ranges and x <= wave._hx < y and wave._hx >= 0
        p.fillRect(max(x, 0), top, min(w, y) - max(x, 0), h - top, QColor(*theme.REGION_RGB, 55 if hovered else 24))
        if wave.take_ranges:
            left = max(x, wave.channel_buttons[0].geometry().right() + 2 if lanes == 2 else 0)
            right = min(w, y)
            number = f"{index + 1:02}"
            label_w = fm.horizontalAdvance(number) + 8
            if right - left >= label_w + 4:
                take_labels.append((QRect((left + right - label_w) // 2, top + 2, label_w, label_h),
                                    number, hovered or index == wave.current_take_index))
            elif right > left and (hovered or index == wave.current_take_index):
                p.fillRect(left, top, max(1, right - left), 3, accent)
        p.setPen(QPen(QColor(*theme.REGION_RGB, 155), 1, Qt.DashLine))
        for edge in (x, y):
            if 0 <= edge < w:
                p.drawLine(edge, top, edge, h)
    _draw_layer(wave, p, top, pos, selected)
    for a, b in wave.candidates:
        if b > view.start and a < view.end:
            x, y = max(0, view.pixel(a, w)), min(w, view.pixel(b, w))
            p.fillRect(x, top, max(1, y - x), 4, accent)
            p.fillRect(x, top + 4, max(1, y - x), h - top - 4, QColor(*theme.ACCENT_RGB, 25))
    if view.selection:
        a, b = view.selection
        x, y = view.pixel(a, w), view.pixel(b, w)
        left, right = max(0, x), min(w, y)
        if left <= right and not theme.signal:
            p.fillRect(left, top, max(1, right - left), h - top, QColor(*theme.ACCENT_RGB, 56))
        for edge, offset in ((x, 0), (y, -7)):
            if 0 <= edge <= w:
                p.fillRect(min(w - 2, edge), top, 2, h - top, accent)
                p.fillRect(edge + offset, top, 8, 10, accent)
                if theme.signal:
                    p.fillRect(edge + offset, h - 9, 8, 9, accent)
        if wave.sync_frame is not None and a <= wave.sync_frame < b:
            sync = view.pixel(wave.sync_frame, w)
            if 0 <= sync < w:
                p.setPen(QPen(QColor(theme.WAVE_TEXT), 1, Qt.DashLine))
                p.drawLine(sync, top + 10, sync, h)
                p.fillRect(sync - 4, h - 4, 9, 4, QColor(theme.WAVE_TEXT))
    _draw_hints(wave, p, top, h)
    for rect, number, active in take_labels:
        if theme.signal and signal_graphics.number_chip(p, rect, number, active=active, center=True):
            continue
        badge(p, rect, number, accent if active else text, active=active)
        if active and not theme.signal:
            p.fillRect(rect.left(), rect.bottom(), rect.width(), 2, accent)
    if not cursor_rect.isEmpty():
        cursor = QColor(theme.SIGNAL_CURSOR if theme.signal else theme.GRAPHITE_CURSOR)
        if theme.signal:
            p.fillRect(tip_x - 2, top, 4, h - top, QColor(theme.SIGNAL_INK))
        p.fillRect(tip_x - 1, top - 2, 2, h - top + 2, cursor)
        if not cursor_rect.intersects(hover_rect) and cursor_rect.right() < w - zoom_width:
            p.save()
            p.setRenderHint(QPainter.Antialiasing)
            p.setPen(Qt.NoPen)
            p.setBrush(cursor)
            p.drawPolygon(QPolygonF([
                QPointF(cursor_rect.topLeft()),
                QPointF(cursor_rect.right() + 1, cursor_rect.top()),
                QPointF(tip_x, top - 1),
            ]))
            p.restore()
    elif 0 <= pos <= w:
        pos = min(w - 1, pos)
        p.fillRect(pos, top, 1, h - top, Qt.white)
        p.fillRect(pos - 3, top - 5, 7, 5, Qt.white)
    if not hover_rect.isEmpty():
        p.setPen(QPen(QColor(255, 255, 255, 145), 1, Qt.DotLine))
        p.drawLine(wave._hx, top, wave._hx, h)
        badge(p, hover_rect, label, Qt.white)
    if zoom:
        badge(p, QRect(w - zoom_width, 0, zoom_width, top), zoom, text)
