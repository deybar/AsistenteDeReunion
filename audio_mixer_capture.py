"""
Capturador de Audio Multifuente en Tiempo Real (WASAPI Loopback + Micrófono Dual).
Permite capturar simultáneamente:
1. Audio interno del PC (Teams, Zoom, Google Meet, navegadores) -> Colegas
2. Micrófono físico local -> Tu propia voz
Remuestrea en vivo a 16kHz mono, mezcla de forma sincronizada al grabador WAV
y etiqueta el origen para una diarización precisa.
"""

import threading
import queue
import time
import logging
from typing import Optional, Callable, List, Dict, Any
import numpy as np
import pyaudiowpatch as pyaudio
from scipy import signal

logger = logging.getLogger(__name__)


class AudioMixerCaptureManager:
    def __init__(
        self,
        audio_queue: queue.Queue,
        sample_rate: int = 16000,
        on_level_changed: Optional[Callable[[float], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        recorder: Optional[Any] = None
    ):
        self.audio_queue = audio_queue
        self.target_rate = sample_rate
        self.on_level_changed = on_level_changed
        self.on_status = on_status
        self.recorder = recorder

        self.p: Optional[pyaudio.PyAudio] = None
        self.loopback_stream = None
        self.mic_stream = None
        self.silent_stream = None  # Mantiene activo el reloj WASAPI

        self.is_running = False
        self.is_paused = False
        self.is_mic_muted = False

        self.current_mode = "mixed"  # "mixed", "loopback", "microphone"
        self.loopback_device_index: Optional[int] = None
        self.mic_device_index: Optional[int] = None

        self.loopback_native_rate = 48000
        self.loopback_channels = 2
        self.mic_native_rate = 48000
        self.mic_channels = 1

        self._lock = threading.RLock()
        self._mix_lock = threading.Lock()
        self._pending_pc_chunks: List[np.ndarray] = []
        self._pending_mic_chunks: List[np.ndarray] = []

        self._capture_thread: Optional[threading.Thread] = None
        self._session_id: int = 0
        self._queue_drop_count: int = 0

        self._last_rms_pc = 0.0
        self._last_rms_mic = 0.0
        self._last_lb_callback_time: float = 0.0
        self._last_mic_callback_time: float = 0.0

    def update_status(self, msg: str):
        if self.on_status:
            self.on_status(msg)

    def get_available_devices(self) -> Dict[str, List[Dict]]:
        """Lista los dispositivos loopback y micrófonos disponibles en Windows."""
        p = pyaudio.PyAudio()
        devices = {"loopback": [], "microphone": []}
        try:
            for dev in p.get_loopback_device_info_generator():
                devices["loopback"].append({
                    "index": dev["index"],
                    "name": dev["name"],
                    "rate": int(dev["defaultSampleRate"]),
                    "channels": dev["maxInputChannels"]
                })
            for i in range(p.get_device_count()):
                dev = p.get_device_info_by_index(i)
                if dev["maxInputChannels"] > 0 and not dev.get("isLoopbackDevice", False):
                    devices["microphone"].append({
                        "index": dev["index"],
                        "name": dev["name"],
                        "rate": int(dev["defaultSampleRate"]),
                        "channels": dev["maxInputChannels"]
                    })
        finally:
            p.terminate()
        return devices

    def _find_default_loopback_device(self, p: pyaudio.PyAudio) -> Optional[Dict]:
        """Busca el dispositivo loopback asociado a los altavoces predeterminados de Windows."""
        try:
            wasapi_info = p.get_host_api_info_by_type(pyaudio.paWASAPI)
            default_speakers = p.get_device_info_by_index(wasapi_info["defaultOutputDevice"])

            for dev in p.get_loopback_device_info_generator():
                if default_speakers["name"] in dev["name"]:
                    return dev

            for dev in p.get_loopback_device_info_generator():
                return dev
        except Exception as e:
            self.update_status(f"Aviso loopback WASAPI: {e}")
        return None

    def start(
        self,
        mode: str = "mixed",
        loopback_device_index: Optional[int] = None,
        mic_device_index: Optional[int] = None
    ):
        """Inicia la captura multicanal en un hilo de fondo."""
        with self._lock:
            if self.is_running:
                self.stop()

            with self._mix_lock:
                self._pending_pc_chunks.clear()
                self._pending_mic_chunks.clear()

            self._session_id += 1
            session_id = self._session_id
            self._queue_drop_count = 0

            self.current_mode = mode
            self.loopback_device_index = loopback_device_index
            self.mic_device_index = mic_device_index
            self.is_running = True
            self.is_paused = False

            self._capture_thread = threading.Thread(
                target=self._run_capture,
                args=(session_id,),
                daemon=True
            )
            self._capture_thread.start()

    def stop(self, expected_session_id: Optional[int] = None):
        """Detiene todos los streams de audio y libera los recursos de forma segura."""
        with self._lock:
            if expected_session_id is not None and expected_session_id != self._session_id:
                return
            self.is_running = False
            capture_thread = self._capture_thread

        if (
            capture_thread is not None
            and capture_thread.is_alive()
            and threading.current_thread() is not capture_thread
        ):
            capture_thread.join(timeout=2.0)

        with self._lock:
            if expected_session_id is not None and expected_session_id != self._session_id:
                return

            for stream_name, stream in [
                ("loopback", self.loopback_stream),
                ("mic", self.mic_stream),
                ("silent", self.silent_stream),
            ]:
                if stream:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception as e:
                        logger.warning("Error al cerrar stream %s: %s", stream_name, e)
            self.loopback_stream = None
            self.mic_stream = None
            self.silent_stream = None

            self._flush_mixed_recorder(force_all=True)

            if self.p:
                try:
                    self.p.terminate()
                except Exception as e:
                    logger.warning("Error al terminar PyAudio: %s", e)
                self.p = None

    def set_paused(self, paused: bool):
        self.is_paused = paused
        if self.recorder:
            self.recorder.set_paused(paused)

    def set_mic_muted(self, muted: bool):
        """Silencia o reactiva el micrófono local en la grabación/transcripción sin perder sincronía WAV."""
        self.is_mic_muted = bool(muted)
        if self.is_mic_muted:
            self._last_rms_mic = 0.0
            self._emit_combined_level()

    def set_audio_queue(self, audio_queue: queue.Queue):
        """Permite asignar una nueva cola de audio por sesión sin recrear el gestor de captura."""
        with self._lock:
            self.audio_queue = audio_queue

    def set_recorder(self, recorder: Any):
        with self._lock:
            self.recorder = recorder

    def _resample_audio(self, audio_data: np.ndarray, native_rate: int) -> np.ndarray:
        """Remuestrea un arreglo de audio a 16000 Hz mono con scipy.signal.resample_poly."""
        if native_rate == self.target_rate:
            return audio_data
        gcd = np.gcd(native_rate, self.target_rate)
        up = self.target_rate // gcd
        down = native_rate // gcd
        return signal.resample_poly(audio_data, up, down).astype(np.float32)

    def _flush_mixed_recorder(self, force_all: bool = False):
        """
        Escribe los chunks de PC y micrófono al WAV sincronizadamente:
        - Si el grabador es estéreo (channels == 2), escribe L=PC y R=Mic separados.
        - Si el grabador es mono (channels == 1), mezcla ambos canales.
        """
        if not self.recorder or self.is_paused:
            return

        use_stereo = (
            getattr(self.recorder, "channels", 1) == 2
            and hasattr(self.recorder, "write_stereo_chunk")
        )

        with self._mix_lock:
            while self._pending_pc_chunks and self._pending_mic_chunks:
                pc_c = self._pending_pc_chunks.pop(0)
                mic_c = self._pending_mic_chunks.pop(0)
                min_len = min(len(pc_c), len(mic_c))
                if min_len > 0:
                    if use_stereo:
                        self.recorder.write_stereo_chunk(pc_c[:min_len], mic_c[:min_len])
                    else:
                        mixed = np.clip(pc_c[:min_len] + mic_c[:min_len], -1.0, 1.0)
                        self.recorder.write_chunk(mixed)

            while len(self._pending_pc_chunks) > 3 or (force_all and self._pending_pc_chunks):
                pc_c = self._pending_pc_chunks.pop(0)
                if use_stereo:
                    self.recorder.write_stereo_chunk(pc_c, np.zeros_like(pc_c))
                else:
                    self.recorder.write_chunk(pc_c)

            while len(self._pending_mic_chunks) > 3 or (force_all and self._pending_mic_chunks):
                mic_c = self._pending_mic_chunks.pop(0)
                if use_stereo:
                    self.recorder.write_stereo_chunk(np.zeros_like(mic_c), mic_c)
                else:
                    self.recorder.write_chunk(mic_c)

    def _process_stream_chunk(self, in_data: bytes, channels: int, native_rate: int, source_tag: str):
        if source_tag == "mic" and self.is_mic_muted:
            n_frames_in = len(in_data) // (2 * max(1, channels))
            n_frames_out = max(1, int(round(n_frames_in * self.target_rate / float(max(1, native_rate)))))
            resampled = np.zeros(n_frames_out, dtype=np.float32)
            self._last_rms_mic = 0.0
            self._emit_combined_level()
        else:
            audio_data = np.frombuffer(in_data, dtype=np.int16).astype(np.float32) / 32768.0
            if channels > 1:
                audio_data = audio_data.reshape(-1, channels)
                audio_data = np.mean(audio_data, axis=1)

            rms = float(np.sqrt(np.mean(audio_data ** 2)))
            if source_tag == "pc":
                self._last_rms_pc = rms
            else:
                self._last_rms_mic = rms
            self._emit_combined_level()

            resampled = self._resample_audio(audio_data, native_rate)

        if self.recorder and not self.is_paused:
            if self.current_mode == "mixed":
                with self._mix_lock:
                    if source_tag == "pc":
                        self._pending_pc_chunks.append(resampled)
                    else:
                        self._pending_mic_chunks.append(resampled)
                self._flush_mixed_recorder()
            else:
                use_stereo = (
                    getattr(self.recorder, "channels", 1) == 2
                    and hasattr(self.recorder, "write_stereo_chunk")
                )
                if use_stereo:
                    if source_tag == "pc":
                        self.recorder.write_stereo_chunk(resampled, np.zeros_like(resampled))
                    else:
                        self.recorder.write_stereo_chunk(np.zeros_like(resampled), resampled)
                else:
                    self.recorder.write_chunk(resampled)

        try:
            self.audio_queue.put_nowait((resampled, source_tag))
        except queue.Full:
            self._queue_drop_count += 1
            if self._queue_drop_count == 1 or self._queue_drop_count % 25 == 0:
                logger.warning(
                    "audio_queue llena: descartando chunk antiguo (total descartes=%d, fuente=%s)",
                    self._queue_drop_count,
                    source_tag
                )
            try:
                self.audio_queue.get_nowait()
                self.audio_queue.put_nowait((resampled, source_tag))
            except (queue.Empty, queue.Full) as e:
                logger.warning("No se pudo reinsertar chunk en audio_queue: %s", e)

    def _loopback_callback(self, in_data, frame_count, time_info, status):
        """Callback invocado por el stream de sonido del PC (WASAPI Loopback)."""
        self._last_lb_callback_time = time.monotonic()
        if not self.is_running or self.is_paused or not in_data:
            return (None, pyaudio.paContinue)
        try:
            self._process_stream_chunk(in_data, self.loopback_channels, self.loopback_native_rate, "pc")
        except Exception as e:
            logger.warning("Error en callback loopback: %s", e)
        return (None, pyaudio.paContinue)

    def _mic_callback(self, in_data, frame_count, time_info, status):
        """Callback invocado por el micrófono físico."""
        self._last_mic_callback_time = time.monotonic()
        if not self.is_running or self.is_paused or not in_data:
            return (None, pyaudio.paContinue)
        try:
            self._process_stream_chunk(in_data, self.mic_channels, self.mic_native_rate, "mic")
        except Exception as e:
            logger.warning("Error en callback micrófono: %s", e)
        return (None, pyaudio.paContinue)

    def _emit_combined_level(self):
        if self.on_level_changed:
            max_rms = max(self._last_rms_pc, self._last_rms_mic)
            self.on_level_changed(min(1.0, max_rms * 5.0))

    def _close_active_streams_only(self):
        """Cierra los streams y PyAudio actuales sin detener el bucle de reconexión."""
        with self._lock:
            for stream_name, stream in [
                ("loopback", self.loopback_stream),
                ("mic", self.mic_stream),
                ("silent", self.silent_stream),
            ]:
                if stream:
                    try:
                        stream.stop_stream()
                        stream.close()
                    except Exception as e:
                        logger.debug("Error cerrando stream %s en reconexión: %s", stream_name, e)
            self.loopback_stream = None
            self.mic_stream = None
            self.silent_stream = None
            if self.p:
                try:
                    self.p.terminate()
                except Exception:
                    pass
                self.p = None

    def _run_capture(self, session_id: int):
        """Bucle multicanal con watchdog y reconexión automática ante cortes Bluetooth/WASAPI."""
        try:
            while self.is_running and self._session_id == session_id:
                silent_buf = b"\x00" * 1024 * 4
                try:
                    self.p = pyaudio.PyAudio()
                    now_mono = time.monotonic()
                    self._last_lb_callback_time = now_mono
                    self._last_mic_callback_time = now_mono

                    # 1. Configurar Audio del PC (Loopback) si aplica
                    if self.current_mode in ["mixed", "loopback"]:
                        if self.loopback_device_index is not None:
                            target_lb = self.p.get_device_info_by_index(self.loopback_device_index)
                        else:
                            target_lb = self._find_default_loopback_device(self.p)

                        if target_lb:
                            self.loopback_native_rate = int(target_lb["defaultSampleRate"])
                            self.loopback_channels = max(1, int(target_lb["maxInputChannels"]))
                            frames_per_buf_lb = int(self.loopback_native_rate * 0.1)

                            # Adaptar silent_stream a los canales reales (evita fallos en Bluetooth Hands-Free mono)
                            try:
                                wasapi_info = self.p.get_host_api_info_by_type(pyaudio.paWASAPI)
                                out_idx = wasapi_info["defaultOutputDevice"]
                                out_info = self.p.get_device_info_by_index(out_idx)
                                out_ch = min(2, max(1, int(out_info.get("maxOutputChannels", 2))))
                                silent_buf = b"\x00" * (1024 * 2 * out_ch)
                                self.silent_stream = self.p.open(
                                    format=pyaudio.paInt16,
                                    channels=out_ch,
                                    rate=self.loopback_native_rate,
                                    output=True,
                                    output_device_index=out_idx,
                                    frames_per_buffer=1024
                                )
                            except Exception as e:
                                logger.debug("Silent keepalive WASAPI no disponible: %s", e)
                                self.silent_stream = None

                            self.loopback_stream = self.p.open(
                                format=pyaudio.paInt16,
                                channels=self.loopback_channels,
                                rate=self.loopback_native_rate,
                                input=True,
                                input_device_index=target_lb["index"],
                                frames_per_buffer=frames_per_buf_lb,
                                stream_callback=self._loopback_callback
                            )
                            self.loopback_stream.start_stream()
                        else:
                            self.update_status("Aviso: No se encontró dispositivo de altavoces loopback.")

                    # 2. Configurar Micrófono Físico si aplica
                    if self.current_mode in ["mixed", "microphone"]:
                        target_mic = None
                        try:
                            if self.mic_device_index is not None:
                                target_mic = self.p.get_device_info_by_index(self.mic_device_index)
                            else:
                                target_mic = self.p.get_default_input_device_info()
                        except Exception as e:
                            logger.warning("No se pudo consultar dispositivo de micrófono: %s", e)

                        if target_mic:
                            self.mic_native_rate = int(target_mic["defaultSampleRate"])
                            self.mic_channels = max(1, int(target_mic["maxInputChannels"]))
                            frames_per_buf_mic = int(self.mic_native_rate * 0.1)

                            self.mic_stream = self.p.open(
                                format=pyaudio.paInt16,
                                channels=self.mic_channels,
                                rate=self.mic_native_rate,
                                input=True,
                                input_device_index=target_mic["index"],
                                frames_per_buffer=frames_per_buf_mic,
                                stream_callback=self._mic_callback
                            )
                            self.mic_stream.start_stream()
                        else:
                            self.update_status("Aviso: No se encontró micrófono disponible.")

                    status_text = {
                        "mixed": "🎙️+🔊 Capturando Reunión Completa (PC + Micrófono)",
                        "loopback": "🔊 Capturando Solo Audio del PC",
                        "microphone": "🎙️ Capturando Solo Micrófono"
                    }.get(self.current_mode, "Captura activa")
                    self.update_status(status_text)

                    # Bucle de mantenimiento con watchdog contra cortes de WASAPI / Bluetooth
                    while self.is_running and self._session_id == session_id:
                        if self.silent_stream and not self.is_paused:
                            try:
                                self.silent_stream.write(silent_buf, exception_on_underflow=False)
                            except Exception:
                                self.silent_stream = None

                        if not self.is_paused:
                            now_check = time.monotonic()
                            lb_stalled = (
                                self.loopback_stream is not None
                                and ((not self.loopback_stream.is_active()) or (now_check - self._last_lb_callback_time > 4.5))
                            )
                            mic_stalled = (
                                self.mic_stream is not None
                                and ((not self.mic_stream.is_active()) or (now_check - self._last_mic_callback_time > 4.5))
                            )
                            if lb_stalled or mic_stalled:
                                logger.warning(
                                    "Stream de audio sin actividad (lb_stalled=%s, mic_stalled=%s). Reconectando...",
                                    lb_stalled,
                                    mic_stalled,
                                )
                                self.update_status("Reconectando audio automáticamente...")
                                break

                        time.sleep(0.06)

                except Exception as e:
                    logger.warning("Error en captura de audio: %s", e)
                    self.update_status(f"Error en captura de audio: {e}")
                    time.sleep(1.2)
                finally:
                    self._close_active_streams_only()

                if self.is_running and self._session_id == session_id:
                    time.sleep(0.5)
        finally:
            self.stop(expected_session_id=session_id)
