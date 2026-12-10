"""
Pruebas automatizadas para Issue #1 de AsistenteDeReunion:
- Renombrar participantes en TranscriptManager (memoria y disco .json/.md/.txt)
- Compresión opcional a .flac y .opus con PyAV
- Instanciación headless de SpeakerRenameDialog
"""

import json
import math
import os
import struct
import tempfile
import unittest
import wave

import av
from PyQt6.QtWidgets import QApplication

from audio_recorder import compress_audio_file
from speaker_rename_dialog import SpeakerRenameDialog
from transcript_manager import TranscriptManager


def _write_synthetic_stereo_wav(path: str, duration_sec: float = 2.0, sample_rate: int = 16000):
    n_frames = int(duration_sec * sample_rate)
    with wave.open(path, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_frames):
            t = i / float(sample_rate)
            l_val = int(12000 * math.sin(2.0 * math.pi * 220.0 * t))
            r_val = int(10000 * math.sin(2.0 * math.pi * 440.0 * t))
            frames.extend(struct.pack("<hh", l_val, r_val))
        wf.writeframes(bytes(frames))


class TestRenameAndCompression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls._app = QApplication.instance() or QApplication([])

    def test_rename_speakers_in_memory_and_disk(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tm = TranscriptManager(save_dir=tmpdir, auto_create_session=True)
            tm.log_entry("10:00:00", "Participante 1", "Revisemos el plan de producción.", 0.0, 4.0, source_type="pc")
            tm.log_entry("10:00:05", "Tú", "De acuerdo, validamos las pruebas hoy.", 5.0, 8.5, source_type="mic")
            tm.finalize_transcription(audio_metadata={"duration_seconds": 8.5, "duration_formatted": "00:00:08"})

            updated = tm.rename_speakers({"Participante 1": "Ana", "Tú": "Carlos"})
            self.assertEqual(updated, 2)

            json_path = tm.get_current_json_path()
            md_path = tm.get_current_filepath()
            with open(json_path, "r", encoding="utf-8") as jf:
                data = json.load(jf)
            self.assertEqual(data["speakers"], ["Ana", "Carlos"])
            self.assertEqual(data["segments"][0]["speaker"], "Ana")
            self.assertEqual(data["segments"][1]["speaker"], "Carlos")

            with open(md_path, "r", encoding="utf-8") as mf:
                md_text = mf.read()
            self.assertIn("Ana", md_text)
            self.assertIn("Carlos", md_text)
            self.assertNotIn("Participante 1", md_text)

            # Renombrado estático directo desde archivo en disco
            speakers = TranscriptManager.load_session_speakers(json_path)
            self.assertEqual(speakers, ["Ana", "Carlos"])
            updated_disk = TranscriptManager.rename_speakers_in_session_file(json_path, {"Ana": "Elena"})
            self.assertEqual(updated_disk, 1)
            with open(json_path, "r", encoding="utf-8") as jf:
                data2 = json.load(jf)
            self.assertEqual(data2["segments"][0]["speaker"], "Elena")

    def test_compress_wav_to_flac_and_opus(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            wav_flac = os.path.join(tmpdir, "sample_flac.wav")
            _write_synthetic_stereo_wav(wav_flac, duration_sec=2.0, sample_rate=16000)
            wav_size = os.path.getsize(wav_flac)

            res_flac = compress_audio_file(wav_flac, target_format="flac", delete_original=False)
            self.assertIsNotNone(res_flac)
            self.assertTrue(os.path.exists(res_flac["filepath"]))
            self.assertTrue(res_flac["filepath"].endswith(".flac"))
            self.assertTrue(os.path.exists(wav_flac))
            self.assertLess(os.path.getsize(res_flac["filepath"]), wav_size)
            with av.open(res_flac["filepath"], mode="r") as c:
                self.assertEqual(len([s for s in c.streams if s.type == "audio"]), 1)

            wav_opus = os.path.join(tmpdir, "sample_opus.wav")
            _write_synthetic_stereo_wav(wav_opus, duration_sec=2.0, sample_rate=16000)
            res_opus = compress_audio_file(wav_opus, target_format="opus", delete_original=True)
            self.assertIsNotNone(res_opus)
            self.assertTrue(os.path.exists(res_opus["filepath"]))
            self.assertTrue(res_opus["filepath"].endswith(".opus"))
            self.assertTrue(res_opus["deleted_original"])
            self.assertFalse(os.path.exists(wav_opus))
            self.assertLess(os.path.getsize(res_opus["filepath"]), wav_size)
            with av.open(res_opus["filepath"], mode="r") as c:
                self.assertEqual(len([s for s in c.streams if s.type == "audio"]), 1)

    def test_speaker_rename_dialog_headless(self):
        dlg = SpeakerRenameDialog(["Participante 1", "Participante 2"], session_label="reunion_test")
        dlg._inputs["Participante 1"].setText("Laura")
        mapping = dlg.get_mapping()
        self.assertEqual(mapping, {"Participante 1": "Laura"})


if __name__ == "__main__":
    unittest.main()
