import math
import sys
import threading
from PySide6.QtCore import Qt, QTimer, Signal, QObject, QRectF, QPointF
from PySide6.QtGui import QPainter, QPen, QColor, QFont, QBrush, QFontMetrics, QPainterPath, QPolygonF
from PySide6.QtWidgets import QApplication, QWidget
import json

class OverlayBridge(QObject):
    draw_signal = Signal(str, int)  # JSON-encoded shape dict, duration_ms


class ScreenOverlay(QWidget):
    def __init__(self, bridge: OverlayBridge):
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

        screen = QApplication.primaryScreen().geometry()
        self.setGeometry(screen)

        self.shapes = []
        bridge.draw_signal.connect(self._add_shape)

    def _to_px(self, x_norm: float, y_norm: float) -> tuple[float, float]:
        x = max(0.0, min(1000.0, float(x_norm))) / 1000.0 * self.width()
        y = max(0.0, min(1000.0, float(y_norm))) / 1000.0 * self.height()
        return x, y

    def _normalize_points(self, raw_pts) -> list[list[float]]:
        if not raw_pts:
            return []
        # Handle flat [x, y]
        if isinstance(raw_pts[0], (int, float)) and len(raw_pts) >= 2:
            return [[float(raw_pts[0]), float(raw_pts[1])]]
        pts = []
        for p in raw_pts:
            if isinstance(p, (list, tuple)) and len(p) >= 2:
                pts.append([float(p[0]), float(p[1])])
            elif isinstance(p, dict) and "x" in p and "y" in p:
                pts.append([float(p["x"]), float(p["y"])])
        return pts

    def _add_shape(self, shape_json: str, duration_ms: int):
        try:
            shape = json.loads(shape_json)
            shape["points"] = self._normalize_points(shape.get("points", []))
            if shape.get("replace", True):
                self.shapes.clear()
            print(f"[OVERLAY] Drawing {shape.get('shape')} with {len(shape['points'])} pts")
            self.shapes.append(shape)
            self.update()
            QTimer.singleShot(duration_ms, lambda: self._remove_shape(shape))
        except Exception as e:
            print(f"[OVERLAY ERROR] {e}")

    def _remove_shape(self, shape: dict):
        if shape in self.shapes:
            self.shapes.remove(shape)
            self.update()

    def _draw_pill(self, painter: QPainter, metrics: QFontMetrics, accent: QColor, cx: float, top_y: float, label: str):
        pad_x, pad_y = 10, 5
        pill_w = metrics.horizontalAdvance(label) + pad_x * 2
        pill_h = metrics.height() + pad_y * 2

        pill_x = max(8.0, min(self.width() - pill_w - 8.0, cx - pill_w / 2))
        pill_y = top_y - pill_h - 10
        if pill_y < 8:
            pill_y = top_y + 18

        rect = QRectF(pill_x, pill_y, pill_w, pill_h)
        painter.setPen(QPen(QColor(accent.red(), accent.green(), accent.blue(), 170), 1.2))
        painter.setBrush(QBrush(QColor(18, 22, 30, 225)))
        painter.drawRoundedRect(rect, 8, 8)

        painter.setPen(QColor(245, 248, 255))
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)

    def paintEvent(self, event):
        if not self.shapes:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        font = QFont("Segoe UI", 10, QFont.Weight.DemiBold)
        painter.setFont(font)
        metrics = QFontMetrics(font)

        accent = QColor(56, 152, 255)
        halo_pen = QPen(QColor(accent.red(), accent.green(), accent.blue(), 65), 10, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        main_pen = QPen(QColor(accent.red(), accent.green(), accent.blue(), 235), 2.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
        soft_fill = QBrush(QColor(accent.red(), accent.green(), accent.blue(), 28))

        for s in self.shapes:
            kind = s.get("shape", "freehand")
            pts = [self._to_px(p[0], p[1]) for p in s.get("points", []) if len(p) >= 2]
            label = s.get("label", "").strip()
            if not pts:
                continue

            anchor_x, anchor_y = pts[0]

            if kind == "box" and len(pts) >= 2:
                x1, y1 = min(pts[0][0], pts[1][0]), min(pts[0][1], pts[1][1])
                x2, y2 = max(pts[0][0], pts[1][0]), max(pts[0][1], pts[1][1])
                rect = QRectF(x1, y1, max(8.0, x2 - x1), max(8.0, y2 - y1))

                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(halo_pen)
                painter.drawRoundedRect(rect, 10, 10)

                painter.setPen(main_pen)
                painter.drawRoundedRect(rect, 10, 10)
                anchor_x, anchor_y = (x1 + x2) / 2, y1

            elif kind == "circle":
                cx, cy = pts[0]
                r = float(s.get("radius", 24))
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(halo_pen)
                painter.drawEllipse(QPointF(cx, cy), r, r)

                painter.setPen(main_pen)
                painter.drawEllipse(QPointF(cx, cy), r, r)
                anchor_x, anchor_y = cx, cy - r

            elif kind == "arrow" and len(pts) >= 2:
                x1, y1 = pts[0]
                x2, y2 = pts[-1]

                painter.setPen(halo_pen)
                painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))

                painter.setPen(main_pen)
                painter.drawLine(QPointF(x1, y1), QPointF(x2, y2))

                # Arrowhead at (x2, y2)
                angle = math.atan2(y2 - y1, x2 - x1)
                head_len = 14.0
                p1 = QPointF(x2 - head_len * math.cos(angle - math.pi / 6), y2 - head_len * math.sin(angle - math.pi / 6))
                p2 = QPointF(x2 - head_len * math.cos(angle + math.pi / 6), y2 - head_len * math.sin(angle + math.pi / 6))
                painter.setBrush(QBrush(accent))
                painter.drawPolygon(QPolygonF([QPointF(x2, y2), p1, p2]))
                anchor_x, anchor_y = (x1 + x2) / 2, min(y1, y2)

            else:  # freehand smooth curve / underline / lasso
                path = QPainterPath(QPointF(pts[0][0], pts[0][1]))
                if len(pts) == 2:
                    path.lineTo(QPointF(pts[1][0], pts[1][1]))
                else:
                    for i in range(1, len(pts) - 1):
                        mid_x = (pts[i][0] + pts[i + 1][0]) / 2
                        mid_y = (pts[i][1] + pts[i + 1][1]) / 2
                        path.quadTo(QPointF(pts[i][0], pts[i][1]), QPointF(mid_x, mid_y))
                    path.lineTo(QPointF(pts[-1][0], pts[-1][1]))

                painter.setPen(halo_pen)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.drawPath(path)

                painter.setPen(main_pen)
                painter.drawPath(path)

                anchor_x = sum(p[0] for p in pts) / len(pts)
                anchor_y = min(p[1] for p in pts)

            if label:
                self._draw_pill(painter, metrics, accent, anchor_x, anchor_y, label)


def start_overlay_thread() -> OverlayBridge:
    bridge = OverlayBridge()

    def _run():
        app = QApplication.instance() or QApplication(sys.argv)
        overlay = ScreenOverlay(bridge)
        overlay.show()
        app.exec()

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    return bridge