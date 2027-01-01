"""ZipMerge's UI label renderer. See fonts/ZipMerge-MIT.txt for the license."""

from functools import lru_cache

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QColorSpace, QFont, QImage, QPainter


@lru_cache(maxsize=32)
def _text_ramp(ink, surface):
    # WPF composites small glyphs in linear light. Encoded-sRGB blending
    # makes the same font outlines visibly thinner on dark surfaces.
    srgb = QColorSpace(QColorSpace.NamedColorSpace.SRgb)
    linear = QColorSpace(QColorSpace.NamedColorSpace.SRgbLinear)
    decode = srgb.transformationToColorSpace(linear)
    encode = linear.transformationToColorSpace(srgb)
    background = decode.map(QColor(surface)).getRgbF()[:3]
    foreground = decode.map(QColor(ink)).getRgbF()[:3]
    table = [0]  # Leave the underlying surface untouched outside the glyph.
    for coverage in range(1, 256):
        channels = [a + (b - a) * coverage / 255 for a, b in zip(background, foreground)]
        table.append(encode.map(QColor.fromRgbF(*channels)).rgb())
    return table


@lru_cache(maxsize=128)
def _label_image(text, font, size, flags, ink, surface, ratio):
    image = QImage(size * ratio, QImage.Format.Format_ARGB32_Premultiplied)
    image.setDevicePixelRatio(ratio)
    image.fill(Qt.GlobalColor.transparent)
    font = QFont(font)
    font.setStyleStrategy(font.styleStrategy() | QFont.StyleStrategy.NoSubpixelAntialias)
    with QPainter(image) as painter:
        painter.setFont(font)
        painter.setPen(QColor(ink))
        painter.drawText(QRect(0, 0, size.width(), size.height()), flags, text)
    image = image.convertToFormat(QImage.Format.Format_Alpha8)
    image.reinterpretAsFormat(QImage.Format.Format_Indexed8)
    image.setColorTable(_text_ramp(ink, surface))
    return image.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)


def draw_ui_label(painter, rect, text, flags, ink, surface):
    """Draw a single UI label using the same grayscale coverage as the title menus."""
    if not rect.isEmpty():
        image = _label_image(text, painter.font(), rect.size(), flags, ink, surface, painter.device().devicePixelRatioF())
        painter.drawImage(rect.x(), rect.y() - 1, image)
