"""APC Smart-UPS telemetry monitor with explicit HID commands."""
from __future__ import annotations

import json
import math
import os
import sys
import time
from collections import deque
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, QSettings, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtCore import QRectF
from PySide6.QtGui import (
    QBrush, QColor, QFont, QFontDatabase, QIcon, QPainter, QPainterPath,
    QPen, QPixmap, QRadialGradient,
)
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QFileDialog, QFrame, QGridLayout,
    QHBoxLayout, QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QSpinBox, QSplitter, QTabWidget,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from apc_smart.hid_protocol import APCDeviceReader

APP_NAME = "APC Smart Control"
APP_VERSION = "0.3.4"
DEFAULT_SOC_CALIBRATION_POINTS = ((20.0, 0), (27.0, 100))
SENSOR_LIMITS = {
    "battery_voltage_v": (10.0, 40.0),
    "battery_nominal_voltage_v": (10.0, 40.0),
    "input_voltage_v": (0.0, 300.0),
    "output_voltage_v": (0.0, 300.0),
    "output_nominal_voltage_v": (0.0, 300.0),
    "input_transfer_low_v": (0.0, 300.0),
    "input_transfer_high_v": (0.0, 300.0),
    "battery_temperature_c": (-40.0, 100.0),
    "output_frequency_hz": (40.0, 70.0),
    "output_load_percent": (0.0, 100.0),
    "battery_charge_percent": (0.0, 100.0),
    "battery_runtime_seconds": (0.0, 86400.0),
}
SENSOR_LABELS = {
    "battery_voltage_v": ("Напряжение батареи", "В"),
    "battery_nominal_voltage_v": ("Номинальное напряжение батареи", "В"),
    "input_voltage_v": ("Входное напряжение", "В"),
    "output_voltage_v": ("Выходное напряжение", "В"),
    "output_nominal_voltage_v": ("Номинальное выходное напряжение", "В"),
    "input_transfer_low_v": ("Нижний порог переключения", "В"),
    "input_transfer_high_v": ("Верхний порог переключения", "В"),
    "battery_temperature_c": ("Температура батареи", "°C"),
    "output_frequency_hz": ("Частота выхода", "Гц"),
    "output_load_percent": ("Нагрузка выхода", "%"),
    "battery_charge_percent": ("Заряд батареи по HID", "%"),
    "battery_runtime_seconds": ("Время работы по HID", "с"),
}


def estimate_battery_percent(
    voltage_v: object,
    calibrated_points: list[tuple[float, int]] | None,
) -> int | None:
    """Interpolate state of charge between user-calibrated voltage points."""
    if (
        isinstance(voltage_v, bool)
        or not isinstance(voltage_v, (int, float))
        or not math.isfinite(float(voltage_v))
        or not calibrated_points
        or len(calibrated_points) < 2
    ):
        return None
    try:
        points = sorted((float(volts), int(percent)) for volts, percent in calibrated_points)
    except (TypeError, ValueError):
        return None
    if any(not math.isfinite(volts) or not 0 <= percent <= 100 for volts, percent in points):
        return None
    if any(points[i][0] >= points[i + 1][0] for i in range(len(points) - 1)):
        return None
    if any(points[i][1] > points[i + 1][1] for i in range(len(points) - 1)):
        return None
    voltage = float(voltage_v)
    if voltage <= points[0][0]:
        return points[0][1]
    if voltage >= points[-1][0]:
        return points[-1][1]
    for (volts_a, pct_a), (volts_b, pct_b) in zip(points, points[1:]):
        if volts_a <= voltage <= volts_b:
            ratio = (voltage - volts_a) / (volts_b - volts_a)
            return round(pct_a + ratio * (pct_b - pct_a))
    return None


def estimate_runtime_minutes(
    load_percent: object,
    calibrated_points: list[tuple[int, int]] | None,
) -> int | None:
    """Interpolate full-charge runtime from user-measured load/runtime points."""
    if (
        isinstance(load_percent, bool)
        or not isinstance(load_percent, (int, float))
        or not math.isfinite(float(load_percent))
        or not calibrated_points
        or len(calibrated_points) < 2
        or load_percent <= 0
    ):
        return None
    try:
        points = sorted((int(load), int(minutes)) for load, minutes in calibrated_points)
    except (TypeError, ValueError):
        return None
    if any(load <= 0 or minutes <= 0 for load, minutes in points):
        return None
    if any(
        points[i][0] >= points[i + 1][0] or points[i][1] < points[i + 1][1]
        for i in range(len(points) - 1)
    ):
        return None
    if load_percent < points[0][0] or load_percent > points[-1][0]:
        return None
    for (load_a, time_a), (load_b, time_b) in zip(points, points[1:]):
        if load_a <= load_percent <= load_b:
            ratio = (load_percent - load_a) / (load_b - load_a)
            return round(time_a + ratio * (time_b - time_a))
    return None

COMMANDS = {
    "beeper.mute": {
        "title": "Временно заглушить текущую тревогу",
        "usage": 0x5A,
        "collection": 0x24,
        "value": 3,
    },
    "beeper.enable": {
        "title": "Включить звуковые тревоги",
        "usage": 0x5A,
        "collection": 0x24,
        "value": 2,
    },
    "beeper.disable": {
        "title": "Отключить звуковые тревоги",
        "usage": 0x5A,
        "collection": 0x24,
        "value": 1,
    },
    "test.battery.quick": {
        "title": "Запустить быстрый тест батареи",
        "usage": 0x58,
        "collection": 0x12,
        "value": 1,
    },
}


def asset_path(relative: str) -> Path:
    if getattr(sys, "frozen", False):
        base = Path(getattr(sys, "_MEIPASS"))
    else:
        base = Path(__file__).resolve().parents[2]
    return base / relative


def create_calibration_settings() -> QSettings:
    """Use a sidecar INI file for portable builds and OS settings otherwise."""
    if getattr(sys, "frozen", False):
        portable_settings = Path(sys.executable).resolve().parent / "portable.ini"
        if portable_settings.is_file():
            return QSettings(str(portable_settings), QSettings.Format.IniFormat)
    return QSettings("APC Smart Control", "SUA1000I")


def register_system_fonts() -> None:
    """Make Windows UI fonts explicit so Qt has a reliable Cyrillic fallback."""
    if sys.platform != "win32":
        return
    font_dir = Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts"
    for filename in ("segoeui.ttf", "segoeuib.ttf", "consola.ttf"):
        font_path = font_dir / filename
        if font_path.exists():
            QFontDatabase.addApplicationFont(str(font_path))


class UPSFrontPanelWidget(QWidget):
    """Real SUA1000I front-panel photo with HID-backed LED overlays."""

    LOAD_LED_POINTS = ((305, 282), (309, 351), (315, 421), (319, 489), (324, 552))
    BATTERY_LED_POINTS = ((1320, 237), (1319, 294), (1319, 349), (1318, 405), (1317, 460))
    STATUS_LED_POINTS = {
        "avr_trim": (579, 261),
        "on_line": (587, 435),
        "avr_boost": (597, 602),
        "overload": (1119, 242),
        "on_battery": (1121, 393),
        "replace_battery": (1123, 542),
    }

    def __init__(self) -> None:
        super().__init__()
        self.photo = QPixmap(str(asset_path("assets/sua1000i_panel.jpg")))
        self.snapshot: dict | None = None
        self.connected = False
        self.setObjectName("upsFrontPanel")
        self.setMinimumSize(560, 394)

    def set_snapshot(self, snapshot: dict | None, connected: bool) -> None:
        self.snapshot = snapshot
        self.connected = connected
        self.update()

    def _draw_led(
        self,
        painter: QPainter,
        image_rect: QRectF,
        x: float,
        y: float,
        color: QColor,
        size: tuple[float, float],
    ) -> None:
        scale = image_rect.width() / max(1, self.photo.width())
        cx = image_rect.left() + x * scale
        cy = image_rect.top() + y * scale
        led_w, led_h = size[0] * scale, size[1] * scale
        radius = max(led_w, led_h) * 0.85
        glow = QRadialGradient(cx, cy, radius)
        glow.setColorAt(0, QColor(color.red(), color.green(), color.blue(), 220))
        glow.setColorAt(0.5, QColor(color.red(), color.green(), color.blue(), 115))
        glow.setColorAt(1, QColor(color.red(), color.green(), color.blue(), 0))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(glow))
        painter.drawEllipse(QRectF(cx - led_w * 1.15, cy - led_h * 1.15, led_w * 2.3, led_h * 2.3))

        painter.setBrush(QColor(color.red(), color.green(), color.blue(), 255))
        painter.drawEllipse(QRectF(cx - led_w / 2, cy - led_h / 2, led_w, led_h))
        painter.setBrush(QColor(255, 255, 245, 205))
        painter.drawEllipse(
            QRectF(cx - led_w * 0.32, cy - led_h * 0.28, led_w * 0.64, led_h * 0.56)
        )

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.fillRect(self.rect(), QColor("#e5e8e4"))
        if self.photo.isNull():
            painter.setPen(QColor("#354139"))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "Не удалось загрузить фото панели")
            return

        bounds = QRectF(self.rect()).adjusted(2, 2, -2, -2)
        scale = min(bounds.width() / self.photo.width(), bounds.height() / self.photo.height())
        width = self.photo.width() * scale
        height = self.photo.height() * scale
        image_rect = QRectF(
            bounds.center().x() - width / 2,
            bounds.center().y() - height / 2,
            width,
            height,
        )
        painter.drawPixmap(image_rect, self.photo, QRectF(self.photo.rect()))
        if not self.connected or not self.snapshot:
            return

        telemetry = self.snapshot.get("telemetry", {})
        led_colors = {
            "green": QColor("#64e767"),
            "amber": QColor("#ffbd54"),
            "red": QColor("#fb6559"),
        }
        status = {
            "on_line": led_colors["green"] if telemetry.get("ac_present") is True else None,
            "on_battery": led_colors["amber"] if telemetry.get("ac_present") is False else None,
            "overload": led_colors["red"] if telemetry.get("overload") is True else None,
            "replace_battery": led_colors["red"] if telemetry.get("battery_needs_replacement") is True else None,
        }
        for key, color in status.items():
            point = self.STATUS_LED_POINTS[key]
            if color is not None:
                self._draw_led(painter, image_rect, *point, color, (38, 23))

        load = telemetry.get("output_load_percent")
        if isinstance(load, (float, int)):
            for point, threshold in zip(self.LOAD_LED_POINTS, (85, 67, 50, 33, 17)):
                if load >= threshold:
                    self._draw_led(painter, image_rect, *point, led_colors["green"], (27, 52))

        charge = telemetry.get("battery_charge_percent")
        if isinstance(charge, (float, int)) and charge > 0:
            for point, threshold in zip(self.BATTERY_LED_POINTS, (96, 72, 48, 24, 1)):
                if charge >= threshold:
                    self._draw_led(painter, image_rect, *point, led_colors["green"], (16, 42))
        painter.end()


