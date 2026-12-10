"""
Diálogo temático para renombrar participantes detectados en una sesión de reunión
(ej. 'Participante 1' -> nombre real del interlocutor), actualizando .md, .txt y .json.
"""

from typing import Dict, List
from PyQt6.QtWidgets import (
    QDialog,
    QVBoxLayout,
    QHBoxLayout,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QWidget,
)
from PyQt6.QtGui import QFont

from theme_config import get_theme_data
from window_utils import ensure_widget_on_screen


class SpeakerRenameDialog(QDialog):
    def __init__(
        self,
        speakers: List[str],
        session_label: str = "",
        theme_key: str = "dark_carbon",
        parent=None,
    ):
        super().__init__(parent)
        self.speakers = list(dict.fromkeys([s for s in (speakers or []) if str(s).strip()]))
        self.session_label = session_label or "Sesión actual"
        self.theme_data = get_theme_data(theme_key)
        self._inputs: Dict[str, QLineEdit] = {}

        self.setWindowTitle("Renombrar Participantes de la Reunión")
        self.resize(460, min(520, max(240, 175 + 44 * len(self.speakers))))
        self.setMinimumWidth(380)
        self._init_ui()
        ensure_widget_on_screen(self, prefer_cursor_screen=True, bottom_docked=False)

    def _init_ui(self):
        t = self.theme_data
        self.setStyleSheet(f"""
            QDialog {{
                background-color: {t.get('card_bg', '#121214')};
                color: {t.get('text_main', '#f4f4f5')};
                font-family: 'Segoe UI', system-ui, sans-serif;
            }}
            QLineEdit {{
                background-color: {t.get('btn_bg', '#18181b')};
                color: {t.get('text_main', '#f4f4f5')};
                border: 1px solid {t.get('btn_border', '#3f3f46')};
                border-radius: 6px;
                padding: 6px 10px;
                font-size: 13px;
            }}
            QLineEdit:focus {{
                border: 1px solid {t.get('text_accent', '#38bdf8')};
            }}
            QPushButton {{
                background-color: {t.get('btn_bg', '#18181b')};
                color: {t.get('text_main', '#f4f4f5')};
                border: 1px solid {t.get('btn_border', '#3f3f46')};
                border-radius: 6px;
                padding: 6px 14px;
                font-weight: 600;
                font-size: 12px;
            }}
            QPushButton:hover {{
                background-color: {t.get('btn_bg_hover', '#27272a')};
            }}
            QPushButton#btn_apply {{
                background-color: {t.get('btn_accent_bg', '#0284c7')};
                color: #ffffff;
                border: none;
            }}
            QPushButton#btn_apply:hover {{
                background-color: {t.get('btn_accent_hover', '#0369a1')};
            }}
        """)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        title = QLabel("👥 Renombrar Participantes", self)
        title.setFont(QFont("Segoe UI", 13, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {t.get('text_accent', '#38bdf8')};")
        layout.addWidget(title)

        sub = QLabel(
            f"Sesión: {self.session_label}\n"
            "Asigna el nombre real de cada interlocutor para actualizar .md, .txt y .json:",
            self,
        )
        sub.setWordWrap(True)
        sub.setStyleSheet(f"color: {t.get('text_muted', '#a1a1aa')}; font-size: 11px;")
        layout.addWidget(sub)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet("QScrollArea { border: none; background: transparent; }")

        container = QWidget()
        form = QFormLayout(container)
        form.setContentsMargins(2, 6, 2, 6)
        form.setSpacing(10)

        if not self.speakers:
            empty_lbl = QLabel("No se encontraron participantes registrados en esta sesión.", container)
            empty_lbl.setStyleSheet(f"color: {t.get('text_muted', '#a1a1aa')};")
            form.addRow(empty_lbl)
        else:
            for spk in self.speakers:
                lbl = QLabel(spk, container)
                lbl.setStyleSheet("font-weight: 600; font-size: 12px;")
                edit = QLineEdit(container)
                edit.setText(spk)
                edit.setPlaceholderText(f"Nombre real para {spk}...")
                self._inputs[spk] = edit
                form.addRow(lbl, edit)

        scroll.setWidget(container)
        layout.addWidget(scroll, 1)

        btn_row = QHBoxLayout()
        btn_row.addStretch()

        self.btn_cancel = QPushButton("Cancelar", self)
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)

        self.btn_apply = QPushButton("Aplicar Cambios", self)
        self.btn_apply.setObjectName("btn_apply")
        self.btn_apply.setEnabled(bool(self.speakers))
        self.btn_apply.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_apply)

        layout.addLayout(btn_row)

    def get_mapping(self) -> Dict[str, str]:
        mapping: Dict[str, str] = {}
        for old_name, edit in self._inputs.items():
            new_name = edit.text().strip()
            if new_name and new_name != old_name:
                mapping[old_name] = new_name
        return mapping
