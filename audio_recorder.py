"""
Grabador de Audio en Streaming para Reuniones (100% Local / WAV PCM).
Escribe en tiempo real el audio mixto (Micrófono + WASAPI Loopback) directamente
a un archivo .wav estándar de 16 kHz mono.
Diseñado para cero impacto en memoria RAM y sincronización milimétrica con el texto transcrito.
"""

import os
import wave
import threading
import time
import logging
from typing import Optional, Dict, Any
import numpy as np

logger = logging.getLogger(__name__)


class AudioMeetingRecorder:
    def __init__(self, sample_rate: int = 16000, channels: int = 1):
        self.sample_rate = sample_rate
        self.channels = channels
        self.current_filepath: Optional[str] = None
        self._wave_file: Optional[wave.Wave_write] = None
        self._lock = threading.RLock()

        self.is_recording = False
        self.is_paused = False
        self.total_samples_written = 0
        self.start_timestamp: float = 0.0

    def start_recording(self, filepath: str, sample_rate: int = 16000, channels: int = 1) -> bool:
        """Inicia un nuevo archivo .wav (mono o estéreo) y prepara el streaming a disco."""
        with self._lock:
            if self.is_recording:
                self.stop_recording()

            self.sample_rate = sample_rate
            self.channels = channels

            # Asegurar que el directorio contenedor exista
            folder = os.path.dirname(os.path.abspath(filepath))
            os.makedirs(folder, exist_ok=True)

            try:
                self._wave_file = wave.open(filepath, "wb")
                self._wave_file.setnchannels(self.channels)
                self._wave_file.setsampwidth(2)  # 16-bit PCM (2 bytes por muestra)
                self._wave_file.setframerate(self.sample_rate)

                self.current_filepath = filepath
                self.is_recording = True
                self.is_paused = False
                self.total_samples_written = 0
                self.start_timestamp = time.time()
                return True
            except Exception as e:
                logger.warning("No se pudo crear archivo WAV '%s': %s", filepath, e)
                self._wave_file = None
                self.is_recording = False
                return False

    def write_chunk(self, audio_data: np.ndarray):
        """
        Escribe un bloque de audio float32 (rango [-1.0, 1.0]) a disco en formato PCM 16-bit.
        Se ejecuta de forma ultra-rápida y continua sin almacenar en memoria RAM.
        """
        if not self.is_recording or self.is_paused or self._wave_file is None:
            return

        with self._lock:
            if not self.is_recording or self.is_paused or self._wave_file is None:
                return
            try:
                samples = np.asarray(audio_data, dtype=np.float32).ravel()
                if len(samples) == 0:
                    return
                # Convertir de float32 [-1.0, 1.0] a int16 [-32768, 32767]
                clamped = np.clip(samples, -1.0, 1.0)
                int16_samples = (clamped * 32767.0).astype(np.int16)

                if self.channels == 2:
                    interleaved = np.empty(len(int16_samples) * 2, dtype=np.int16)
                    interleaved[0::2] = int16_samples
                    interleaved[1::2] = int16_samples
                    self._wave_file.writeframes(interleaved.tobytes())
                else:
                    self._wave_file.writeframes(int16_samples.tobytes())

                self.total_samples_written += len(int16_samples)
            except Exception as e:
                logger.warning("Error al escribir bloque de audio: %s", e)

    def write_stereo_chunk(self, left_float32: np.ndarray, right_float32: np.ndarray):
        """
        Escribe dos canales independientes float32 [-1.0, 1.0] (L=PC, R=Mic):
        - Si channels == 2: intercala (L, R) en PCM 16-bit estéreo.
        - Si channels == 1: mezcla ambos canales a mono antes de escribir.
        """
        if not self.is_recording or self.is_paused or self._wave_file is None:
            return

        with self._lock:
            if not self.is_recording or self.is_paused or self._wave_file is None:
                return
            try:
                left = np.asarray(left_float32, dtype=np.float32).ravel()
                right = np.asarray(right_float32, dtype=np.float32).ravel()
                n = max(len(left), len(right))
                if n == 0:
                    return
                if len(left) < n:
                    left = np.pad(left, (0, n - len(left)))
                if len(right) < n:
                    right = np.pad(right, (0, n - len(right)))

                if self.channels == 2:
                    left_i16 = (np.clip(left, -1.0, 1.0) * 32767.0).astype(np.int16)
                    right_i16 = (np.clip(right, -1.0, 1.0) * 32767.0).astype(np.int16)
                    interleaved = np.empty(n * 2, dtype=np.int16)
                    interleaved[0::2] = left_i16
                    interleaved[1::2] = right_i16
                    self._wave_file.writeframes(interleaved.tobytes())
                else:
                    mixed = np.clip(left + right, -1.0, 1.0)
                    int16_samples = (mixed * 32767.0).astype(np.int16)
                    self._wave_file.writeframes(int16_samples.tobytes())

                self.total_samples_written += n
            except Exception as e:
                logger.warning("Error al escribir bloque estéreo: %s", e)

    def set_paused(self, paused: bool):
        with self._lock:
            self.is_paused = paused

    def get_current_audio_time_sec(self) -> float:
        """Retorna el tiempo de audio exacto grabado hasta el momento en segundos."""
        return self.total_samples_written / float(self.sample_rate)

    def stop_recording(self) -> Optional[Dict[str, Any]]:
        """Finaliza el archivo WAV, elimina archivos vacíos huérfanos y retorna metadatos."""
        with self._lock:
            if not self.is_recording or self._wave_file is None:
                return None

            filepath = self.current_filepath
            samples_written = self.total_samples_written
            duration_sec = self.get_current_audio_time_sec()

            try:
                self._wave_file.close()
            except Exception as e:
                logger.warning("Error al cerrar archivo WAV: %s", e)

            self._wave_file = None
            self.is_recording = False
            self.is_paused = False

            if samples_written == 0:
                if filepath and os.path.exists(filepath):
                    try:
                        os.remove(filepath)
                    except OSError as e:
                        logger.warning("No se pudo eliminar WAV vacío '%s': %s", filepath, e)
                return None

            # Calcular tamaño de archivo en MB
            file_size_mb = 0.0
            if filepath and os.path.exists(filepath):
                try:
                    file_size_mb = round(os.path.getsize(filepath) / (1024 * 1024), 2)
                except Exception as e:
                    logger.warning("No se pudo obtener tamaño del WAV '%s': %s", filepath, e)

            return {
                "filepath": filepath,
                "filename": os.path.basename(filepath) if filepath else "",
                "duration_seconds": round(duration_sec, 2),
                "duration_formatted": self.format_seconds(duration_sec),
                "sample_rate": self.sample_rate,
                "channels": self.channels,
                "file_size_mb": file_size_mb
            }

    @staticmethod
    def format_seconds(seconds: float) -> str:
        """Formatea segundos en HH:MM:SS."""
        secs = int(seconds)
        h = secs // 3600
        m = (secs % 3600) // 60
        s = secs % 60
        return f"{h:02d}:{m:02d}:{s:02d}"


