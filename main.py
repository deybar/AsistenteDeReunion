"""
Asistente de Reunión Local (100% Offline, Confidencial y Privado).
Orquestador Principal:
- Grabación de audio maestro (.wav) con control de mute del micrófono del PC
- Transcripción en paralelo de alta precisión por sesión (sin visor de texto en vivo)
- Finalización no bloqueante en segundo plano (permite iniciar otra reunión de inmediato)
- Notificaciones nativas de escritorio al completar cada transcripción
- Bandeja del sistema y control de instancia única
"""

import os
import sys
import json
import time
import queue
import logging
from logging.handlers import RotatingFileHandler
import threading
from typing import Dict, Any, Optional, List

_DLL_DIR_HANDLES = []


def _register_frozen_dll_dirs():
    """Registra _internal y carpetas *.libs en Windows frozen para cargar DLLs nativas sin error."""
    if not getattr(sys, "frozen", False) or not hasattr(os, "add_dll_directory"):
        return
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(sys.executable)))
    candidates = [base]
    try:
        for entry in os.listdir(base):
            full = os.path.join(base, entry)
            if os.path.isdir(full) and entry.endswith(".libs"):
                candidates.append(full)
    except OSError:
        pass
    for d in candidates:
        if os.path.isdir(d):
            try:
                _DLL_DIR_HANDLES.append(os.add_dll_directory(d))
            except OSError:
                pass


_register_frozen_dll_dirs()

if "--version" in sys.argv:
    print("AsistenteDeReunion v2.0.1")
    sys.exit(0)

if "--check-imports" in sys.argv:
    try:
        from PyQt6 import QtWidgets  # noqa: F401
        import faster_whisper  # noqa: F401
        import ctranslate2  # noqa: F401
        import onnxruntime  # noqa: F401
        import sherpa_onnx  # noqa: F401
        import av  # noqa: F401
        import pyaudiowpatch  # noqa: F401
        import speaker_diarizer  # noqa: F401
        import audio_recorder  # noqa: F401
        print("IMPORTS_OK", flush=True)
        sys.exit(0)
    except Exception as exc:
        print(f"IMPORT_CHECK_FAILED: {exc}", flush=True)
        sys.exit(1)

if "--prepare-models" in sys.argv:
    try:
        from faster_whisper import WhisperModel
        from theme_config import load_config as _load_cfg
        from speaker_diarizer import OfflineNeuralDiarizer

        _cfg = _load_cfg()
        _model_size = _cfg.get("model_size", "small")
        print(f"Preparando Whisper ({_model_size})...", flush=True)
        WhisperModel(_model_size, device="cpu", compute_type="int8")
        print("Preparando diarizador neuronal CAM++ ONNX...", flush=True)
        OfflineNeuralDiarizer(auto_download=True)._ensure_model_file()
        print("Modelos listos.", flush=True)
        sys.exit(0)
    except Exception as exc:
        print(f"Error preparando modelos: {exc}", flush=True)
        sys.exit(1)

IS_FROZEN = bool(getattr(sys, "frozen", False))
APP_DIR = os.path.dirname(os.path.abspath(sys.executable if IS_FROZEN else __file__))
if IS_FROZEN:
    _local_app = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    USER_DATA_DIR = os.path.join(_local_app, "SuiteIALocal", "AsistenteDeReunion")
    os.makedirs(USER_DATA_DIR, exist_ok=True)
else:
    USER_DATA_DIR = APP_DIR

os.chdir(USER_DATA_DIR if IS_FROZEN else APP_DIR)
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)


class FlushingRotatingFileHandler(RotatingFileHandler):
    def emit(self, record):
        super().emit(record)
        self.flush()


LOG_FILE = os.path.join(USER_DATA_DIR, "asistente_reunion.log")
log_handlers = [
    FlushingRotatingFileHandler(
        LOG_FILE,
        maxBytes=2 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
]
if sys.stdout is not None:
    log_handlers.append(logging.StreamHandler(sys.stdout))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    handlers=log_handlers
)
logger = logging.getLogger("AsistenteReunion.Main")

from PyQt6.QtCore import Qt, QObject, pyqtSignal
from PyQt6.QtWidgets import QApplication, QSystemTrayIcon, QMenu
from PyQt6.QtGui import QIcon, QPixmap, QPainter, QColor, QFont
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

from theme_config import load_config, save_config, get_theme_data
from audio_mixer_capture import AudioMixerCaptureManager
from audio_recorder import AudioMeetingRecorder, compress_audio_file
from meeting_transcriber import LiveMeetingTranscriber
from transcript_manager import TranscriptManager
from meeting_agent import MeetingInsightsAgent
from summary_dialog import MeetingSummaryDialog
from speaker_rename_dialog import SpeakerRenameDialog
from meeting_window import MeetingWindow, RecordingState
from glossary_manager import GlossaryManager

SOCKET_NAME = "AsistenteReunion_SingleInstance_2026"