TELEMETRY_LABELS = {
    "power_source": ("Источник питания", ""),
    "battery_state_text": ("Состояние батареи", ""),
    "battery_charge_percent": ("Оценка заряда по калибровке", "%"),
    "battery_charge_percent_hid": ("Заряд из HID отчёта ИБП", "%"),
    "battery_charge_source": ("Источник оценки заряда", ""),
    "battery_runtime_seconds": ("Остаток по калибровке", "с"),
    "battery_runtime_seconds_hid": ("Время работы из HID отчёта ИБП", "с"),
    "battery_runtime_source": ("Источник оценки времени", ""),
    "battery_voltage_v": ("Напряжение батареи", "В"),
    "battery_nominal_voltage_v": ("Номинальное напряжение батареи", "В"),
    "input_voltage_v": ("Входное напряжение", "В"),
    "output_voltage_v": ("Выходное напряжение", "В"),
    "output_nominal_voltage_v": ("Номинальное выходное напряжение", "В"),
    "output_voltage_deviation_v": ("Отклонение выхода от номинала", "В"),
    "input_output_delta_v": ("Разница входа и выхода", "В"),
    "input_transfer_low_v": ("Нижний порог переключения", "В"),
    "input_transfer_high_v": ("Верхний порог переключения", "В"),
    "output_load_percent": ("Нагрузка выхода", "%"),
    "output_frequency_hz": ("Частота выхода", "Гц"),
    "battery_temperature_c": ("Температура батареи", "°C"),
    "beeper_control_code": ("Код сигнала зуммера", ""),
    "battery_test_code": ("Код команды теста батареи", ""),
}
STATUS_LABELS = {
    "ac_present": "Сеть присутствует",
    "charging": "Батарея заряжается",
    "discharging": "Батарея разряжается",
    "battery_low": "Низкий заряд батареи",
    "shutdown_imminent": "Ожидается отключение",
    "overload": "Перегрузка",
    "battery_needs_replacement": "Требуется замена батареи",
    "remaining_time_limit_expired": "Истёк лимит времени батареи",
}


def make_app_icon() -> QIcon:
    pixmap = QPixmap(64, 64)
    pixmap.fill(QColor("#f3f5f2"))
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor("#477b3e"), 3))
    painter.drawRoundedRect(9, 10, 46, 43, 7, 7)
    painter.setPen(QPen(QColor("#37413a"), 2))
    painter.drawLine(32, 17, 32, 46)
    painter.drawLine(22, 24, 42, 24)
    painter.drawLine(22, 31, 42, 31)
    painter.drawLine(22, 38, 42, 38)
    painter.setPen(QPen(QColor("#477b3e"), 3))
    painter.drawLine(26, 57, 38, 57)
    painter.end()
    return QIcon(pixmap)


class VoltageTrend(QWidget):
    """Compact, bounded history of measured input and output voltage."""

    def __init__(self) -> None:
        super().__init__()
        self.samples: deque[tuple[datetime, float | None, float | None]] = deque(maxlen=120)
        self.setMinimumHeight(176)
        self.setMaximumHeight(196)

    def add_sample(self, snapshot: dict) -> None:
        captured = snapshot.get("captured_at_utc", "")
        try:
            timestamp = datetime.fromisoformat(captured.replace("Z", "+00:00")).astimezone()
        except ValueError:
            timestamp = datetime.now().astimezone()
        telemetry = snapshot.get("telemetry", {})
        input_v = telemetry.get("input_voltage_v")
        output_v = telemetry.get("output_voltage_v")
        self.samples.append((
            timestamp,
            float(input_v) if input_v is not None else None,
            float(output_v) if output_v is not None else None,
        ))
        self.update()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.fillRect(self.rect(), QColor("#ffffff"))
        painter.setPen(QPen(QColor("#d8ded8"), 1))
        painter.drawRect(self.rect().adjusted(0, 0, -1, -1))
        painter.setPen(QColor("#344039"))
        painter.drawText(16, 23, "Напряжение сети и выхода")
        if self.samples:
            first = self.samples[0][0].strftime("%H:%M:%S")
            last = self.samples[-1][0].strftime("%H:%M:%S")
            painter.setPen(QColor("#778178"))
            painter.drawText(16, 43, f"{len(self.samples)} последних измерений  ·  {first} — {last}")
            input_value = self.samples[-1][1]
            output_value = self.samples[-1][2]
            legend_x = max(340, self.width() - 250)
            if input_value is not None:
                painter.setPen(QPen(QColor("#477b3e"), 2))
                painter.drawLine(legend_x, 20, legend_x + 18, 20)
                painter.setPen(QColor("#344039"))
                painter.drawText(legend_x + 24, 24, f"Вход  {input_value:.1f} В")
            if output_value is not None:
                painter.setPen(QPen(QColor("#7b8580"), 2))
                painter.drawLine(legend_x + 126, 20, legend_x + 144, 20)
                painter.setPen(QColor("#344039"))
                painter.drawText(legend_x + 150, 24, f"Выход  {output_value:.1f} В")

        plot = self.rect().adjusted(54, 52, -18, -26)
        if plot.width() < 20 or plot.height() < 20:
            return
        valid = [value for sample in self.samples for value in sample[1:] if value is not None]
        if not valid:
            painter.setPen(QColor("#778178"))
            painter.drawText(plot, Qt.AlignmentFlag.AlignCenter, "Ожидаю измерения напряжения")
            return

        low, high = min(valid), max(valid)
        padding = max(1.0, (high - low) * 0.2)
        low -= padding
        high += padding
        span = high - low or 1.0
        for tick in range(4):
            fraction = tick / 3
            y = plot.bottom() - round(fraction * plot.height())
            voltage = low + fraction * span
            painter.setPen(QPen(QColor("#e6eae6"), 1))
            painter.drawLine(plot.left(), y, plot.right(), y)
            painter.setPen(QColor("#778178"))
            painter.drawText(2, y + 4, 48, 16, Qt.AlignmentFlag.AlignRight, f"{voltage:.1f}")

        count = len(self.samples)
        series = (
            (1, QColor("#477b3e"), Qt.PenStyle.SolidLine),
            (2, QColor("#7b8580"), Qt.PenStyle.DashLine),
        )
        for value_index, color, pen_style in series:
            points = [
                (index, sample[value_index])
                for index, sample in enumerate(self.samples)
                if sample[value_index] is not None
            ]
            if not points:
                continue
            path = QPainterPath()
            for point_index, (index, value) in enumerate(points):
                x = plot.left() if count <= 1 else plot.left() + (index / (count - 1)) * plot.width()
                y = plot.bottom() - ((value - low) / span) * plot.height()
                if point_index == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)
            painter.setPen(QPen(color, 2, pen_style))
            painter.drawPath(path)
            last_index, last_value = points[-1]
            last_x = plot.left() if count <= 1 else plot.left() + (last_index / (count - 1)) * plot.width()
            last_y = plot.bottom() - ((last_value - low) / span) * plot.height()
            painter.setBrush(color)
            painter.drawEllipse(round(last_x) - 3, round(last_y) - 3, 6, 6)
            painter.setBrush(Qt.BrushStyle.NoBrush)

        painter.setPen(QColor("#778178"))
        painter.drawText(plot.left(), self.height() - 5, "первое")
        painter.drawText(plot.right() - 46, self.height() - 5, "сейчас")
        painter.end()


class DeviceWorker(QObject):
    connection_changed = Signal(bool, str)
    snapshot_ready = Signal(dict)
    event = Signal(str, str)
    busy_changed = Signal(bool)
    command_result = Signal(bool, str, dict)

    def __init__(self, interval_seconds: int = 3) -> None:
        super().__init__()
        self.interval_ms = interval_seconds * 1000
        self.reader: APCDeviceReader | None = None
        self.timer: QTimer | None = None
        self._last_connection: tuple[bool, str] | None = None
        self._busy = False
        self._stopped = False

    def _set_connection(self, connected: bool, detail: str) -> None:
        state = (connected, detail)
        if state != self._last_connection:
            self._last_connection = state
            self.connection_changed.emit(connected, detail)

    @Slot()
    def start(self) -> None:
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.poll)
        self.poll()

    @Slot()
    def poll(self, full: bool = False) -> None:
        if self._stopped or self._busy:
            return
        self._busy = True
        self.busy_changed.emit(True)
        if self.timer is not None:
            self.timer.stop()
        try:
            if self.reader is None:
                try:
                    self.reader = APCDeviceReader.open_first()
                    product = self.reader.device_info.get("product_string") or "APC HID"
                    self._set_connection(True, str(product))
                    self.event.emit("INFO", f"Открыт HID-интерфейс APC: {product}")
                except Exception as exc:
                    self._set_connection(False, f"{type(exc).__name__}: {exc}")
                    return
            try:
                snapshot = self.reader.read_snapshot(full=full)
                self.snapshot_ready.emit(snapshot)
                if full:
                    self.event.emit(
                        "INFO",
                        f"Полный опрос: {snapshot['report_count']} отчётов, "
                        f"{len(snapshot.get('errors', []))} ошибок, "
                        f"{snapshot['poll_duration_ms']:.0f} мс.",
                    )
                errors = snapshot.get("errors", [])
                if errors:
                    self.event.emit(
                        "WARN",
                        f"Ошибки чтения ({len(errors)}): " + " | ".join(errors[:4]),
                    )
            except Exception as exc:
                self.event.emit("ERROR", f"Ошибка HID: {type(exc).__name__}: {exc}")
                try:
                    self.reader.close()
                except Exception:
                    pass
                self.reader = None
                self._set_connection(False, "Соединение потеряно; повторная попытка будет автоматически.")
        finally:
            self._busy = False
            self.busy_changed.emit(False)
            if not self._stopped and self.timer is not None:
                self.timer.start(self.interval_ms)

    @Slot()
    def full_scan(self) -> None:
        self.poll(True)

    @Slot(str)
    def execute_command(self, command: str) -> None:
        if self._stopped:
            return
        if self._busy:
            self.command_result.emit(
                False,
                "ИБП занят опросом. Повтори команду через секунду.",
                {"command": command},
            )
            return
        definition = COMMANDS.get(command)
        if definition is None:
            self.command_result.emit(False, f"Неизвестная команда: {command}", {})
            return
        self._busy = True
        self.busy_changed.emit(True)
        if self.timer is not None:
            self.timer.stop()
        try:
            if self.reader is None:
                self.reader = APCDeviceReader.open_first()
                product = self.reader.device_info.get("product_string") or "APC HID"
                self._set_connection(True, str(product))
            result = self.reader.set_feature_value(
                0x84,
                definition["usage"],
                definition["collection"],
                definition["value"],
            )
            result["command"] = command
            result["command_title"] = definition["title"]
            observed = result.get("readback_value")
            if observed is None:
                observed_text = "запись принята HIDAPI; обратное чтение недоступно"
                if result.get("readback_error"):
                    observed_text += f" ({result['readback_error']})"
            elif command.startswith("beeper."):
                observed_text = f"ответ ИБП: {self._code_text(command, observed)}"
            else:
                observed_text = (
                    f"обратное чтение кода {self._display_code(observed)}; "
                    "отдельный статус теста ИБП не передаёт"
                )
            message = f"{definition['title']} · {observed_text}"
            self.command_result.emit(True, message, result)
            self.event.emit("COMMAND", message)
            self.snapshot_ready.emit(self.reader.read_snapshot(full=False))
        except Exception as exc:
            message = f"{type(exc).__name__}: {exc}"
            self.command_result.emit(False, message, {"command": command})
            self.event.emit("ERROR", f"Команда {command} не выполнена: {message}")
        finally:
            self._busy = False
            self.busy_changed.emit(False)
            if not self._stopped and self.timer is not None:
                self.timer.start(self.interval_ms)

    @staticmethod
    def _display_code(value: object) -> str:
        try:
            return str(int(value))
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def _code_text(command: str, value: object) -> str:
        try:
            code = int(value)
        except (TypeError, ValueError):
            return str(value)
        if command.startswith("beeper."):
            return {1: "звуковой сигнал отключён", 2: "сигнал включён", 3: "текущая тревога заглушена"}.get(code, str(code))
        return f"код команды теста батареи {code}"

    @Slot(int)
    def set_interval(self, seconds: int) -> None:
        self.interval_ms = max(1, seconds) * 1000
        if self.timer is not None and not self._busy and not self._stopped:
            self.timer.start(self.interval_ms)

    @Slot()
    def reconnect(self) -> None:
        if self._busy:
            return
        if self.reader is not None:
            try:
                self.reader.close()
            except Exception:
                pass
            self.reader = None
        self.event.emit("INFO", "Запрошено повторное подключение к ИБП.")
        self._set_connection(False, "Переподключение…")
        self.poll()

    @Slot()
    def stop(self) -> None:
        self._stopped = True
        if self.timer is not None:
            self.timer.stop()
        if self.reader is not None:
            try:
                self.reader.close()
            except Exception:
                pass
            self.reader = None
        self._set_connection(False, "Монитор остановлен.")
        QThread.currentThread().quit()


