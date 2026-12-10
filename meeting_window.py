"""
Ventana Flotante Compacta del Asistente de Reuniones (PyQt6).
Diseño HUD Cápsula Minimalista sin visor de transcripción en tiempo real para máximo rendimiento.
Incluye:
- Ciclo de vida de grabación (Grabar / Detener + Pausar / Reanudar)
- Control directo de silencio del micrófono del PC (Mute / Unmute)
- Indicador no bloqueante de transcripciones procesándose en segundo plano
- Acceso rápido a Minuta, Glosario, Archivos y Configuración
"""

from enum import Enum
from typing import Dict, Any, Optional
from PyQt6.QtCore import Qt, QPoint, QPointF, pyqtSignal, QRectF, QTimer, QSize
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel,
    QPushButton, QGraphicsDropShadowEffect, QFrame,
    QMenu, QInputDialog
)
from PyQt6.QtGui import QColor, QCursor, QPainter, QShortcut, QKeySequence

from theme_config import THEMES, get_theme_data, save_config
from icons import make_stroke_icon
from window_utils import DesktopFollowController, ensure_widget_on_screen, get_screen_for_point
from glossary_manager import GlossaryManager
from glossary_dialog import GlossaryDialog


class RecordingState(str, Enum):
    LOADING = "loading"
    IDLE = "idle"
    RECORDING = "recording"
    PAUSED = "paused"
    STOPPING = "stopping"
    STOPPED = "stopped"
    REFINING = "refining"


class AudioWavePulseWidget(QWidget):
    """Visualizador reactivo de ondas sonoras que pulsa en tiempo real según el volumen de voz."""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(44, 22)
        self.level = 0.0  # Rango 0.0 a 1.0
        self.decay_timer = QTimer(self)
        self.decay_timer.timeout.connect(self._decay)
        self.decay_timer.start(45)

    def set_level(self, lvl: float):
        if lvl <= 0.0:
            self.level = 0.0
        else:
            self.level = max(self.level, min(1.0, lvl))
        self.update()

    def _decay(self):
        if self.level > 0.04:
            self.level *= 0.82
            self.update()
        elif self.level != 0.0:
            self.level = 0.0
            self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)

        num_bars = 5
        bar_w = 3.6
        gap = 3.6
        total_w = num_bars * bar_w + (num_bars - 1) * gap
        start_x = (self.width() - total_w) / 2.0
        mid_y = self.height() / 2.0

        multipliers = [0.45, 0.8, 1.0, 0.8, 0.45]

        for i in range(num_bars):
            h_base = 3.5
            h_dynamic = (self.height() - 6.0) * multipliers[i] * self.level
            bar_h = max(h_base, h_base + h_dynamic)

            x = start_x + i * (bar_w + gap)
            y = mid_y - bar_h / 2.0

            alpha = int(140 + 115 * self.level)
            if self.level > 0.14:
                color = QColor(16, 185, 129, alpha)  # #10b981 verde activo
            else:
                color = QColor(56, 189, 248, alpha)  # #38bdf8 cian escucha

            painter.setBrush(color)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawRoundedRect(QRectF(x, y, bar_w, bar_h), 2, 2)
        painter.end()