def ensure_single_instance(app, on_activate_cb, on_quit_cb=None) -> bool:
    """Evita ejecuciones duplicadas del asistente en segundo plano."""
    test_socket = QLocalSocket()
    test_socket.connectToServer(SOCKET_NAME)
    if test_socket.waitForConnected(800):
        logger.info("Ya existe una instancia del Asistente de Reunión activa. Activando ventana...")
        test_socket.write(b"ACTIVATE")
        test_socket.waitForBytesWritten(400)
        test_socket.disconnectFromServer()
        return False

    QLocalServer.removeServer(SOCKET_NAME)
    server = QLocalServer()
    if server.listen(SOCKET_NAME):
        def handle_connection():
            client = server.nextPendingConnection()
            if client:
                if client.bytesAvailable() > 0 or client.waitForReadyRead(300):
                    data = client.readAll().data().decode("utf-8", errors="ignore")
                    if "QUIT" in data:
                        logger.info("Recibida orden de cierre remoto (QUIT).")
                        if on_quit_cb:
                            on_quit_cb()
                        else:
                            app.quit()
                    elif "ACTIVATE" in data:
                        on_activate_cb()
                client.disconnectFromServer()
        server.newConnection.connect(handle_connection)
        app._instance_server = server
        return True
    return True


def create_tray_icon_pixmap(theme_key: str = "dark_carbon") -> QPixmap:
    """Dibuja un icono vectorial para la bandeja del sistema."""
    t = get_theme_data(theme_key)
    pixmap = QPixmap(32, 32)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)

    painter.setBrush(QColor(t.get("card_bg", "#121214")))
    painter.setPen(QColor(t.get("border", "#27272a")))
    painter.drawRoundedRect(2, 2, 28, 28, 8, 8)

    painter.setPen(QColor(t.get("text_accent", "#38bdf8")))
    painter.setFont(QFont("Segoe UI Emoji", 13, QFont.Weight.Bold))
    painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "🎙️")
    painter.end()
    return pixmap


class SignalBridge(QObject):
    audio_level_received = pyqtSignal(float)
    status_received = pyqtSignal(str)
    model_loaded = pyqtSignal(bool, str)
    recording_stopped = pyqtSignal(dict)              # audio_meta (rápido, sin esperar transcripción)
    bg_transcription_done = pyqtSignal(dict, bool)    # result_info, then_generate_summary
    summary_ready = pyqtSignal(str, dict)             # filepath, report
    refine_progress = pyqtSignal(str)
    refine_finished = pyqtSignal(list)                # refined_entries
    audio_compressed = pyqtSignal(dict)               # info de compresión .flac/.opus
    error_occurred = pyqtSignal(str)


