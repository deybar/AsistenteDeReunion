"""
Gestor de Transcripción y Registro Continuo Dual (Markdown .md + Timeline .json + .txt).
Mantiene la trazabilidad milimétrica de audio y tiempo relativo de cada interlocutor,
sincroniza con el archivo de audio maestro .wav y anexa la minuta ejecutiva estructurada.
"""

import os
import re
import time
import json
import difflib
import threading
from datetime import datetime
from typing import Optional, List, Dict, Any, Tuple
from meeting_agent import MeetingInsightsAgent

_SENTENCE_END_RE = re.compile(r"""[.?!…]["'”’)\]]*\s*$""")
_CLAUSE_END_RE = re.compile(r"""[,;]["'”’)\]]*\s*$""")


class TranscriptManager:
    def __init__(
        self,
        base_dir: str = "reuniones",
        auto_create_session: bool = True,
        save_dir: Optional[str] = None
    ):
        effective_dir = save_dir if save_dir is not None else base_dir
        self.base_dir = os.path.abspath(effective_dir)
        self.current_filepath: Optional[str] = None
        self.current_md_path: Optional[str] = None
        self.current_json_path: Optional[str] = None
        self.current_wav_path: Optional[str] = None
        self.current_audio_path: Optional[str] = None
        self.current_txt_path: Optional[str] = None
        self.session_id: str = ""
        self.start_iso_time: str = ""

        self._lock = threading.Lock()

        # Registro en memoria estructurado de intervenciones con timestamps relativos
        self.entries: List[Dict[str, Any]] = []
        self._last_speaker: Optional[str] = None
        self._last_time: float = 0.0
        self._is_finalized: bool = False
        self._last_report: Optional[Dict[str, Any]] = None

        self._ensure_dir()
        if auto_create_session:
            self._init_session_files()

    def _ensure_dir(self):
        if not os.path.exists(self.base_dir):
            try:
                os.makedirs(self.base_dir, exist_ok=True)
            except Exception as e:
                print(f"[ERROR] No se pudo crear carpeta de reuniones: {e}")

    @staticmethod
    def format_offset(seconds: float) -> str:
        """Formatea segundos en MM:SS o HH:MM:SS."""
        secs = int(max(0.0, seconds))
        h = secs // 3600
        m = (secs % 3600) // 60
        s = secs % 60
        if h > 0:
            return f"{h:02d}:{m:02d}:{s:02d}"
        return f"{m:02d}:{s:02d}"

    def _active_audio_name(self) -> str:
        target = self.current_audio_path or self.current_wav_path
        if target:
            return os.path.basename(target)
        return f"{self.session_id}.wav"

    def _build_md_header(self, status: str = "en_grabacion") -> str:
        audio_name = self._active_audio_name()
        return (
            f"---\n"
            f"session_id: \"{self.session_id}\"\n"
            f"date: \"{self.start_iso_time}\"\n"
            f"audio_file: \"{audio_name}\"\n"
            f"timeline_file: \"{self.session_id}.json\"\n"
            f"type: \"reunion_transcripcion_local\"\n"
            f"status: \"{status}\"\n"
            f"---\n\n"
            f"# 🎙️ Transcripción y Minuta de Reunión Local\n\n"
            f"> **Inicio de sesión:** `{self.start_iso_time}`  \n"
            f"> **Audio sincronizado:** `{audio_name}`  \n"
            f"> **Privacidad:** `100% Offline / Local en PC (Sin Nube)`\n\n"
            f"---\n\n"
            f"## 💬 Registro de Diálogo en Tiempo Real\n\n"
        )

    def _build_txt_header(self) -> str:
        sep = "=" * 76
        audio_name = self._active_audio_name()
        return (
            f"{sep}\n"
            f"   ASISTENTE DE REUNIÓN LOCAL - TRANSCRIPCIÓN Y NOTAS CONFIDENCIALES\n"
            f"   Inicio de sesión: {self.start_iso_time}\n"
            f"   Archivo de Audio: {audio_name}\n"
            f"   Modo: 100% Offline / Privado (Local en PC)\n"
            f"{sep}\n\n"
        )

    def _init_session_files(self):
        self._ensure_dir()
        self.entries.clear()
        self._is_finalized = False
        self._last_report = None
        self._last_speaker = None
        self._last_time = 0.0

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.session_id = f"reunion_{timestamp}"
        self.start_iso_time = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

        # Nombres de archivos sincronizados de la sesión
        self.current_wav_path = os.path.join(self.base_dir, f"{self.session_id}.wav")
        self.current_audio_path = self.current_wav_path
        self.current_md_path = os.path.join(self.base_dir, f"{self.session_id}.md")
        self.current_json_path = os.path.join(self.base_dir, f"{self.session_id}.json")
        self.current_txt_path = os.path.join(self.base_dir, f"{self.session_id}.txt")
        self.current_filepath = self.current_md_path  # Formato principal

        # 1. Encabezado Markdown con Frontmatter YAML estructurado
        try:
            with open(self.current_md_path, "w", encoding="utf-8") as f:
                f.write(self._build_md_header())
        except Exception as e:
            print(f"[ERROR] Al inicializar archivo .md de reunión: {e}")

        # 2. Encabezado legacy .txt
        try:
            with open(self.current_txt_path, "w", encoding="utf-8") as f:
                f.write(self._build_txt_header())
        except Exception as e:
            print(f"[ERROR] Al inicializar archivo .txt de reunión: {e}")

    def has_active_session(self) -> bool:
        """Indica si ya se inicializó una sesión activa en disco."""
        with self._lock:
            return bool(self.session_id and self.current_md_path)

    def start_new_session(self) -> str:
        """Crea una nueva sesión limpia (.md, .txt, rutas .wav/.json) y reinicia el estado."""
        with self._lock:
            self._init_session_files()
            return self.current_md_path

    def new_session(self) -> str:
        """Alias compatible con sesiones anteriores; inicia una nueva reunión limpia."""
        return self.start_new_session()

    def _format_entries_for_files(self) -> Tuple[str, str]:
        """Genera el cuerpo completo en formato Markdown y TXT a partir de self.entries."""
        md_parts: List[str] = []
        txt_parts: List[str] = []
        for entry in self.entries:
            time_range_str = entry.get("time_range", "00:00 ➔ 00:00")
            clock_time = entry.get("clock_time", "")
            speaker = entry.get("speaker", "Participante")
            source_type = entry.get("source", "pc")
            clean_text = entry.get("text", "").strip()
            if not clean_text:
                continue
            speaker_icon = "🎙️" if source_type == "mic" else "🔊"
            md_parts.append(f"> **[{time_range_str}] {speaker_icon} {speaker}:**  \n> {clean_text}\n>\n")
            txt_parts.append(f"[{time_range_str}] [{clock_time}] [{speaker}]\n{clean_text}\n\n")
        return "".join(md_parts), "".join(txt_parts)

    def _write_json_unlocked(
        self,
        audio_metadata: Optional[Dict[str, Any]] = None,
        report: Optional[Dict[str, Any]] = None
    ):
        if not self.current_json_path:
            return
        duration_sec = audio_metadata.get("duration_seconds", 0.0) if audio_metadata else 0.0
        duration_fmt = audio_metadata.get("duration_formatted", "00:00:00") if audio_metadata else "00:00:00"
        distinct_speakers = sorted(list(set(e["speaker"] for e in self.entries if e.get("speaker"))))
        active_audio = self.current_audio_path or self.current_wav_path
        json_payload = {
            "session_id": self.session_id,
            "title": "Sesión de Trabajo y Reunión Local",
            "date": self.start_iso_time,
            "audio_file": os.path.basename(active_audio) if active_audio else "",
            "markdown_file": os.path.basename(self.current_md_path) if self.current_md_path else "",
            "duration_seconds": duration_sec,
            "duration_formatted": duration_fmt,
            "speakers": distinct_speakers,
            "total_segments": len(self.entries),
            "segments": self.entries,
            "summary": report if report is not None else self._last_report
        }
        try:
            with open(self.current_json_path, "w", encoding="utf-8") as f:
                json.dump(json_payload, f, ensure_ascii=False, indent=2)
        except Exception as e:
            print(f"[ERROR] Al guardar archivo JSON sincronizado: {e}")

    def save_json(self, audio_metadata: Optional[Dict[str, Any]] = None):
        """Guarda el estado actual de la transcripción en el archivo .json de la sesión."""
        with self._lock:
            if not self.current_json_path:
                return
            self._write_json_unlocked(audio_metadata=audio_metadata)

    def log_entry(
        self,
        timestamp_str: str,
        speaker: str,
        text: str,
        start_sec: float = 0.0,
        end_sec: float = 0.0,
        source_type: str = "pc"
    ):
        """
        Registra una intervención con doble trazabilidad:
        1. Desplazamiento relativo respecto al audio [MM:SS -> MM:SS] (para el reproductor/frontend).
        2. Hora del reloj de pared [HH:MM:SS].
        """
        if not text or not text.strip():
            return
        clean_text = text.strip()

        with self._lock:
            if not self.current_md_path or not os.path.exists(self.current_md_path):
                self._init_session_files()

            start_fmt = self.format_offset(start_sec)
            end_fmt = self.format_offset(end_sec)
            time_range_str = f"{start_fmt} ➔ {end_fmt}"

            # 1. Guardar en memoria estructurada (para JSON y Agente)
            entry_obj = {
                "id": len(self.entries) + 1,
                "start": round(start_sec, 2),
                "end": round(end_sec, 2),
                "start_sec": round(start_sec, 2),
                "end_sec": round(end_sec, 2),
                "time_range": time_range_str,
                "clock_time": timestamp_str,
                "timestamp": timestamp_str,
                "speaker": speaker,
                "source": source_type,
                "text": clean_text
            }
            self.entries.append(entry_obj)

            # Icono distintivo por canal
            speaker_icon = "🎙️" if source_type == "mic" else "🔊"

            # 2. Formato Markdown enriquecido
            now = time.time()
            if self._last_speaker == speaker and (now - self._last_time < 4.0):
                md_entry = f"> {clean_text}\n>\n"
                txt_entry = f"{clean_text}\n\n"
            else:
                md_entry = f"> **[{time_range_str}] {speaker_icon} {speaker}:**  \n> {clean_text}\n>\n"
                txt_entry = f"[{time_range_str}] [{timestamp_str}] [{speaker}]\n{clean_text}\n\n"
                self._last_speaker = speaker

            self._last_time = now

            # Escribir en Markdown (.md)
            try:
                with open(self.current_md_path, "a", encoding="utf-8") as f:
                    f.write(md_entry)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al escribir en archivo Markdown de reunión: {e}")

            # Escribir en Legacy TXT (.txt)
            try:
                with open(self.current_txt_path, "a", encoding="utf-8") as f:
                    f.write(txt_entry)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al escribir en archivo TXT de reunión: {e}")

    def replace_entries(self, new_entries: List[Dict[str, Any]], consolidate: bool = False):
        """
        Reemplaza todas las entradas de la sesión (ej. tras refinamiento post-reunión)
        y reescribe limpiamente los archivos .md, .txt y .json.
        """
        with self._lock:
            if not self.current_md_path:
                self._init_session_files()

            normalized: List[Dict[str, Any]] = []
            default_clock = datetime.now().strftime("%H:%M:%S")
            for item in (new_entries or []):
                text = (item.get("text") or "").strip()
                if not text:
                    continue
                start_sec = float(item.get("start_sec", item.get("start", 0.0)) or 0.0)
                end_sec = float(item.get("end_sec", item.get("end", 0.0)) or 0.0)
                start_fmt = self.format_offset(start_sec)
                end_fmt = self.format_offset(end_sec)
                time_range_str = item.get("time_range") or f"{start_fmt} ➔ {end_fmt}"
                clock_time = item.get("clock_time") or item.get("timestamp") or default_clock
                speaker = item.get("speaker") or "Participante"
                source = item.get("source") or ("mic" if "Tú" in speaker else "pc")

                normalized.append({
                    "id": len(normalized) + 1,
                    "start": round(start_sec, 2),
                    "end": round(end_sec, 2),
                    "start_sec": round(start_sec, 2),
                    "end_sec": round(end_sec, 2),
                    "time_range": time_range_str,
                    "clock_time": clock_time,
                    "timestamp": clock_time,
                    "speaker": speaker,
                    "source": source,
                    "text": text
                })

            if consolidate and normalized:
                normalized = self.consolidate_entries(normalized)

            self.entries = normalized
            self._is_finalized = False
            self._last_report = None
            self._last_speaker = normalized[-1]["speaker"] if normalized else None
            self._last_time = time.time()

            md_body, txt_body = self._format_entries_for_files()

            try:
                with open(self.current_md_path, "w", encoding="utf-8") as f:
                    f.write(self._build_md_header(status="refinado"))
                    f.write(md_body)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al reescribir archivo Markdown refinado: {e}")

            try:
                with open(self.current_txt_path, "w", encoding="utf-8") as f:
                    f.write(self._build_txt_header())
                    f.write(txt_body)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al reescribir archivo TXT refinado: {e}")

            self._write_json_unlocked()

    @staticmethod
    def consolidate_entries(
        entries: List[Dict[str, Any]],
        max_pause_gap: float = 4.0,
        target_block_sec: float = 35.0,
        target_block_words: int = 75,
        hard_max_sec: float = 110.0,
        hard_max_words: int = 220,
    ) -> List[Dict[str, Any]]:
        """
        Une segmentos consecutivos del mismo hablante y canal en párrafos continuos
        con ventana de tiempo completa [MM:SS ➔ MM:SS].
        Solo corta intervenciones largas cuando termina una oración (o supera el tope de seguridad).
        """
        if not entries:
            return []

        ordered = sorted(
            [dict(e) for e in entries if (e.get("text") or "").strip()],
            key=lambda item: (
                float(item.get("start_sec", item.get("start", 0.0)) or 0.0),
                float(item.get("end_sec", item.get("end", 0.0)) or 0.0),
            ),
        )
        if not ordered:
            return []

        consolidated: List[Dict[str, Any]] = []
        current: Optional[Dict[str, Any]] = None

        for raw in ordered:
            clean_txt = re.sub(r"\s+", " ", str(raw.get("text", "")).strip())
            if not clean_txt:
                continue

            s_sec = float(raw.get("start_sec", raw.get("start", 0.0)) or 0.0)
            e_sec = float(raw.get("end_sec", raw.get("end", s_sec)) or s_sec)
            if e_sec < s_sec:
                e_sec = s_sec

            speaker = raw.get("speaker") or "Participante"
            source = raw.get("source") or ("mic" if "Tú" in speaker else "pc")
            clock_time = raw.get("clock_time") or raw.get("timestamp") or ""

            if current is None:
                current = {
                    "id": 1,
                    "start": round(s_sec, 2),
                    "end": round(e_sec, 2),
                    "start_sec": round(s_sec, 2),
                    "end_sec": round(e_sec, 2),
                    "time_range": f"{TranscriptManager.format_offset(s_sec)} ➔ {TranscriptManager.format_offset(e_sec)}",
                    "clock_time": clock_time,
                    "timestamp": clock_time,
                    "speaker": speaker,
                    "source": source,
                    "text": clean_txt,
                }
                continue

            same_speaker = (current["speaker"] == speaker and current["source"] == source)
            gap = max(0.0, s_sec - float(current["end_sec"]))
            block_dur = float(current["end_sec"]) - float(current["start_sec"])
            block_words = len(current["text"].split())
            ends_sentence = bool(_SENTENCE_END_RE.search(current["text"]))
            ends_clause = bool(_CLAUSE_END_RE.search(current["text"]))

            should_split = False
            if not same_speaker or gap > max_pause_gap:
                should_split = True
            elif ends_sentence and (
                block_dur >= target_block_sec
                or block_words >= target_block_words
                or (gap >= 2.2 and block_dur >= 15.0)
            ):
                should_split = True
            elif block_dur >= hard_max_sec or block_words >= hard_max_words:
                if ends_sentence or ends_clause or gap >= 0.8 or block_dur >= hard_max_sec + 25.0:
                    should_split = True

            if should_split:
                consolidated.append(current)
                current = {
                    "id": len(consolidated) + 1,
                    "start": round(s_sec, 2),
                    "end": round(e_sec, 2),
                    "start_sec": round(s_sec, 2),
                    "end_sec": round(e_sec, 2),
                    "time_range": f"{TranscriptManager.format_offset(s_sec)} ➔ {TranscriptManager.format_offset(e_sec)}",
                    "clock_time": clock_time,
                    "timestamp": clock_time,
                    "speaker": speaker,
                    "source": source,
                    "text": clean_txt,
                }
            else:
                merged_end = max(float(current["end_sec"]), e_sec)
                current["end"] = round(merged_end, 2)
                current["end_sec"] = round(merged_end, 2)
                current["time_range"] = (
                    f"{TranscriptManager.format_offset(current['start_sec'])} ➔ "
                    f"{TranscriptManager.format_offset(merged_end)}"
                )
                current["text"] = f"{current['text']} {clean_txt}".strip()

        if current is not None:
            consolidated.append(current)

        for idx, item in enumerate(consolidated, start=1):
            item["id"] = idx
        return consolidated

    def update_entries_in_memory(self, entries: List[Dict[str, Any]]):
        """Actualiza la lista de entradas en memoria (thread-safe) previo a consolidación/escritura."""
        with self._lock:
            self.entries = [dict(e) for e in (entries or [])]

    def finalize_transcription(
        self,
        audio_metadata: Optional[Dict[str, Any]] = None,
        deduplicate_echoes: bool = True,
        consolidate: bool = True,
    ) -> Dict[str, Any]:
        """
        Consolida la transcripción en paralelo al terminar todo el audio pendiente:
        - Deduplica posibles ecos entre micrófono y PC (±1.5s y similitud > 0.72).
        - Ordena cronológicamente todos los segmentos por start_sec.
        - Consolida fragmentos consecutivos del mismo hablante en ideas/párrafos completos.
        - Reescribe .md (status='completado'), .txt y .json con metadatos del audio.
        """
        with self._lock:
            if not self.current_md_path:
                return {"total_segments": 0}

            raw_entries = list(self.entries)
            if deduplicate_echoes and raw_entries:
                pc_entries = [e for e in raw_entries if e.get("source") != "mic"]
                mic_entries = [e for e in raw_entries if e.get("source") == "mic"]
                filtered_mic: List[Dict[str, Any]] = []
                for m_seg in mic_entries:
                    m_start = float(m_seg.get("start_sec", m_seg.get("start", 0.0)) or 0.0)
                    m_end = float(m_seg.get("end_sec", m_seg.get("end", m_start)) or m_start)
                    m_txt = (m_seg.get("text") or "").lower()
                    is_echo = False
                    for p_seg in pc_entries:
                        p_start = float(p_seg.get("start_sec", p_seg.get("start", 0.0)) or 0.0)
                        p_end = float(p_seg.get("end_sec", p_seg.get("end", p_start)) or p_start)
                        if m_start <= p_end + 1.5 and m_end >= p_start - 1.5:
                            sim = difflib.SequenceMatcher(None, m_txt, (p_seg.get("text") or "").lower()).ratio()
                            if sim > 0.72:
                                is_echo = True
                                break
                    if not is_echo:
                        filtered_mic.append(m_seg)
                consolidated = pc_entries + filtered_mic
            else:
                consolidated = raw_entries

            consolidated.sort(
                key=lambda item: (
                    float(item.get("start_sec", item.get("start", 0.0)) or 0.0),
                    float(item.get("end_sec", item.get("end", 0.0)) or 0.0),
                )
            )
            if consolidate and consolidated:
                consolidated = self.consolidate_entries(consolidated)
            else:
                for idx, item in enumerate(consolidated, start=1):
                    item["id"] = idx

            self.entries = consolidated
            md_body, txt_body = self._format_entries_for_files()

            try:
                with open(self.current_md_path, "w", encoding="utf-8") as f:
                    f.write(self._build_md_header(status="completado"))
                    f.write(md_body)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al consolidar archivo Markdown: {e}")

            try:
                with open(self.current_txt_path, "w", encoding="utf-8") as f:
                    f.write(self._build_txt_header())
                    f.write(txt_body)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al consolidar archivo TXT: {e}")

            self._write_json_unlocked(audio_metadata=audio_metadata)
            return {
                "session_id": self.session_id,
                "md_path": self.current_md_path,
                "txt_path": self.current_txt_path,
                "json_path": self.current_json_path,
                "wav_path": self.current_wav_path,
                "total_segments": len(self.entries),
            }

    def finalize_meeting(
        self,
        agent: MeetingInsightsAgent,
        audio_metadata: Optional[Dict[str, Any]] = None,
        force: bool = False
    ) -> Tuple[str, Dict[str, Any]]:
        """
        Ejecuta el agente de compromisos, guarda el timeline completo en JSON
        y anexa la minuta ejecutiva tanto al .md como al .txt.
        Evita escrituras duplicadas si la sesión ya fue finalizada (salvo force=True).
        """
        with self._lock:
            if not self.current_md_path or not os.path.exists(self.current_md_path):
                self._init_session_files()

            if self._is_finalized and self._last_report is not None and not force:
                return (self.current_md_path, self._last_report)

            # 1. Generar reporte mediante el agente de compromisos
            report = agent.generate_meeting_report(self.entries)

            summary_md = agent.format_for_markdown(report)
            summary_txt = agent.format_for_txt(report)

            if self._is_finalized and force:
                # Reescribir limpiamente para no duplicar la minuta previa
                md_body, txt_body = self._format_entries_for_files()
                try:
                    with open(self.current_md_path, "w", encoding="utf-8") as f:
                        f.write(self._build_md_header(status="finalizado"))
                        f.write(md_body)
                        f.write(summary_md)
                        f.flush()
                except Exception as e:
                    print(f"[ERROR] Al reescribir minuta en archivo .md: {e}")

                try:
                    with open(self.current_txt_path, "w", encoding="utf-8") as f:
                        f.write(self._build_txt_header())
                        f.write(txt_body)
                        f.write(summary_txt)
                        f.flush()
                except Exception as e:
                    print(f"[ERROR] Al reescribir minuta en archivo .txt: {e}")
            else:
                # 2. Anexar al archivo Markdown (.md)
                try:
                    with open(self.current_md_path, "a", encoding="utf-8") as f:
                        f.write(summary_md)
                        f.flush()
                except Exception as e:
                    print(f"[ERROR] Al anexar minuta al archivo .md: {e}")

                # 3. Anexar al archivo .txt
                try:
                    with open(self.current_txt_path, "a", encoding="utf-8") as f:
                        f.write(summary_txt)
                        f.flush()
                except Exception as e:
                    print(f"[ERROR] Al anexar minuta al archivo .txt: {e}")

            # 4. Guardar archivo JSON maestro sincronizado para el futuro Frontend
            self._is_finalized = True
            self._last_report = report
            self._write_json_unlocked(audio_metadata=audio_metadata, report=report)

            return (self.current_md_path, report)

    def _rewrite_session_files_unlocked(
        self,
        status: str = "completado",
        audio_metadata: Optional[Dict[str, Any]] = None,
    ):
        """Reescribe de forma consistente .md, .txt y .json preservando entries y minuta."""
        md_body, txt_body = self._format_entries_for_files()
        summary_md = ""
        summary_txt = ""
        if self._is_finalized and self._last_report is not None:
            agent = MeetingInsightsAgent(ollama_enabled=False)
            summary_md = agent.format_for_markdown(self._last_report)
            summary_txt = agent.format_for_txt(self._last_report)

        if self.current_md_path:
            try:
                with open(self.current_md_path, "w", encoding="utf-8") as f:
                    f.write(self._build_md_header(status=status))
                    f.write(md_body)
                    if summary_md:
                        f.write(summary_md)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al reescribir archivo .md: {e}")

        if self.current_txt_path:
            try:
                with open(self.current_txt_path, "w", encoding="utf-8") as f:
                    f.write(self._build_txt_header())
                    f.write(txt_body)
                    if summary_txt:
                        f.write(summary_txt)
                    f.flush()
            except Exception as e:
                print(f"[ERROR] Al reescribir archivo .txt: {e}")

        self._write_json_unlocked(audio_metadata=audio_metadata, report=self._last_report)

    def update_audio_file(
        self,
        new_audio_path: str,
        audio_metadata: Optional[Dict[str, Any]] = None,
    ):
        """Actualiza la ruta de audio sincronizada (ej. tras compresión a .flac/.opus) en .md/.txt/.json."""
        if not new_audio_path:
            return
        with self._lock:
            self.current_audio_path = new_audio_path
            if new_audio_path.lower().endswith(".wav"):
                self.current_wav_path = new_audio_path
            status = "finalizado" if self._is_finalized else "completado"
            self._rewrite_session_files_unlocked(status=status, audio_metadata=audio_metadata)

    def rename_speakers(
        self,
        mapping: Dict[str, str],
        audio_metadata: Optional[Dict[str, Any]] = None,
    ) -> int:
        """
        Reemplaza nombres genéricos de interlocutores (ej. 'Participante 1' -> nombre real)
        en memoria, resumen/compromisos y archivos .md, .txt y .json de la sesión actual.
        """
        clean_map = {
            str(old): str(new).strip()
            for old, new in (mapping or {}).items()
            if str(new).strip() and str(new).strip() != str(old)
        }
        if not clean_map:
            return 0

        updated = 0
        with self._lock:
            for entry in self.entries:
                spk = entry.get("speaker")
                if spk in clean_map:
                    entry["speaker"] = clean_map[spk]
                    updated += 1

            if self._last_report:
                for c in self._last_report.get("commitments", []) or []:
                    if isinstance(c, dict) and c.get("assignee") in clean_map:
                        c["assignee"] = clean_map[c["assignee"]]
                for st in self._last_report.get("study_topics", []) or []:
                    if isinstance(st, dict) and st.get("speaker") in clean_map:
                        st["speaker"] = clean_map[st["speaker"]]

            if updated > 0 or self._last_report:
                status = "finalizado" if self._is_finalized else "completado"
                self._rewrite_session_files_unlocked(status=status, audio_metadata=audio_metadata)

        return updated

    @staticmethod
    def load_session_speakers(json_path: str) -> List[str]:
        """Extrae la lista ordenada de hablantes únicos desde un archivo de sesión .json."""
        if not json_path or not os.path.exists(json_path):
            return []
        try:
            with open(json_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            ordered: List[str] = []
            seen = set()
            for seg in data.get("segments", []) or []:
                spk = (seg.get("speaker") or "").strip()
                if spk and spk not in seen:
                    seen.add(spk)
                    ordered.append(spk)
            for spk in data.get("speakers", []) or []:
                s = str(spk).strip()
                if s and s not in seen:
                    seen.add(s)
                    ordered.append(s)
            return ordered
        except Exception:
            return []

    @staticmethod
    def rename_speakers_in_session_file(json_path: str, mapping: Dict[str, str]) -> int:
        """Renombra participantes en una sesión guardada en disco (.json y archivos hermanos .md/.txt)."""
        clean_map = {
            str(old): str(new).strip()
            for old, new in (mapping or {}).items()
            if str(new).strip() and str(new).strip() != str(old)
        }
        if not clean_map or not json_path or not os.path.exists(json_path):
            return 0

        with open(json_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)

        updated = 0
        for seg in data.get("segments", []) or []:
            spk = seg.get("speaker")
            if spk in clean_map:
                seg["speaker"] = clean_map[spk]
                updated += 1

        summary = data.get("summary")
        if isinstance(summary, dict):
            for c in summary.get("commitments", []) or []:
                if isinstance(c, dict) and c.get("assignee") in clean_map:
                    c["assignee"] = clean_map[c["assignee"]]
            for st in summary.get("study_topics", []) or []:
                if isinstance(st, dict) and st.get("speaker") in clean_map:
                    st["speaker"] = clean_map[st["speaker"]]

        data["speakers"] = sorted(
            list(set(seg.get("speaker", "") for seg in data.get("segments", []) if seg.get("speaker")))
        )
        tmp_json = f"{json_path}.tmp"
        with open(tmp_json, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        os.replace(tmp_json, json_path)

        base, _ = os.path.splitext(json_path)
        for ext in (".md", ".txt"):
            sib = f"{base}{ext}"
            if os.path.exists(sib):
                try:
                    with open(sib, "r", encoding="utf-8") as fh:
                        content = fh.read()
                    for old, new in sorted(clean_map.items(), key=lambda kv: -len(kv[0])):
                        content = content.replace(f"{old}:", f"{new}:")
                        content = content.replace(f"[{old}]", f"[{new}]")
                        content = content.replace(f"— {old}", f"— {new}")
                    with open(sib, "w", encoding="utf-8") as fh:
                        fh.write(content)
                except Exception as exc:
                    print(f"[ERROR] Al actualizar hablantes en '{sib}': {exc}")

        return updated

    def get_current_filepath(self) -> Optional[str]:
        return self.current_md_path or self.current_filepath

    def get_current_wav_path(self) -> Optional[str]:
        return self.current_audio_path or self.current_wav_path

    def get_current_json_path(self) -> Optional[str]:
        return self.current_json_path

    def get_entries(self) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self.entries)

    def is_finalized(self) -> bool:
        return self._is_finalized

    def open_current_file(self):
        """Abre el archivo Markdown (.md) de la reunión actual."""
        target = self.current_md_path or self.current_filepath
        if target and os.path.exists(target):
            try:
                os.startfile(target)
            except Exception as e:
                print(f"[ERROR] Al abrir archivo de reunión: {e}")

    def open_current_audio(self):
        """Abre el archivo de audio (.wav/.flac/.opus) en el reproductor de Windows."""
        target = self.current_audio_path or self.current_wav_path
        if target and os.path.exists(target):
            try:
                os.startfile(target)
            except Exception as e:
                print(f"[ERROR] Al abrir audio de reunión: {e}")

    def open_folder(self):
        """Abre la carpeta de reuniones en el Explorador de Windows."""
        self._ensure_dir()
        try:
            os.startfile(self.base_dir)
        except Exception as e:
            print(f"[ERROR] Al abrir carpeta de reuniones: {e}")
