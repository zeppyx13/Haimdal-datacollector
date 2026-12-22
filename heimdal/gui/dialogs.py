"""Dialog identitas percobaan, tinjauan label, dan konfirmasi saat sesi berjalan."""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QRadioButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from ..models import CLASS_FALL, CLASS_NON_FALL, REVIEW_TEXT, LabelReview, TrialLabels
from ..storage import label_problems
from .widgets import muted

ACTIVITY_EXAMPLES = (
    "jatuh depan",
    "jatuh belakang",
    "jatuh samping",
    "duduk",
    "berdiri",
    "berjalan",
    "berbaring",
)


class LabelFields(QWidget):
    """Isian identitas percobaan. Dipakai di halaman Rekam dan di dialog koreksi."""

    def __init__(self) -> None:
        super().__init__()
        self.volunteer = QLineEdit()
        self.volunteer.setPlaceholderText("Kode anonim, misalnya S01")
        self.volunteer.setMaxLength(24)
        self.fall = QRadioButton("fall")
        self.fall.setToolTip("Percobaan jatuh")
        self.non_fall = QRadioButton("non_fall")
        self.non_fall.setToolTip("Aktivitas biasa, bukan jatuh")
        classes = QHBoxLayout()
        classes.addWidget(self.fall)
        classes.addWidget(self.non_fall)
        classes.addStretch(1)
        self.activity = QComboBox()
        self.activity.setEditable(True)
        self.activity.addItems(ACTIVITY_EXAMPLES)
        self.activity.setCurrentIndex(-1)
        self.activity.lineEdit().setPlaceholderText("Pilih atau ketik")
        self.activity.lineEdit().setMaxLength(48)
        self.trial = QSpinBox()
        self.trial.setRange(1, 9999)
        self.orientation = QLineEdit()
        self.orientation.setPlaceholderText("Opsional, misalnya kabel di bawah")
        self.notes = QPlainTextEdit()
        self.notes.setPlaceholderText("Opsional. Jangan menulis nama lengkap.")
        self.notes.setTabChangesFocus(True)
        self.notes.setFixedHeight(52)

        form = QFormLayout(self)
        form.setContentsMargins(0, 0, 0, 0)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft)
        form.addRow("Relawan", self.volunteer)
        form.addRow("Kelas", classes)
        form.addRow("Aktivitas", self.activity)
        form.addRow("Percobaan", self.trial)
        form.addRow("Orientasi", self.orientation)
        form.addRow("Catatan", self.notes)

    def labels(self) -> TrialLabels:
        chosen = CLASS_FALL if self.fall.isChecked() else CLASS_NON_FALL if self.non_fall.isChecked() else ""
        return TrialLabels(
            volunteer=self.volunteer.text().strip(),
            label=chosen,
            activity=self.activity.currentText().strip(),
            trial=self.trial.value(),
            orientation=self.orientation.text().strip(),
            notes=self.notes.toPlainText().strip(),
        )

    def set_labels(self, labels: TrialLabels) -> None:
        self.volunteer.setText(labels.volunteer)
        self.fall.setChecked(labels.label == CLASS_FALL)
        self.non_fall.setChecked(labels.label == CLASS_NON_FALL)
        self.activity.setCurrentText(labels.activity)
        self.trial.setValue(max(1, labels.trial))
        self.orientation.setText(labels.orientation)
        self.notes.setPlainText(labels.notes)


class LabelDialog(QDialog):
    def __init__(
        self, parent: QWidget, title: str, explanation: str, labels: TrialLabels, *, ask_reason: bool
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(440)
        self.fields = LabelFields()
        self.fields.set_labels(labels)
        self.reason = QLineEdit()
        self.reason.setPlaceholderText("Wajib diisi, tersimpan di riwayat perubahan")
        self._ask_reason = ask_reason
        self._problem = muted()
        buttons = QDialogButtonBox()
        save = buttons.addButton("Simpan", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Batal", QDialogButtonBox.ButtonRole.RejectRole)
        save.setDefault(True)
        buttons.accepted.connect(self._accept_if_valid)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        layout.addWidget(muted(explanation))
        layout.addWidget(self.fields)
        if ask_reason:
            row = QFormLayout()
            row.addRow("Alasan", self.reason)
            layout.addLayout(row)
        layout.addWidget(self._problem)
        layout.addWidget(buttons)

    def _accept_if_valid(self) -> None:
        problems = label_problems(self.fields.labels())
        if self._ask_reason and not self.reason.text().strip():
            problems.append("Isi alasan perubahan.")
        if problems:
            self._problem.setText(" ".join(problems))
            return
        self.accept()


class ReviewDialog(QDialog):
    def __init__(self, parent: QWidget, count: int, current: str) -> None:
        super().__init__(parent)
        self.setWindowTitle("Tinjau label")
        self.setMinimumWidth(420)
        self.choice = QComboBox()
        for value, text in REVIEW_TEXT.items():
            self.choice.addItem(text, str(value))
        self.choice.setCurrentIndex(max(0, self.choice.findData(current)))
        self.note = QLineEdit()
        self.note.setPlaceholderText("Opsional")
        buttons = QDialogButtonBox()
        buttons.addButton("Simpan", QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton("Batal", QDialogButtonBox.ButtonRole.RejectRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(
            muted(
                f"Berlaku untuk {count} sesi terpilih. Tinjauan ini menilai kebenaran label dan "
                "terpisah dari status integritas data."
            )
        )
        form = QFormLayout()
        form.addRow("Hasil tinjauan", self.choice)
        form.addRow("Catatan", self.note)
        layout.addLayout(form)
        layout.addWidget(buttons)

    @property
    def review(self) -> LabelReview:
        return LabelReview(self.choice.currentData())


def ask(parent: QWidget, title: str, text: str, choices: list[tuple[str, str]], default: str) -> str:
    """Pertanyaan dengan tombol bernama. Escape selalu berarti `default`, pilihan yang aman."""
    box = QMessageBox(parent)
    box.setIcon(QMessageBox.Icon.Warning)
    box.setWindowTitle(title)
    box.setText(text)
    buttons = {}
    for key, label in choices:
        role = QMessageBox.ButtonRole.RejectRole if key == default else QMessageBox.ButtonRole.ActionRole
        buttons[key] = box.addButton(label, role)
    box.setDefaultButton(buttons[default])
    box.setEscapeButton(buttons[default])
    box.exec()
    clicked = box.clickedButton()
    return next((key for key, item in buttons.items() if item is clicked), default)