class MeetingAppController:
    def __init__(self, qapp: QApplication):
        self.qapp = qapp
        self.config = load_config()

        self.state: RecordingState = RecordingState.LOADING
        self.last_wav_path: Optional[str] = None
        self.last_audio_meta: Optional[Dict[str, Any]] = None
        self._last_notified_md_path: Optional[str] = None
        self._summary_in_progress: bool = False
        self._pending_bg_jobs: int = 0
        self._bg_threads: List[threading.Thread] = []
        self.is_incognito: bool = False
        self._recording_started_epoch: Optional[float] = None
        self._runtime_status_path = self._get_runtime_status_path()

        self.bridge = SignalBridge()

        # 1. Grabador de Audio Maestro en Streaming (.wav)
        self.recorder = AudioMeetingRecorder(sample_rate=16000, channels=1)

        # 2. Gestor de Datos de la sesión actual / última completada
        raw_save_dir = self.config.get("save_dir", "reuniones")
        if IS_FROZEN and raw_save_dir == "reuniones":
            raw_save_dir = os.path.join(USER_DATA_DIR, "reuniones")
        self.save_dir = raw_save_dir
        self.transcript_manager = TranscriptManager(
            save_dir=self.save_dir,
            auto_create_session=False
        )
        self.active_transcript_manager: Optional[TranscriptManager] = None
        self.active_session_transcriber: Optional[LiveMeetingTranscriber] = None

        self.meeting_agent = MeetingInsightsAgent(
            ollama_url=self.config.get("ollama_url", "http://localhost:11434"),
            ollama_model=self.config.get("ollama_model", "qwen2.5:3b"),
            ollama_enabled=self.config.get("ollama_enabled", True),
            allow_remote_ollama=bool(self.config.get("allow_remote_ollama", False)),
        )

        # 3. Captura de audio multifuente conectado al grabador en streaming
        self.audio_queue: queue.Queue = queue.Queue(maxsize=1200)
        self.audio_manager = AudioMixerCaptureManager(
            audio_queue=self.audio_queue,
            sample_rate=16000,
            on_level_changed=self.bridge.audio_level_received.emit,
            on_status=self.bridge.status_received.emit,
            recorder=self.recorder
        )
        self.audio_manager.set_mic_muted(bool(self.config.get("mic_muted", False)))

        # 3b. Biblioteca externa de Glosario (fuera del repositorio)
        self.glossary_manager = GlossaryManager(
            self.config.get("glossary_library_path") or None
        )
        self.glossary_manager.migrate_legacy_string(self.config.get("custom_glossary", ""))

        # 4. Motor base Whisper (mantiene el modelo IA y Silero VAD compartidos bajo lock)
        self.transcriber = LiveMeetingTranscriber(
            audio_queue=self.audio_queue,
            model_size=self.config.get("model_size", "small"),
            language=self.config.get("language", "es"),
            sample_rate=16000,
            latency_mode=self.config.get("latency_mode", "high_accuracy"),
            user_label=self.config.get("user_label", "Tú"),
            on_transcript_ready=None,
            on_status=self.bridge.status_received.emit,
            logger=self.transcript_manager,
            offline_diarization_enabled=bool(self.config.get("offline_diarization_enabled", True)),
            diarization_threshold=float(self.config.get("diarization_threshold", 0.58)),
            glossary_manager=self.glossary_manager,
        )

        # 5. Ventana Flotante Compacta (Cápsula HUD sin texto en vivo)
        self.window = MeetingWindow(self.config, glossary_manager=self.glossary_manager)

        # 6. Conexión de señales
        self._connect_signals()

        # 7. Bandeja del sistema y notificaciones nativas
        self._init_tray_icon()
        self._publish_runtime_status()

    def _connect_signals(self):
        # Señales desde hilos de fondo hacia la UI (Qt Main Thread)
        self.bridge.audio_level_received.connect(self.window.set_audio_level)
        self.bridge.status_received.connect(self.window.show_status_message)
        self.bridge.model_loaded.connect(self._on_model_loaded)
        self.bridge.recording_stopped.connect(self._on_recording_stopped)
        self.bridge.bg_transcription_done.connect(self._on_bg_transcription_done)
        self.bridge.summary_ready.connect(self._on_summary_ready)
        self.bridge.refine_progress.connect(self._on_refine_progress)
        self.bridge.refine_finished.connect(self._on_refine_finished)
        self.bridge.audio_compressed.connect(self._on_audio_compressed)
        self.bridge.error_occurred.connect(self._on_error_occurred)

        # Señales desde la ventana hacia el controlador
        self.window.start_recording_requested.connect(self.start_recording_session)
        self.window.stop_recording_requested.connect(lambda: self.stop_recording_session(False))
        self.window.toggle_pause_requested.connect(self._on_toggle_pause)
        self.window.mic_mute_toggled.connect(self._on_mic_mute_toggled)
        self.window.incognito_requested.connect(self.enter_incognito_mode)
        self.window.timer_ticked.connect(lambda _secs: self._publish_runtime_status())
        self.window.audio_mode_changed.connect(self._on_audio_mode_changed)
        self.window.new_session_requested.connect(self._on_new_session)
        self.window.finalize_meeting_requested.connect(self._on_generate_summary)
        self.window.refine_transcript_requested.connect(self._on_refine_transcript)
        self.window.glossary_changed.connect(self._on_glossary_changed)
        self.window.refine_model_changed.connect(self._on_refine_model_changed)
        self.window.rename_speakers_requested.connect(self._on_rename_speakers)
        self.window.open_file_requested.connect(self._open_latest_file)
        self.window.open_audio_requested.connect(self._open_latest_audio)
        self.window.open_folder_requested.connect(self.transcript_manager.open_folder)
        self.window.theme_changed.connect(self._on_theme_changed)
        self.window.latency_mode_changed.connect(self._on_latency_mode_changed)
        self.window.model_changed.connect(self._on_model_changed)
        self.window.language_changed.connect(self._on_language_changed)

    def _on_mic_mute_toggled(self, muted: bool):
        self.audio_manager.set_mic_muted(muted)
        logger.info("Micrófono del PC %s.", "SILENCIADO" if muted else "ACTIVO")
        self.window.show_status_message("🔇 Mic silenciado" if muted else "🎙️ Mic activo")
        self._publish_runtime_status()

    @staticmethod
    def _get_runtime_status_path() -> str:
        base_dir = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        status_dir = os.path.join(base_dir, "SuiteIALocal")
        try:
            os.makedirs(status_dir, exist_ok=True)
        except Exception:
            pass
        return os.path.join(status_dir, "status_asistente_reunion.json")

    def _publish_runtime_status(self, state_override: Optional[str] = None):
        """Publica el estado en vivo de grabación para el Widget Lanzador (escritura atómica)."""
        if not self._runtime_status_path:
            return
        state_val = state_override or (
            self.state.value if isinstance(self.state, RecordingState) else str(self.state)
        )
        payload = {
            "app_id": "asistente_reunion",
            "state": state_val,
            "elapsed_seconds": int(getattr(self.window, "elapsed_seconds", 0)),
            "recording_started_epoch": self._recording_started_epoch,
            "is_paused": bool(self.state == RecordingState.PAUSED),
            "is_incognito": bool(self.is_incognito),
            "is_mic_muted": bool(getattr(self.window, "is_mic_muted", False)),
            "bg_jobs": int(self._pending_bg_jobs),
            "pid": os.getpid(),
            "updated_at": time.time(),
        }
        tmp_path = f"{self._runtime_status_path}.tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp_path, self._runtime_status_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass

    def _on_latency_mode_changed(self, mode_key: str):
        self.transcriber.set_latency_mode(mode_key)
        if self.active_session_transcriber is not None:
            self.active_session_transcriber.set_latency_mode(mode_key)

    def _on_language_changed(self, lang_code: str):
        self.transcriber.set_language(lang_code)
        if self.active_session_transcriber is not None:
            self.active_session_transcriber.set_language(lang_code)

    def _on_model_changed(self, new_model: str):
        logger.info(f"Cambiando modelo Whisper a: {new_model}")
        self.transcriber.change_model_size(
            new_model,
            on_done=lambda ok, msg: self.bridge.model_loaded.emit(ok, msg)
        )

    def _on_glossary_changed(self, glossary_text: str):
        logger.info("Actualizando biblioteca de glosario técnico.")
        self.glossary_manager.load()
        self.transcriber.set_glossary_manager(self.glossary_manager)
        self.transcriber.set_custom_glossary(glossary_text)
        if self.active_session_transcriber is not None:
            self.active_session_transcriber.set_glossary_manager(self.glossary_manager)
            self.active_session_transcriber.set_custom_glossary(glossary_text)

    def _on_refine_model_changed(self, refine_model: str):
        logger.info(f"Modelo de refinamiento configurado en: {refine_model}")
        self.config["refine_model_size"] = refine_model
        save_config(self.config)

    def _open_latest_file(self):
        if self._last_notified_md_path and os.path.exists(self._last_notified_md_path):
            try:
                os.startfile(self._last_notified_md_path)
                return
            except Exception as e:
                logger.warning("No se pudo abrir archivo notificado: %s", e)
        self.transcript_manager.open_current_file()

    def _open_latest_audio(self):
        if self.last_wav_path and os.path.exists(self.last_wav_path):
            try:
                os.startfile(self.last_wav_path)
                return
            except Exception as e:
                logger.warning("No se pudo abrir último WAV: %s", e)
        self.transcript_manager.open_current_audio()

    def _init_tray_icon(self):
        self.tray_icon = QSystemTrayIcon(self.window)
        self.tray_icon.setIcon(QIcon(create_tray_icon_pixmap(self.config.get("theme", "dark_carbon"))))
        self.tray_icon.setToolTip("Asistente de Reunión Local (100% Offline)")

        menu = QMenu()
        act_show = menu.addAction("Mostrar Barra / Salir de Incógnito")
        act_show.triggered.connect(self._activate_window)

        act_incog = menu.addAction("🕶️ Modo Incógnito (Ocultar)")
        act_incog.triggered.connect(self.enter_incognito_mode)

        act_minuta = menu.addAction("✨ Generar Minuta y Compromisos")
        act_minuta.triggered.connect(self._on_generate_summary)

        act_rename = menu.addAction("👥 Renombrar Participantes...")
        act_rename.triggered.connect(self._on_rename_speakers)

        menu.addSeparator()

        act_file = menu.addAction("📄 Abrir Última Transcripción (.md)")
        act_file.triggered.connect(self._open_latest_file)

        act_folder = menu.addAction("📂 Abrir Carpeta de Reuniones")
        act_folder.triggered.connect(self.transcript_manager.open_folder)

        menu.addSeparator()

        act_quit = menu.addAction("Salir del Asistente")
        act_quit.triggered.connect(self.quit_application)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.messageClicked.connect(self._open_latest_file)
        self.tray_icon.show()

    def _notify_user(self, title: str, message: str):
        """Envía una notificación nativa de Windows en la bandeja del sistema (suprimida en modo incógnito)."""
        if self.is_incognito:
            return
        try:
            if self.tray_icon and QSystemTrayIcon.supportsMessages():
                self.tray_icon.showMessage(
                    title,
                    message,
                    QSystemTrayIcon.MessageIcon.Information,
                    7000
                )
        except Exception as e:
            logger.warning("No se pudo mostrar notificación del sistema: %s", e)

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if self.window.isVisible() and not self.is_incognito:
                self.window.hide()
            else:
                self._activate_window()

    def enter_incognito_mode(self):
        """Oculta completamente la barra flotante y suprime notificaciones para grabar en discreción total."""
        self.is_incognito = True
        if hasattr(self.window, "stop_confirm_popup"):
            self.window.stop_confirm_popup.hide()
        self.window.hide()
        if hasattr(self, "tray_icon") and self.tray_icon:
            self.tray_icon.setToolTip("Asistente de Reunión Local")
        self._publish_runtime_status()
        logger.info("Modo incógnito activado: barra oculta (restaurar desde bandeja o Widget).")

    def _activate_window(self):
        if self.is_incognito:
            self.is_incognito = False
            if hasattr(self, "tray_icon") and self.tray_icon:
                self.tray_icon.setToolTip("Asistente de Reunión Local (100% Offline)")
            self._publish_runtime_status()
        self.window.showNormal()
        self.window.desktop_controller.bring_to_current_desktop_and_screen(activate=True)

    def _on_model_loaded(self, success: bool, msg: str):
        if success:
            glossary = self.config.get("custom_glossary", "")
            self.transcriber.set_custom_glossary(glossary)

            if self.state == RecordingState.LOADING:
                if self.config.get("auto_record_on_start", False):
                    logger.info("Modelo IA cargado. auto_record_on_start=True -> Iniciando grabación...")
                    self.start_recording_session()
                else:
                    logger.info("Modelo IA cargado (%s). Listo en espera (IDLE).", self.transcriber.model_size)
                    self.state = RecordingState.IDLE
                    self.window.set_recording_state(RecordingState.IDLE, "Listo para grabar")
                    self.window.show_status_message(f"✓ IA lista ({self.transcriber.model_size})")
                    self._publish_runtime_status()
            else:
                self.window.show_status_message(f"✓ Modelo {self.transcriber.model_size} listo")
        else:
            logger.error(f"Error cargando modelo Whisper: {msg}")
            self.state = RecordingState.IDLE
            self.window.set_recording_state(RecordingState.IDLE, "⚠️ Error IA")
            self.window.show_status_message(f"❌ Error IA: {msg}")
            self._publish_runtime_status()

    def start_recording_session(self):
        """
        Inicia una nueva sesión aislada de grabación + transcripción paralela de alta precisión.
        Puede iniciarse inmediatamente aunque una sesión anterior siga finalizando en 2º plano.
        """
        if self.state in (
            RecordingState.RECORDING,
            RecordingState.PAUSED,
            RecordingState.STOPPING,
            RecordingState.REFINING,
            RecordingState.LOADING
        ):
            return

        logger.info("Iniciando nueva sesión de grabación con transcripción paralela en segundo plano...")

        # Crear gestor y cola aislados para esta reunión
        session_tm = TranscriptManager(save_dir=self.save_dir, auto_create_session=True)
        session_queue: queue.Queue = queue.Queue(maxsize=1200)
        session_tx = self.transcriber.create_session_transcriber(
            audio_queue=session_queue,
            transcript_manager=session_tm,
            on_transcript_ready=None,
            on_status=None
        )

        self.active_transcript_manager = session_tm
        self.active_session_transcriber = session_tx
        self.transcript_manager = session_tm
        self.audio_queue = session_queue

        self.window.reset_timer()
        self.last_audio_meta = None

        audio_mode = self.config.get("audio_mode", "mixed")
        channels = 2 if audio_mode == "mixed" else 1
        wav_path = session_tm.get_current_wav_path()
        self.last_wav_path = wav_path

        self.recorder.start_recording(wav_path, sample_rate=16000, channels=channels)
        self.audio_manager.set_audio_queue(session_queue)
        self.audio_manager.set_paused(False)
        self.audio_manager.set_mic_muted(self.window.is_mic_muted)
        self.audio_manager.start(
            mode=audio_mode,
            loopback_device_index=self.config.get("loopback_device_index"),
            mic_device_index=self.config.get("mic_device_index")
        )
        session_tx.start()

        self.state = RecordingState.RECORDING
        self._recording_started_epoch = time.time()
        badge = "🔇 Grabando (Mic off)" if self.window.is_mic_muted else "🎙️ Grabando"
        self.window.set_recording_state(RecordingState.RECORDING, badge)
        self._publish_runtime_status()
        logger.info("Sesión %s iniciada (%s, %dch).", session_tm.session_id, audio_mode, channels)

    def stop_recording_session(self, then_generate_summary: bool = False):
        """
        Detiene el audio en <0.2s y delega la transcripción restante a un trabajo en 2º plano
        sin bloquear la interfaz ni impedir iniciar una nueva reunión.
        """
        if self.state not in (RecordingState.RECORDING, RecordingState.PAUSED):
            if then_generate_summary:
                self._generate_summary_async(self.transcript_manager, self.last_audio_meta)
            return

        logger.info("Deteniendo captura de audio y delegando transcripción restante a segundo plano...")
        self.state = RecordingState.STOPPING
        self._recording_started_epoch = None
        self.window.set_recording_state(RecordingState.STOPPING, "⏳ Cerrando WAV...")
        self._publish_runtime_status()

        session_tx = self.active_session_transcriber
        session_tm = self.active_transcript_manager
        self.active_session_transcriber = None
        self.active_transcript_manager = None

        def _fast_stop_worker():
            try:
                self.audio_manager.stop()
                audio_meta = self.recorder.stop_recording() or {}
            except Exception as e:
                logger.exception("Error cerrando grabación de audio")
                self.bridge.error_occurred.emit(f"Error al detener audio: {e}")
                audio_meta = {}

            # Liberar la UI inmediatamente
            self.bridge.recording_stopped.emit(audio_meta)

            # Continuar procesando en segundo plano el audio pendiente de esta sesión
            if session_tx is not None:
                def _on_done(result: Dict[str, Any]):
                    self.bridge.bg_transcription_done.emit(result, then_generate_summary)

                bg_t = session_tx.finish_in_background(audio_meta=audio_meta, on_complete=_on_done)
                self._bg_threads.append(bg_t)
                self._bg_threads = [t for t in self._bg_threads if t.is_alive()]
            elif then_generate_summary and session_tm is not None:
                self.bridge.bg_transcription_done.emit(
                    {"transcript_manager": session_tm, "audio_meta": audio_meta},
                    True
                )

        threading.Thread(target=_fast_stop_worker, daemon=True).start()

    def _on_recording_stopped(self, audio_meta: Dict[str, Any]):
        """Se ejecuta en <0.2s tras detener el WAV: deja la app lista para otra reunión al instante."""
        self.last_audio_meta = audio_meta
        wav_path = audio_meta.get("filepath") or self.last_wav_path
        if wav_path and os.path.exists(wav_path) and os.path.getsize(wav_path) > 44:
            self.last_wav_path = wav_path
            self.window.set_has_recorded_audio(True)

        self._pending_bg_jobs += 1
        self.window.set_background_jobs_count(self._pending_bg_jobs)

        self.state = RecordingState.STOPPED
        dur = audio_meta.get("duration_formatted", "")
        badge = f"⏳ Procesando ({dur})" if dur else "⏳ Transcribiendo..."
        self.window.set_recording_state(RecordingState.STOPPED, badge)
        self._publish_runtime_status()
        logger.info("Audio cerrado (%s). Interfaz liberada; transcripción finalizando en segundo plano.", dur)

    def _on_bg_transcription_done(self, result: Dict[str, Any], then_generate_summary: bool):
        """Se dispara cuando una sesión terminó de transcribir todo el audio restante en 2º plano."""
        self._pending_bg_jobs = max(0, self._pending_bg_jobs - 1)
        self.window.set_background_jobs_count(self._pending_bg_jobs)
        self._publish_runtime_status()

        if result.get("error"):
            logger.error("Error en transcripción en segundo plano: %s", result["error"])
            self._notify_user("⚠️ Error en transcripción", str(result["error"]))
            return

        tm = result.get("transcript_manager")
        if tm is not None and self.state not in (RecordingState.RECORDING, RecordingState.PAUSED):
            self.transcript_manager = tm

        session_id = result.get("session_id") or (tm.session_id if tm else "reunión")
        md_path = result.get("md_path") or (tm.get_current_filepath() if tm else None)
        total_segments = int(result.get("total_segments", 0))
        dur = result.get("duration_formatted", "")

        if md_path:
            self._last_notified_md_path = md_path
        if result.get("wav_path"):
            self.last_wav_path = result["wav_path"]
            self.window.set_has_recorded_audio(True)

        logger.info(
            "Transcripción en segundo plano completada: %s (%s, %d segmentos).",
            session_id,
            dur,
            total_segments
        )

        # Actualizar badge solo si no estamos grabando otra reunión en este momento
        if self.state not in (RecordingState.RECORDING, RecordingState.PAUSED):
            self.window.show_status_message(f"✅ Lista ({total_segments} seg)")

        # Notificación nativa de escritorio
        dur_txt = f" ({dur})" if dur else ""
        self._notify_user(
            "✅ Transcripción terminada",
            f"{session_id}{dur_txt} — {total_segments} segmentos guardados. Haz clic para abrir."
        )

        if then_generate_summary and tm is not None:
            self._generate_summary_async(tm, result.get("audio_meta"))

        comp_fmt = str(self.config.get("audio_compression", "none") or "none").strip().lower()
        target_wav = result.get("wav_path") or (tm.get_current_wav_path() if tm else None)
        if comp_fmt in ("flac", "opus") and target_wav and os.path.exists(target_wav) and target_wav.lower().endswith(".wav"):
            delete_orig = bool(self.config.get("delete_wav_after_compression", False))
            audio_meta = result.get("audio_meta")

            def _compress_worker():
                comp_res = compress_audio_file(target_wav, target_format=comp_fmt, delete_original=delete_orig)
                if comp_res and comp_res.get("filepath"):
                    if tm is not None:
                        tm.update_audio_file(comp_res["filepath"], audio_metadata=audio_meta)
                    self.bridge.audio_compressed.emit(comp_res)

            threading.Thread(target=_compress_worker, daemon=True).start()

    def _on_audio_compressed(self, comp_res: Dict[str, Any]):
        new_path = comp_res.get("filepath")
        fmt = str(comp_res.get("format", "")).upper()
        if new_path and comp_res.get("deleted_original"):
            self.last_wav_path = new_path
        size_mb = comp_res.get("compressed_size_mb", 0.0)
        logger.info("Audio comprimido a %s: %s (%.2f MB)", fmt, new_path, size_mb)
        self.window.show_status_message(f"🗜️ Audio {fmt} ({size_mb:.1f} MB)")

    def _find_latest_session_json(self) -> Optional[str]:
        base = os.path.abspath(self.save_dir or "reuniones")
        if not os.path.isdir(base):
            return None
        jsons = [
            os.path.join(base, f)
            for f in os.listdir(base)
            if f.lower().endswith(".json")
        ]
        if not jsons:
            return None
        return max(jsons, key=os.path.getmtime)

    def _on_rename_speakers(self):
        tm = self.active_transcript_manager or self.transcript_manager
        latest_json = None
        speakers: List[str] = []
        session_label = ""

        if tm is not None and tm.get_entries():
            speakers = sorted(list(dict.fromkeys([
                (e.get("speaker") or "").strip()
                for e in tm.get_entries()
                if (e.get("speaker") or "").strip()
            ])))
            session_label = tm.session_id or "Sesión actual"
        else:
            latest_json = self._find_latest_session_json()
            if latest_json:
                speakers = TranscriptManager.load_session_speakers(latest_json)
                session_label = os.path.basename(latest_json)

        if not speakers:
            self.window.show_status_message("⚠️ Sin participantes")
            return

        dlg = SpeakerRenameDialog(
            speakers=speakers,
            session_label=session_label,
            theme_key=self.config.get("theme", "dark_carbon"),
            parent=self.window,
        )
        if dlg.exec() != SpeakerRenameDialog.DialogCode.Accepted:
            return
        mapping = dlg.get_mapping()
        if not mapping:
            return

        if latest_json and (tm is None or not tm.get_entries()):
            updated = TranscriptManager.rename_speakers_in_session_file(latest_json, mapping)
        else:
            updated = tm.rename_speakers(mapping, audio_metadata=self.last_audio_meta)
        logger.info("Participantes renombrados (%d segmentos): %s", updated, mapping)
        self.window.show_status_message(f"👥 Renombrados ({len(mapping)})")

    def _on_toggle_pause(self):
        if self.state not in (RecordingState.RECORDING, RecordingState.PAUSED):
            return
        paused = self.window.is_paused
        self.state = RecordingState.PAUSED if paused else RecordingState.RECORDING
        self.audio_manager.set_paused(paused)
        self._publish_runtime_status()

    def _on_audio_mode_changed(self, new_mode: str):
        logger.info(f"Preferencia de modo de audio actualizada a: {new_mode}")
        self.config["audio_mode"] = new_mode
        save_config(self.config)

        if self.state in (RecordingState.RECORDING, RecordingState.PAUSED):
            self.audio_manager.stop()
            self.audio_manager.start(
                mode=new_mode,
                loopback_device_index=self.config.get("loopback_device_index"),
                mic_device_index=self.config.get("mic_device_index")
            )
        else:
            self.window.show_status_message(f"✓ Audio: {new_mode}")

    def _on_new_session(self):
        """Inicia una sesión limpia: si está grabando, detiene primero."""
        if self.state in (RecordingState.RECORDING, RecordingState.PAUSED):
            self.stop_recording_session(then_generate_summary=False)
        else:
            self.window.reset_timer()
            self.state = RecordingState.IDLE
            self._recording_started_epoch = None
            self.window.set_recording_state(RecordingState.IDLE, "Listo para grabar")
            self._publish_runtime_status()
            logger.info("Nueva sesión lista.")

    def _on_generate_summary(self):
        """Genera la minuta ejecutiva; si está grabando, detiene y espera a que termine la transcripción."""
        if self._summary_in_progress or self.state in (RecordingState.LOADING, RecordingState.STOPPING, RecordingState.REFINING):
            return

        if self.state in (RecordingState.RECORDING, RecordingState.PAUSED):
            self.stop_recording_session(then_generate_summary=True)
            return

        if not self.transcript_manager.has_active_session() and not self.transcript_manager.get_entries():
            self.window.show_status_message("⚠️ Sin transcripción")
            return

        self._generate_summary_async(self.transcript_manager, self.last_audio_meta)

    def _generate_summary_async(self, tm: TranscriptManager, audio_meta: Optional[Dict[str, Any]] = None):
        if self._summary_in_progress:
            return
        self._summary_in_progress = True
        self.window.show_status_message("✨ Generando minuta...")

        def _summary_worker():
            try:
                filepath, report = tm.finalize_meeting(
                    self.meeting_agent,
                    audio_metadata=audio_meta
                )
                self.bridge.summary_ready.emit(filepath or "", report or {})
            except Exception as e:
                logger.exception("Error al generar minuta")
                self.bridge.error_occurred.emit(f"Error al generar minuta: {e}")
            finally:
                self._summary_in_progress = False

        threading.Thread(target=_summary_worker, daemon=True).start()

    def _on_summary_ready(self, filepath: str, report: Dict[str, Any]):
        self.window.show_status_message("✓ Minuta lista")
        if filepath:
            self._last_notified_md_path = filepath
        dialog = MeetingSummaryDialog(
            report=report,
            filepath=filepath,
            theme_key=self.config.get("theme", "dark_carbon"),
            parent=self.window,
            on_rename_speakers=self._on_rename_speakers,
        )
        dialog.exec()

    def _on_refine_transcript(self):
        """Retranscribe el archivo .wav grabado con mayor precisión y aplica pulido IA opcional."""
        if self.state not in (RecordingState.STOPPED, RecordingState.IDLE):
            self.window.show_status_message("⚠️ Detén antes")
            return

        wav_path = self.last_wav_path or self.transcript_manager.get_current_wav_path()
        if not wav_path or not os.path.exists(wav_path) or os.path.getsize(wav_path) <= 44:
            self.window.show_status_message("⚠️ Sin archivo WAV")
            return

        refine_model = self.config.get("refine_model_size", "small")
        use_llm = self.config.get("post_process_llm", True)
        glossary = self.glossary_manager.get_all_terms_string() or self.config.get("custom_glossary", "")
        target_tm = self.transcript_manager

        self.state = RecordingState.REFINING
        self.window.set_recording_state(RecordingState.REFINING, f"🎯 Refinando ({refine_model})")
        self._publish_runtime_status()

        def _progress_cb(*args):
            msg = args[-1] if args else ""
            self.bridge.refine_progress.emit(str(msg))

        def _refine_worker():
            try:
                refined = self.transcriber.retranscribe_wav_file(
                    wav_path,
                    model_size=refine_model,
                    progress_callback=_progress_cb
                )
                if use_llm and refined and hasattr(self.meeting_agent, "polish_transcript"):
                    _progress_cb("✨ Puliendo redacción con IA...")
                    refined = self.meeting_agent.polish_transcript(
                        refined,
                        custom_glossary=glossary,
                        progress_callback=_progress_cb
                    )
                target_tm.replace_entries(refined or [])
                self.bridge.refine_finished.emit(target_tm.get_entries())
            except Exception as e:
                logger.exception("Error durante el refinamiento post-reunión")
                self.bridge.error_occurred.emit(f"Error al refinar: {e}")

        threading.Thread(target=_refine_worker, daemon=True).start()

    def _on_refine_progress(self, msg: str):
        self.window.show_status_message(msg)

    def _on_refine_finished(self, refined_entries: List[Dict[str, Any]]):
        self.state = RecordingState.STOPPED
        self.window.set_recording_state(RecordingState.STOPPED, f"✅ Refinado ({len(refined_entries)})")
        self._publish_runtime_status()
        self._notify_user(
            "✅ Refinamiento completado",
            f"Transcripción refinada ({len(refined_entries)} segmentos) guardada en .md/.json."
        )

    def _on_error_occurred(self, err_msg: str):
        logger.error(err_msg)
        if self.state == RecordingState.REFINING:
            self.state = RecordingState.STOPPED
            self.window.set_recording_state(RecordingState.STOPPED, "⚠️ Error")
            self._publish_runtime_status()
        self.window.show_status_message(f"❌ {err_msg}")

    def _on_theme_changed(self, theme_key: str):
        self.tray_icon.setIcon(QIcon(create_tray_icon_pixmap(theme_key)))

    def start(self):
        self.window.showNormal()
        self.window.desktop_controller.bring_to_current_desktop_and_screen(activate=True)

        def on_model_loaded(success: bool, msg: str):
            self.bridge.model_loaded.emit(success, msg)

        self.transcriber.initialize_model_async(callback=on_model_loaded)

    def quit_application(self):
        logger.info("Cerrando Asistente de Reunión...")
        self._recording_started_epoch = None
        self._publish_runtime_status(state_override="closed")
        try:
            self.audio_manager.stop()
            audio_meta = self.recorder.stop_recording()
            if self.active_session_transcriber is not None:
                self.active_session_transcriber.flush_and_stop(timeout=12.0)
                if self.active_transcript_manager is not None:
                    self.active_transcript_manager.finalize_transcription(audio_metadata=audio_meta)
            # Esperar brevemente a trabajos en segundo plano activos antes de salir
            for t in list(self._bg_threads):
                if t.is_alive():
                    t.join(timeout=8.0)
        except Exception as e:
            logger.error(f"Error al cerrar limpiamente: {e}")

        self.qapp.quit()


def main():
    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(False)

    controller = None

    def activate_cb():
        if controller:
            controller._activate_window()

    def quit_cb():
        if controller:
            controller.quit_application()
        else:
            app.quit()

    if not ensure_single_instance(app, activate_cb, on_quit_cb=quit_cb):
        sys.exit(0)

    controller = MeetingAppController(app)
    controller.start()

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