class SpeakerPulseDotWidget(QWidget):
    """Punto luminoso compacto para vista miniatura que pulsa al ritmo del hablante."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(16, 16)
        self.level = 0.0
        self._state: RecordingState = RecordingState.LOADING
        self._blink_phase = 0.0

        self._anim_timer = QTimer(self)
        self._anim_timer.timeout.connect(self._tick_anim)
        self._anim_timer.start(55)

    def set_level(self, lvl: float):
        if lvl <= 0.0:
            self.level = 0.0
        else:
            self.level = max(self.level, min(1.0, float(lvl)))
        self.update()

    def set_state(self, state: RecordingState):
        self._state = state
        if state != RecordingState.RECORDING:
            self.level = 0.0
        self.update()

    def _tick_anim(self):
        changed = False
        if self.level > 0.04:
            self.level *= 0.80
            changed = True
        elif self.level != 0.0:
            self.level = 0.0
            changed = True

        if self._state == RecordingState.RECORDING:
            self._blink_phase = (self._blink_phase + 0.22) % 6.283185
            changed = True
        if changed:
            self.update()

    def paintEvent(self, event):
        import math
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        cx, cy = self.width() / 2.0, self.height() / 2.0

        if self._state == RecordingState.RECORDING:
            idle_pulse = 0.5 + 0.5 * math.sin(self._blink_phase)
            intensity = max(self.level, 0.25 * idle_pulse)
            halo_r = 4.5 + 2.8 * intensity
            core_r = 3.4 + 1.1 * min(1.0, self.level * 1.2)
            halo_alpha = int(45 + 115 * intensity)
            core_alpha = int(175 + 80 * max(self.level, 0.45 * idle_pulse))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(16, 185, 129, halo_alpha))
            painter.drawEllipse(QPointF(cx, cy), halo_r, halo_r)
            painter.setBrush(QColor(52, 211, 153, core_alpha))
            painter.drawEllipse(QPointF(cx, cy), core_r, core_r)
        elif self._state == RecordingState.PAUSED:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(245, 158, 11, 220))
            painter.drawEllipse(QPointF(cx, cy), 3.8, 3.8)
        elif self._state in (RecordingState.STOPPING, RecordingState.REFINING):
            color = QColor(168, 85, 247, 220) if self._state == RecordingState.REFINING else QColor(245, 158, 11, 220)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(QPointF(cx, cy), 3.8, 3.8)
        else:
            color = QColor(56, 189, 248, 200) if self._state in (RecordingState.IDLE, RecordingState.STOPPED) else QColor(161, 161, 170, 180)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(QPointF(cx, cy), 3.5, 3.5)

        painter.end()


class MiniCapsuleBar(QFrame):
    """Vista miniatura ultra-compacta: punto verde reactivo + tiempo (sin reloj). Clic para ampliar; arrastrar para mover."""

    def __init__(self, parent_window):
        super().__init__(parent_window)
        self.window = parent_window
        self._press_global: Optional[QPoint] = None
        self._has_dragged = False
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.setToolTip("Clic para ampliar barra • Arrastrar para mover • Clic derecho para opciones")

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._has_dragged = False
            self.window.start_drag(self._press_global)
            event.accept()
        elif event.button() == Qt.MouseButton.RightButton:
            self.window._show_mini_context_menu(event.globalPosition().toPoint())
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if (event.buttons() & Qt.MouseButton.LeftButton) and self._press_global is not None:
            cur = event.globalPosition().toPoint()
            if (cur - self._press_global).manhattanLength() > 4:
                self._has_dragged = True
            if self._has_dragged:
                self.window.do_drag(cur)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.window.end_drag()
            was_drag = self._has_dragged
            self._press_global = None
            self._has_dragged = False
            if not was_drag:
                self.window.set_mini_mode(False)
            event.accept()
        else:
            super().mouseReleaseEvent(event)


class DraggableHeader(QFrame):
    """Barra superior que permite arrastrar la cápsula flotante."""
    def __init__(self, parent_window):
        super().__init__()
        self.window = parent_window
        self.setCursor(QCursor(Qt.CursorShape.SizeAllCursor))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.window.start_drag(event.globalPosition().toPoint())
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if event.buttons() & Qt.MouseButton.LeftButton:
            self.window.do_drag(event.globalPosition().toPoint())
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.window.end_drag()
            event.accept()
        else:
            super().mouseReleaseEvent(event)


class StopConfirmPopup(QWidget):
    """Popover flotante sutil y no bloqueante junto al botón de grabación."""
    confirmed = pyqtSignal()
    cancelled = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.WindowType.Popup |
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self.box = QFrame(self)
        self.box.setObjectName("confirm_popup_box")
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(18)
        shadow.setColor(QColor(0, 0, 0, 175))
        shadow.setOffset(0, 4)
        self.box.setGraphicsEffect(shadow)

        layout = QVBoxLayout(self.box)
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        self.lbl_title = QLabel("¿Detener la grabación?", self.box)
        self.lbl_title.setObjectName("confirm_popup_title")
        layout.addWidget(self.lbl_title)

        self.lbl_desc = QLabel("Se guardará el audio y finalizará la transcripción.", self.box)
        self.lbl_desc.setObjectName("confirm_popup_desc")
        self.lbl_desc.setWordWrap(True)
        layout.addWidget(self.lbl_desc)

        btn_row = QHBoxLayout()
        btn_row.setContentsMargins(0, 2, 0, 0)
        btn_row.setSpacing(6)
        btn_row.addStretch()

        self.btn_no = QPushButton("Cancelar", self.box)
        self.btn_no.setObjectName("btn_confirm_stop_no")
        self.btn_no.setFixedHeight(24)
        self.btn_no.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_no.clicked.connect(self._on_cancel)
        btn_row.addWidget(self.btn_no)

        self.btn_yes = QPushButton("Sí, detener", self.box)
        self.btn_yes.setObjectName("btn_confirm_stop_yes")
        self.btn_yes.setFixedHeight(24)
        self.btn_yes.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_yes.clicked.connect(self._on_confirm)
        btn_row.addWidget(self.btn_yes)

        layout.addLayout(btn_row)
        outer.addWidget(self.box)
        self.setFixedWidth(285)

    def apply_theme(self, theme_data: Dict[str, str]):
        card_q = QColor(theme_data.get("card_bg", "#121214"))
        popup_bg = card_q.lighter(145).name() if card_q.lightness() < 128 else "#ffffff"
        border_col = "#ef4444" if card_q.lightness() < 128 else "#dc2626"
        text_main = theme_data.get("text_main", "#f4f4f5")
        text_muted = theme_data.get("text_muted", "#a1a1aa")
        btn_bg = theme_data.get("btn_bg", "#18181b")
        btn_hover = theme_data.get("btn_bg_hover", "#27272a")
        btn_border = theme_data.get("btn_border", "#3f3f46")

        self.box.setStyleSheet(f"""
            QFrame#confirm_popup_box {{
                background-color: {popup_bg};
                border: 1px solid {border_col};
                border-radius: 8px;
            }}
            QLabel#confirm_popup_title {{
                color: {text_main};
                font-size: 12px;
                font-weight: 700;
            }}
            QLabel#confirm_popup_desc {{
                color: {text_muted};
                font-size: 11px;
            }}
            QPushButton#btn_confirm_stop_no {{
                background-color: {btn_bg};
                color: {text_main};
                border: 1px solid {btn_border};
                border-radius: 4px;
                padding: 2px 10px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton#btn_confirm_stop_no:hover {{
                background-color: {btn_hover};
            }}
            QPushButton#btn_confirm_stop_yes {{
                background-color: #dc2626;
                color: #ffffff;
                border: 1px solid #ef4444;
                border-radius: 4px;
                padding: 2px 10px;
                font-size: 11px;
                font-weight: 700;
            }}
            QPushButton#btn_confirm_stop_yes:hover {{
                background-color: #ef4444;
            }}
        """)

    def popup_near(self, anchor_widget: QWidget):
        self.adjustSize()
        top_left = anchor_widget.mapToGlobal(QPoint(0, 0))
        pos = QPoint(top_left.x(), top_left.y() + anchor_widget.height() + 4)
        screen = get_screen_for_point(top_left)
        if screen is not None:
            avail = screen.availableGeometry()
            if pos.y() + self.height() > avail.bottom():
                pos.setY(top_left.y() - self.height() - 4)
            if pos.x() + self.width() > avail.right():
                pos.setX(avail.right() - self.width() - 6)
            if pos.x() < avail.left():
                pos.setX(avail.left() + 6)
            if pos.y() < avail.top():
                pos.setY(avail.top() + 6)
        self.move(pos)
        self.show()
        self.raise_()

    def _on_confirm(self):
        self.hide()
        self.confirmed.emit()

    def _on_cancel(self):
        self.hide()
        self.cancelled.emit()


class MeetingWindow(QWidget):
    # Señales para comunicación con el controlador principal
    start_recording_requested = pyqtSignal()
    stop_recording_requested = pyqtSignal()
    toggle_pause_requested = pyqtSignal()
    mic_mute_toggled = pyqtSignal(bool)
    incognito_requested = pyqtSignal()
    timer_ticked = pyqtSignal(int)
    refine_transcript_requested = pyqtSignal()
    glossary_changed = pyqtSignal(str)
    refine_model_changed = pyqtSignal(str)
    rename_speakers_requested = pyqtSignal()
    audio_compression_changed = pyqtSignal(str)

    audio_mode_changed = pyqtSignal(str)   # "mixed", "loopback", "microphone"
    new_session_requested = pyqtSignal()
    finalize_meeting_requested = pyqtSignal()
    open_file_requested = pyqtSignal()
    open_audio_requested = pyqtSignal()
    open_folder_requested = pyqtSignal()
    theme_changed = pyqtSignal(str)
    latency_mode_changed = pyqtSignal(str)
    model_changed = pyqtSignal(str)
    language_changed = pyqtSignal(str)

    COMPACT_HEIGHT = 52
    MINI_HEIGHT = 36
    DEFAULT_WIDTH = 560

    def __init__(self, config: Dict[str, Any], glossary_manager: Optional[GlossaryManager] = None):
        super().__init__()
        self.config = config
        self.glossary_manager = glossary_manager if glossary_manager is not None else GlossaryManager(
            self.config.get("glossary_library_path") or None
        )
        self.theme_data = get_theme_data(self.config.get("theme", "dark_carbon"))

        self._is_dragging = False
        self._drag_start_offset = QPoint(0, 0)
        self.is_paused = False
        self.is_mic_muted = bool(self.config.get("mic_muted", False))
        self.is_mini_mode = False
        self._expanded_width = max(500, min(760, int(self.config.get("window_width", self.DEFAULT_WIDTH))))
        self.recording_state: RecordingState = RecordingState.LOADING
        self.has_recorded_audio: bool = False
        self.background_jobs_count: int = 0
        self.audio_mode = self.config.get("audio_mode", "mixed")

        # Cronómetro de reunión en vivo (se activa solo al grabar)
        self.elapsed_seconds = 0
        self.timer_session = QTimer(self)
        self.timer_session.timeout.connect(self._on_tick_timer)

        self._init_ui()
        self._setup_shortcuts()
        self.apply_theme(self.config.get("theme", "dark_carbon"))
        self.set_window_opacity_percent(self.config.get("opacity", 94))
        self._refresh_mic_mute_button()

        # Posición y tamaño compacto fijo
        x = self.config.get("window_pos_x", 140)
        y = self.config.get("window_pos_y", 560)
        w = max(500, min(720, int(self.config.get("window_width", self.DEFAULT_WIDTH))))
        self.setMinimumSize(500, self.COMPACT_HEIGHT)
        self.setMaximumSize(760, self.COMPACT_HEIGHT)
        self.setGeometry(x, y, w, self.COMPACT_HEIGHT)
        self.ensure_on_screen()

        # Seguimiento multi-pantalla y multi-escritorio virtual
        self.desktop_controller = DesktopFollowController(
            self,
            follow_virtual_desktops=True,
            on_screen_changed_cb=self.ensure_on_screen,
        )

        # Estado inicial: cargando modelo IA
        self.set_recording_state(RecordingState.LOADING)

    def _init_ui(self):
        self.setWindowTitle("Asistente de Reunión Local")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)

        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(4, 4, 4, 4)

        # Contenedor estilo cápsula compacta
        self.card = QFrame(self)
        self.card.setObjectName("card")
        self.card_layout = QVBoxLayout(self.card)
        self.card_layout.setContentsMargins(10, 6, 10, 6)
        self.card_layout.setSpacing(0)

        self.shadow = QGraphicsDropShadowEffect(self)
        self.shadow.setBlurRadius(18)
        self.shadow.setColor(QColor(0, 0, 0, 170))
        self.shadow.setOffset(0, 4)
        self.card.setGraphicsEffect(self.shadow)

        # --- HEADER ARRASTRABLE (CÁPSULA COMPACTA ÚNICA) ---
        self.header = DraggableHeader(self)
        self.header.setObjectName("header")
        header_layout = QHBoxLayout(self.header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(6)

        # 1. Botón de encoger a vista miniatura (reemplaza la matriz de 6 puntos)
        self.btn_mini_toggle = QPushButton("", self.header)
        self.btn_mini_toggle.setObjectName("btn_mini_toggle")
        self.btn_mini_toggle.setFixedSize(22, 22)
        self.btn_mini_toggle.setIconSize(QSize(13, 13))
        self.btn_mini_toggle.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_mini_toggle.setToolTip("Encoger a vista miniatura (solo pulso y tiempo)")
        self.btn_mini_toggle.clicked.connect(lambda: self.set_mini_mode(True))
        header_layout.addWidget(self.btn_mini_toggle)

        # 2. Indicador luminoso de estado
        self.status_dot = QLabel("◌ CARGANDO", self.header)
        self.status_dot.setStyleSheet("color: #a1a1aa; font-size: 11px; font-weight: 800; letter-spacing: 0.4px;")
        self.status_dot.setToolTip("Estado actual del asistente")
        header_layout.addWidget(self.status_dot)

        # 3. Cronómetro de la reunión
        self.lbl_timer = QLabel("⏱️ 00:00", self.header)
        self.lbl_timer.setStyleSheet("color: #e4e4e7; font-size: 11px; font-weight: 700; font-family: monospace;")
        self.lbl_timer.setToolTip("Tiempo grabado en el audio de la sesión actual")
        header_layout.addWidget(self.lbl_timer)

        # 4. Visualizador Reactivo de Onda de Audio
        self.audio_wave = AudioWavePulseWidget(self.header)
        self.audio_wave.setToolTip("Nivel de audio en vivo")
        header_layout.addWidget(self.audio_wave)

        # 5. Badge compacto de estado
        self.lbl_speaker_badge = QLabel("⏳ Cargando IA...", self.header)
        self.lbl_speaker_badge.setStyleSheet("""
            background-color: rgba(56, 189, 248, 0.14);
            color: #38bdf8;
            font-size: 10px;
            font-weight: 600;
            padding: 2px 6px;
            border-radius: 4px;
        """)
        self.lbl_speaker_badge.setMaximumWidth(145)
        header_layout.addWidget(self.lbl_speaker_badge)

        # 6. Pill no bloqueante de trabajos en segundo plano (oculto cuando es 0)
        self.lbl_bg_jobs = QLabel("", self.header)
        self.lbl_bg_jobs.setStyleSheet("""
            background-color: rgba(245, 158, 11, 0.18);
            color: #fbbf24;
            font-size: 10px;
            font-weight: 700;
            padding: 2px 6px;
            border-radius: 4px;
        """)
        self.lbl_bg_jobs.hide()
        header_layout.addWidget(self.lbl_bg_jobs)

        header_layout.addStretch()

        # 7. Botón de Silenciar / Activar Micrófono del PC
        self.btn_mic_mute = QPushButton("", self.header)
        self.btn_mic_mute.setObjectName("btn_mic_mute")
        self.btn_mic_mute.setFixedSize(28, 22)
        self.btn_mic_mute.setIconSize(QSize(14, 14))
        self.btn_mic_mute.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_mic_mute.clicked.connect(self._on_mic_mute_clicked)
        header_layout.addWidget(self.btn_mic_mute)

        # 8. Botón dual Grabar / Detener
        self.btn_rec_stop = QPushButton("Cargando", self.header)
        self.btn_rec_stop.setObjectName("btn_rec_stop")
        self.btn_rec_stop.setFixedHeight(22)
        self.btn_rec_stop.setIconSize(QSize(13, 13))
        self.btn_rec_stop.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_rec_stop.clicked.connect(self._on_rec_stop_clicked)
        header_layout.addWidget(self.btn_rec_stop)

        # 9. Botón Play / Pausa
        self.btn_pause = QPushButton("", self.header)
        self.btn_pause.setToolTip("Pausar / Reanudar grabación (Ctrl+P)")
        self.btn_pause.setFixedSize(24, 22)
        self.btn_pause.setIconSize(QSize(13, 13))
        self.btn_pause.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_pause.clicked.connect(self._on_pause_clicked)
        header_layout.addWidget(self.btn_pause)

        # 10. Botón Generar Minuta
        self.btn_minuta = QPushButton("Minuta", self.header)
        self.btn_minuta.setToolTip("Generar minuta ejecutiva con compromisos (Ctrl+M)")
        self.btn_minuta.setFixedHeight(22)
        self.btn_minuta.setIconSize(QSize(13, 13))
        self.btn_minuta.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_minuta.setObjectName("btn_minuta")
        self.btn_minuta.setStyleSheet("""
            QPushButton {
                background-color: #0284c7;
                color: #ffffff;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 8px;
                border-radius: 4px;
                border: none;
            }
            QPushButton:hover {
                background-color: #0369a1;
            }
            QPushButton:disabled {
                background-color: #27272a;
                color: #71717a;
            }
        """)
        self.btn_minuta.clicked.connect(self._on_minuta_clicked)
        header_layout.addWidget(self.btn_minuta)

        # 11. Menú Más Opciones (4 cuadritos minimalistas)
        self.btn_more = QPushButton("", self.header)
        self.btn_more.setToolTip("Más opciones (Archivos .md/.wav, Glosario, Audio, Modelo IA, Temas)")
        self.btn_more.setFixedSize(24, 22)
        self.btn_more.setIconSize(QSize(14, 14))
        self.btn_more.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_more.clicked.connect(self._show_more_menu)
        header_layout.addWidget(self.btn_more)

        # 11b. Botón Modo Incógnito (oculta completamente la barra sin delatar grabación)
        self.btn_incognito = QPushButton("", self.header)
        self.btn_incognito.setObjectName("btn_incognito")
        self.btn_incognito.setToolTip("Modo incógnito: ocultar barra sin indicadores visibles (Ctrl+Shift+H)")
        self.btn_incognito.setFixedSize(24, 22)
        self.btn_incognito.setIconSize(QSize(14, 14))
        self.btn_incognito.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_incognito.clicked.connect(self._on_incognito_clicked)
        header_layout.addWidget(self.btn_incognito)

        # 12. Botón Minimizar a bandeja
        self.btn_close = QPushButton("", self.header)
        self.btn_close.setToolTip("Ocultar a la bandeja del sistema")
        self.btn_close.setFixedSize(22, 22)
        self.btn_close.setIconSize(QSize(13, 13))
        self.btn_close.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.btn_close.clicked.connect(self.hide)
        header_layout.addWidget(self.btn_close)

        self.card_layout.addWidget(self.header)

        # --- VISTA MINIATURA ULTRA-COMPACTA (Punto reactivo + tiempo sin reloj) ---
        self.mini_bar = MiniCapsuleBar(self)
        self.mini_bar.setObjectName("mini_bar")
        mini_layout = QHBoxLayout(self.mini_bar)
        mini_layout.setContentsMargins(2, 0, 4, 0)
        mini_layout.setSpacing(6)

        self.mini_pulse_dot = SpeakerPulseDotWidget(self.mini_bar)
        mini_layout.addWidget(self.mini_pulse_dot)

        self.mini_timer_lbl = QLabel("00:00", self.mini_bar)
        self.mini_timer_lbl.setObjectName("mini_timer_lbl")
        self.mini_timer_lbl.setStyleSheet("color: #f4f4f5; font-size: 11px; font-weight: 700; font-family: monospace;")
        mini_layout.addWidget(self.mini_timer_lbl)

        self.mini_bar.hide()
        self.card_layout.addWidget(self.mini_bar)

        main_layout.addWidget(self.card)

        self.stop_confirm_popup = StopConfirmPopup(self)
        self.stop_confirm_popup.confirmed.connect(self._confirm_stop_recording)

    def _setup_shortcuts(self):
        self.sc_rec = QShortcut(QKeySequence("Ctrl+R"), self)
        self.sc_rec.activated.connect(self._on_rec_stop_clicked)

        self.sc_pause = QShortcut(QKeySequence("Ctrl+P"), self)
        self.sc_pause.activated.connect(self._on_pause_clicked)

        self.sc_mic_mute = QShortcut(QKeySequence("Ctrl+Shift+M"), self)
        self.sc_mic_mute.activated.connect(self._on_mic_mute_clicked)

        self.sc_incognito = QShortcut(QKeySequence("Ctrl+Shift+H"), self)
        self.sc_incognito.activated.connect(self._on_incognito_clicked)

        self.sc_minuta = QShortcut(QKeySequence("Ctrl+M"), self)
        self.sc_minuta.activated.connect(self._on_minuta_clicked)

    def _refresh_mic_mute_button(self):
        fg = self.theme_data.get("text_main", "#f4f4f5")
        if self.is_mic_muted:
            self.btn_mic_mute.setIcon(make_stroke_icon("mic_off", "#fca5a5", 14, stroke_width=1.7))
            self.btn_mic_mute.setToolTip("Micrófono del PC SILENCIADO — clic para reactivar (Ctrl+Shift+M)")
            self.btn_mic_mute.setStyleSheet("""
                QPushButton {
                    background-color: rgba(220, 38, 38, 0.25);
                    color: #fca5a5;
                    border: 1px solid #dc2626;
                    border-radius: 5px;
                }
                QPushButton:hover {
                    background-color: rgba(220, 38, 38, 0.40);
                }
            """)
        else:
            self.btn_mic_mute.setIcon(make_stroke_icon("mic", fg, 14))
            self.btn_mic_mute.setToolTip("Micrófono del PC activo — clic para silenciar (Ctrl+Shift+M)")
            self.btn_mic_mute.setStyleSheet("")

    def _refresh_static_icons(self):
        fg = self.theme_data.get("text_main", "#f4f4f5")
        muted = self.theme_data.get("text_muted", "#a1a1aa")
        self.btn_mini_toggle.setIcon(make_stroke_icon("collapse_left", muted, 13))
        self.btn_pause.setIcon(make_stroke_icon("play" if self.recording_state == RecordingState.PAUSED else "pause", fg, 13))
        self.btn_minuta.setIcon(make_stroke_icon("sparkles", "#ffffff", 13))
        self.btn_more.setIcon(make_stroke_icon("grid", fg, 14))
        self.btn_incognito.setIcon(make_stroke_icon("incognito", fg, 14))
        self.btn_close.setIcon(make_stroke_icon("close", fg, 13))

    def set_mic_muted(self, muted: bool, emit_signal: bool = False):
        self.is_mic_muted = bool(muted)
        self.config["mic_muted"] = self.is_mic_muted
        save_config(self.config)
        self._refresh_mic_mute_button()
        if emit_signal:
            self.mic_mute_toggled.emit(self.is_mic_muted)

    def _on_mic_mute_clicked(self):
        self.set_mic_muted(not self.is_mic_muted, emit_signal=True)

    def _on_incognito_clicked(self):
        self.stop_confirm_popup.hide()
        self.incognito_requested.emit()

    def _update_mini_geometry(self):
        if not self.is_mini_mode:
            return
        has_hours = (self.elapsed_seconds >= 3600)
        mini_w = 108 if has_hours else 90
        self.setMinimumSize(mini_w, self.MINI_HEIGHT)
        self.setMaximumSize(mini_w, self.MINI_HEIGHT)
        self.resize(mini_w, self.MINI_HEIGHT)

    def set_mini_mode(self, mini: bool):
        """Alterna entre la barra completa y la vista miniatura (punto verde + tiempo sin reloj)."""
        target = bool(mini)
        if target == self.is_mini_mode:
            return
        self.is_mini_mode = target
        if target:
            self._expanded_width = max(500, min(760, self.width()))
            self.stop_confirm_popup.hide()
            self.header.hide()
            self.mini_bar.show()
            self.card_layout.setContentsMargins(8, 4, 8, 4)
            self._update_mini_geometry()
        else:
            self.mini_bar.hide()
            self.header.show()
            self.card_layout.setContentsMargins(10, 6, 10, 6)
            self.setMinimumSize(500, self.COMPACT_HEIGHT)
            self.setMaximumSize(760, self.COMPACT_HEIGHT)
            self.resize(self._expanded_width, self.COMPACT_HEIGHT)
        self.ensure_on_screen()

    def _show_mini_context_menu(self, global_pos: QPoint):
        menu = QMenu(self)
        act_expand = menu.addAction("⤢ Ampliar barra")
        act_expand.triggered.connect(lambda: self.set_mini_mode(False))

        act_incog = menu.addAction("🕶️ Modo incógnito (ocultar)")
        act_incog.triggered.connect(self._on_incognito_clicked)

        menu.addSeparator()

        mic_label = "🎙️ Reactivar Micrófono" if self.is_mic_muted else "🔇 Silenciar Micrófono"
        act_mic = menu.addAction(mic_label)
        act_mic.triggered.connect(self._on_mic_mute_clicked)

        if self.recording_state in (RecordingState.RECORDING, RecordingState.PAUSED):
            pause_label = "▶️ Reanudar" if self.recording_state == RecordingState.PAUSED else "⏸️ Pausar"
            act_pause = menu.addAction(pause_label)
            act_pause.triggered.connect(self._on_pause_clicked)

            act_stop = menu.addAction("⏹️ Detener grabación")
            act_stop.triggered.connect(self._confirm_stop_recording)

        menu.exec(global_pos)

    def set_background_jobs_count(self, count: int):
        """Muestra cuántas sesiones anteriores están terminando de transcribirse en segundo plano."""
        self.background_jobs_count = max(0, int(count))
        if self.background_jobs_count > 0:
            self.lbl_bg_jobs.setText(f"⏳ {self.background_jobs_count}")
            self.lbl_bg_jobs.setToolTip(
                f"{self.background_jobs_count} transcripción(es) finalizando en segundo plano.\n"
                "Puedes iniciar una nueva grabación sin esperar."
            )
            self.lbl_bg_jobs.show()
        else:
            self.lbl_bg_jobs.hide()

    def set_has_recorded_audio(self, has_audio: bool):
        """Indica si existe un archivo .wav grabado disponible para refinamiento o minuta."""
        self.has_recorded_audio = bool(has_audio)
        if self.recording_state in (RecordingState.IDLE, RecordingState.STOPPED):
            self.btn_minuta.setEnabled(self.has_recorded_audio)

    def set_recording_state(self, state: str, status_text: Optional[str] = None):
        """Actualiza de manera coherente toda la barra HUD según el estado de grabación."""
        try:
            st = state if isinstance(state, RecordingState) else RecordingState(str(state).lower())
        except ValueError:
            st = RecordingState.IDLE

        self.recording_state = st
        if hasattr(self, "mini_pulse_dot"):
            self.mini_pulse_dot.set_state(st)

        rec_btn_idle_style = """
            QPushButton {
                background-color: #10b981;
                color: #ffffff;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 9px;
                border-radius: 4px;
                border: none;
            }
            QPushButton:hover {
                background-color: #059669;
            }
        """
        rec_btn_stop_style = """
            QPushButton {
                background-color: #dc2626;
                color: #ffffff;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 9px;
                border-radius: 4px;
                border: none;
            }
            QPushButton:hover {
                background-color: #b91c1c;
            }
        """
        rec_btn_disabled_style = """
            QPushButton {
                background-color: #27272a;
                color: #a1a1aa;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 9px;
                border-radius: 4px;
                border: 1px solid #3f3f46;
            }
        """

        rec_btn_stopping_style = """
            QPushButton {
                background-color: #f59e0b;
                color: #111827;
                font-size: 11px;
                font-weight: 700;
                padding: 2px 9px;
                border-radius: 4px;
                border: 1px solid #fbbf24;
            }
        """
        fg = self.theme_data.get("text_main", "#f4f4f5")

        if st == RecordingState.LOADING:
            self.is_paused = True
            self.status_dot.setText("◌ CARGANDO")
            self.status_dot.setStyleSheet("color: #a1a1aa; font-size: 11px; font-weight: 800;")
            self.btn_rec_stop.setText("Cargando")
            self.btn_rec_stop.setIcon(make_stroke_icon("hourglass", "#a1a1aa", 13))
            self.btn_rec_stop.setEnabled(False)
            self.btn_rec_stop.setToolTip("Cargando modelo Whisper en memoria...")
            self.btn_rec_stop.setStyleSheet(rec_btn_disabled_style)
            self.btn_pause.setIcon(make_stroke_icon("pause", fg, 13))
            self.btn_pause.setEnabled(False)
            self.btn_minuta.setEnabled(False)
            self.timer_session.stop()
            self.audio_wave.set_level(0.0)
            self.lbl_speaker_badge.setText(status_text or "Cargando IA...")

        elif st == RecordingState.IDLE:
            self.is_paused = True
            self.status_dot.setText("● LISTO")
            self.status_dot.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: 800;")
            self.btn_rec_stop.setText("Grabar")
            self.btn_rec_stop.setIcon(make_stroke_icon("record_circle", "#ffffff", 13, stroke_width=1.7))
            self.btn_rec_stop.setEnabled(True)
            self.btn_rec_stop.setToolTip("Iniciar grabación de reunión (Ctrl+R)")
            self.btn_rec_stop.setStyleSheet(rec_btn_idle_style)
            self.btn_pause.setIcon(make_stroke_icon("pause", fg, 13))
            self.btn_pause.setEnabled(False)
            self.btn_minuta.setEnabled(self.has_recorded_audio)
            self.timer_session.stop()
            self.audio_wave.set_level(0.0)
            self.lbl_speaker_badge.setText(status_text or "Listo para grabar")

        elif st == RecordingState.RECORDING:
            self.is_paused = False
            self.status_dot.setText("● REC")
            self.status_dot.setStyleSheet("color: #10b981; font-size: 11px; font-weight: 800; letter-spacing: 0.5px;")
            self.btn_rec_stop.setText("Detener")
            self.btn_rec_stop.setIcon(make_stroke_icon("stop_square", "#ffffff", 13, stroke_width=1.7))
            self.btn_rec_stop.setEnabled(True)
            self.btn_rec_stop.setToolTip("Detener grabación y finalizar transcripción en 2º plano (Ctrl+R)")
            self.btn_rec_stop.setStyleSheet(rec_btn_stop_style)
            self.btn_pause.setIcon(make_stroke_icon("pause", fg, 13))
            self.btn_pause.setEnabled(True)
            self.btn_minuta.setEnabled(True)
            if not self.timer_session.isActive():
                self.timer_session.start(1000)
            self.lbl_speaker_badge.setText(status_text or "Grabando")

        elif st == RecordingState.PAUSED:
            self.is_paused = True
            self.status_dot.setText("PAUSA")
            self.status_dot.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 800;")
            self.btn_rec_stop.setText("Detener")
            self.btn_rec_stop.setIcon(make_stroke_icon("stop_square", "#ffffff", 13, stroke_width=1.7))
            self.btn_rec_stop.setEnabled(True)
            self.btn_rec_stop.setToolTip("Detener grabación (Ctrl+R)")
            self.btn_rec_stop.setStyleSheet(rec_btn_stop_style)
            self.btn_pause.setIcon(make_stroke_icon("play", fg, 13))
            self.btn_pause.setEnabled(True)
            self.btn_minuta.setEnabled(True)
            self.timer_session.stop()
            self.audio_wave.set_level(0.0)
            self.lbl_speaker_badge.setText(status_text or "En pausa")

        elif st == RecordingState.STOPPING:
            self.is_paused = True
            self.status_dot.setText("CERRANDO")
            self.status_dot.setStyleSheet("color: #f59e0b; font-size: 11px; font-weight: 800;")
            self.btn_rec_stop.setText("Deteniendo...")
            self.btn_rec_stop.setIcon(make_stroke_icon("hourglass", "#111827", 13, stroke_width=1.7))
            self.btn_rec_stop.setEnabled(False)
            self.btn_rec_stop.setToolTip("Cerrando archivo de audio y guardando...")
            self.btn_rec_stop.setStyleSheet(rec_btn_stopping_style)
            self.btn_pause.setIcon(make_stroke_icon("pause", fg, 13))
            self.btn_pause.setEnabled(False)
            self.btn_minuta.setEnabled(False)
            self.timer_session.stop()
            self.audio_wave.set_level(0.0)
            self.lbl_speaker_badge.setText(status_text or "Guardando...")

        elif st == RecordingState.STOPPED:
            self.is_paused = True
            self.status_dot.setText("● LISTO")
            self.status_dot.setStyleSheet("color: #38bdf8; font-size: 11px; font-weight: 800;")
            self.btn_rec_stop.setText("Grabar")
            self.btn_rec_stop.setIcon(make_stroke_icon("record_circle", "#ffffff", 13, stroke_width=1.7))
            self.btn_rec_stop.setEnabled(True)
            self.btn_rec_stop.setToolTip("Iniciar nueva grabación de reunión (Ctrl+R)")
            self.btn_rec_stop.setStyleSheet(rec_btn_idle_style)
            self.btn_pause.setIcon(make_stroke_icon("pause", fg, 13))
            self.btn_pause.setEnabled(False)
            self.btn_minuta.setEnabled(self.has_recorded_audio)
            self.timer_session.stop()
            self.audio_wave.set_level(0.0)
            self.lbl_speaker_badge.setText(status_text or "✓ Audio guardado")

        elif st == RecordingState.REFINING:
            self.is_paused = True
            self.status_dot.setText("REFINANDO")
            self.status_dot.setStyleSheet("color: #a855f7; font-size: 11px; font-weight: 800;")
            self.btn_rec_stop.setText("Refinando...")
            self.btn_rec_stop.setIcon(make_stroke_icon("hourglass", "#a1a1aa", 13))
            self.btn_rec_stop.setEnabled(False)
            self.btn_rec_stop.setToolTip("Refinando transcripción con modelo de alta precisión...")
            self.btn_rec_stop.setStyleSheet(rec_btn_disabled_style)
            self.btn_pause.setIcon(make_stroke_icon("pause", fg, 13))
            self.btn_pause.setEnabled(False)
            self.btn_minuta.setEnabled(False)
            self.timer_session.stop()
            self.audio_wave.set_level(0.0)
            self.lbl_speaker_badge.setText(status_text or "Refinando...")

    def show_status_message(self, message: str):
        """Muestra una notificación breve en el badge de estado de la cápsula."""
        if not message:
            return
        clean = message.strip()
        short = clean if len(clean) <= 22 else (clean[:19] + "...")
        self.lbl_speaker_badge.setText(short)
        self.lbl_speaker_badge.setToolTip(clean)

    def _on_tick_timer(self):
        if self.recording_state == RecordingState.RECORDING and not self.is_paused:
            self.elapsed_seconds += 1
            m = self.elapsed_seconds // 60
            s = self.elapsed_seconds % 60
            h = m // 60
            m = m % 60
            if h > 0:
                time_str = f"{h:02d}:{m:02d}:{s:02d}"
            else:
                time_str = f"{m:02d}:{s:02d}"
            self.lbl_timer.setText(f"⏱️ {time_str}")
            self.mini_timer_lbl.setText(time_str)
            if self.is_mini_mode:
                self._update_mini_geometry()
            self.timer_ticked.emit(self.elapsed_seconds)

    def reset_timer(self):
        self.elapsed_seconds = 0
        self.lbl_timer.setText("⏱️ 00:00")
        self.mini_timer_lbl.setText("00:00")
        if self.is_mini_mode:
            self._update_mini_geometry()

    def _on_rec_stop_clicked(self):
        if not self.btn_rec_stop.isEnabled():
            return
        if self.recording_state in (RecordingState.IDLE, RecordingState.STOPPED):
            self.stop_confirm_popup.hide()
            self.start_recording_requested.emit()
        elif self.recording_state in (RecordingState.RECORDING, RecordingState.PAUSED):
            if self.stop_confirm_popup.isVisible():
                self.stop_confirm_popup.hide()
            else:
                self.stop_confirm_popup.popup_near(self.btn_rec_stop)

    def _confirm_stop_recording(self):
        if self.recording_state not in (RecordingState.RECORDING, RecordingState.PAUSED):
            return
        self.set_recording_state(RecordingState.STOPPING, "Guardando...")
        QTimer.singleShot(30, self.stop_recording_requested.emit)

    def _on_pause_clicked(self):
        if not self.btn_pause.isEnabled():
            return
        if self.recording_state not in (RecordingState.RECORDING, RecordingState.PAUSED):
            return
        if self.recording_state == RecordingState.RECORDING:
            self.set_recording_state(RecordingState.PAUSED)
        else:
            self.set_recording_state(RecordingState.RECORDING)
        self.toggle_pause_requested.emit()

    def _on_new_session_clicked(self):
        self.reset_timer()
        self.new_session_requested.emit()

    def _on_minuta_clicked(self):
        if not self.btn_minuta.isEnabled():
            return
        self.finalize_meeting_requested.emit()

    def _open_glossary_dialog(self):
        dlg = GlossaryDialog(
            manager=self.glossary_manager,
            theme_key=self.config.get("theme", "dark_carbon"),
        )

        def _on_lib_changed():
            terms_str = self.glossary_manager.get_all_terms_string()
            self.glossary_changed.emit(terms_str)
            _, active = self.glossary_manager.get_counts()
            self.show_status_message(f"📖 Glosario ({active})")

        dlg.library_changed.connect(_on_lib_changed)
        dlg.exec()
        _, active = self.glossary_manager.get_counts()
        self.show_status_message(f"📖 Glosario ({active})")

    def _set_refine_model_size(self, model_key: str):
        self.config["refine_model_size"] = model_key
        save_config(self.config)
        self.refine_model_changed.emit(model_key)
        self.show_status_message(f"🔬 Refinado: {model_key}")

    def _set_audio_compression(self, fmt: str):
        fmt_clean = (fmt or "none").strip().lower()
        self.config["audio_compression"] = fmt_clean
        save_config(self.config)
        self.audio_compression_changed.emit(fmt_clean)
        self.show_status_message(f"🗜️ Audio: {fmt_clean.upper()}")

    def _set_delete_wav_after_compression(self, enabled: bool):
        self.config["delete_wav_after_compression"] = bool(enabled)
        save_config(self.config)

    def _show_more_menu(self):
        menu = QMenu(self)

        # 1. Control rápido de micrófono y vistas
        mic_label = "🎙️ Reactivar Micrófono del PC" if self.is_mic_muted else "🔇 Silenciar Micrófono del PC"
        act_mic = menu.addAction(mic_label)
        act_mic.triggered.connect(self._on_mic_mute_clicked)

        act_mini = menu.addAction("🔹 Encoger a Vista Miniatura")
        act_mini.triggered.connect(lambda: self.set_mini_mode(True))

        act_incog = menu.addAction("🕶️ Modo Incógnito (Ocultar barra)")
        act_incog.triggered.connect(self._on_incognito_clicked)

        menu.addSeparator()

        # 2. Archivos sincronizados
        act_open_md = menu.addAction("📄 Abrir Última Transcripción (.md)")
        act_open_md.triggered.connect(self.open_file_requested.emit)

        act_open_wav = menu.addAction("🎵 Reproducir Último Audio (.wav)")
        act_open_wav.triggered.connect(self.open_audio_requested.emit)

        act_open_folder = menu.addAction("📂 Abrir Carpeta de Reuniones")
        act_open_folder.triggered.connect(self.open_folder_requested.emit)

        menu.addSeparator()

        # 3. Refinamiento Post-Reunión y Glosario
        act_refine = menu.addAction("🎯 Refinar Última Grabación (Alta Precisión + IA)")
        can_refine = self.has_recorded_audio and self.recording_state in (
            RecordingState.STOPPED, RecordingState.IDLE
        )
        act_refine.setEnabled(can_refine)
        act_refine.triggered.connect(self.refine_transcript_requested.emit)

        act_glossary = menu.addAction("📖 Biblioteca de Glosario (Agregar / Importar / Exportar)...")
        act_glossary.triggered.connect(self._open_glossary_dialog)

        act_rename_spk = menu.addAction("👥 Renombrar Participantes...")
        act_rename_spk.triggered.connect(self.rename_speakers_requested.emit)

        comp_menu = menu.addMenu("🗜️ Compresión de Audio")
        curr_comp = str(self.config.get("audio_compression", "none") or "none").lower()
        comp_options = [
            ("none", "Sin compresión (.wav)"),
            ("flac", "FLAC sin pérdida (.flac)"),
            ("opus", "Opus alta compresión (.opus)"),
        ]
        for ck, clabel in comp_options:
            prefix = "✓ " if ck == curr_comp else "   "
            act_c = comp_menu.addAction(f"{prefix}{clabel}")
            act_c.triggered.connect(lambda checked, fmt=ck: self._set_audio_compression(fmt))
        comp_menu.addSeparator()
        act_del_wav = comp_menu.addAction("Eliminar .wav original tras comprimir")
        act_del_wav.setCheckable(True)
        act_del_wav.setChecked(bool(self.config.get("delete_wav_after_compression", False)))
        act_del_wav.toggled.connect(self._set_delete_wav_after_compression)

        refine_menu = menu.addMenu("🔬 Modelo de Refinamiento")
        curr_ref_model = self.config.get("refine_model_size", "small")
        refine_options = [
            ("small", "🎯 Small (Rápido y Preciso - Recomendado)"),
            ("medium", "🧠 Medium (Alta Precisión)"),
            ("large-v3-turbo", "🚀 Large-v3-Turbo (Máxima Precisión)")
        ]
        for mk, mlabel in refine_options:
            prefix = "✓ " if mk == curr_ref_model else "   "
            act_rm = refine_menu.addAction(f"{prefix}{mlabel}")
            act_rm.triggered.connect(lambda checked, m=mk: self._set_refine_model_size(m))

        menu.addSeparator()

        # 4. Modo de Audio
        audio_menu = menu.addMenu("🎙️ Fuente de Audio")
        curr_audio = self.config.get("audio_mode", "mixed")
        audio_options = [
            ("mixed", "🎙️+🔊 Dual (PC + Micrófono) [Recomendado]"),
            ("loopback", "🔊 Solo Audio del PC (WASAPI)"),
            ("microphone", "🎙️ Solo Micrófono Físico")
        ]
        for ak, alabel in audio_options:
            prefix = "✓ " if ak == curr_audio else "   "
            act_a = audio_menu.addAction(f"{prefix}{alabel}")
            act_a.triggered.connect(lambda checked, mode=ak: self._set_audio_mode(mode))

        # 5. Modo de Procesamiento en Paralelo
        lat_menu = menu.addMenu("🎯 Modo de Transcripción")
        curr_lat = self.config.get("latency_mode", "high_accuracy")
        lat_options = [
            ("high_accuracy", "🎯 Alta Precisión en Paralelo (Recomendado)"),
            ("extended", "📖 Bloques Medios (~4-10s)"),
            ("balanced", "⚖️ Equilibrado (~2.5-8s)")
        ]
        for lk, llabel in lat_options:
            prefix = "✓ " if lk == curr_lat else "   "
            act_l = lat_menu.addAction(f"{prefix}{llabel}")
            act_l.triggered.connect(lambda checked, mode=lk: self._set_latency(mode))

        # 6. Idioma
        lang_menu = menu.addMenu("🌐 Idioma de Voz")
        curr_lang = self.config.get("language", "es")
        lang_options = [
            ("es", "🇪🇸 Español (Optimizado)"),
            ("auto", "🌐 Detección Automática (ES/EN)"),
            ("en", "🇺🇸 Inglés")
        ]
        for lgk, lglabel in lang_options:
            prefix = "✓ " if lgk == curr_lang else "   "
            act_lg = lang_menu.addAction(f"{prefix}{lglabel}")
            act_lg.triggered.connect(lambda checked, code=lgk: self._set_language(code))

        # 7. Modelo Whisper IA
        model_menu = menu.addMenu("🧠 Modelo de Voz IA (Whisper)")
        curr_model = self.config.get("model_size", "small")
        model_options = [
            ("small", "🎯 Small (Alta Precisión en Paralelo - Recomendado)"),
            ("base", "⚖️ Base (Más Rápido / Menor Precisión)"),
            ("tiny", "⚡ Tiny (Ultra-Ligero)")
        ]
        for m_key, m_label in model_options:
            prefix = "✓ " if m_key == curr_model else "   "
            act_m = model_menu.addAction(f"{prefix}{m_label}")
            act_m.triggered.connect(lambda checked, mk=m_key: self._set_model_size(mk))

        menu.addSeparator()

        # 8. Temas y Opacidad
        theme_menu = menu.addMenu("🎨 Cambiar Tema Visual")
        curr_theme = self.config.get("theme", "dark_carbon")
        for k, v in THEMES.items():
            prefix = "✓ " if k == curr_theme else "   "
            act = theme_menu.addAction(f"{prefix}{v['name']}")
            act.triggered.connect(lambda checked, key=k: self._set_theme(key))

        opac_menu = menu.addMenu("👁️ Opacidad de Ventana")
        for op in [100, 94, 88, 75]:
            act_op = opac_menu.addAction(f"{op}%")
            act_op.triggered.connect(lambda checked, val=op: self.set_window_opacity_percent(val))

        menu.exec(QCursor.pos())

    def _set_audio_mode(self, mode: str):
        self.audio_mode = mode
        self.config["audio_mode"] = mode
        save_config(self.config)
        self.audio_mode_changed.emit(mode)

    def _set_latency(self, mode: str):
        self.config["latency_mode"] = mode
        save_config(self.config)
        self.latency_mode_changed.emit(mode)

    def _set_language(self, lang_code: str):
        self.config["language"] = lang_code
        save_config(self.config)
        self.language_changed.emit(lang_code)

    def _set_model_size(self, model_key: str):
        self.config["model_size"] = model_key
        save_config(self.config)
        self.model_changed.emit(model_key)

    def _set_theme(self, theme_key: str):
        self.config["theme"] = theme_key
        save_config(self.config)
        self.apply_theme(theme_key)
        self.theme_changed.emit(theme_key)

    def set_window_opacity_percent(self, percent: int):
        clamped = max(50, min(100, percent))
        self.setWindowOpacity(clamped / 100.0)
        self.config["opacity"] = clamped
        save_config(self.config)

    def apply_theme(self, theme_key: str):
        self.theme_data = get_theme_data(theme_key)
        t = self.theme_data
        rgb = t.get("card_bg_rgb", "18, 18, 20")
        card_bg = f"rgba({rgb}, 0.94)"

        self.setStyleSheet(f"""
            QFrame#card {{
                background-color: {card_bg};
                border: 1px solid {t.get('border', '#27272a')};
                border-radius: 10px;
            }}
            QPushButton {{
                background-color: {t.get('btn_bg', '#18181b')};
                color: {t.get('text_main', '#f4f4f5')};
                border: 1px solid {t.get('btn_border', '#3f3f46')};
                border-radius: 5px;
                font-size: 11px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                background-color: {t.get('btn_bg_hover', '#27272a')};
            }}
            QPushButton:disabled {{
                color: #71717a;
                border-color: #27272a;
            }}
            QMenu {{
                background-color: {t.get('card_bg', '#121214')};
                color: {t.get('text_main', '#f4f4f5')};
                border: 1px solid {t.get('border', '#27272a')};
                border-radius: 8px;
                padding: 4px;
            }}
            QMenu::item {{
                padding: 6px 14px;
                border-radius: 4px;
            }}
            QMenu::item:selected {{
                background-color: {t.get('btn_bg_hover', '#27272a')};
            }}
            QMenu::item:disabled {{
                color: #52525b;
            }}
        """)
        self.mini_timer_lbl.setStyleSheet(
            f"color: {t.get('text_main', '#f4f4f5')}; font-size: 11px; font-weight: 700; font-family: monospace;"
        )
        self._refresh_mic_mute_button()
        self._refresh_static_icons()
        self.stop_confirm_popup.apply_theme(t)

    def ensure_on_screen(self):
        """Garantiza que la cápsula quede visible dentro de las pantallas conectadas."""
        if ensure_widget_on_screen(self, prefer_cursor_screen=False, bottom_docked=True):
            self.config["window_pos_x"] = self.pos().x()
            self.config["window_pos_y"] = self.pos().y()
            save_config(self.config)

    def set_audio_level(self, level: float):
        """Alimenta la onda de audio reactiva y el punto verde de vista miniatura."""
        if self.recording_state == RecordingState.RECORDING and not self.is_paused:
            self.audio_wave.set_level(level)
            self.mini_pulse_dot.set_level(level)

    # Gestión de arrastre de la cápsula
    def start_drag(self, global_pos: QPoint):
        self._is_dragging = True
        self._drag_start_offset = global_pos - self.pos()

    def do_drag(self, global_pos: QPoint):
        if self._is_dragging:
            self.move(global_pos - self._drag_start_offset)

    def end_drag(self):
        self._is_dragging = False
        self.config["window_pos_x"] = self.pos().x()
        self.config["window_pos_y"] = self.pos().y()
        if not self.is_mini_mode:
            self._expanded_width = max(500, min(760, self.width()))
            self.config["window_width"] = self._expanded_width
        save_config(self.config)