class MetricCard(QFrame):
    def __init__(self, title: str) -> None:
        super().__init__()
        self.setObjectName("metricCard")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 13, 16, 13)
        layout.setSpacing(5)
        self.title = QLabel(title)
        self.title.setObjectName("metricTitle")
        self.value = QLabel("—")
        self.value.setObjectName("metricValue")
        self.unit = QLabel("")
        self.unit.setObjectName("metricUnit")
        value_row = QHBoxLayout()
        value_row.setSpacing(7)
        value_row.addWidget(self.value)
        value_row.addWidget(self.unit)
        value_row.addStretch()
        layout.addWidget(self.title)
        layout.addLayout(value_row)
        self.bar: QProgressBar | None = None

    def set_value(self, value: str, unit: str = "", percent: float | None = None) -> None:
        self.value.setText(value)
        self.unit.setText(unit)
        if percent is not None:
            if self.bar is None:
                self.bar = QProgressBar()
                self.bar.setRange(0, 100)
                self.bar.setTextVisible(False)
                self.bar.setFixedHeight(5)
                self.layout().addWidget(self.bar)
            self.bar.show()
            self.bar.setValue(max(0, min(100, int(percent))))
        elif self.bar is not None:
            self.bar.hide()
            self.bar.show()
        elif self.bar is not None:
            self.bar.hide()