def compress_audio_file(
    wav_path: str,
    target_format: str = "flac",
    delete_original: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Comprime un archivo .wav PCM a .flac (sin pérdida) o .opus (OGG/Opus alta compresión)
    usando PyAV local (100% offline). Retorna metadatos del archivo generado o None si no aplica.
    """
    fmt = (target_format or "").strip().lower()
    if fmt not in ("flac", "opus"):
        return None
    if not wav_path or not os.path.exists(wav_path) or os.path.getsize(wav_path) <= 44:
        return None

    try:
        import av
    except ImportError as exc:
        logger.warning("PyAV no está disponible para compresión %s: %s", fmt, exc)
        return None

    base, _ = os.path.splitext(wav_path)
    out_path = f"{base}.{fmt}"
    tmp_path = f"{out_path}.tmp"
    original_size_mb = round(os.path.getsize(wav_path) / (1024 * 1024), 3)

    in_container = None
    out_container = None
    try:
        in_container = av.open(wav_path, mode="r")
        audio_streams = [s for s in in_container.streams if s.type == "audio"]
        if not audio_streams:
            return None
        in_stream = audio_streams[0]
        channels = in_stream.channels or 1
        layout_name = in_stream.layout.name if in_stream.layout else ("stereo" if channels == 2 else "mono")
        in_rate = in_stream.rate or 16000

        if fmt == "flac":
            container_fmt = "flac"
            codec_name = "flac"
            target_rate = in_rate
            sample_fmt = "s16"
        else:
            container_fmt = "ogg"
            codec_name = "libopus"
            target_rate = 48000
            sample_fmt = "s16"

        out_container = av.open(tmp_path, mode="w", format=container_fmt)
        out_stream = out_container.add_stream(codec_name, rate=target_rate)
        try:
            out_stream.layout = layout_name
        except Exception:
            pass
        if fmt == "opus":
            out_stream.bit_rate = 48000

        resampler = av.AudioResampler(
            format=sample_fmt,
            layout=layout_name,
            rate=target_rate,
        )

        next_pts = 0
        for frame in in_container.decode(in_stream):
            for out_frame in resampler.resample(frame):
                out_frame.pts = next_pts
                next_pts += out_frame.samples
                for packet in out_stream.encode(out_frame):
                    out_container.mux(packet)

        for out_frame in resampler.resample(None):
            out_frame.pts = next_pts
            next_pts += out_frame.samples
            for packet in out_stream.encode(out_frame):
                out_container.mux(packet)

        for packet in out_stream.encode(None):
            out_container.mux(packet)

        out_container.close()
        out_container = None
        in_container.close()
        in_container = None

        if not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
            return None

        os.replace(tmp_path, out_path)
        compressed_size_mb = round(os.path.getsize(out_path) / (1024 * 1024), 3)

        deleted = False
        if delete_original and os.path.abspath(out_path) != os.path.abspath(wav_path):
            try:
                os.remove(wav_path)
                deleted = True
            except OSError as exc:
                logger.warning("No se pudo eliminar WAV original '%s': %s", wav_path, exc)

        return {
            "filepath": out_path,
            "filename": os.path.basename(out_path),
            "format": fmt,
            "original_size_mb": original_size_mb,
            "compressed_size_mb": compressed_size_mb,
            "deleted_original": deleted,
        }
    except Exception as exc:
        logger.warning("Error comprimiendo '%s' a %s: %s", wav_path, fmt, exc)
        if out_container is not None:
            try:
                out_container.close()
            except Exception:
                pass
        if in_container is not None:
            try:
                in_container.close()
            except Exception:
                pass
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        return None
