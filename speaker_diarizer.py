"""
Motor de Diarización e Identificación de Hablantes (100% Local en CPU).
Diferencia interlocutores de forma estable con histeresis anti-fragmentación.

Capacidades:
1. Micrófono local: por defecto asigna al usuario ('Tú'); si multi_local_mode=True,
   diferencia múltiples voces en sala ([Tú], [Local 2], etc.).
2. Audio remoto del PC (Teams/Meet/Zoom): diferencia [Participante 1], [Participante 2]
   con inercia temporal para no dividir a un mismo locutor en decenas de perfiles falsos.
"""

import numpy as np
from typing import Dict, Optional, List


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