class MainWindow(QMainWindow):
    interval_change = Signal(int)
    full_scan_request = Signal()
    reconnect_request = Signal()
    command_request = Signal(str)
    stop_request = Signal()

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"{APP_NAME} — SUA1000I")
        self.setWindowIcon(make_app_icon())
        self.resize(1320, 890)
        self.setMinimumSize(1050, 700)
        self.latest_snapshot: dict | None = None
        self.snapshot_history: deque[dict] = deque(maxlen=120)
        self.calibration_settings = create_calibration_settings()
        self._runtime_battery_started_at: float | None = None
        self._runtime_battery_start_seconds: float | None = None
        self._last_valid_sensor_values: dict[str, float] = {}
        self._last_sensor_warning_at: dict[str, float] = {}
        self._last_connection_state: bool | None = None
        self._last_flags: dict[str, bool] = {}
        self._last_errors: tuple[str, ...] = ()
        self._device_connected = False
        self._worker_busy = False
        self.command_buttons: dict[str, QPushButton] = {}
        self._stopping = False
        self._build_ui()
        self._apply_style()
        self._start_worker()

    def _build_ui(self) -> None:
        central = QWidget()
        central.setObjectName("appRoot")
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        header = QFrame()
        header.setObjectName("header")
        header_layout = QHBoxLayout(header)
        header_layout.setContentsMargins(24, 12, 24, 12)
        brand = QVBoxLayout()
        brand.setSpacing(2)
        app_label = QLabel("APC Smart Control")
        app_label.setObjectName("brand")
        model_label = QLabel("SUA1000I · USB/HID")
        model_label.setObjectName("subbrand")
        brand.addWidget(app_label)
        brand.addWidget(model_label)
        header_layout.addLayout(brand)
        header_layout.addStretch()
        self.connection_badge = QLabel("Поиск ИБП")
        self.connection_badge.setObjectName("connectionBadge")
        header_layout.addWidget(self.connection_badge)
        self.device_text = QLabel("VID/PID 051D:0002")
        self.device_text.setObjectName("deviceText")
        self.device_text.setMaximumWidth(420)
        self.device_text.setMinimumWidth(180)
        header_layout.addWidget(self.device_text)
        self.reconnect_button = QPushButton("Переподключить")
        self.reconnect_button.clicked.connect(self.reconnect_request.emit)
        header_layout.addWidget(self.reconnect_button)
        root.addWidget(header)

        toolbar = QFrame()
        toolbar.setObjectName("toolbar")
        toolbar_layout = QHBoxLayout(toolbar)
        toolbar_layout.setContentsMargins(24, 8, 24, 8)
        toolbar_layout.setSpacing(8)
        self.full_scan_button = QPushButton("Полный опрос")
        self.full_scan_button.setObjectName("primaryButton")
        self.full_scan_button.clicked.connect(self.full_scan_request.emit)
        toolbar_layout.addWidget(self.full_scan_button)
        self.export_button = QPushButton("Экспорт JSON")
        self.export_button.clicked.connect(self.export_snapshot)
        toolbar_layout.addWidget(self.export_button)
        toolbar_layout.addSpacing(14)
        interval_label = QLabel("Интервал")
        interval_label.setObjectName("quietText")
        toolbar_layout.addWidget(interval_label)
        self.interval_spin = QSpinBox()
        self.interval_spin.setRange(1, 60)
        self.interval_spin.setValue(3)
        self.interval_spin.setSuffix(" с")
        self.interval_spin.valueChanged.connect(self.interval_change.emit)
        toolbar_layout.addWidget(self.interval_spin)
        toolbar_layout.addStretch()
        self.busy_label = QLabel("Ожидание")
        self.busy_label.setObjectName("quietText")
        toolbar_layout.addWidget(self.busy_label)
        root.addWidget(toolbar)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_ups_panel_tab(), "Панель ИБП")
        self.tabs.addTab(self._build_overview_tab(), "Сводка")
        self.tabs.addTab(self._build_calibration_tab(), "Калибровка")
        self.tabs.addTab(self._build_commands_tab(), "Команды")
        self.tabs.addTab(self._build_fields_tab(), "Поля HID")
        self.tabs.addTab(self._build_reports_tab(), "Отчёты")
        self.tabs.addTab(self._build_events_tab(), "Журнал")
        root.addWidget(self.tabs, 1)

        footer = QFrame()
        footer.setObjectName("footer")
        footer_layout = QHBoxLayout(footer)
        footer_layout.setContentsMargins(24, 8, 24, 8)
        footer_layout.addStretch()
        footer_layout.addWidget(QLabel(f"Версия {APP_VERSION}"))
        root.addWidget(footer)
        self.setCentralWidget(central)

    def _build_ups_panel_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 16, 24, 12)
        layout.setSpacing(12)
        self.panel_state_banner = QLabel("Ожидаю данные ИБП")
        self.panel_state_banner.setObjectName("stateBanner")
        self.panel_state_banner.setMinimumHeight(44)
        layout.addWidget(self.panel_state_banner)

        body = QHBoxLayout()
        body.setSpacing(16)
        self.front_panel = UPSFrontPanelWidget()
        body.addWidget(self.front_panel, 3)

        readout = QFrame()
        readout.setObjectName("dataPanel")
        readout.setMinimumWidth(390)
        readout_layout = QVBoxLayout(readout)
        readout_layout.setContentsMargins(16, 12, 16, 12)
        readout_layout.setSpacing(8)
        title = QLabel("Текущие показания")
        title.setObjectName("panelTitle")
        readout_layout.addWidget(title)

        top_cards = QGridLayout()
        top_cards.setHorizontalSpacing(8)
        top_cards.setVerticalSpacing(8)
        self.panel_charge_card = MetricCard("Заряд батареи")
        self.panel_temperature_card = MetricCard("Температура батареи")
        top_cards.addWidget(self.panel_charge_card, 0, 0)
        top_cards.addWidget(self.panel_temperature_card, 0, 1)
        readout_layout.addLayout(top_cards)

        self.panel_readouts: dict[str, QLabel] = {}
        compact_specs = [
            ("battery_runtime_seconds", "Остаток по калибровке"),
            ("output_load_percent", "Нагрузка"),
            ("input_voltage_v", "Напряжение на входе"),
            ("output_voltage_v", "Напряжение на выходе"),
            ("battery_voltage_v", "Напряжение батареи"),
            ("output_frequency_hz", "Частота выхода"),
            ("input_transfer_low_v", "Порог переключения, нижний"),
            ("input_transfer_high_v", "Порог переключения, верхний"),
        ]
        for key, label in compact_specs:
            row = QHBoxLayout()
            name = QLabel(label)
            name.setObjectName("quietText")
            value = QLabel("—")
            value.setObjectName("readoutValue")
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            row.addWidget(name, 1)
            row.addWidget(value)
            readout_layout.addLayout(row)
            self.panel_readouts[key] = value

        status_title = QLabel("Световые индикаторы")
        status_title.setObjectName("panelTitle")
        readout_layout.addWidget(status_title)
        self.panel_status_values: dict[str, QLabel] = {}
        led_names = [
            ("on_line", "On Line"),
            ("on_battery", "On Battery"),
            ("overload", "Overload"),
            ("battery_needs_replacement", "Replace Battery"),
        ]
        led_grid = QGridLayout()
        led_grid.setHorizontalSpacing(12)
        led_grid.setVerticalSpacing(4)
        for index, (key, label) in enumerate(led_names):
            row = index // 2
            column = (index % 2) * 2
            name = QLabel(label)
            name.setObjectName("quietText")
            value = QLabel("—")
            value.setObjectName("flagValue")
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            led_grid.addWidget(name, row, column)
            led_grid.addWidget(value, row, column + 1)
            self.panel_status_values[key] = value
        readout_layout.addLayout(led_grid)
        readout_layout.addStretch(1)
        body.addWidget(readout, 2)
        layout.addLayout(body, 1)
        return page

    def _build_commands_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(12)
        intro = QLabel(
            "Поддерживаемые HID-команды SUA1000I. Команда отправляется только после нажатия кнопки."
        )
        intro.setObjectName("quietText")
        layout.addWidget(intro)

        columns = QHBoxLayout()
        columns.setSpacing(12)

        beeper_panel = QFrame()
        beeper_panel.setObjectName("dataPanel")
        beeper_layout = QVBoxLayout(beeper_panel)
        beeper_layout.setContentsMargins(18, 16, 18, 16)
        beeper_layout.setSpacing(10)
        beeper_title = QLabel("Звуковая сигнализация")
        beeper_title.setObjectName("panelTitle")
        beeper_layout.addWidget(beeper_title)
        self.beeper_status_label = QLabel("Состояние: ожидаю телеметрию")
        self.beeper_status_label.setObjectName("readoutValue")
        beeper_layout.addWidget(self.beeper_status_label)
        self._add_command_button(
            beeper_layout,
            "beeper.mute",
            "Заглушить текущую тревогу",
        )
        self._add_command_button(
            beeper_layout,
            "beeper.enable",
            "Включить звуковые тревоги",
        )
        disable_button = self._add_command_button(
            beeper_layout,
            "beeper.disable",
            "Отключить звуковые тревоги",
        )
        disable_button.setObjectName("cautionButton")
        disable_button.setToolTip("Отключит звуковую сигнализацию до повторного включения.")
        beeper_help = QLabel(
            "«Заглушить» действует только на текущую тревогу. "
            "«Отключить» запрещает звуковые сигналы, пока не включишь их обратно."
        )
        beeper_help.setObjectName("quietText")
        beeper_help.setWordWrap(True)
        beeper_layout.addWidget(beeper_help)
        beeper_layout.addStretch(1)
        columns.addWidget(beeper_panel, 1)

        test_panel = QFrame()
        test_panel.setObjectName("dataPanel")
        test_layout = QVBoxLayout(test_panel)
        test_layout.setContentsMargins(18, 16, 18, 16)
        test_layout.setSpacing(10)
        test_title = QLabel("Проверка батареи")
        test_title.setObjectName("panelTitle")
        test_layout.addWidget(test_title)
        self.battery_test_status_label = QLabel("Статус выполнения: отдельный результат HID не передаёт")
        self.battery_test_status_label.setObjectName("readoutValue")
        test_layout.addWidget(self.battery_test_status_label)
        self._add_command_button(
            test_layout,
            "test.battery.quick",
            "Запустить быстрый тест",
            primary=True,
        )
        test_help = QLabel(
            "Короткий тест временно проверяет работу батареи. Перед запуском "
            "убедись, что питание от сети стабильно и подключённая нагрузка не критична."
        )
        test_help.setObjectName("quietText")
        test_help.setWordWrap(True)
        test_layout.addWidget(test_help)
        test_layout.addStretch(1)
        columns.addWidget(test_panel, 1)
        layout.addLayout(columns, 1)

        self.command_status = QLabel("Команды не отправлялись")
        self.command_status.setObjectName("commandStatus")
        self.command_status.setWordWrap(True)
        layout.addWidget(self.command_status)
        no_shutdown = QLabel(
            "Выключение выхода, перезагрузка и изменение порогов напряжения здесь не доступны."
        )
        no_shutdown.setObjectName("quietText")
        layout.addWidget(no_shutdown)
        return page

    def _add_command_button(
        self,
        layout: QVBoxLayout,
        command: str,
        text: str,
        primary: bool = False,
    ) -> QPushButton:
        button = QPushButton(text)
        button.setEnabled(False)
        button.setToolTip("Подключите ИБП, чтобы отправлять команды.")
        if primary:
            button.setObjectName("primaryButton")
        button.clicked.connect(lambda checked=False, name=command: self._request_command(name))
        layout.addWidget(button)
        self.command_buttons[command] = button
        return button

    def _request_command(self, command: str) -> None:
        if command == "beeper.disable":
            answer = QMessageBox.warning(
                self,
                "Отключить звуковые тревоги",
                "ИБП перестанет подавать звуковой сигнал при новых тревогах. "
                "Продолжить?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        elif command == "test.battery.quick":
            answer = QMessageBox.question(
                self,
                "Запустить быстрый тест батареи",
                "ИБП кратковременно проверит батарею и может перейти на неё. "
                "Сетевая нагрузка должна быть готова к этому переключению. Запустить тест?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        title = COMMANDS.get(command, {}).get("title", command)
        self.command_status.setText(f"Отправляю: {title}")
        self.command_request.emit(command)

    def _build_overview_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 16, 24, 12)
        layout.setSpacing(12)
        self.state_banner = QLabel("Ожидаю данные ИБП…")
        self.state_banner.setObjectName("stateBanner")
        self.state_banner.setMinimumHeight(44)
        layout.addWidget(self.state_banner)

        metrics = QGridLayout()
        metrics.setHorizontalSpacing(8)
        metrics.setVerticalSpacing(8)
        self.metric_cards: dict[str, MetricCard] = {}
        card_specs = [
            ("battery_charge_percent", "Заряд по калибровке"),
            ("battery_runtime_seconds", "Время по калибровке"),
            ("output_load_percent", "Нагрузка выхода"),
            ("output_voltage_v", "Выходное напряжение"),
            ("battery_temperature_c", "Температура батареи"),
        ]
        for index, (key, title) in enumerate(card_specs):
            card = MetricCard(title)
            self.metric_cards[key] = card
            metrics.addWidget(card, 0, index)
            metrics.setColumnStretch(index, 1)
        layout.addLayout(metrics)

        self.voltage_chart = VoltageTrend()
        self.voltage_chart.setObjectName("chartPanel")
        layout.addWidget(self.voltage_chart)

        lower = QHBoxLayout()
        lower.setSpacing(12)
        self.status_panel = QFrame()
        self.status_panel.setObjectName("dataPanel")
        status_layout = QVBoxLayout(self.status_panel)
        status_layout.setContentsMargins(16, 12, 16, 12)
        status_layout.setSpacing(8)
        status_title = QLabel("Состояние ИБП")
        status_title.setObjectName("panelTitle")
        status_layout.addWidget(status_title)
        status_grid = QGridLayout()
        status_grid.setHorizontalSpacing(12)
        status_grid.setVerticalSpacing(8)
        status_grid.setColumnStretch(1, 1)
        status_grid.setColumnStretch(4, 1)
        self.flag_labels: dict[str, QLabel] = {}
        self.flag_values: dict[str, QLabel] = {}
        for index, (key, label) in enumerate(STATUS_LABELS.items()):
            row = index % 4
            group = (index // 4) * 3
            indicator = QLabel("·")
            indicator.setObjectName("flagUnknown")
            indicator.setAlignment(Qt.AlignmentFlag.AlignCenter)
            indicator.setFixedWidth(14)
            text = QLabel(label)
            text.setObjectName("flagText")
            value = QLabel("—")
            value.setObjectName("flagValue")
            value.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            status_grid.addWidget(indicator, row, group)
            status_grid.addWidget(text, row, group + 1)
            status_grid.addWidget(value, row, group + 2)
            self.flag_labels[key] = indicator
            self.flag_values[key] = value
        status_layout.addLayout(status_grid, 1)
        lower.addWidget(self.status_panel, 1)

        self.details_table = QTableWidget(0, 3)
        self.details_table.setObjectName("compactTable")
        self.details_table.setHorizontalHeaderLabels(["Параметр", "Значение", "Единица"])
        self.details_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.details_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
        self.details_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self.details_table.verticalHeader().setVisible(False)
        self.details_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.details_table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.details_table.setAlternatingRowColors(True)
        self.details_table.verticalHeader().setDefaultSectionSize(22)
        self.details_table.setMinimumWidth(475)
        lower.addWidget(self.details_table, 1)
        layout.addLayout(lower, 1)
        self.snapshot_meta = QLabel("Ожидаю первый снимок телеметрии.")
        self.snapshot_meta.setObjectName("quietText")
        layout.addWidget(self.snapshot_meta)
        return page

    def _build_fields_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(18, 15, 18, 18)
        top = QHBoxLayout()
        explanation = QLabel(
            "Декодированные поля по HID Report Descriptor. Output reports не читаются и не отправляются."
        )
        explanation.setObjectName("quietText")
        top.addWidget(explanation)
        top.addStretch()
        self.field_filter = QLineEdit()
        self.field_filter.setPlaceholderText("Фильтр: usage, путь, значение, FF86")
        self.field_filter.setClearButtonEnabled(True)
        self.field_filter.setMaximumWidth(360)
        self.field_filter.textChanged.connect(self._filter_field_rows)
        top.addWidget(self.field_filter)
        layout.addLayout(top)
        self.fields_table = QTableWidget(0, 13)
        self.fields_table.setHorizontalHeaderLabels([
            "Коллекция / путь", "Тип", "Report ID", "Usage page", "Usage",
            "Название usage", "Значение", "Logical min…max", "Physical min…max",
            "Размер", "Смещение", "Единица", "Флаги",
        ])
        self.fields_table.setAlternatingRowColors(True)
        self.fields_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.fields_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.fields_table.setSortingEnabled(True)
        header = self.fields_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        for column in (1, 2, 3, 4, 6, 7, 8, 9, 10, 11, 12):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        self.fields_table.verticalHeader().setDefaultSectionSize(25)
        layout.addWidget(self.fields_table)
        self.fields_summary = QLabel("Полный HID-опрос загрузит строки всех доступных input/feature полей.")
        self.fields_summary.setObjectName("quietText")
        self.fields_summary.setWordWrap(True)
        self.fields_summary.setMaximumHeight(40)
        layout.addWidget(self.fields_summary)
        return page

    def _build_reports_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(18, 15, 18, 18)
        note = QLabel("Показаны запрошенные input/feature reports. Report с серийным номером пропускается.")
        note.setObjectName("quietText")
        layout.addWidget(note)
        splitter = QSplitter(Qt.Orientation.Vertical)
        self.reports_table = QTableWidget(0, 6)
        self.reports_table.setHorizontalHeaderLabels([
            "Тип", "ID", "Запрошено байт", "Получено байт", "Размер данных", "Данные (hex)"
        ])
        self.reports_table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.reports_table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.reports_table.horizontalHeader().setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)
        self.reports_table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        self.reports_table.itemSelectionChanged.connect(self._show_selected_report)
        splitter.addWidget(self.reports_table)
        raw_panel = QWidget()
        raw_layout = QVBoxLayout(raw_panel)
        raw_layout.setContentsMargins(0, 4, 0, 0)
        self.report_detail_label = QLabel("Выберите отчёт для подробного просмотра.")
        self.report_detail_label.setObjectName("quietText")
        raw_layout.addWidget(self.report_detail_label)
        self.report_hex = QPlainTextEdit()
        self.report_hex.setReadOnly(True)
        self.report_hex.setPlaceholderText("HEX-байты выбранного отчёта")
        raw_layout.addWidget(self.report_hex)
        splitter.addWidget(raw_panel)
        splitter.setSizes([330, 220])
        layout.addWidget(splitter, 1)
        self.descriptor_text = QPlainTextEdit()
        self.descriptor_text.setReadOnly(True)
        self.descriptor_text.setPlaceholderText("Дескриптор появится после полного HID-опроса.")
        self.descriptor_text.setMaximumHeight(120)
        layout.addWidget(self.descriptor_text)
        return page

    def _build_events_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(18, 15, 18, 18)
        intro = QLabel("Соединение, изменения статуса батареи, ошибки чтения и полные опросы.")
        intro.setObjectName("quietText")
        layout.addWidget(intro)
        self.events_view = QPlainTextEdit()
        self.events_view.setReadOnly(True)
        self.events_view.setMaximumBlockCount(3000)
        layout.addWidget(self.events_view)
        clear_button = QPushButton("Очистить журнал")
        clear_button.clicked.connect(self.events_view.clear)
        layout.addWidget(clear_button, alignment=Qt.AlignmentFlag.AlignRight)
        return page

    def _build_calibration_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(24, 18, 24, 18)
        layout.setSpacing(12)
        intro = QLabel(
            "Добавь свои точки: заряд интерполируется по напряжению, а время — по измеренной "
            "автономности при разных нагрузках. Точки сохраняются автоматически."
        )
        intro.setObjectName("quietText")
        intro.setWordWrap(True)
        layout.addWidget(intro)

        panels = QHBoxLayout()
        panels.setSpacing(12)

        soc_panel = QFrame()
        soc_panel.setObjectName("dataPanel")
        soc_layout = QVBoxLayout(soc_panel)
        soc_layout.setContentsMargins(18, 16, 18, 16)
        soc_layout.setSpacing(10)
        soc_title = QLabel("Калибровка заряда")
        soc_title.setObjectName("panelTitle")
        soc_layout.addWidget(soc_title)
        soc_note = QLabel("Точки соответствия напряжения батареи и процента заряда.")
        soc_note.setObjectName("quietText")
        soc_note.setWordWrap(True)
        soc_layout.addWidget(soc_note)

        soc_row = QHBoxLayout()
        self.soc_voltage_input = QDoubleSpinBox()
        self.soc_voltage_input.setRange(0.0, 40.0)
        self.soc_voltage_input.setDecimals(2)
        self.soc_voltage_input.setSingleStep(0.1)
        self.soc_voltage_input.setValue(20.0)
        self.soc_voltage_input.setSuffix(" В")
        self.soc_percent_input = QSpinBox()
        self.soc_percent_input.setRange(0, 100)
        self.soc_percent_input.setValue(0)
        self.soc_percent_input.setSuffix(" %")
        self.soc_add_button = QPushButton("Добавить точку")
        self.soc_add_button.setObjectName("primaryButton")
        soc_row.addWidget(self.soc_voltage_input)
        soc_row.addWidget(self.soc_percent_input)
        soc_row.addWidget(self.soc_add_button)
        soc_layout.addLayout(soc_row)

        self.soc_points_label = QLabel()
        self.soc_points_label.setObjectName("quietText")
        self.soc_points_label.setWordWrap(True)
        soc_layout.addWidget(self.soc_points_label)
        soc_remove_row = QHBoxLayout()
        self.soc_remove_combo = QComboBox()
        self.soc_remove_combo.setMinimumWidth(180)
        self.soc_remove_button = QPushButton("Удалить точку")
        soc_remove_row.addWidget(self.soc_remove_combo, 1)
        soc_remove_row.addWidget(self.soc_remove_button)
        soc_layout.addLayout(soc_remove_row)
        panels.addWidget(soc_panel, 1)

        runtime_panel = QFrame()
        runtime_panel.setObjectName("dataPanel")
        runtime_layout = QVBoxLayout(runtime_panel)
        runtime_layout.setContentsMargins(18, 16, 18, 16)
        runtime_layout.setSpacing(10)
        runtime_title = QLabel("Калибровка автономности")
        runtime_title.setObjectName("panelTitle")
        runtime_layout.addWidget(runtime_title)
        runtime_note = QLabel(
            "Добавь измеренное время работы от полного заряда при разных показаниях нагрузки. "
            "Программа считает только между заданными точками."
        )
        runtime_note.setObjectName("quietText")
        runtime_note.setWordWrap(True)
        runtime_layout.addWidget(runtime_note)

        runtime_row = QHBoxLayout()
        self.runtime_load_input = QSpinBox()
        self.runtime_load_input.setRange(1, 100)
        self.runtime_load_input.setValue(10)
        self.runtime_load_input.setSuffix(" % нагрузки")
        self.runtime_minutes_input = QSpinBox()
        self.runtime_minutes_input.setRange(1, 600)
        self.runtime_minutes_input.setValue(15)
        self.runtime_minutes_input.setSuffix(" мин")
        self.runtime_add_button = QPushButton("Добавить точку")
        self.runtime_add_button.setObjectName("primaryButton")
        runtime_row.addWidget(self.runtime_load_input)
        runtime_row.addWidget(self.runtime_minutes_input)
        runtime_row.addWidget(self.runtime_add_button)
        runtime_layout.addLayout(runtime_row)

        self.runtime_points_label = QLabel()
        self.runtime_points_label.setObjectName("quietText")
        self.runtime_points_label.setWordWrap(True)
        runtime_layout.addWidget(self.runtime_points_label)
        runtime_remove_row = QHBoxLayout()
        self.runtime_remove_combo = QComboBox()
        self.runtime_remove_combo.setMinimumWidth(180)
        self.runtime_remove_button = QPushButton("Удалить точку")
        runtime_remove_row.addWidget(self.runtime_remove_combo, 1)
        runtime_remove_row.addWidget(self.runtime_remove_button)
        runtime_layout.addLayout(runtime_remove_row)
        panels.addWidget(runtime_panel, 1)

        layout.addLayout(panels)
        calibration_note = QLabel(
            "Время не подменяется фиксированным числом: нужны минимум две точки заряда и две "
            "точки автономности, охватывающие текущую нагрузку. Во время работы от батареи "
            "остаток уменьшается по таймеру."
        )
        calibration_note.setObjectName("quietText")
        calibration_note.setWordWrap(True)
        layout.addWidget(calibration_note)
        layout.addStretch(1)

        self.soc_add_button.clicked.connect(self._add_soc_calibration_point)
        self.soc_remove_button.clicked.connect(self._remove_soc_calibration_point)
        self.runtime_add_button.clicked.connect(self._add_runtime_calibration_point)
        self.runtime_remove_button.clicked.connect(self._remove_runtime_calibration_point)
        self._refresh_soc_calibration_points()
        self._refresh_runtime_calibration_points()
        return page

    @staticmethod
    def _valid_soc_points(points: list[tuple[float, int]]) -> bool:
        if any(not math.isfinite(volts) or not 0 <= percent <= 100 for volts, percent in points):
            return False
        return (
            all(points[i][0] < points[i + 1][0] for i in range(len(points) - 1))
            and all(points[i][1] <= points[i + 1][1] for i in range(len(points) - 1))
        )

    @staticmethod
    def _valid_runtime_points(points: list[tuple[int, int]]) -> bool:
        if any(not 1 <= load <= 100 or minutes <= 0 for load, minutes in points):
            return False
        return (
            all(points[i][0] < points[i + 1][0] for i in range(len(points) - 1))
            and all(points[i][1] >= points[i + 1][1] for i in range(len(points) - 1))
        )

    def _load_soc_calibration_points(self) -> list[tuple[float, int]]:
        raw = self.calibration_settings.value("soc_points")
        if raw is None:
            return list(DEFAULT_SOC_CALIBRATION_POINTS)
        try:
            points = sorted((float(item[0]), int(item[1])) for item in json.loads(str(raw)))
        except (TypeError, ValueError, IndexError, json.JSONDecodeError):
            return []
        return points if self._valid_soc_points(points) else []

    def _load_runtime_calibration_points(self) -> list[tuple[int, int]]:
        raw = self.calibration_settings.value("runtime_points", "[]")
        try:
            points = sorted((int(item[0]), int(item[1])) for item in json.loads(str(raw)))
        except (TypeError, ValueError, IndexError, json.JSONDecodeError):
            return []
        return points if self._valid_runtime_points(points) else []

    def _refresh_soc_calibration_points(self) -> None:
        points = self._load_soc_calibration_points()
        self.soc_points_label.setText(
            "Точки заряда: " + (" · ".join(f"{volts:.2f} В = {percent}%" for volts, percent in points) or "нет данных")
        )
        self.soc_remove_combo.clear()
        for point in points:
            self.soc_remove_combo.addItem(f"{point[0]:.2f} В = {point[1]}%", point)
        self.soc_remove_combo.setEnabled(bool(points))
        self.soc_remove_button.setEnabled(bool(points))

    def _refresh_runtime_calibration_points(self) -> None:
        points = self._load_runtime_calibration_points()
        self.runtime_points_label.setText(
            "Точки автономности: " + (" · ".join(f"{load}% → {minutes} мин" for load, minutes in points) or "нет данных")
        )
        self.runtime_remove_combo.clear()
        for point in points:
            self.runtime_remove_combo.addItem(f"{point[0]}% → {point[1]} мин", point)
        self.runtime_remove_combo.setEnabled(bool(points))
        self.runtime_remove_button.setEnabled(bool(points))

    def _reset_runtime_estimator(self) -> None:
        self._runtime_battery_started_at = None
        self._runtime_battery_start_seconds = None

    def _add_soc_calibration_point(self) -> None:
        points = self._load_soc_calibration_points()
        voltage = round(self.soc_voltage_input.value(), 2)
        percent = self.soc_percent_input.value()
        points = [point for point in points if round(point[0], 2) != voltage]
        points.append((voltage, percent))
        points.sort()
        if not self._valid_soc_points(points):
            QMessageBox.warning(self, APP_NAME, "Точки должны идти по напряжению вверх, а процент заряда не должен уменьшаться.")
            return
        self.calibration_settings.setValue("soc_points", json.dumps(points))
        self.calibration_settings.sync()
        self._reset_runtime_estimator()
        self._refresh_soc_calibration_points()
        self._append_event("INFO", f"Добавлена точка заряда: {voltage:.2f} В = {percent}%.")

    def _remove_soc_calibration_point(self) -> None:
        point = self.soc_remove_combo.currentData()
        if not point:
            return
        points = self._load_soc_calibration_points()
        target = (float(point[0]), int(point[1]))
        if target not in points:
            return
        points.remove(target)
        self.calibration_settings.setValue("soc_points", json.dumps(points))
        self.calibration_settings.sync()
        self._reset_runtime_estimator()
        self._refresh_soc_calibration_points()
        self._append_event("INFO", f"Удалена точка заряда: {target[0]:.2f} В = {target[1]}%.")

    def _add_runtime_calibration_point(self) -> None:
        points = self._load_runtime_calibration_points()
        load, minutes = self.runtime_load_input.value(), self.runtime_minutes_input.value()
        points = [point for point in points if point[0] != load]
        points.append((load, minutes))
        points.sort()
        if not self._valid_runtime_points(points):
            QMessageBox.warning(self, APP_NAME, "Время автономности должно уменьшаться или оставаться тем же при росте нагрузки.")
            return
        self.calibration_settings.setValue("runtime_points", json.dumps(points))
        self.calibration_settings.sync()
        self._reset_runtime_estimator()
        self._refresh_runtime_calibration_points()
        self._append_event("INFO", f"Добавлена точка автономности: {load}% нагрузки = {minutes} мин при полном заряде.")

    def _remove_runtime_calibration_point(self) -> None:
        point = self.runtime_remove_combo.currentData()
        if not point:
            return
        points = self._load_runtime_calibration_points()
        target = (int(point[0]), int(point[1]))
        if target not in points:
            return
        points.remove(target)
        self.calibration_settings.setValue("runtime_points", json.dumps(points))
        self.calibration_settings.sync()
        self._reset_runtime_estimator()
        self._refresh_runtime_calibration_points()
        self._append_event("INFO", f"Удалена точка автономности: {target[0]}% нагрузки = {target[1]} мин.")

    def _filter_sensor_spikes(self, telemetry: dict) -> dict[str, object]:
        rejected: dict[str, object] = {}
        now = time.monotonic()
        for key, (minimum, maximum) in SENSOR_LIMITS.items():
            value = telemetry.get(key)
            if value is None:
                continue
            valid = (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
                and minimum <= float(value) <= maximum
            )
            if valid:
                self._last_valid_sensor_values[key] = float(value)
                continue
            rejected[key] = value
            previous = self._last_valid_sensor_values.get(key)
            if previous is None:
                telemetry.pop(key, None)
            else:
                telemetry[key] = previous
            if now - self._last_sensor_warning_at.get(key, -60.0) >= 60.0:
                label, unit = SENSOR_LABELS.get(key, (key, ""))
                self._append_event(
                    "WARN",
                    f"Отброшен выброс {label}: {value} {unit}; оставлено последнее нормальное показание.",
                )
                self._last_sensor_warning_at[key] = now
        return rejected

    def _apply_style(self) -> None:
        self.setStyleSheet("""
            QMainWindow, QWidget#appRoot { background: #f1f3f0; color: #27312a; }
            QWidget { background: transparent; color: #27312a; font-family: "Segoe UI"; font-size: 10pt; }
            QLabel { background: transparent; }
            QFrame#header { background: #e9ede9; border-bottom: 1px solid #d9dfd9; }
            QFrame#toolbar { background: #f8f9f7; border-bottom: 1px solid #dfe4df; }
            QLabel#brand { color: #365b32; font-size: 14pt; font-weight: 600; }
            QLabel#subbrand, QLabel#quietText { color: #4d594f; font-size: 9pt; }
            QLabel#deviceText { color: #4b574e; font-size: 9pt; }
            QLabel#connectionBadge { color: #354139; background: #ffffff; border: 1px solid #cbd4cb; border-radius: 3px; padding: 6px 10px; font-size: 9pt; font-weight: 600; }
            QPushButton { background: #ffffff; border: 1px solid #cfd7cf; border-radius: 3px; padding: 7px 12px; color: #303a32; }
            QPushButton:hover { background: #f0f4ef; border-color: #aeb9ad; }
            QPushButton:pressed { background: #e8ede7; }
            QPushButton:disabled { color: #667168; background: #ecefeb; }
            QPushButton#primaryButton { background: #477b3e; border-color: #477b3e; color: #ffffff; font-weight: 600; }
            QPushButton#primaryButton:hover { background: #3d6c35; }
            QPushButton#cautionButton { color: #704714; background: #fff9ef; border-color: #d7bd91; }
            QPushButton#cautionButton:hover { background: #fbf0dc; border-color: #b89255; }
            QSpinBox, QDoubleSpinBox, QLineEdit, QComboBox, QPlainTextEdit { background: #ffffff; color: #27312a; border: 1px solid #cfd7cf; border-radius: 3px; padding: 6px; selection-background-color: #dcebd8; selection-color: #263126; }
            QSpinBox:focus, QDoubleSpinBox:focus, QLineEdit:focus, QComboBox:focus, QPlainTextEdit:focus { border-color: #71916c; }
            QTabWidget::pane { border: 0; background: #f1f3f0; }
            QTabBar::tab { background: #e9ede9; color: #4e5a51; padding: 10px 18px; border-bottom: 2px solid transparent; }
            QTabBar::tab:selected { color: #2e542a; background: #f1f3f0; border-bottom: 2px solid #477b3e; }
            QTabBar::tab:hover { color: #27312a; background: #f2f5f1; }
            QFrame#metricCard, QFrame#dataPanel, QFrame#chartPanel { background: #ffffff; border: 1px solid #d9dfd9; border-radius: 4px; }
            QLabel#metricTitle { color: #4b574e; font-size: 9pt; }
            QLabel#metricValue { color: #202b23; font-family: "Consolas"; font-size: 21pt; font-weight: 500; }
            QLabel#metricUnit { color: #4b574e; font-family: "Segoe UI"; font-size: 10pt; padding-bottom: 2px; }
            QProgressBar { background: #e8ece7; border: 0; border-radius: 2px; }
            QProgressBar::chunk { background: #5b8a50; border-radius: 2px; }
            QLabel#panelTitle { color: #2d392f; font-size: 11pt; font-weight: 600; }
            QLabel#readoutValue { color: #263129; font-size: 10pt; font-weight: 600; }
            QLabel#commandStatus { color: #3f4c42; background: #ffffff; border: 1px solid #cbd4cb; padding: 10px 12px; }
            QLabel#commandStatusSuccess { color: #285d2c; background: #f0f6ee; border: 1px solid #c5d8bf; padding: 10px 12px; }
            QLabel#commandStatusError { color: #823b30; background: #fff5f2; border: 1px solid #dfc2bc; padding: 10px 12px; }
            QLabel#stateBanner { background: #ffffff; color: #2e3a31; border: 1px solid #cfd8cf; border-left: 4px solid #477b3e; padding: 9px 12px; font-size: 10pt; font-weight: 500; }
            QLabel#flagText { color: #465249; font-size: 9pt; }
            QLabel#flagValue { color: #58645a; font-family: "Consolas"; font-size: 9pt; }
            QLabel#flagOn { color: #2f682c; font-weight: 700; }
            QLabel#flagOff { color: #69756b; }
            QLabel#flagUnknown { color: #616d63; }
            QTableWidget { background: #ffffff; alternate-background-color: #f7f8f6; color: #27312a; border: 1px solid #d9dfd9; gridline-color: #e8ece8; selection-background-color: #e6f0e3; selection-color: #27312a; }
            QPlainTextEdit { background: #ffffff; color: #27312a; border: 1px solid #d9dfd9; }
            QHeaderView::section { background: #eef1ed; color: #465249; border: 0; border-right: 1px solid #d8ded8; border-bottom: 1px solid #cfd8cf; padding: 6px 8px; font-weight: 500; }
            QTableWidget#compactTable { gridline-color: #edf0ed; }
            QFrame#footer { background: #e9ede9; border-top: 1px solid #d9dfd9; }
            QScrollBar:vertical { background: #f1f3f0; width: 12px; margin: 0; }
            QScrollBar::handle:vertical { background: #c8d0c8; min-height: 28px; border-radius: 3px; }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
        """)

    def _start_worker(self) -> None:
        self.thread = QThread(self)
        self.worker = DeviceWorker(self.interval_spin.value())
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.start)
        self.worker.connection_changed.connect(self._on_connection)
        self.worker.snapshot_ready.connect(self._on_snapshot)
        self.worker.event.connect(self._append_event)
        self.worker.busy_changed.connect(self._on_busy)
        self.worker.command_result.connect(self._on_command_result)
        self.interval_change.connect(self.worker.set_interval)
        self.full_scan_request.connect(self.worker.full_scan)
        self.command_request.connect(self.worker.execute_command)
        self.reconnect_request.connect(self.worker.reconnect)
        self.stop_request.connect(self.worker.stop)
        self.thread.finished.connect(self.worker.deleteLater)
        self.thread.start()

    @staticmethod
    def _display_value(value: object, digits: int = 2) -> str:
        if isinstance(value, bool):
            return "Да" if value else "Нет"
        if isinstance(value, (float, int)):
            rounded = round(float(value), digits)
            return str(int(rounded)) if rounded.is_integer() else f"{rounded:g}"
        return str(value)

    @staticmethod
    def _display_code(value: object) -> str:
        try:
            return str(int(value))
        except (TypeError, ValueError):
            return str(value)

    @staticmethod
    def _format_measurement(key: str, value: object) -> str:
        if isinstance(value, bool):
            return "Да" if value else "Нет"
        if not isinstance(value, (float, int)):
            return str(value)
        if key.endswith(("_v", "_hz", "_c")):
            return f"{float(value):.1f}"
        if key.endswith("_percent"):
            return f"{float(value):.0f}"
        return f"{float(value):.2f}".rstrip("0").rstrip(".")

    @staticmethod
    def _runtime_text(seconds: float) -> str:
        total = max(0, int(seconds))
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        if hours:
            return f"{hours} ч {minutes:02d} мин"
        if minutes:
            return f"{minutes} мин {secs:02d} с"
        return f"{secs} с"

    def _on_connection(self, connected: bool, detail: str) -> None:
        self._device_connected = connected
        self._refresh_command_controls()
        if connected:
            self.connection_badge.setText("HID подключён")
            self.connection_badge.setStyleSheet(
                "color:#365b32;background:#edf5ea;border:1px solid #cbdcc6;border-radius:3px;padding:6px 10px;font-weight:600;"
            )
            self.device_text.setText(f"VID/PID 051D:0002  ·  {detail}")
            self.front_panel.set_snapshot(None, True)
            self.panel_state_banner.setText("Связь установлена · ожидаю свежую телеметрию")
            self.panel_state_banner.setStyleSheet("")
            self.state_banner.setText("Связь установлена · ожидаю свежую телеметрию")
            self.state_banner.setStyleSheet("")
        else:
            self.connection_badge.setText("Нет связи")
            self.connection_badge.setStyleSheet(
                "color:#8c3d31;background:#fbefec;border:1px solid #e5c6bf;border-radius:3px;padding:6px 10px;font-weight:600;"
            )
            self.device_text.setText(detail)
            self.state_banner.setText(f"Нет связи с ИБП · {detail}")
            self.state_banner.setStyleSheet(
                "background:#fff9f7;color:#823b30;border:1px solid #e5c6bf;border-left:4px solid #b95543;padding:9px 12px;font-weight:500;"
            )
            self._clear_panel_data()
            self.beeper_status_label.setText("Состояние: нет связи")
            self.battery_test_status_label.setText("Статус выполнения: нет связи с ИБП")
        if connected != self._last_connection_state:
            self._append_event("INFO" if connected else "WARN", detail)
            self._last_connection_state = connected

    def _on_busy(self, busy: bool) -> None:
        self._worker_busy = busy
        self._refresh_command_controls()
        self.busy_label.setText("Читаю HID" if busy else "Ожидание")
        self.full_scan_button.setEnabled(not busy)
        self.full_scan_button.setText("Читаю отчёты…" if busy else "Полный опрос")

    def _refresh_command_controls(self) -> None:
        enabled = self._device_connected and not self._worker_busy
        for button in self.command_buttons.values():
            button.setEnabled(enabled)
            button.setToolTip(
                "Команда будет отправлена в ИБП после подтверждения, если оно требуется."
                if enabled else "Подключите ИБП и дождитесь завершения опроса."
            )

    @Slot(bool, str, dict)
    def _on_command_result(self, success: bool, message: str, result: dict) -> None:
        self.command_status.setText(message)
        self.command_status.setObjectName("commandStatusSuccess" if success else "commandStatusError")
        self.command_status.style().unpolish(self.command_status)
        self.command_status.style().polish(self.command_status)
        command = result.get("command")
        observed = result.get("readback_value")
        if success and command and command.startswith("beeper.") and observed is not None:
            self.beeper_status_label.setText(
                f"Состояние: {self._beeper_status_text(observed)}"
            )
        if command == "test.battery.quick":
            if success:
                self.battery_test_status_label.setText(
                    "Команда передана · статус выполнения ИБП отдельно не сообщает"
                )
            else:
                self.battery_test_status_label.setText("Тест не запущен · проверьте журнал")

    @staticmethod
    def _beeper_status_text(value: object) -> str:
        try:
            code = int(value)
        except (TypeError, ValueError):
            return f"неизвестный код {value}"
        return {
            1: "звуковые тревоги отключены",
            2: "звуковые тревоги включены",
            3: "текущая тревога заглушена",
        }.get(code, f"неизвестный код {code}")

    def _clear_panel_data(self) -> None:
        self._reset_runtime_estimator()
        self.front_panel.set_snapshot(None, False)
        self.panel_charge_card.set_value("—")
        self.panel_temperature_card.set_value("—")
        for value in self.panel_readouts.values():
            value.setText("—")
        for value in self.panel_status_values.values():
            value.setText("—")
        self.panel_state_banner.setText("Нет связи · подсветка и текущие показания сброшены")
        self.panel_state_banner.setStyleSheet(
            "background:#fff8f6;color:#873f33;border:1px solid #dfc2bc;border-left:4px solid #b95543;padding:9px 12px;font-weight:600;"
        )

    def _on_snapshot(self, snapshot: dict) -> None:
        snapshot = dict(snapshot)
        telemetry = dict(snapshot.get("telemetry", {}))
        rejected = self._filter_sensor_spikes(telemetry)
        if rejected:
            snapshot["filtered_sensor_values"] = rejected

        hid_charge = telemetry.get("battery_charge_percent_hid", telemetry.get("battery_charge_percent"))
        if hid_charge is not None:
            telemetry["battery_charge_percent_hid"] = hid_charge
        hid_runtime = telemetry.get("battery_runtime_seconds_hid", telemetry.get("battery_runtime_seconds"))
        if hid_runtime is not None:
            telemetry["battery_runtime_seconds_hid"] = hid_runtime

        estimated_charge = estimate_battery_percent(
            telemetry.get("battery_voltage_v"),
            self._load_soc_calibration_points(),
        )
        if estimated_charge is not None:
            telemetry["battery_charge_percent"] = estimated_charge
            telemetry["battery_charge_source"] = "Интерполяция между пользовательскими точками напряжения"
        else:
            telemetry.pop("battery_charge_percent", None)
            telemetry["battery_charge_source"] = "Добавьте минимум две точки напряжение–заряд"

        ac_present = telemetry.get("ac_present")
        on_battery = ac_present is False or telemetry.get("discharging") is True
        if ac_present is True:
            self._reset_runtime_estimator()
            telemetry.pop("battery_runtime_seconds", None)
            telemetry["battery_runtime_source"] = "Питание от сети"
        elif not on_battery:
            self._reset_runtime_estimator()
            telemetry.pop("battery_runtime_seconds", None)
            telemetry["battery_runtime_source"] = "Источник питания не определён"
        elif estimated_charge is None:
            self._reset_runtime_estimator()
            telemetry.pop("battery_runtime_seconds", None)
            telemetry["battery_runtime_source"] = "Нет оценки заряда: добавьте точки напряжение–заряд"
        else:
            full_runtime_minutes = estimate_runtime_minutes(
                telemetry.get("output_load_percent"),
                self._load_runtime_calibration_points(),
            )
            if full_runtime_minutes is None:
                self._reset_runtime_estimator()
                telemetry.pop("battery_runtime_seconds", None)
                telemetry["battery_runtime_source"] = (
                    "Нужны две точки автономности, охватывающие текущую нагрузку"
                )
            else:
                charge_based_seconds = max(0.0, full_runtime_minutes * 60 * estimated_charge / 100)
                now = time.monotonic()
                if self._runtime_battery_started_at is None:
                    self._runtime_battery_started_at = now
                    self._runtime_battery_start_seconds = charge_based_seconds
                elapsed = max(0.0, now - self._runtime_battery_started_at)
                timer_seconds = max(0.0, (self._runtime_battery_start_seconds or 0.0) - elapsed)
                telemetry["battery_runtime_seconds"] = round(min(charge_based_seconds, timer_seconds))
                telemetry["battery_runtime_source"] = (
                    "Измеренное время при текущей нагрузке × заряд по меткам; "
                    "прошедшее время вычитается"
                )
        snapshot["telemetry"] = telemetry
        self.latest_snapshot = snapshot
        self.snapshot_history.append({
            "captured_at_utc": snapshot.get("captured_at_utc"),
            "telemetry": dict(telemetry),
        })
        product = snapshot.get("device", {}).get("product_string")
        if product:
            self.device_text.setText(f"VID/PID 051D:0002  ·  {product}")

        charge = telemetry.get("battery_charge_percent")
        runtime = telemetry.get("battery_runtime_seconds")
        load = telemetry.get("output_load_percent")
        if runtime is not None:
            runtime_display = self._runtime_text(runtime)
        elif telemetry.get("ac_present") is True:
            runtime_display = "От сети"
        elif on_battery:
            runtime_display = "Нужна калибровка"
        else:
            runtime_display = "—"
        card_values = {
            "battery_charge_percent": (charge, "%", charge),
            "battery_runtime_seconds": (runtime_display, "", None),
            "output_load_percent": (load, "%", load),
            "output_voltage_v": (telemetry.get("output_voltage_v"), "В", None),
            "battery_temperature_c": (telemetry.get("battery_temperature_c"), "°C", None),
        }
        for key, (value, unit, percent) in card_values.items():
            text = "—" if value is None else self._format_measurement(key, value)
            self.metric_cards[key].set_value(text, unit, percent)

        self._update_front_panel(snapshot, telemetry)
        beeper_code = telemetry.get("beeper_control_code")
        if beeper_code is None:
            self.beeper_status_label.setText("Состояние: не передано ИБП")
        else:
            self.beeper_status_label.setText(
                f"Состояние: {self._beeper_status_text(beeper_code)}"
            )
        test_code = telemetry.get("battery_test_code")
        test_text = "статус выполнения теста не передаётся ИБП"
        if test_code is not None:
            test_text += f" · код команды HID: {self._display_code(test_code)}"
        self.battery_test_status_label.setText(test_text)

        self.voltage_chart.add_sample(snapshot)
        flags: dict[str, bool | None] = {
            key: telemetry.get(key) if isinstance(telemetry.get(key), bool) else None
            for key in STATUS_LABELS
        }
        for key, indicator in self.flag_labels.items():
            active = flags[key]
            indicator.setText("●" if active is True else "○" if active is False else "·")
            indicator.setObjectName(
                "flagOn" if active is True else "flagOff" if active is False else "flagUnknown"
            )
            indicator.style().unpolish(indicator)
            indicator.style().polish(indicator)
            self.flag_values[key].setText("Да" if active is True else "Нет" if active is False else "—")

        state_parts = []
        if telemetry.get("ac_present") is True:
            state_parts.append("Питание от сети")
        elif telemetry.get("ac_present") is False:
            state_parts.append("Питание от батареи")
        if telemetry.get("charging") is True:
            state_parts.append("зарядка")
        elif telemetry.get("discharging") is True:
            state_parts.append("разряд")
        critical = [
            STATUS_LABELS[key]
            for key in ("battery_low", "shutdown_imminent", "overload", "battery_needs_replacement")
            if telemetry.get(key) is True
        ]
        if critical:
            self.state_banner.setText("Внимание · " + " · ".join(critical))
            self.state_banner.setStyleSheet(
                "background:#fff8ed;color:#80521a;border:1px solid #ead8b7;border-left:4px solid #b67b27;padding:9px 12px;font-weight:600;"
            )
        else:
            summary = " · ".join(state_parts) if state_parts else "Снимок получен; статус сети не передан"
            self.state_banner.setText(summary)
            self.state_banner.setStyleSheet(
                "background:#ffffff;color:#354139;border:1px solid #d9dfd9;border-left:4px solid #477b3e;padding:9px 12px;font-weight:500;"
            )

        self._fill_details(telemetry)
        self._update_reports(snapshot.get("reports", []))
        if snapshot.get("full_scan"):
            self._update_fields(snapshot.get("field_rows", []), snapshot.get("report_lengths", []))
            self._update_descriptor(snapshot.get("descriptor_hex", ""))
        errors = snapshot.get("errors", [])
        self.snapshot_meta.setText(
            f"{snapshot.get('report_count', 0)} отчётов  ·  "
            f"{snapshot.get('field_count', 0)} полей  ·  "
            f"{snapshot.get('poll_duration_ms', 0):g} мс  ·  "
            f"ошибок чтения: {len(errors)}  ·  "
            f"{'полный опрос' if snapshot.get('full_scan') else 'автоопрос'}"
        )
        if snapshot.get("full_scan"):
            self.fields_summary.setText(
                f"Строк полей: {len(snapshot.get('field_rows', []))}  ·  "
                f"Отчётов в дескрипторе: {len(snapshot.get('report_lengths', []))}  ·  "
                "отчёт с серийным номером пропущен"
            )
        for key, value in flags.items():
            if value is not None and key in self._last_flags and self._last_flags[key] != value:
                self._append_event("STATE", f"{STATUS_LABELS[key]}: {'активно' if value else 'сброшено'}.")
        self._last_flags = {key: value for key, value in flags.items() if value is not None}
        error_key = tuple(errors)
        if error_key and error_key != self._last_errors:
            self._append_event("WARN", "Ошибки последнего опроса: " + " | ".join(error_key[:4]))
        self._last_errors = error_key

    def _update_front_panel(self, snapshot: dict, telemetry: dict) -> None:
        self.front_panel.set_snapshot(snapshot, self._device_connected)

        charge = telemetry.get("battery_charge_percent")
        charge_text = "—" if charge is None else self._format_measurement("battery_charge_percent", charge)
        self.panel_charge_card.set_value(charge_text, "%", charge if isinstance(charge, (int, float)) else None)

        temperature = telemetry.get("battery_temperature_c")
        temperature_text = "—" if temperature is None else self._format_measurement("battery_temperature_c", temperature)
        self.panel_temperature_card.set_value(temperature_text, "°C")

        units = {
            "output_load_percent": "%",
            "input_voltage_v": "В",
            "output_voltage_v": "В",
            "battery_voltage_v": "В",
            "output_frequency_hz": "Гц",
            "input_transfer_low_v": "В",
            "input_transfer_high_v": "В",
        }
        for key, label in self.panel_readouts.items():
            value = telemetry.get(key)
            if value is None:
                if key == "battery_runtime_seconds" and telemetry.get("ac_present") is True:
                    text = "От сети"
                elif key == "battery_runtime_seconds" and telemetry.get("ac_present") is False:
                    text = "Нужна калибровка"
                else:
                    text = "—"
            elif key == "battery_runtime_seconds":
                text = self._runtime_text(value)
            else:
                text = f"{self._format_measurement(key, value)} {units.get(key, '')}".strip()
            label.setText(text)

        ac_present = telemetry.get("ac_present")
        statuses: dict[str, bool | None] = {
            "on_line": ac_present if isinstance(ac_present, bool) else None,
            "on_battery": not ac_present if isinstance(ac_present, bool) else None,
            "overload": telemetry.get("overload") if isinstance(telemetry.get("overload"), bool) else None,
            "battery_needs_replacement": telemetry.get("battery_needs_replacement")
            if isinstance(telemetry.get("battery_needs_replacement"), bool) else None,
        }
        for key, value in statuses.items():
            self.panel_status_values[key].setText(
                "Вкл." if value is True else "Выкл." if value is False else "—"
            )

        critical = [
            STATUS_LABELS[key]
            for key in ("battery_low", "shutdown_imminent", "overload", "battery_needs_replacement")
            if telemetry.get(key) is True
        ]
        parts = []
        if ac_present is True:
            parts.append("Питание от сети")
        elif ac_present is False:
            parts.append("Работа от батареи")
        else:
            parts.append("Источник питания не определён")
        if telemetry.get("charging") is True:
            parts.append("батарея заряжается")
        elif telemetry.get("discharging") is True:
            parts.append("батарея разряжается")
        if critical:
            self.panel_state_banner.setText("Внимание · " + " · ".join(critical))
            self.panel_state_banner.setStyleSheet(
                "background:#fff7eb;color:#704714;border:1px solid #e5d1ad;border-left:4px solid #a66b1d;padding:9px 12px;font-weight:600;"
            )
        elif ac_present is False:
            self.panel_state_banner.setText(" · ".join(parts))
            self.panel_state_banner.setStyleSheet(
                "background:#fff9ef;color:#704714;border:1px solid #e5d1ad;border-left:4px solid #a66b1d;padding:9px 12px;font-weight:600;"
            )
        else:
            self.panel_state_banner.setText(" · ".join(parts))
            self.panel_state_banner.setStyleSheet(
                "background:#ffffff;color:#354139;border:1px solid #cfd8cf;border-left:4px solid #477b3e;padding:9px 12px;font-weight:600;"
            )

    def _fill_details(self, telemetry: dict) -> None:
        details = dict(telemetry)
        if "ac_present" in telemetry:
            details["power_source"] = "Сеть" if telemetry["ac_present"] else "Батарея"
        if telemetry.get("charging") is True:
            details["battery_state_text"] = "Зарядка"
        elif telemetry.get("discharging") is True:
            details["battery_state_text"] = "Разряд"
        elif "charging" in telemetry or "discharging" in telemetry:
            details["battery_state_text"] = "Ожидание"
        output = telemetry.get("output_voltage_v")
        nominal = telemetry.get("output_nominal_voltage_v")
        if output is not None and nominal:
            details["output_voltage_deviation_v"] = output - nominal
        input_v = telemetry.get("input_voltage_v")
        if input_v is not None and output is not None:
            details["input_output_delta_v"] = output - input_v
        rows = []
        for key, (label, unit) in TELEMETRY_LABELS.items():
            if key in details:
                value = details[key]
                if key in ("battery_runtime_seconds", "battery_runtime_seconds_hid"):
                    display = f"{self._runtime_text(value)} ({self._display_value(value, 0)} с)"
                elif key == "beeper_control_code":
                    display = self._beeper_status_text(value)
                elif key == "battery_test_code":
                    display = f"код HID {self._display_code(value)}"
                else:
                    display = self._format_measurement(key, value)
                rows.append((label, display, unit))
        self.details_table.setRowCount(len(rows))
        for row, (label, value, unit) in enumerate(rows):
            for column, text in enumerate((label, str(value), unit)):
                item = QTableWidgetItem(text)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                if column == 1:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
                self.details_table.setItem(row, column, item)

    def _update_fields(self, rows: list[dict], report_lengths: list[dict]) -> None:
        self.fields_table.setSortingEnabled(False)
        self.fields_table.setRowCount(len(rows))
        for row_index, field in enumerate(rows):
            usage = "—" if field.get("usage") is None else f"0x{field['usage']:04X}"
            values = [
                field.get("path", ""), field.get("kind", ""), f"0x{field.get('report_id', 0):02X}",
                f"0x{field.get('usage_page', 0):04X}", usage, field.get("usage_label", ""),
                self._display_value(field.get("value", "unavailable"), 6),
                f"{field.get('logical_minimum')} … {field.get('logical_maximum')}",
                f"{field.get('physical_minimum')} … {field.get('physical_maximum')}",
                str(field.get("report_size_bits", "")), str(field.get("bit_offset", "")),
                f"{field.get('unit_label', '')} ×10^{field.get('unit_exponent', 0)}",
                f"0x{field.get('flags', 0):02X}",
            ]
            for col, text in enumerate(values):
                self.fields_table.setItem(row_index, col, QTableWidgetItem(str(text)))
        self.fields_table.setSortingEnabled(True)
        vendor_rows = [
            row for row in rows
            if row.get("usage_page", 0) >= 0xFF00
            and row.get("usage") is not None
            and isinstance(row.get("value"), (int, float))
        ]
        vendor_pages = sorted({row["usage_page"] for row in vendor_rows})
        vendor_text = ", ".join(
            f"0x{page:04X} — {sum(row['usage_page'] == page for row in vendor_rows)} числовых значений"
            for page in vendor_pages
        )
        if vendor_text:
            vendor_text = f"  ·  Поля производителя: {vendor_text}; показаны без интерпретации"
        self.fields_summary.setText(
            f"Строк: {len(rows)}  ·  reports в дескрипторе: {len(report_lengths)}"
            f"{vendor_text}  ·  фильтр FF86"
        )
        self._filter_field_rows(self.field_filter.text())

    def _filter_field_rows(self, text: str) -> None:
        needle = text.strip().casefold()
        for row in range(self.fields_table.rowCount()):
            visible = not needle or any(
                needle in (self.fields_table.item(row, col).text().casefold() if self.fields_table.item(row, col) else "")
                for col in range(self.fields_table.columnCount())
            )
            self.fields_table.setRowHidden(row, not visible)

    def _update_reports(self, reports: list[dict]) -> None:
        selected = self.reports_table.currentRow()
        self.reports_table.setRowCount(len(reports))
        for row, report in enumerate(reports):
            data_hex = report.get("data_hex", "")
            values = [
                report.get("kind", ""), f"0x{report.get('report_id', 0):02X}",
                str(report.get("requested_bytes", "")), str(report.get("returned_bytes", "")),
                str(len(data_hex.split())), data_hex,
            ]
            for col, value in enumerate(values):
                item = QTableWidgetItem(value)
                if col == 5:
                    item.setData(Qt.ItemDataRole.UserRole, data_hex)
                self.reports_table.setItem(row, col, item)
        if reports:
            self.reports_table.selectRow(max(0, min(selected, len(reports) - 1)))
        else:
            self.report_hex.clear()
        self.reports_table.resizeColumnsToContents()

    def _show_selected_report(self) -> None:
        row = self.reports_table.currentRow()
        if row < 0:
            return
        kind = self.reports_table.item(row, 0).text()
        report_id = self.reports_table.item(row, 1).text()
        requested = self.reports_table.item(row, 2).text()
        returned = self.reports_table.item(row, 3).text()
        data_hex = self.reports_table.item(row, 5).data(Qt.ItemDataRole.UserRole)
        self.report_detail_label.setText(
            f"{kind.upper()} report {report_id}  ·  запрошено {requested} байт  ·  получено {returned} байт"
        )
        self.report_hex.setPlainText(self._format_hex(data_hex))

    @staticmethod
    def _format_hex(data_hex: str) -> str:
        parts = data_hex.split()
        return "\n".join(
            f"{offset:04X}  " + " ".join(parts[offset:offset + 16])
            for offset in range(0, len(parts), 16)
        )

    def _update_descriptor(self, descriptor_hex: str) -> None:
        parts = descriptor_hex.split()
        self.descriptor_text.setPlainText("\n".join(
            f"{offset:04X}  " + " ".join(parts[offset:offset + 16])
            for offset in range(0, len(parts), 16)
        ))

    @Slot(str, str)
    def _append_event(self, level: str, message: str) -> None:
        stamp = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
        self.events_view.appendPlainText(f"{stamp}  [{level:<5}]  {message}")

    def export_snapshot(self) -> None:
        if self.latest_snapshot is None:
            QMessageBox.information(self, APP_NAME, "Пока нет данных для экспорта. Дождитесь первого опроса.")
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        path, _ = QFileDialog.getSaveFileName(
            self, "Экспорт снимка телеметрии", f"APC_Smart_UPS_{stamp}.json", "JSON (*.json)"
        )
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8") as stream:
                export_data = dict(self.latest_snapshot)
                export_data["history"] = list(self.snapshot_history)
                json.dump(export_data, stream, ensure_ascii=False, indent=2)
                stream.write("\n")
            self._append_event("INFO", f"Снимок сохранён в {Path(path).name}.")
            QMessageBox.information(self, APP_NAME, f"Снимок сохранён:\n{path}")
        except OSError as exc:
            QMessageBox.critical(self, APP_NAME, f"Не удалось сохранить файл:\n{exc}")

    def closeEvent(self, event) -> None:
        if not self._stopping:
            self._stopping = True
            self.stop_request.emit()
            if not self.thread.wait(5000):
                self.thread.quit()
                self.thread.wait(1500)
        event.accept()


def main() -> int:
    app = QApplication(sys.argv)
    register_system_fonts()
    app.setFont(QFont("Segoe UI", 10))
    app.setApplicationName(APP_NAME)
    app.setOrganizationName("APC Smart Control")
    app.setWindowIcon(make_app_icon())
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
