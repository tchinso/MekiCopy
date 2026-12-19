"""Static one-shot preview and region selection for the screen-auto Beta mode."""
from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from mekicopy_screen_regions import PixelRect, TextBlock


@dataclass(frozen=True)
class ScreenRegionFilter:
    included: tuple[tuple[float, float, float, float], ...] | None = None
    excluded: tuple[tuple[float, float, float, float], ...] = ()

    @staticmethod
    def normalize_rect(local_rect: PixelRect, full_rect: PixelRect) -> tuple[float, float, float, float]:
        if full_rect.width <= 0 or full_rect.height <= 0:
            return (0.0, 0.0, 0.0, 0.0)
        return (
            local_rect.left / full_rect.width,
            local_rect.top / full_rect.height,
            local_rect.right / full_rect.width,
            local_rect.bottom / full_rect.height,
        )

    @staticmethod
    def _contains(rect, point) -> bool:
        return rect[0] <= point[0] < rect[2] and rect[1] <= point[1] < rect[3]

    def admits(self, local_rect: PixelRect, full_rect: PixelRect) -> bool:
        if full_rect.width <= 0 or full_rect.height <= 0 or local_rect.area <= 0:
            return False
        nx = (local_rect.center[0]) / full_rect.width
        ny = (local_rect.center[1]) / full_rect.height
        point = (nx, ny)
        if any(self._contains(zone, point) for zone in self.excluded):
            return False
        if self.included is None:
            return True
        return any(self._contains(zone, point) for zone in self.included)


def _image_to_fit_rect(image_width: int, image_height: int, view_width: int, view_height: int) -> QRectF:
    if image_width <= 0 or image_height <= 0 or view_width <= 0 or view_height <= 0:
        return QRectF(0, 0, 0, 0)
    scale = min(view_width / image_width, view_height / image_height)
    size_width = image_width * scale
    size_height = image_height * scale
    return QRectF(
        (view_width - size_width) / 2.0, (view_height - size_height) / 2.0,
        size_width, size_height,
    )


def map_view_to_image_point(
    x: float, y: float, image_width: int, image_height: int,
    view_width: int, view_height: int,
) -> tuple[float, float] | None:
    target = _image_to_fit_rect(image_width, image_height, view_width, view_height)
    if not target.contains(QPointF(x, y)) or target.width() <= 0 or target.height() <= 0:
        return None
    return (
        (x - target.left()) * image_width / target.width(),
        (y - target.top()) * image_height / target.height(),
    )


class ScreenPreviewCanvas(QWidget):
    blockClicked = Signal(int)

    def __init__(self, image, blocks: tuple[TextBlock, ...], parent=None) -> None:
        super().__init__(parent)
        rgb = image.convert("RGB")
        self._image = QImage(
            rgb.tobytes("raw", "RGB"), rgb.width, rgb.height, rgb.width * 3,
            QImage.Format.Format_RGB888,
        ).copy()
        self._blocks = tuple(blocks)
        self._admitted: tuple[bool, ...] = tuple(True for _ in self._blocks)
        self.setMinimumSize(480, 280)
        self.setMouseTracking(False)

    @property
    def image_size(self) -> tuple[int, int]:
        return self._image.width(), self._image.height()

    def set_admitted(self, values) -> None:
        self._admitted = tuple(bool(value) for value in values)
        self.update()

    def fit_rect(self) -> QRectF:
        return _image_to_fit_rect(self._image.width(), self._image.height(), self.width(), self.height())

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(24, 25, 30))
            target = self.fit_rect()
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
            painter.drawImage(target, self._image)
            scale_x = target.width() / max(1, self._image.width())
            scale_y = target.height() / max(1, self._image.height())
            for index, block in enumerate(self._blocks):
                rect = QRectF(
                    target.left() + block.rect.left * scale_x,
                    target.top() + block.rect.top * scale_y,
                    block.rect.width * scale_x,
                    block.rect.height * scale_y,
                )
                admitted = self._admitted[index] if index < len(self._admitted) else True
                color = QColor(255, 209, 102) if admitted else QColor(255, 96, 96)
                painter.setPen(QPen(color, 2.0 if admitted else 2.5, Qt.PenStyle.DashLine if not admitted else Qt.PenStyle.SolidLine))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawRect(rect)
                if not admitted:
                    painter.fillRect(rect, QColor(60, 20, 20, 120))
        finally:
            painter.end()

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() != Qt.MouseButton.LeftButton:
            return
        point = map_view_to_image_point(
            event.position().x(), event.position().y(),
            self._image.width(), self._image.height(), self.width(), self.height(),
        )
        if point is None:
            return
        for index, block in enumerate(self._blocks):
            if block.rect.left <= point[0] < block.rect.right and block.rect.top <= point[1] < block.rect.bottom:
                self.blockClicked.emit(index)
                break


