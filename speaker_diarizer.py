"""
Motor de Diarización e Identificación de Hablantes (100% Local en CPU).
Diferencia interlocutores de forma estable con histeresis anti-fragmentación.

Capacidades:
1. Micrófono local: por defecto asigna al usuario ('Tú'); si multi_local_mode=True,
   diferencia múltiples voces en sala ([Tú], [Local 2], etc.).
2. Audio remoto del PC (Teams/Meet/Zoom): diferencia [Participante 1], [Participante 2]
   con inercia temporal para no dividir a un mismo locutor en decenas de perfiles falsos.
"""

import os
import wave
import logging
import threading
import urllib.request
import numpy as np
from typing import Dict, Optional, List, Any
from scipy import signal as scipy_signal
from scipy.cluster.hierarchy import linkage, fcluster
from scipy.spatial.distance import pdist

_log = logging.getLogger(__name__)

CAMPP_MODEL_NAME = "wespeaker_en_voxceleb_CAM++_LM.onnx"
CAMPP_MODEL_URL = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/"
    "speaker-recongition-models/wespeaker_en_voxceleb_CAM++_LM.onnx"
)
_MIN_VALID_MODEL_BYTES = 1_000_000


def get_diarization_cache_dir() -> str:
    """Devuelve la ruta de caché local fuera del repositorio para modelos de diarización."""
    cache_dir = os.path.join(os.path.expanduser("~"), ".cache", "asistente_reunion", "diarization")
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir


class MeetingSpeakerDiarizer:
    def __init__(
        self,
        user_label: str = "Tú",
        max_speakers: int = 10,
        similarity_threshold: float = 0.70,
        multi_local_mode: bool = False
    ):
        self.user_label = user_label
        self.max_speakers = max_speakers
        self.similarity_threshold = similarity_threshold
        self.multi_local_mode = multi_local_mode

        # Hablantes frente al micrófono local
        self.local_speakers: Dict[int, Dict] = {}
        self.last_local_id: int = 1
        self.next_local_id: int = 1
        self._local_divergent_streak: int = 0

        # Hablantes remotos del PC (WASAPI Loopback)
        self.remote_speakers: Dict[int, Dict] = {}
        self.last_remote_id: int = 1
        self.next_remote_id: int = 1
        self._remote_divergent_streak: int = 0

        self.last_speaker_name: str = self.user_label

        # Precomputar banco de filtros Mel (20 filtros triangulares de 100 Hz a 4000 Hz)
        self.sample_rate = 16000
        self.n_mels = 20
        self.feature_dim = 44  # 20 mel mean + 20 mel std + 2 F0 stats + 2 spectral centroid stats
        self._filterbank = None
        self._filterbank_key = None

    def reset(self):
        """Reinicia los perfiles de todos los interlocutores para una nueva reunión."""
        self.local_speakers.clear()
        self.last_local_id = 1
        self.next_local_id = 1
        self._local_divergent_streak = 0

        self.remote_speakers.clear()
        self.last_remote_id = 1
        self.next_remote_id = 1
        self._remote_divergent_streak = 0

        self.last_speaker_name = self.user_label

    def set_user_label(self, label: str):
        self.user_label = label.strip() or "Tú"
        if 1 in self.local_speakers:
            self.local_speakers[1]["name"] = self.user_label

    def get_known_speakers(self) -> List[str]:
        names = []
        for spk in self.local_speakers.values():
            if spk["name"] not in names:
                names.append(spk["name"])
        for spk in self.remote_speakers.values():
            if spk["name"] not in names:
                names.append(spk["name"])
        if not names:
            names.append(self.user_label)
        return names

    def _get_mel_filterbank(self, n_freqs: int, sample_rate: int) -> np.ndarray:
        cache_key = (n_freqs, sample_rate)
        if self._filterbank is not None and self._filterbank_key == cache_key:
            return self._filterbank

        freqs = np.fft.rfftfreq((n_freqs - 1) * 2, 1.0 / sample_rate)
        low_mel = 2595.0 * np.log10(1.0 + 100.0 / 700.0)
        high_hz = min(4000.0, sample_rate / 2.0 - 50.0)
        high_mel = 2595.0 * np.log10(1.0 + high_hz / 700.0)
        mel_points = np.linspace(low_mel, high_mel, self.n_mels + 2)
        hz_points = 700.0 * (10.0 ** (mel_points / 2595.0) - 1.0)

        fb = np.zeros((self.n_mels, len(freqs)), dtype=np.float32)
        for i in range(self.n_mels):
            left, center, right = hz_points[i], hz_points[i + 1], hz_points[i + 2]
            fb[i] = np.maximum(0.0, np.minimum(
                (freqs - left) / (center - left + 1e-6),
                (right - freqs) / (right - center + 1e-6)
            ))

        self._filterbank = fb
        self._filterbank_key = cache_key
        return self._filterbank

    def extract_voiceprint(self, audio: np.ndarray, sample_rate: int = 16000) -> Optional[np.ndarray]:
        """
        Extrae un vector acústico discriminativo ligero en CPU (44 dims normalizado):
        - Tramas activas de 25ms (salto 10ms) con ventana Hann
        - Banco de 20 filtros triangulares log-mel (100 Hz – 4000 Hz): media + std normalizada (40 dims)
        - Estadísticas de tono fundamental F0 (media y std) + centroide espectral (media y std)
        """
        if len(audio) < int(sample_rate * 0.35):
            return None

        samples = audio.astype(np.float32)
        samples = samples - float(np.mean(samples))
        global_rms = float(np.sqrt(np.mean(samples ** 2)))
        if global_rms < 1e-4:
            return None

        # Limitar a 3.0 segundos para mantener inferencia ultra-ligera en CPU
        max_len = int(sample_rate * 3.0)
        analysis = samples[:max_len] if len(samples) > max_len else samples

        frame_len = max(64, int(sample_rate * 0.025))  # 25 ms (400 muestras @ 16kHz)
        hop_len = max(32, int(sample_rate * 0.010))    # 10 ms (160 muestras @ 16kHz)
        if len(analysis) < frame_len:
            return None

        n_fft = 1
        while n_fft < frame_len:
            n_fft <<= 1

        # Segmentación vectorizada en tramas solapadas
        all_frames = np.lib.stride_tricks.sliding_window_view(analysis, frame_len)[::hop_len]
        frame_rms = np.sqrt(np.mean(all_frames ** 2, axis=1))
        active_mask = frame_rms >= max(1e-4, global_rms * 0.25)
        active_frames = all_frames[active_mask]
        if len(active_frames) < 3:
            active_frames = all_frames

        window = np.hanning(frame_len).astype(np.float32)
        windowed = active_frames * window[None, :]
        mag = np.abs(np.fft.rfft(windowed, n=n_fft, axis=1)).astype(np.float32)

        fb = self._get_mel_filterbank(mag.shape[1], sample_rate)
        mel_energies = np.dot(mag, fb.T) + 1e-6
        log_mel = np.log(mel_energies)

        # Normalización cepstral por trama (remueve ganancia global y resalta timbre)
        log_mel_centered = log_mel - np.mean(log_mel, axis=1, keepdims=True)
        mel_mean = np.mean(log_mel_centered, axis=0)
        mel_std = np.std(log_mel_centered, axis=0)
        mel_std = mel_std - float(np.mean(mel_std))

        mean_norm = float(np.linalg.norm(mel_mean))
        if mean_norm > 1e-6:
            mel_mean = mel_mean / mean_norm
        std_norm = float(np.linalg.norm(mel_std))
        if std_norm > 1e-6:
            mel_std = (mel_std / std_norm) * 0.45

        # Estadísticas de centroide espectral sobre tramas activas
        freqs = np.fft.rfftfreq(n_fft, 1.0 / sample_rate).astype(np.float32)
        mag_sum = np.sum(mag, axis=1) + 1e-6
        centroids = np.sum(mag * freqs[None, :], axis=1) / mag_sum
        cent_mean_feat = float(np.clip((np.mean(centroids) - 1200.0) / 1500.0, -2.0, 2.0)) * 0.35
        cent_std_feat = float(np.clip(np.std(centroids) / 1500.0, 0.0, 2.0)) * 0.20

        # Estadísticas de tono fundamental F0 mediante autocorrelación en ventanas activas
        min_lag = max(1, int(sample_rate / 400))
        max_lag = int(sample_rate / 60)
        f0_win = max(1024, max_lag * 3)
        f0_values = []
        active_indices = np.flatnonzero(active_mask)
        if len(active_indices) == 0:
            active_indices = np.arange(len(all_frames))
        sample_positions = active_indices * hop_len + frame_len // 2
        if len(sample_positions) > 10:
            pick = np.linspace(0, len(sample_positions) - 1, 10, dtype=int)
            sample_positions = sample_positions[pick]

        for pos in sample_positions:
            s_idx = max(0, int(pos) - f0_win // 2)
            e_idx = min(len(analysis), s_idx + f0_win)
            seg = analysis[s_idx:e_idx]
            if len(seg) <= max_lag + 4:
                continue
            seg = seg - float(np.mean(seg))
            energy = float(np.dot(seg, seg))
            if energy < 1e-7:
                continue
            corr = np.correlate(seg, seg, mode="full")[len(seg) - 1 :]
            if len(corr) > max_lag:
                sub = corr[min_lag:max_lag]
                peak_idx = int(np.argmax(sub))
                if sub[peak_idx] > 0.25 * corr[0]:
                    pitch_lag = min_lag + peak_idx
                    f0_values.append(sample_rate / float(pitch_lag))

        if f0_values:
            f0_med = float(np.median(f0_values))
            f0_sd = float(np.std(f0_values))
        else:
            f0_med = 150.0
            f0_sd = 0.0

        f0_mean_feat = float(np.clip(np.log(np.clip(f0_med, 50.0, 500.0)) - 5.0, -1.5, 1.5)) * 0.65
        f0_std_feat = float(np.clip(f0_sd / 100.0, 0.0, 1.5)) * 0.20

        vec = np.concatenate([
            mel_mean,
            mel_std,
            np.array([f0_mean_feat, f0_std_feat, cent_mean_feat, cent_std_feat], dtype=np.float32)
        ]).astype(np.float32)

        norm = float(np.linalg.norm(vec))
        if norm > 1e-6:
            vec = vec / norm
        return vec

    def _cluster_speaker(
        self,
        voiceprint: Optional[np.ndarray],
        audio_len: int,
        sample_rate: int,
        speakers_dict: Dict[int, Dict],
        is_mic: bool,
        pause_duration: float
    ) -> str:
        last_id = self.last_local_id if is_mic else self.last_remote_id

        if voiceprint is None:
            if speakers_dict and last_id in speakers_dict:
                name = speakers_dict[last_id]["name"]
                self.last_speaker_name = name
                return name
            default_name = self.user_label if is_mic else f"Participante {last_id}"
            self.last_speaker_name = default_name
            return default_name

        # Primer hablante en este canal
        if not speakers_dict:
            first_name = self.user_label if is_mic else "Participante 1"
            speakers_dict[1] = {
                "name": first_name,
                "centroid": voiceprint,
                "count": 1
            }
            if is_mic:
                self.last_local_id = 1
                self.next_local_id = 2
                self._local_divergent_streak = 0
            else:
                self.last_remote_id = 1
                self.next_remote_id = 2
                self._remote_divergent_streak = 0

            self.last_speaker_name = first_name
            return first_name

        best_id = None
        best_sim = -1.0
        for spk_id, spk_data in speakers_dict.items():
            centroid = spk_data["centroid"]
            if len(centroid) != len(voiceprint):
                continue
            sim = float(np.dot(voiceprint, centroid))
            if sim > best_sim:
                best_sim = sim
                best_id = spk_id

        # Coincide con hablante conocido
        active_threshold = 0.85 if (is_mic and self.multi_local_mode) else self.similarity_threshold
        if best_sim >= active_threshold and best_id is not None:
            spk = speakers_dict[best_id]
            alpha = min(0.2, 1.0 / (spk["count"] + 1))
            new_centroid = (1.0 - alpha) * spk["centroid"] + alpha * voiceprint
            new_norm = np.linalg.norm(new_centroid)
            if new_norm > 1e-6:
                spk["centroid"] = new_centroid / new_norm
            spk["count"] += 1

            if is_mic:
                self.last_local_id = best_id
                self._local_divergent_streak = 0
            else:
                self.last_remote_id = best_id
                self._remote_divergent_streak = 0

            self.last_speaker_name = spk["name"]
            return spk["name"]

        # Histeresis e inercia para canal remoto ('pc') para evitar falsos Participante 2..10
        if not is_mic:
            self._remote_divergent_streak += 1
            is_long_clear_turn = (audio_len >= sample_rate * 1.2) and (pause_duration >= 0.30)
            allow_new = is_long_clear_turn and (
                (self._remote_divergent_streak >= 2 and best_sim < self.similarity_threshold)
                or (best_sim < 0.55 and pause_duration >= 0.30)
            )
            if not allow_new:
                fallback_spk = speakers_dict.get(last_id) or speakers_dict.get(1)
                self.last_speaker_name = fallback_spk["name"]
                return fallback_spk["name"]
            self._remote_divergent_streak = 0

        # Nuevo hablante confirmado
        if is_mic:
            new_id = self.next_local_id
            if len(speakers_dict) < self.max_speakers:
                self.next_local_id += 1
            else:
                new_id = max(1, (self.last_local_id % self.max_speakers) + 1)
            new_name = f"Local {new_id}"
            self.last_local_id = new_id
            self._local_divergent_streak = 0
        else:
            new_id = self.next_remote_id
            if len(speakers_dict) < self.max_speakers:
                self.next_remote_id += 1
            else:
                new_id = max(1, (self.last_remote_id % self.max_speakers) + 1)
            new_name = f"Participante {new_id}"
            self.last_remote_id = new_id

        speakers_dict[new_id] = {
            "name": new_name,
            "centroid": voiceprint,
            "count": 1
        }
        self.last_speaker_name = new_name
        return new_name

    def identify_speaker(
        self,
        audio: np.ndarray,
        source_type: str = "pc",
        sample_rate: int = 16000,
        pause_duration: float = 0.0,
        gap_since_prev: Optional[float] = None
    ) -> str:
        """
        Determina quién está hablando:
        - Si viene del micrófono y multi_local_mode=False: asigna siempre al usuario ('Tú').
        - Si viene del PC: aplica clustering con inercia entre Participante 1, Participante 2, etc.
        """
        is_mic = (source_type == "mic")
        if is_mic and not self.multi_local_mode:
            if 1 not in self.local_speakers:
                self.local_speakers[1] = {
                    "name": self.user_label,
                    "centroid": np.zeros(self.feature_dim, dtype=np.float32),
                    "count": 1
                }
            self.last_speaker_name = self.user_label
            return self.user_label

        effective_pause = gap_since_prev if gap_since_prev is not None else pause_duration
        voiceprint = self.extract_voiceprint(audio, sample_rate)
        target_dict = self.local_speakers if is_mic else self.remote_speakers
        return self._cluster_speaker(
            voiceprint=voiceprint,
            audio_len=len(audio),
            sample_rate=sample_rate,
            speakers_dict=target_dict,
            is_mic=is_mic,
            pause_duration=effective_pause
        )


# Alias semántico para uso en refinamiento post-reunión
AcousticSpeakerDiarizer = MeetingSpeakerDiarizer


class OfflineNeuralDiarizer:
    """
    Motor de Diarización Neuronal Offline post-sesión (100% CPU, sin tokens):
    - Extrae embeddings de hablante (512 dims) mediante `wespeaker_en_voxceleb_CAM++_LM.onnx`
      con `sherpa_onnx.SpeakerEmbeddingExtractor`.
    - Agrupa hablantes mediante clustering aglomerativo jerárquico (distancia coseno + average linkage),
      anclado en segmentos claros (`>= min_anchor_sec`), con absorción de micro-clusters,
      asignación temporal de segmentos cortos y suavizado anti-parpadeo A-B-A.
    - Incluye fallback automático a `MeetingSpeakerDiarizer.extract_voiceprint` si `sherpa_onnx`
      no está disponible o no se puede descargar/cargar el modelo ONNX.
    """

    def __init__(
        self,
        distance_threshold: float = 0.58,
        min_anchor_sec: float = 1.6,
        num_threads: int = 4,
        auto_download: bool = True,
        model_path: Optional[str] = None,
    ):
        self.distance_threshold = float(distance_threshold)
        self.min_anchor_sec = float(min_anchor_sec)
        self.num_threads = max(1, int(num_threads))
        self.auto_download = bool(auto_download)
        self.model_path = model_path or os.path.join(get_diarization_cache_dir(), CAMPP_MODEL_NAME)

        self._extractor: Any = None
        self._extractor_lock = threading.Lock()
        self._extractor_failed = False
        self._fallback_diarizer: Optional[MeetingSpeakerDiarizer] = None

    def _ensure_model_file(self) -> Optional[str]:
        if os.path.exists(self.model_path) and os.path.getsize(self.model_path) >= _MIN_VALID_MODEL_BYTES:
            return self.model_path
        if not self.auto_download:
            return None

        os.makedirs(os.path.dirname(self.model_path), exist_ok=True)
        tmp_path = f"{self.model_path}.tmp"
        try:
            _log.info("Descargando modelo neuronal de diarización (%s)...", CAMPP_MODEL_NAME)
            urllib.request.urlretrieve(CAMPP_MODEL_URL, tmp_path)
            if os.path.exists(tmp_path) and os.path.getsize(tmp_path) >= _MIN_VALID_MODEL_BYTES:
                os.replace(tmp_path, self.model_path)
                _log.info("Modelo CAM++_LM guardado en caché: %s", self.model_path)
                return self.model_path
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception as e:
            _log.warning("No se pudo descargar %s (se usará fallback acústico): %s", CAMPP_MODEL_NAME, e)
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
        return None

    def _get_extractor(self) -> Any:
        if self._extractor is not None:
            return self._extractor
        if self._extractor_failed:
            return None

        with self._extractor_lock:
            if self._extractor is not None:
                return self._extractor
            if self._extractor_failed:
                return None
            try:
                import sherpa_onnx  # type: ignore

                model_file = self._ensure_model_file()
                if not model_file:
                    self._extractor_failed = True
                    return None

                cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
                    model=model_file,
                    num_threads=self.num_threads,
                    debug=False,
                    provider="cpu",
                )
                self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
                return self._extractor
            except Exception as e:
                _log.warning("No se pudo inicializar sherpa_onnx.SpeakerEmbeddingExtractor: %s", e)
                self._extractor_failed = True
                return None

    def extract_embedding(self, audio: np.ndarray, sample_rate: int = 16000) -> Optional[np.ndarray]:
        """Extrae un embedding L2-normalizado de 512 dims (o fallback 44 dims si ONNX no está disponible)."""
        if audio is None or len(audio) < int(0.25 * sample_rate):
            return None

        samples = np.asarray(audio, dtype=np.float32)
        if samples.ndim > 1:
            samples = np.mean(samples, axis=1)
        rms = float(np.sqrt(np.mean(samples ** 2)))
        if rms < 1e-4:
            return None

        if sample_rate != 16000:
            gcd = int(np.gcd(sample_rate, 16000))
            samples = scipy_signal.resample_poly(samples, 16000 // gcd, sample_rate // gcd).astype(np.float32)
            sample_rate = 16000

        # Limitar a máximo 8s activos para acelerar y estabilizar segmentos largos
        max_len = int(8.0 * sample_rate)
        if len(samples) > max_len:
            samples = samples[:max_len]
        samples = np.ascontiguousarray(samples, dtype=np.float32)

        extractor = self._get_extractor()
        if extractor is not None:
            try:
                with self._extractor_lock:
                    stream = extractor.create_stream()
                    stream.accept_waveform(sample_rate=sample_rate, waveform=samples)
                    stream.input_finished()
                    if extractor.is_ready(stream):
                        vec = np.asarray(extractor.compute(stream), dtype=np.float32)
                        norm = float(np.linalg.norm(vec))
                        if norm > 1e-6:
                            return (vec / norm).astype(np.float32)
            except Exception as e:
                _log.debug("Fallo extrayendo embedding CAM++: %s", e)

        if self._fallback_diarizer is None:
            self._fallback_diarizer = MeetingSpeakerDiarizer()
        return self._fallback_diarizer.extract_voiceprint(samples, sample_rate=sample_rate)

    @staticmethod
    def cluster_embeddings(
        embeddings: List[Optional[np.ndarray]],
        durations: List[float],
        gaps: List[float],
        distance_threshold: float = 0.58,
        min_anchor_sec: float = 1.6,
    ) -> List[int]:
        """
        Agrupa una secuencia cronológica de embeddings en IDs de hablante (1..K)
        en estricto orden de primera aparición:
        1. Clustering jerárquico aglomerativo sobre segmentos ancla (>= min_anchor_sec).
        2. Absorción de micro-clusters (1 solo clip < 4.5s) cuando existen >= 2 hablantes principales.
        3. Asignación de segmentos cortos / sin embedding con bono de continuidad (+0.10 si gap <= 1.0s).
        4. Suavizado anti-parpadeo A-B-A en turnos cortos (< 1.8s) rodeados del mismo hablante.
        """
        n = len(embeddings)
        if n == 0:
            return []
        if n == 1:
            return [1]

        valid_indices = [i for i, e in enumerate(embeddings) if e is not None]
        if not valid_indices:
            return [1] * n

        anchor_indices = [i for i in valid_indices if durations[i] >= min_anchor_sec]
        if len(anchor_indices) < 2:
            anchor_indices = valid_indices

        if len(anchor_indices) == 1:
            raw_anchor_labels = np.array([1], dtype=int)
        else:
            E_anchor = np.stack([embeddings[i] for i in anchor_indices]).astype(np.float32)
            # Evitar NaNs si algún vector tiene norma cero
            norms = np.linalg.norm(E_anchor, axis=1, keepdims=True)
            E_anchor = E_anchor / np.maximum(norms, 1e-6)
            dists = pdist(E_anchor, metric="cosine")
            dists = np.nan_to_num(dists, nan=1.0, posinf=1.0, neginf=0.0)
            dists = np.clip(dists, 0.0, 2.0)
            Z = linkage(dists, method="average")
            raw_anchor_labels = fcluster(Z, t=distance_threshold, criterion="distance")

        # Estadísticas por cluster de anclas
        clusters: Dict[int, Dict[str, Any]] = {}
        for pos, seg_idx in enumerate(anchor_indices):
            cid = int(raw_anchor_labels[pos])
            if cid not in clusters:
                clusters[cid] = {"indices": [], "dur": 0.0, "vecs": []}
            clusters[cid]["indices"].append(seg_idx)
            clusters[cid]["dur"] += float(durations[seg_idx])
            clusters[cid]["vecs"].append(embeddings[seg_idx])

        def _compute_centroid(vecs: List[np.ndarray]) -> np.ndarray:
            c = np.mean(np.stack(vecs), axis=0).astype(np.float32)
            cn = float(np.linalg.norm(c))
            return (c / cn) if cn > 1e-6 else c

        for cdata in clusters.values():
            cdata["centroid"] = _compute_centroid(cdata["vecs"])

        # Absorber micro-clusters aislados cuando hay >= 2 hablantes principales
        major_ids = [
            cid for cid, cdata in clusters.items()
            if len(cdata["indices"]) >= 2 or cdata["dur"] >= 5.0
        ]
        if len(major_ids) >= 2:
            micro_ids = [
                cid for cid, cdata in list(clusters.items())
                if len(cdata["indices"]) == 1 and cdata["dur"] < 4.5
            ]
            for m_cid in micro_ids:
                m_data = clusters.get(m_cid)
                if not m_data:
                    continue
                m_cent = m_data["centroid"]
                best_major = None
                best_sim = -1.0
                for maj_id in major_ids:
                    sim = float(np.dot(m_cent, clusters[maj_id]["centroid"]))
                    if sim > best_sim:
                        best_sim = sim
                        best_major = maj_id
                if best_major is not None and best_sim >= 0.28:
                    clusters[best_major]["indices"].extend(m_data["indices"])
                    clusters[best_major]["dur"] += m_data["dur"]
                    clusters[best_major]["vecs"].extend(m_data["vecs"])
                    clusters[best_major]["centroid"] = _compute_centroid(clusters[best_major]["vecs"])
                    del clusters[m_cid]

        # Asignar todas las anclas consolidadas
        assigned: List[Optional[int]] = [None] * n
        for cid, cdata in clusters.items():
            for seg_idx in cdata["indices"]:
                assigned[seg_idx] = cid

        # Asignar segmentos no-ancla o sin embedding
        centroids = {cid: cdata["centroid"] for cid, cdata in clusters.items()}
        prev_cid: Optional[int] = None
        for i in range(n):
            if assigned[i] is not None:
                prev_cid = assigned[i]
                continue
            vec = embeddings[i]
            if vec is not None and centroids:
                best_cid = None
                best_score = -2.0
                for cid, cent in centroids.items():
                    score = float(np.dot(vec, cent))
                    if prev_cid == cid and gaps[i] <= 1.0:
                        score += 0.10
                    if score > best_score:
                        best_score = score
                        best_cid = cid
                assigned[i] = best_cid
                prev_cid = best_cid
            elif prev_cid is not None:
                assigned[i] = prev_cid

        # Rellenar el inicio si los primeros no tenían embedding
        first_valid = next((c for c in assigned if c is not None), 1)
        final_cids: List[int] = [c if c is not None else first_valid for c in assigned]

        # Suavizado anti-parpadeo A-B-A para turnos breves (< 1.8s) pegados a un mismo hablante
        for i in range(1, n - 1):
            if (
                durations[i] < 1.8
                and final_cids[i - 1] == final_cids[i + 1]
                and final_cids[i] != final_cids[i - 1]
                and gaps[i] <= 1.0
                and gaps[i + 1] <= 1.0
            ):
                final_cids[i] = final_cids[i - 1]

        # Renumerar clusters en orden de primera aparición (1, 2, 3...)
        remap: Dict[int, int] = {}
        renumbered: List[int] = []
        for cid in final_cids:
            if cid not in remap:
                remap[cid] = len(remap) + 1
            renumbered.append(remap[cid])
        return renumbered

    def diarize_entries_with_audio(
        self,
        entries: List[Dict[str, Any]],
        pc_audio: np.ndarray,
        sample_rate: int = 16000,
        source_filter: str = "pc",
        label_prefix: str = "Participante",
    ) -> List[Dict[str, Any]]:
        """
        Re-etiqueta únicamente las entradas cuyo `source == source_filter` (por defecto `"pc"`),
        preservando intactas las entradas locales (`source == "mic"`).
        """
        updated = [dict(e) for e in (entries or [])]
        target_indices = [
            idx for idx, e in enumerate(updated)
            if (e.get("source") or "pc") == source_filter
        ]
        if not target_indices or pc_audio is None or len(pc_audio) == 0:
            return updated

        if len(target_indices) == 1:
            updated[target_indices[0]]["speaker"] = f"{label_prefix} 1"
            return updated

        total_audio_sec = len(pc_audio) / float(sample_rate)
        embeddings: List[Optional[np.ndarray]] = []
        durations: List[float] = []
        gaps: List[float] = []
        prev_end = 0.0

        for pos, idx in enumerate(target_indices):
            e = updated[idx]
            s_sec = max(0.0, float(e.get("start_sec", e.get("start", 0.0)) or 0.0))
            e_sec = max(s_sec, float(e.get("end_sec", e.get("end", s_sec)) or s_sec))
            dur = max(0.0, e_sec - s_sec)
            gap = max(0.0, s_sec - prev_end) if pos > 0 else 0.0
            prev_end = max(prev_end, e_sec)

            s_idx = int(min(total_audio_sec, s_sec) * sample_rate)
            e_idx = int(min(total_audio_sec, e_sec) * sample_rate)
            clip = pc_audio[s_idx:e_idx] if e_idx > s_idx else np.array([], dtype=np.float32)

            emb = self.extract_embedding(clip, sample_rate=sample_rate)
            embeddings.append(emb)
            durations.append(dur)
            gaps.append(gap)

        speaker_ids = self.cluster_embeddings(
            embeddings=embeddings,
            durations=durations,
            gaps=gaps,
            distance_threshold=self.distance_threshold,
            min_anchor_sec=self.min_anchor_sec,
        )

        for idx, spk_num in zip(target_indices, speaker_ids):
            updated[idx]["speaker"] = f"{label_prefix} {spk_num}"

        return updated

    def diarize_entries_from_wav(
        self,
        entries: List[Dict[str, Any]],
        wav_path: str,
        channel: int = 0,
        source_filter: str = "pc",
        label_prefix: str = "Participante",
    ) -> List[Dict[str, Any]]:
        """Lee un canal del archivo WAV de la sesión y re-etiqueta los hablantes de forma offline."""
        if not wav_path or not os.path.exists(wav_path) or os.path.getsize(wav_path) <= 44:
            return [dict(e) for e in (entries or [])]

        with wave.open(wav_path, "rb") as wf:
            n_channels = wf.getnchannels()
            sample_width = wf.getsampwidth()
            file_sr = wf.getframerate()
            n_frames = wf.getnframes()
            raw_bytes = wf.readframes(n_frames)

        if n_frames == 0 or not raw_bytes:
            return [dict(e) for e in (entries or [])]

        if sample_width == 4:
            samples = np.frombuffer(raw_bytes, dtype=np.int32).astype(np.float32) / 2147483648.0
        else:
            samples = np.frombuffer(raw_bytes, dtype=np.int16).astype(np.float32) / 32768.0

        if n_channels >= 2:
            ch_idx = min(max(0, channel), n_channels - 1)
            chan_audio = samples.reshape(-1, n_channels)[:, ch_idx]
        else:
            chan_audio = samples

        if file_sr != 16000 and len(chan_audio) > 0:
            gcd = int(np.gcd(file_sr, 16000))
            chan_audio = scipy_signal.resample_poly(chan_audio, 16000 // gcd, file_sr // gcd).astype(np.float32)
            file_sr = 16000

        return self.diarize_entries_with_audio(
            entries=entries,
            pc_audio=chan_audio,
            sample_rate=file_sr,
            source_filter=source_filter,
            label_prefix=label_prefix,
        )
