"""
Motor de Transcripción Multilingüe de Reuniones en Vivo (100% Local).
Usa Silero VAD v6 (ONNX) neuronal para detección de habla real resistente a ruido/música,
acondicionamiento acústico (filtro pasa-altos 80Hz + control automático de ganancia AGC),
Faster-Whisper con contexto continuo y bloqueo estricto de bucles de alucinación.
"""

import re
import os
import wave
import queue
import logging
import difflib
import threading
from collections import deque
from datetime import datetime, timedelta
from typing import Optional, Callable, Dict, Any, List
import numpy as np
from scipy import signal as scipy_signal
from faster_whisper import WhisperModel
from faster_whisper.vad import get_vad_model

from speaker_diarizer import MeetingSpeakerDiarizer, AcousticSpeakerDiarizer, OfflineNeuralDiarizer
from transcript_manager import TranscriptManager

_log = logging.getLogger(__name__)

# Presets de latencia con ventanas naturales para evitar cortes a mitad de palabra
LATENCY_PRESETS: Dict[str, Dict[str, Any]] = {
    "high_accuracy": {
        "name": "🎯 Alta Precisión en Paralelo (Recomendado)",
        "min_speech": 4.0,        # Acumula frases completas (>=4s) antes de cortar en pausa corta
        "min_valid_speech": 0.45, # Mínimo para considerar habla real y no descartar intervenciones cortas
        "short_flush_pause": 1.55,# Pausa prolongada tras frase corta (<4s) -> transcribir en vez de borrar
        "max_speech": 22.0,       # Bloques largos de hasta 22s con contexto completo
        "pause_trigger": 1.15,    # Solo corta ante pausas naturales reales (>=1.15s)
        "silence_rms": 0.008,
        "beam_size": 5,
        "best_of": 5,
        "vad_filter": True,
        "use_segment_timestamps": True
    },
    "ultra_fast": {
        "name": "⚡ Ultra-Rápido (~1.5s)",
        "min_speech": 0.55,      # 550 ms mínimo de habla neuronal
        "min_valid_speech": 0.40,
        "short_flush_pause": 0.85,
        "max_speech": 6.0,       # Ventana máxima antes de buscar valle entre palabras
        "pause_trigger": 0.42,   # 420 ms de pausa natural disparan transcripción
        "silence_rms": 0.008     # Umbral fallback solo para tests sintéticos sin modelo
    },
    "balanced": {
        "name": "⚖️ Equilibrado (~2.5s)",
        "min_speech": 0.90,
        "min_valid_speech": 0.45,
        "short_flush_pause": 1.05,
        "max_speech": 8.5,
        "pause_trigger": 0.55,
        "silence_rms": 0.008
    },
    "extended": {
        "name": "📖 Frases Largas (~4s)",
        "min_speech": 1.00,
        "min_valid_speech": 0.45,
        "short_flush_pause": 1.15,
        "max_speech": 10.0,
        "pause_trigger": 0.60,
        "silence_rms": 0.009
    }
}

LATENCY_MODES = LATENCY_PRESETS

_HALLUCINATIONS = {
    ".", "..", "...", "y", "a", "e", "o", "u",
    "you", "thank you.", "thank you", "bye.", "gracias",
    "subtítulos", "subtitulado", "subtítulos por la comunidad de amara.org",
    "suscríbete al canal", "thanks for watching.",
    "¿qué es eso?", "qué es eso", "¿no?", "y...", "en...", "ehm...", "gracias por ver"
}


def _is_repetitive_hallucination(text: str) -> bool:
    """Detecta alucinaciones repetitivas (n-gramas repetidos >=3 veces) o cadenas vacías."""
    if not text:
        return True
    stripped = text.strip()
    if len(stripped) <= 1:
        return True
    lower = stripped.lower()
    if lower in _HALLUCINATIONS:
        return True

    words = re.findall(r"\w+", lower)
    if len(words) >= 6:
        for n in range(1, 6):
            for i in range(len(words) - 3 * n + 1):
                ngram = words[i : i + n]
                if words[i + n : i + 2 * n] == ngram and words[i + 2 * n : i + 3 * n] == ngram:
                    return True
    return False