class ScreenPreviewDialog(QDialog):
    """Shows detected blocks on a still screenshot and edits an immutable filter."""

    def __init__(
        self,
        parent,
        *,
        image,
        blocks: tuple[TextBlock, ...],
        capture_region: PixelRect,
        full_rect: PixelRect,
        initial_filter: ScreenRegionFilter | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("탐지 영역 미리보기")
        self._blocks = tuple(blocks)
        self._capture_region = capture_region
        self._full_rect = full_rect
        self._initial_filter = initial_filter or ScreenRegionFilter()
        self._normalized = []
        for block in self._blocks:
            local = PixelRect(
                block.rect.left + capture_region.left - full_rect.left,
                block.rect.top + capture_region.top - full_rect.top,
                block.rect.right + capture_region.left - full_rect.left,
                block.rect.bottom + capture_region.top - full_rect.top,
            )
            self._normalized.append(ScreenRegionFilter.normalize_rect(local, full_rect))
        self._included: set[int] | None = None
        self._excluded: set[int] = set()
        for index, zone in enumerate(self._normalized):
            if any(ScreenRegionFilter._contains(rule, ((zone[0] + zone[2]) / 2, (zone[1] + zone[3]) / 2)) for rule in initial_filter_filter_excluded(initial_filter)):
                self._excluded.add(index)
        if initial_filter is not None and initial_filter.included is not None:
            self._included = {
                index for index, zone in enumerate(self._normalized)
                if any(ScreenRegionFilter._contains(rule, ((zone[0] + zone[2]) / 2, (zone[1] + zone[3]) / 2)) for rule in initial_filter.included)
            }
        self._result_filter = self._initial_filter
        layout = QVBoxLayout(self)
        self.canvas = ScreenPreviewCanvas(image, self._blocks, self)
        layout.addWidget(self.canvas, 1)
        self.summary = QLabel(self)
        layout.addWidget(self.summary)
        buttons = QHBoxLayout()
        for label, handler in (
            ("선택 영역만", self._use_selected_only),
            ("선택 영역 제외", self._exclude_selected),
            ("초기화", self._reset),
        ):
            button = QPushButton(label, self)
            button.clicked.connect(handler)
            buttons.addWidget(button)
        buttons.addStretch()
        apply_button = QPushButton("적용", self)
        apply_button.setDefault(True)
        apply_button.clicked.connect(self._accept)
        cancel_button = QPushButton("취소", self)
        cancel_button.clicked.connect(self.reject)
        buttons.addWidget(apply_button)
        buttons.addWidget(cancel_button)
        layout.addLayout(buttons)
        self.canvas.blockClicked.connect(self._toggle_block)
        self._sync_canvas()

    def _is_admitted(self, index: int) -> bool:
        if index in self._excluded:
            return False
        return self._included is None or index in self._included

    def _toggle_block(self, index: int) -> None:
        if self._included is None:
            self._excluded.symmetric_difference_update({index})
        else:
            self._included.symmetric_difference_update({index})
            self._excluded.discard(index)
        self._sync_canvas()

    def _use_selected_only(self) -> None:
        self._included = {index for index in range(len(self._blocks)) if self._is_admitted(index)}
        self._excluded = set()
        self._sync_canvas()

    def _exclude_selected(self) -> None:
        self._excluded = {index for index in range(len(self._blocks)) if not self._is_admitted(index)}
        self._included = None
        self._sync_canvas()

    def _reset(self) -> None:
        self._included = None
        self._excluded = set()
        self._sync_canvas()

    def _sync_canvas(self) -> None:
        admitted = [self._is_admitted(index) for index in range(len(self._blocks))]
        self.canvas.set_admitted(admitted)
        count = sum(1 for value in admitted if value)
        self.summary.setText(f"탐지 영역 {len(admitted)}개 · 포함 {count}개 · 클릭하여 포함/제외")

    def _build_filter(self) -> ScreenRegionFilter:
        excluded = tuple(self._normalized[index] for index in sorted(self._excluded))
        included = None
        if self._included is not None:
            included = tuple(self._normalized[index] for index in sorted(self._included) if index not in self._excluded)
        return ScreenRegionFilter(included=included, excluded=excluded)

    def _accept(self) -> None:
        self._result_filter = self._build_filter()
        self.accept()

    def selected_filter(self) -> ScreenRegionFilter:
        return self._result_filter


def initial_filter_filter_excluded(value):
    """Small readability helper used by ScreenPreviewDialog for legacy filter rules."""
    return value.excluded if value is not None else ()


__all__ = [
    "ScreenRegionFilter", "ScreenPreviewCanvas", "ScreenPreviewDialog",
    "map_view_to_image_point", "_image_to_fit_rect",
]