class LiveMeetingTranscriber:
    def __init__(
        self,
        audio_queue: queue.Queue,
        model_size: str = "small",
        language: str = "es",
        sample_rate: int = 16000,
        latency_mode: str = "high_accuracy",
        user_label: str = "Tú",
        on_transcript_ready: Optional[Callable[[str, str, str, str], None]] = None,
        on_status: Optional[Callable[[str], None]] = None,
        logger: Optional[TranscriptManager] = None,
        shared_whisper_model: Optional[WhisperModel] = None,
        shared_vad_model: Optional[Any] = None,
        shared_model_lock: Optional[threading.Lock] = None,
        offline_diarization_enabled: bool = True,
        diarization_threshold: float = 0.58,
        glossary_manager: Optional[Any] = None,
    ):
        self.audio_queue = audio_queue
        self.model_size = model_size
        self.language = language
        self.sample_rate = sample_rate
        self.latency_mode = latency_mode if latency_mode in LATENCY_PRESETS else "high_accuracy"
        self.user_label = user_label
        self.on_transcript_ready = on_transcript_ready
        self.on_status = on_status
        self.logger = logger

        self.whisper_model: Optional[WhisperModel] = shared_whisper_model
        self._model_lock: threading.Lock = shared_model_lock if shared_model_lock is not None else threading.Lock()
        self.diarizer = MeetingSpeakerDiarizer(user_label=self.user_label)
        self.offline_diarization_enabled = bool(offline_diarization_enabled)
        self.diarization_threshold = float(diarization_threshold)
        self.glossary_manager = glossary_manager
        self.custom_glossary: str = ""

        if shared_vad_model is not None:
            self.vad_model = shared_vad_model
        else:
            try:
                self.vad_model = get_vad_model()
            except Exception as e:
                _log.warning("No se pudo inicializar Silero VAD en __init__: %s", e)
                self.vad_model = None

        # Coeficientes del filtro pasa-altos 80 Hz para limpiar zumbido eléctrico
        nyq = max(4000.0, self.sample_rate / 2.0)
        self._hp_b, self._hp_a = scipy_signal.butter(2, 80.0 / nyq, btype="highpass")

        # Cola desacoplada y amplia para bloques consolidados de ambos canales sin descartes
        self._transcribe_queue: queue.Queue = queue.Queue(maxsize=128)
        self._last_context: Dict[str, str] = {"mic": "", "pc": ""}
        self._last_emitted_text: Dict[str, str] = {"mic": "", "pc": ""}

        self.is_running = False
        self.is_model_loaded = shared_whisper_model is not None
        self._drain_on_stop = False
        self._audio_thread: Optional[threading.Thread] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()

    def update_status(self, msg: str):
        if self.on_status:
            self.on_status(msg)

    def set_latency_mode(self, mode_key: str):
        if mode_key in LATENCY_PRESETS:
            self.latency_mode = mode_key
            self.update_status(f"Modo de latencia: {LATENCY_PRESETS[mode_key]['name']}")

    def set_language(self, new_lang: str):
        self.language = new_lang
        label = {"es": "Español (Ultra-rápido)", "auto": "Detección Automática", "en": "Inglés"}.get(new_lang, new_lang)
        self.update_status(f"Idioma: {label}")

    def set_custom_glossary(self, glossary_text: str):
        """Configura un glosario opcional de términos técnicos y nombres propios para el prompt ASR."""
        self.custom_glossary = (glossary_text or "").strip()

    def set_glossary_manager(self, manager: Optional[Any]):
        """Asigna o actualiza la referencia al gestor de biblioteca externa de glosario."""
        self.glossary_manager = manager

    def _get_effective_prompt_glossary(self) -> str:
        if self.glossary_manager is not None:
            terms = self.glossary_manager.build_asr_prompt_terms(max_chars=520, max_terms=55)
            if terms:
                return terms
        return self.custom_glossary

    def _get_hotwords(self) -> Optional[str]:
        if self.glossary_manager is not None:
            return self.glossary_manager.build_hotwords_string(max_chars=400, max_terms=45)
        return None

    def _apply_glossary_postprocess(self, text: str) -> str:
        if self.glossary_manager is not None and text:
            return self.glossary_manager.apply_alias_corrections(text)
        return text

    def _build_initial_prompt(self, prev_ctx: str = "") -> str:
        """Construye un initial_prompt neutro y configurable sin sesgos de dominio hardcodeados."""
        effective_glossary = self._get_effective_prompt_glossary()
        if self.language == "en":
            base = "Accurate transcription of a professional meeting in English."
            if effective_glossary:
                base += f" Technical terms and proper nouns: {effective_glossary}"
        else:
            base = "Transcripción precisa de una reunión profesional en español."
            if effective_glossary:
                base += f" Términos técnicos y nombres propios: {effective_glossary}"
        if prev_ctx:
            return f"{base} {prev_ctx}".strip()
        return base

    def change_model_size(self, new_model_size: str, on_done: Optional[Callable] = None):
        if new_model_size != self.model_size:
            self.model_size = new_model_size
            self.is_model_loaded = False
            self.initialize_model_async(callback=on_done)

    def set_user_label(self, label: str):
        self.user_label = label
        self.diarizer.set_user_label(label)

    def _condition_and_normalize_audio(
        self,
        audio: np.ndarray,
        target_peak: float = 0.65,
        max_gain: float = 12.0,
        source: str = "pc"
    ) -> np.ndarray:
        """Elimina offset DC, ruido sub-80Hz y aplica ganancia adaptativa (AGC) diferenciada por fuente."""
        if len(audio) == 0:
            return audio.astype(np.float32)

        clean = audio.astype(np.float32) - float(np.mean(audio))
        if len(clean) > 16:
            clean = scipy_signal.lfilter(self._hp_b, self._hp_a, clean).astype(np.float32)

        if source == "mic":
            effective_max_gain = min(max_gain, 8.5)
            min_peak = 0.0025
        else:
            effective_max_gain = max_gain
            min_peak = 0.0015

        peak = float(np.max(np.abs(clean)))
        if peak > min_peak:
            p95 = float(np.percentile(np.abs(clean), 95))
            ref_level = max(p95 * 1.5, peak * 0.70, 1e-5)
            gain = min(effective_max_gain, target_peak / ref_level)
            clean = np.clip(clean * gain, -0.95, 0.95).astype(np.float32)
        return clean

    def _get_neural_speech_prob(self, chunk: np.ndarray, channel_peak_est: float) -> float:
        """Calcula probabilidad neuronal de habla humana con Silero VAD v6 (ONNX)."""
        if self.vad_model is None or len(chunk) == 0:
            return 0.0

        rms = float(np.sqrt(np.mean(chunk ** 2)))
        if rms < 0.0008:
            return 0.0

        chunk_peak = float(np.max(np.abs(chunk)))
        # Ganancia moderada (<= 3.5x) para evitar amplificar música de fondo o respiración sobre el VAD
        gain = min(3.5, 0.25 / max(channel_peak_est, chunk_peak, 0.02))
        amplified = np.clip((chunk.astype(np.float32) - float(np.mean(chunk))) * gain, -0.95, 0.95).astype(np.float32)

        target_len = 1536  # 3 x 512 muestras requeridas por Silero VAD v6 a 16kHz
        if len(amplified) >= target_len:
            vad_in = amplified[:target_len]
        else:
            vad_in = np.pad(amplified, (0, target_len - len(amplified))).astype(np.float32)

        try:
            probs = self.vad_model(vad_in)
            return float(np.max(probs))
        except Exception as e:
            _log.warning("Error en inferencia Silero VAD: %s", e)
            return 0.0

    @staticmethod
    def _find_best_valley_cut(
        audio: np.ndarray,
        sample_rate: int = 16000,
        search_back_sec: float = 2.0
    ) -> int:
        """
        Busca el valle acústico de menor energía (130ms + 240ms) en la cola del segmento
        para dividir exactamente entre palabras y nunca cortar una sílaba por la mitad.
        """
        n = len(audio)
        margin_end = int(0.14 * sample_rate)
        max_idx = max(1, n - margin_end)
        min_idx = max(int(1.6 * sample_rate), n - int(search_back_sec * sample_rate))
        if min_idx >= max_idx - int(0.1 * sample_rate):
            return n

        w_short = max(1, int(0.13 * sample_rate))
        w_long = max(1, int(0.24 * sample_rate))
        step = max(1, int(0.02 * sample_rate))

        sq = audio[:n].astype(np.float64) ** 2
        cs = np.concatenate(([0.0], np.cumsum(sq)))

        best_cut = n
        min_score = float("inf")
        for center in range(min_idx, max_idx, step):
            s1 = max(0, center - w_short // 2)
            e1 = min(n, center + w_short // 2)
            s2 = max(0, center - w_long // 2)
            e2 = min(n, center + w_long // 2)
            rms_short = (cs[e1] - cs[s1]) / max(1, e1 - s1)
            rms_long = (cs[e2] - cs[s2]) / max(1, e2 - s2)
            score = 0.65 * rms_short + 0.35 * rms_long
            if score < min_score:
                min_score = score
                best_cut = center
        return best_cut

    def initialize_model_async(self, callback: Optional[Callable[[bool, str], None]] = None):
        """Carga el modelo Whisper multilingüe optimizado para CPU (100% offline si está en caché)."""
        def _load():
            try:
                self.update_status(f"Cargando modelo Whisper '{self.model_size}' optimizado para CPU...")
                cores = os.cpu_count() or 4
                threads = min(4, cores)

                if self.vad_model is None:
                    try:
                        self.vad_model = get_vad_model()
                    except Exception as e:
                        _log.warning("No se pudo cargar Silero VAD durante inicialización: %s", e)

                try:
                    self.whisper_model = WhisperModel(
                        self.model_size,
                        device="cpu",
                        compute_type="int8",
                        cpu_threads=threads,
                        num_workers=1,
                        local_files_only=True
                    )
                except Exception:
                    self.whisper_model = WhisperModel(
                        self.model_size,
                        device="cpu",
                        compute_type="int8",
                        cpu_threads=threads,
                        num_workers=1,
                        local_files_only=False
                    )

                self.is_model_loaded = True
                lang_str = "Español" if self.language == "es" else ("Auto" if self.language == "auto" else "Inglés")
                self.update_status(f"Asistente listo [{self.model_size} | {lang_str}] (100% Offline)")
                if callback:
                    callback(True, "Modelo cargado con éxito")
            except Exception as e:
                _log.warning("Error al cargar modelo Whisper: %s", e)
                self.update_status(f"Error al cargar modelo Whisper: {e}")
                if callback:
                    callback(False, str(e))

        thread = threading.Thread(target=_load, daemon=True)
        thread.start()

    @staticmethod
    def _drain_queue(q: queue.Queue) -> int:
        drained = 0
        while True:
            try:
                q.get_nowait()
                drained += 1
            except queue.Empty:
                break
        return drained

    def start(self):
        """Inicia los hilos de segmentación de audio e inferencia con colas limpias."""
        with self._lock:
            if self.is_running:
                return
            dropped_audio = self._drain_queue(self.audio_queue)
            dropped_seg = self._drain_queue(self._transcribe_queue)
            if dropped_audio or dropped_seg:
                _log.warning(
                    "Limpieza de inicio de sesión: descartados %d chunks en audio_queue y %d en _transcribe_queue",
                    dropped_audio,
                    dropped_seg
                )
            self._drain_on_stop = False
            self.is_running = True

            self._audio_thread = threading.Thread(target=self._process_audio_loop, daemon=True)
            self._audio_thread.start()

            self._worker_thread = threading.Thread(target=self._transcription_worker_loop, daemon=True)
            self._worker_thread.start()

    def stop(self):
        with self._lock:
            self._drain_on_stop = False
            self.is_running = False

    def flush_and_stop(self, timeout: float = 60.0):
        """Vacía todo el audio en cola, espera la inferencia pendiente y detiene los hilos."""
        with self._lock:
            self._drain_on_stop = True
            self.is_running = False
            audio_t = self._audio_thread
            worker_t = self._worker_thread
        if audio_t is not None and audio_t.is_alive():
            audio_t.join(timeout=min(5.0, timeout))
        if worker_t is not None and worker_t.is_alive():
            worker_t.join(timeout=timeout)

    def create_session_transcriber(
        self,
        audio_queue: queue.Queue,
        transcript_manager: TranscriptManager,
        on_transcript_ready: Optional[Callable] = None,
        on_status: Optional[Callable[[str], None]] = None
    ) -> "LiveMeetingTranscriber":
        """
        Crea una instancia aislada por sesión que comparte el modelo Whisper y Silero VAD
        bajo lock thread-safe, permitiendo finalizar sesiones en segundo plano mientras
        otra reunión ya está grabando.
        """
        session_tx = LiveMeetingTranscriber(
            audio_queue=audio_queue,
            model_size=self.model_size,
            language=self.language,
            sample_rate=self.sample_rate,
            latency_mode=self.latency_mode,
            user_label=self.user_label,
            on_transcript_ready=on_transcript_ready,
            on_status=on_status,
            logger=transcript_manager,
            shared_whisper_model=self.whisper_model,
            shared_vad_model=self.vad_model,
            shared_model_lock=self._model_lock,
            offline_diarization_enabled=self.offline_diarization_enabled,
            diarization_threshold=self.diarization_threshold,
            glossary_manager=self.glossary_manager,
        )
        session_tx.is_model_loaded = self.is_model_loaded
        session_tx.custom_glossary = self.custom_glossary
        return session_tx

    def finish_in_background(
        self,
        audio_meta: Optional[Dict[str, Any]] = None,
        on_complete: Optional[Callable[[Dict[str, Any]], None]] = None
    ) -> threading.Thread:
        """
        Finaliza en segundo plano todo el audio pendiente de esta sesión sin bloquear la UI
        ni impedir iniciar una nueva reunión. Aplica diarización neuronal offline sobre el WAV
        cuando está habilitada, consolida párrafos continuos y genera .md/.txt/.json.
        """
        def _bg_finalize():
            try:
                self.flush_and_stop(timeout=3600.0)
                result: Dict[str, Any] = {}
                if self.logger is not None:
                    wav_path = (audio_meta or {}).get("filepath") or self.logger.get_current_wav_path()
                    entries = self.logger.get_entries()
                    has_pc = any((e.get("source") or "pc") == "pc" for e in entries)
                    if (
                        self.offline_diarization_enabled
                        and has_pc
                        and wav_path
                        and os.path.exists(wav_path)
                        and os.path.getsize(wav_path) > 44
                    ):
                        try:
                            neural_diarizer = OfflineNeuralDiarizer(
                                distance_threshold=self.diarization_threshold,
                            )
                            diarized_entries = neural_diarizer.diarize_entries_from_wav(
                                entries=entries,
                                wav_path=wav_path,
                                channel=0,
                                source_filter="pc",
                                label_prefix="Participante",
                            )
                            self.logger.update_entries_in_memory(diarized_entries)
                        except Exception as d_err:
                            _log.warning("Diarización neuronal offline omitida por error: %s", d_err)

                    result = self.logger.finalize_transcription(
                        audio_metadata=audio_meta,
                        deduplicate_echoes=True,
                        consolidate=True,
                    )
                result["audio_meta"] = audio_meta or {}
                result["duration_formatted"] = (audio_meta or {}).get("duration_formatted", "")
                result["transcript_manager"] = self.logger
                if on_complete:
                    on_complete(result)
            except Exception as e:
                _log.exception("Error finalizando transcripción en segundo plano: %s", e)
                if on_complete:
                    on_complete({
                        "error": str(e),
                        "audio_meta": audio_meta or {},
                        "transcript_manager": self.logger
                    })

        t = threading.Thread(target=_bg_finalize, daemon=True)
        t.start()
        return t

    def reset_session(self):
        """Reinicia el diarizador, contexto y abre una nueva sesión de archivo."""
        self.diarizer.reset()
        self._last_context = {"mic": "", "pc": ""}
        self._last_emitted_text = {"mic": "", "pc": ""}
        if self.logger:
            return self.logger.new_session()
        return None

    def _enqueue_segment(
        self,
        full_audio: np.ndarray,
        src: str,
        pause_time: float,
        t_start: float,
        t_end: float,
        gap_since_prev: float = 0.0
    ):
        if self._transcribe_queue.full():
            try:
                self._transcribe_queue.get_nowait()
                _log.warning("_transcribe_queue llena: descartando segmento antiguo (fuente=%s)", src)
            except queue.Empty:
                pass
        self._transcribe_queue.put((full_audio, src, pause_time, t_start, t_end, gap_since_prev))

    def _process_audio_loop(self):
        """
        Segmentador continuo por canal independiente impulsado por Silero VAD neuronal:
        Mantiene buffers aislados para 'pc' y 'mic' con pre-roll de 200ms, protección anti-bleed
        y ganancia adaptativa.
        """
        channels: Dict[str, Dict[str, Any]] = {
            "pc": {
                "buffer": [],
                "pre_roll": deque(maxlen=2),
                "speech_dur": 0.0,
                "silence_dur": 0.0,
                "total_sec": 0.0,
                "start_sec": 0.0,
                "prev_end_sec": 0.0,
                "peak_est": 0.05,
                "speech_streak": 0
            },
            "mic": {
                "buffer": [],
                "pre_roll": deque(maxlen=2),
                "speech_dur": 0.0,
                "silence_dur": 0.0,
                "total_sec": 0.0,
                "start_sec": 0.0,
                "prev_end_sec": 0.0,
                "peak_est": 0.05,
                "speech_streak": 0
            }
        }
        last_pc_rms = 0.0

        while self.is_running or (self._drain_on_stop and not self.audio_queue.empty()):
            preset = LATENCY_PRESETS.get(self.latency_mode, LATENCY_PRESETS["ultra_fast"])
            silence_threshold = preset["silence_rms"]
            min_speech = preset["min_speech"]
            min_valid_speech = float(preset.get("min_valid_speech", min(0.45, min_speech)))
            short_flush_pause = float(preset.get("short_flush_pause", max(preset["pause_trigger"], 1.55)))
            max_speech = preset["max_speech"]
            pause_trigger = preset["pause_trigger"]

            try:
                item = self.audio_queue.get(timeout=0.06)
            except queue.Empty:
                if not self.is_running:
                    break
                continue

            if isinstance(item, tuple):
                chunk, source_type = item
            else:
                chunk, source_type = item, "pc"

            src = "mic" if source_type == "mic" else "pc"
            st = channels[src]

            chunk_duration = len(chunk) / self.sample_rate
            st["total_sec"] += chunk_duration

            chunk_peak = float(np.max(np.abs(chunk))) if len(chunk) > 0 else 0.0
            st["peak_est"] = max(chunk_peak, st["peak_est"] * 0.96)
            rms = float(np.sqrt(np.mean(chunk ** 2))) if len(chunk) > 0 else 0.0

            speech_prob = self._get_neural_speech_prob(chunk, st["peak_est"])

            if src == "pc":
                last_pc_rms = max(rms, last_pc_rms * 0.80)
                if self.whisper_model is not None and self.is_model_loaded:
                    is_speech = (speech_prob >= 0.42)
                else:
                    # Permite pruebas unitarias sintéticas (tonos puros) sin modelo Whisper cargado
                    is_speech = (speech_prob >= 0.42) or (rms >= silence_threshold)
            else:
                # Protección reforzada contra falsos positivos y bleed de altavoces en micrófono
                mic_vad_threshold = 0.72 if (last_pc_rms > 0.025 and rms < last_pc_rms * 0.45) else 0.42
                last_pc_rms *= 0.85

                if self.whisper_model is not None and self.is_model_loaded:
                    raw_speech = (rms >= 0.002) and (speech_prob >= mic_vad_threshold)
                else:
                    raw_speech = (rms >= 0.002) and ((speech_prob >= mic_vad_threshold) or (rms >= silence_threshold))

                if raw_speech:
                    st["speech_streak"] += 1
                else:
                    st["speech_streak"] = 0

                if st["buffer"]:
                    is_speech = raw_speech
                else:
                    # Exige al menos 2 chunks consecutivos con voz antes de activar habla en mic
                    is_speech = raw_speech and (st["speech_streak"] >= 2)

            if is_speech:
                if not st["buffer"]:
                    pre_list = list(st["pre_roll"])
                    pre_dur = sum(len(c) for c in pre_list) / self.sample_rate
                    st["buffer"].extend(pre_list)
                    st["start_sec"] = max(0.0, st["total_sec"] - chunk_duration - pre_dur)
                    st["pre_roll"].clear()
                st["buffer"].append(chunk)
                st["speech_dur"] += chunk_duration
                st["silence_dur"] = 0.0
            else:
                if st["buffer"]:
                    st["buffer"].append(chunk)
                    st["silence_dur"] += chunk_duration
                    if st["speech_dur"] < min_valid_speech and st["silence_dur"] >= pause_trigger:
                        st["buffer"].clear()
                        st["speech_dur"] = 0.0
                        st["silence_dur"] = 0.0
                        st["speech_streak"] = 0
                else:
                    st["pre_roll"].append(chunk)

            should_transcribe = False
            cut_by_max = False
            if st["speech_dur"] >= min_speech:
                if st["silence_dur"] >= pause_trigger:
                    should_transcribe = True
                elif st["speech_dur"] >= max_speech:
                    should_transcribe = True
                    cut_by_max = True
            elif st["speech_dur"] >= min_valid_speech and st["silence_dur"] >= short_flush_pause:
                # Intervención corta válida (< min_speech) seguida de pausa real: transcribir sin descartar
                should_transcribe = True

            if should_transcribe:
                raw_buffer = np.concatenate(st["buffer"])
                pause_time = st["silence_dur"]
                t_start = st["start_sec"]
                gap_since_prev = (
                    max(0.0, t_start - st["prev_end_sec"])
                    if st["prev_end_sec"] > 0.0
                    else pause_time
                )

                if cut_by_max and len(raw_buffer) > int(2.0 * self.sample_rate):
                    cut_idx = self._find_best_valley_cut(raw_buffer, self.sample_rate, search_back_sec=2.0)
                    if 0 < cut_idx < len(raw_buffer) - int(0.10 * self.sample_rate):
                        full_audio = raw_buffer[:cut_idx]
                        carry_over = raw_buffer[cut_idx:].astype(np.float32)
                        carry_dur = len(carry_over) / self.sample_rate
                        t_end = max(t_start, st["total_sec"] - carry_dur)
                        st["buffer"] = [carry_over]
                        st["speech_dur"] = carry_dur
                        st["silence_dur"] = 0.0
                        st["start_sec"] = t_end
                    else:
                        full_audio = raw_buffer
                        t_end = st["total_sec"]
                        st["buffer"] = []
                        st["speech_dur"] = 0.0
                        st["silence_dur"] = 0.0
                else:
                    full_audio = raw_buffer
                    t_end = st["total_sec"]
                    st["buffer"] = []
                    st["speech_dur"] = 0.0
                    st["silence_dur"] = 0.0

                st["prev_end_sec"] = t_end
                self._enqueue_segment(full_audio, src, pause_time, t_start, t_end, gap_since_prev)

        # Vaciar cola restante si existe habla residual al detener la sesión
        for src, st in channels.items():
            if st["buffer"] and st["speech_dur"] >= 0.45:
                full_audio = np.concatenate(st["buffer"])
                gap_since_prev = (
                    max(0.0, st["start_sec"] - st["prev_end_sec"])
                    if st["prev_end_sec"] > 0.0
                    else st["silence_dur"]
                )
                st["prev_end_sec"] = st["total_sec"]
                self._enqueue_segment(
                    full_audio,
                    src,
                    st["silence_dur"],
                    st["start_sec"],
                    st["total_sec"],
                    gap_since_prev
                )
                st["buffer"].clear()
                st["speech_dur"] = 0.0

    def _transcription_worker_loop(self):
        """Hilo de inferencia Whisper que consume los fragmentos de audio preparados."""
        while True:
            try:
                item = self._transcribe_queue.get(timeout=0.08)
            except queue.Empty:
                audio_alive = self._audio_thread is not None and self._audio_thread.is_alive()
                if not self.is_running and not audio_alive:
                    break
                continue

            if not self.whisper_model or not self.is_model_loaded:
                continue

            if len(item) >= 6:
                audio, source_type, pause_time, t_start, t_end, gap_since_prev = item[:6]
            elif len(item) == 5:
                audio, source_type, pause_time, t_start, t_end = item
                gap_since_prev = pause_time
            else:
                audio, source_type, pause_time = item[:3]
                t_start, t_end, gap_since_prev = 0.0, 0.0, pause_time

            self._transcribe_chunk(audio, source_type, pause_time, t_start, t_end, gap_since_prev)

    def _transcribe_chunk(
        self,
        audio: np.ndarray,
        source_type: str,
        pause_duration: float,
        t_start: float = 0.0,
        t_end: float = 0.0,
        gap_since_prev: Optional[float] = None
    ):
        try:
            # 1. Acondicionamiento acústico y AGC antes de inferencia y diarización
            conditioned_audio = self._condition_and_normalize_audio(audio, source=source_type)

            preset = LATENCY_PRESETS.get(self.latency_mode, LATENCY_PRESETS["high_accuracy"])
            use_seg_ts = bool(preset.get("use_segment_timestamps", False))
            beam_size = int(preset.get("beam_size", 2))
            best_of = int(preset.get("best_of", 2))
            use_vad_filter = bool(preset.get("vad_filter", False))

            target_lang = None if self.language == "auto" else self.language
            src_key = "mic" if source_type == "mic" else "pc"
            prev_ctx = self._last_context.get(src_key, "")[-160:]
            prompt_ctx = self._build_initial_prompt(prev_ctx)
            hotwords = self._get_hotwords()

            with self._model_lock:
                segments_iter, info = self.whisper_model.transcribe(
                    conditioned_audio,
                    beam_size=beam_size,
                    best_of=best_of,
                    language=target_lang,
                    initial_prompt=prompt_ctx,
                    hotwords=hotwords,
                    condition_on_previous_text=use_seg_ts,
                    without_timestamps=not use_seg_ts,
                    temperature=0.0,
                    repetition_penalty=1.14 if use_seg_ts else 1.16,
                    no_repeat_ngram_size=3,
                    log_prob_threshold=-1.0,
                    compression_ratio_threshold=2.0,
                    no_speech_threshold=0.6,
                    vad_filter=use_vad_filter
                )
                segments = list(segments_iter)

            if use_seg_ts:
                # Modo Alta Precisión en Paralelo: emitir cada sub-segmento con timestamp y diarización propios
                prev_sub_end = 0.0
                for seg in segments:
                    t = self._apply_glossary_postprocess(seg.text.strip())
                    if not t:
                        continue
                    comp_ratio = getattr(seg, "compression_ratio", 1.0)
                    no_speech = getattr(seg, "no_speech_prob", 0.0)
                    avg_lp = getattr(seg, "avg_logprob", -0.5)

                    if comp_ratio > 2.0 or no_speech > 0.75:
                        continue
                    word_count = len(re.findall(r"\w+", t))
                    if word_count <= 3 and (no_speech > 0.55 or avg_lp < -0.95):
                        continue
                    if _is_repetitive_hallucination(t):
                        continue
                    if t.lower() == self._last_emitted_text.get(src_key, "").lower():
                        continue

                    rel_s = max(0.0, float(getattr(seg, "start", 0.0)))
                    rel_e = max(rel_s, float(getattr(seg, "end", rel_s)))
                    seg_start = t_start + rel_s
                    seg_end = min(t_end, t_start + rel_e) if t_end > t_start else (t_start + rel_e)
                    if seg_end < seg_start:
                        seg_end = seg_start

                    if source_type == "pc":
                        s_idx = int(rel_s * self.sample_rate)
                        e_idx = min(len(conditioned_audio), int(rel_e * self.sample_rate))
                        seg_audio = conditioned_audio[s_idx:e_idx] if e_idx > s_idx else conditioned_audio
                        sub_gap = max(0.0, rel_s - prev_sub_end) if prev_sub_end > 0.0 else (gap_since_prev or pause_duration)
                        speaker = self.diarizer.identify_speaker(
                            seg_audio,
                            source_type="pc",
                            sample_rate=self.sample_rate,
                            pause_duration=sub_gap,
                            gap_since_prev=sub_gap
                        )
                    else:
                        speaker = self.diarizer.identify_speaker(
                            conditioned_audio,
                            source_type="mic",
                            sample_rate=self.sample_rate,
                            pause_duration=pause_duration,
                            gap_since_prev=gap_since_prev
                        )

                    prev_sub_end = rel_e
                    self._last_emitted_text[src_key] = t
                    if avg_lp > -0.85 and no_speech < 0.45:
                        self._last_context[src_key] = (self._last_context.get(src_key, "") + " " + t).strip()[-240:]

                    timestamp_str = datetime.now().strftime("%H:%M:%S")
                    if self.logger:
                        self.logger.log_entry(
                            timestamp_str=timestamp_str,
                            speaker=speaker,
                            text=t,
                            start_sec=seg_start,
                            end_sec=seg_end,
                            source_type=source_type
                        )
                    if self.on_transcript_ready:
                        try:
                            self.on_transcript_ready(timestamp_str, speaker, t, source_type, seg_start, seg_end)
                        except TypeError:
                            self.on_transcript_ready(timestamp_str, speaker, t, source_type)
                return

            speaker = self.diarizer.identify_speaker(
                conditioned_audio,
                source_type=source_type,
                sample_rate=self.sample_rate,
                pause_duration=pause_duration,
                gap_since_prev=gap_since_prev
            )

            text_list = []
            logprobs = []
            no_speech_probs = []
            for seg in segments:
                t = seg.text.strip()
                if not t:
                    continue
                comp_ratio = getattr(seg, "compression_ratio", 1.0)
                no_speech = getattr(seg, "no_speech_prob", 0.0)
                avg_lp = getattr(seg, "avg_logprob", -0.5)

                if comp_ratio > 2.0:
                    continue
                if no_speech > 0.75:
                    continue

                # Filtro endurecido contra alucinaciones en segmentos muy cortos (<= 3 palabras)
                word_count = len(re.findall(r"\w+", t))
                if word_count <= 3 and (no_speech > 0.55 or avg_lp < -0.95):
                    continue

                if _is_repetitive_hallucination(t):
                    continue
                text_list.append(t)
                logprobs.append(avg_lp)
                no_speech_probs.append(no_speech)

            if not text_list:
                return

            full_text = self._apply_glossary_postprocess(" ".join(text_list).strip())
            if _is_repetitive_hallucination(full_text):
                return
            if full_text.lower() == self._last_emitted_text.get(src_key, "").lower():
                return

            self._last_emitted_text[src_key] = full_text
            mean_logprob = sum(logprobs) / len(logprobs) if logprobs else -1.0
            max_no_speech = max(no_speech_probs) if no_speech_probs else 1.0
            if mean_logprob > -0.85 and max_no_speech < 0.45:
                self._last_context[src_key] = (self._last_context.get(src_key, "") + " " + full_text).strip()[-240:]

            timestamp_str = datetime.now().strftime("%H:%M:%S")

            if self.logger:
                self.logger.log_entry(
                    timestamp_str=timestamp_str,
                    speaker=speaker,
                    text=full_text,
                    start_sec=t_start,
                    end_sec=t_end,
                    source_type=source_type
                )

            if self.on_transcript_ready:
                try:
                    self.on_transcript_ready(timestamp_str, speaker, full_text, source_type, t_start, t_end)
                except TypeError:
                    self.on_transcript_ready(timestamp_str, speaker, full_text, source_type)

        except Exception as e:
            _log.warning("Error en _transcribe_chunk (fuente=%s): %s", source_type, e)

    # =========================================================================
    # FASE 2: REFINAMIENTO POST-REUNIÓN DE ARCHIVO WAV (ALTA PRECISIÓN)
    # =========================================================================
    @staticmethod
    def _format_range_timestamp(start_sec: float, end_sec: float) -> str:
        s_int = max(0, int(start_sec))
        e_int = max(s_int, int(end_sec))
        return f"[{s_int // 60:02d}:{s_int % 60:02d} ➔ {e_int // 60:02d}:{e_int % 60:02d}]"

    def retranscribe_wav_file(
        self,
        wav_path: str,
        model_size: Optional[str] = None,
        progress_callback: Optional[Callable[[int, str], None]] = None
    ) -> List[Dict[str, Any]]:
        """
        Re-transcribe un archivo WAV completo con mayor precisión (beam_size=5, vad_filter=True,
        contexto continuo):
        - Si el WAV es estéreo (2 canales): separa L = pc (diarizado Participante 1..N) y R = mic (user_label).
        - Si el WAV es mono (1 canal): procesa el canal único como 'pc'.
        - Deduplica posibles ecos entre mic y pc (±1.5s y similitud > 0.72).
        """
        def _report(pct: int, msg: str):
            if progress_callback:
                try:
                    progress_callback(pct, msg)
                except Exception as e:
                    _log.warning("Error en progress_callback: %s", e)

        if not wav_path or not os.path.exists(wav_path):
            raise FileNotFoundError(f"No se encontró el archivo WAV: {wav_path}")

        _report(5, "Leyendo archivo de audio WAV...")
        with wave.open(wav_path, "rb") as wf:
            n_channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            file_sr = wf.getframerate()
            n_frames = wf.getnframes()
            raw_bytes = wf.readframes(n_frames)

        if n_frames == 0 or not raw_bytes:
            _report(100, "El archivo de audio está vacío.")
            return []

        if sample_width == 2:
            samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0
        elif sample_width == 4:
            samples = np.frombuffer(raw_bytes, dtype=np.int32).astype(np.float32) / 2147483648.0
        else:
            samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0

        def _to_16k(arr: np.ndarray) -> np.ndarray:
            if file_sr == 16000 or len(arr) == 0:
                return arr.astype(np.float32)
            gcd = int(np.gcd(file_sr, 16000))
            return scipy_signal.resample_poly(arr, 16000 // gcd, file_sr // gcd).astype(np.float32)

        if n_channels >= 2:
            framed = samples.reshape(-1, n_channels)
            pc_audio = _to_16k(framed[:, 0])
            mic_audio: Optional[np.ndarray] = _to_16k(framed[:, 1])
        else:
            pc_audio = _to_16k(samples)
            mic_audio = None

        target_model = model_size or self.model_size
        use_existing = (
            self.whisper_model is not None
            and self.is_model_loaded
            and target_model == self.model_size
        )

        _report(15, f"Preparando modelo Whisper '{target_model}'...")
        if use_existing:
            model = self.whisper_model
        else:
            try:
                model = WhisperModel(
                    target_model,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=4,
                    num_workers=1,
                    local_files_only=True
                )
            except Exception:
                model = WhisperModel(
                    target_model,
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=4,
                    num_workers=1,
                    local_files_only=False
                )

        target_lang = None if self.language == "auto" else self.language
        initial_prompt = self._build_initial_prompt()
        hotwords = self._get_hotwords()
        base_clock = datetime.fromtimestamp(os.path.getmtime(wav_path))
        total_dur_sec = len(pc_audio) / 16000.0
        session_start_clock = base_clock - timedelta(seconds=total_dur_sec)

        pc_entries: List[Dict[str, Any]] = []
        mic_entries: List[Dict[str, Any]] = []

        def _transcribe_channel(
            chan_audio: np.ndarray,
            source_tag: str,
            pct_start: int,
            pct_end: int
        ) -> List[Dict[str, Any]]:
            if chan_audio is None or len(chan_audio) < 1600:
                return []
            if float(np.sqrt(np.mean(chan_audio ** 2))) < 0.0008:
                return []

            conditioned = self._condition_and_normalize_audio(chan_audio, source=source_tag)
            diarizer = AcousticSpeakerDiarizer(user_label=self.user_label) if source_tag == "pc" else None

            _report(pct_start, f"Transcribiendo canal {'PC' if source_tag == 'pc' else 'Micrófono'}...")
            segments, _ = model.transcribe(
                conditioned,
                beam_size=5,
                language=target_lang,
                initial_prompt=initial_prompt,
                hotwords=hotwords,
                condition_on_previous_text=True,
                vad_filter=True,
                temperature=0.0,
                repetition_penalty=1.12,
                no_repeat_ngram_size=3,
                log_prob_threshold=-1.0,
                compression_ratio_threshold=2.0,
                no_speech_threshold=0.6
            )

            results: List[Dict[str, Any]] = []
            prev_end = 0.0
            chan_dur = max(1.0, len(conditioned) / 16000.0)

            for seg in segments:
                txt = self._apply_glossary_postprocess(seg.text.strip())
                if not txt:
                    continue
                comp_ratio = getattr(seg, "compression_ratio", 1.0)
                no_speech = getattr(seg, "no_speech_prob", 0.0)
                avg_lp = getattr(seg, "avg_logprob", -0.5)
                if comp_ratio > 2.0 or no_speech > 0.75:
                    continue
                if len(re.findall(r"\w+", txt)) <= 3 and (no_speech > 0.55 or avg_lp < -0.95):
                    continue
                if _is_repetitive_hallucination(txt):
                    continue

                s_sec = max(0.0, float(getattr(seg, "start", 0.0)))
                e_sec = max(s_sec, float(getattr(seg, "end", s_sec)))

                if source_tag == "pc" and diarizer is not None:
                    s_idx = int(s_sec * 16000)
                    e_idx = min(len(conditioned), int(e_sec * 16000))
                    seg_audio = conditioned[s_idx:e_idx]
                    gap = max(0.0, s_sec - prev_end) if prev_end > 0.0 else 0.0
                    speaker = diarizer.identify_speaker(
                        seg_audio,
                        source_type="pc",
                        sample_rate=16000,
                        pause_duration=gap,
                        gap_since_prev=gap
                    )
                else:
                    speaker = self.user_label

                prev_end = e_sec
                seg_clock = (session_start_clock + timedelta(seconds=s_sec)).strftime("%H:%M:%S")
                results.append({
                    "timestamp": self._format_range_timestamp(s_sec, e_sec),
                    "start_sec": round(s_sec, 2),
                    "end_sec": round(e_sec, 2),
                    "speaker": speaker,
                    "source": source_tag,
                    "text": txt,
                    "clock_time": seg_clock
                })

                frac = min(1.0, e_sec / chan_dur)
                cur_pct = int(pct_start + frac * (pct_end - pct_start))
                _report(cur_pct, f"Transcribiendo {'PC' if source_tag == 'pc' else 'Micrófono'} ({int(frac * 100)}%)...")

            return results

        if mic_audio is not None:
            pc_entries = _transcribe_channel(pc_audio, "pc", 20, 56)
            mic_entries = _transcribe_channel(mic_audio, "mic", 56, 82)
        else:
            pc_entries = _transcribe_channel(pc_audio, "pc", 20, 82)

        if self.offline_diarization_enabled and pc_entries:
            _report(85, "Identificando hablantes con modelo neuronal offline...")
            try:
                neural_diarizer = OfflineNeuralDiarizer(distance_threshold=self.diarization_threshold)
                pc_entries = neural_diarizer.diarize_entries_with_audio(
                    entries=pc_entries,
                    pc_audio=pc_audio,
                    sample_rate=16000,
                    source_filter="pc",
                    label_prefix="Participante",
                )
            except Exception as d_err:
                _log.warning("Error en diarización neuronal durante refinamiento: %s", d_err)

        _report(92, "Deduplicando ecos y consolidando párrafos...")
        filtered_mic: List[Dict[str, Any]] = []
        for m_seg in mic_entries:
            m_start = m_seg["start_sec"]
            m_end = m_seg["end_sec"]
            m_txt = m_seg["text"].lower()
            is_echo = False
            for p_seg in pc_entries:
                if m_start <= p_seg["end_sec"] + 1.5 and m_end >= p_seg["start_sec"] - 1.5:
                    sim = difflib.SequenceMatcher(None, m_txt, p_seg["text"].lower()).ratio()
                    if sim > 0.72:
                        is_echo = True
                        break
            if not is_echo:
                filtered_mic.append(m_seg)

        combined = pc_entries + filtered_mic
        combined.sort(key=lambda item: (item["start_sec"], item["end_sec"]))
        combined = TranscriptManager.consolidate_entries(combined)

        _report(100, f"Transcripción refinada completada ({len(combined)} bloques).")
        return combined
