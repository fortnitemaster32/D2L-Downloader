#!/usr/bin/env python3
"""Simple desktop GUI for the D2L grade dashboard and manual grade entries.

Run:  python Dashboard.py

Data:
  d2l_downloads/grades/all_grades.json   dashboard snapshot (written by Main.py)
  d2l_downloads/grades/manual_grades.json manual items / overrides / targets

Notes:
  - "Sync grades" runs `Main.py --mode grades --headless --no-prompt`, which reuses the
    saved browser profile. If the login expired, run `python Main.py` once in a terminal.
  - Manual edits are recalculated in memory on top of the last snapshot. Removing an
    override only restores the original D2L score after the next sync, because the
    snapshot does not keep the pre-override values.
"""

import contextlib
import copy
import io
import json
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QProcess, QSize, Qt
from PySide6.QtGui import QColor, QFont, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDockWidget,
    QDoubleSpinBox,
    QFormLayout,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

try:
    import Main
except Exception as exc:  # playwright / matplotlib missing
    sys.exit(f"Could not import Main.py: {exc}\nInstall deps: pip install playwright matplotlib")

BASE_DIR = Path(__file__).resolve().parent
GRADES_DIR = BASE_DIR / "d2l_downloads" / "grades"
ALL_GRADES_PATH = GRADES_DIR / "all_grades.json"
MANUAL_PATH = GRADES_DIR / "manual_grades.json"

MUTED = "#64748B"
WARN = "#B45309"
BAD = "#B91C1C"


# --------------------------------------------------------------------------- helpers


def fmt_number(value, digits: int = 2, missing: str = "—") -> str:
    number = Main.as_float(value)
    return f"{number:.{digits}f}" if number is not None else missing


def fmt_points(earned, possible) -> str:
    e = Main.as_float(earned)
    p = Main.as_float(possible)
    if e is None and p is None:
        return "—"
    return f"{fmt_number(e, 2, '?')} / {fmt_number(p, 2, '?')}"


def letter_for_course(course: dict, a_plus_minimum: float | None) -> str:
    """Letter for display, with the per-course A+ cutoff instead of a fixed scale."""
    standing = Main.as_float(course.get("standing_percentage"))
    if standing is None:
        return "—"
    if a_plus_minimum is None:
        return Main.letter_grade(standing)
    if standing >= a_plus_minimum:
        return "A+"
    letter = Main.letter_grade(standing)
    return "A" if letter == "A+" else letter


def parse_optional_float(text: str) -> float | None:
    text = str(text or "").strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"'{text}' is not a number.")


def _drop_trailing_commas(text: str) -> str:
    return re.sub(r",(\s*[}\]])", r"\1", text)


_ITEMS_ARRAY_RE = re.compile(r'("items"\s*:\s*\[)(.*?)(\])', re.S)
_VALUE_BEFORE_KEY_RE = re.compile(
    r'(:\s*(?:"(?:[^"\\]|\\.)*"|[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?|true|false|null))(\s+)(")'
)


def _fix_keyed_items_arrays(text: str) -> str:
    """Turn `"items": [ "Name": {...} ]` (a common hand-editing mistake) into a real list."""

    def repl(match: re.Match) -> str:
        body = re.sub(
            r'"([^"]+)"\s*:\s*\{([^{}]*)\}',
            lambda m: '{"name": ' + json.dumps(m.group(1)) + ", " + m.group(2).strip() + "}",
            match.group(2),
        )
        return match.group(1) + body + match.group(3)

    return _ITEMS_ARRAY_RE.sub(repl, text)


def _fix_missing_commas(text: str) -> str:
    """Add the comma when a value is directly followed by the next quoted key."""
    return _VALUE_BEFORE_KEY_RE.sub(r"\1,\2\3", text)


def load_manual_lenient(path: Path) -> dict:
    """Load manual_grades.json, repairing trailing commas and keyed item arrays if needed.

    The original text is backed up next to the file when a repair was necessary.
    """
    text = path.read_text(encoding="utf-8-sig")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as first_error:
        fixed = _drop_trailing_commas(
            _fix_missing_commas(_fix_keyed_items_arrays(text))
        )
        try:
            data = json.loads(fixed)
        except json.JSONDecodeError:
            raise ValueError(
                f"{path.name} is not valid JSON (line {first_error.lineno}: {first_error.msg})."
            ) from None
        backup = path.with_name(f"{path.stem}.broken-{datetime.now():%Y%m%d_%H%M%S}{path.suffix}")
        backup.write_text(text, encoding="utf-8")
        print(f"[GUI] Repaired {path.name}; original saved to {backup.name}")
    if not isinstance(data, dict):
        raise ValueError(f"{path.name} must contain a JSON object.")
    return data


# --------------------------------------------------------------------------- dialogs


class ManualItemDialog(QDialog):
    """Add one entry to a course's `items` array."""

    def __init__(self, course: dict, block: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Add manual grade item")
        self.entry: dict = {}
        mode = course.get("weighting_mode") or "points"

        form = QFormLayout(self)
        self.name_edit = QLineEdit()
        form.addRow("Name", self.name_edit)

        self.category_combo = QComboBox()
        self.category_combo.setEditable(True)
        self.category_combo.addItem("")
        for cat in course.get("categories") or []:
            name = cat.get("name")
            if name:
                self.category_combo.addItem(str(name))
        form.addRow("Category", self.category_combo)

        self.weight_edit = QLineEdit()
        form.addRow("Weight", self.weight_edit)

        self.earned_edit = QLineEdit()
        form.addRow("Points earned", self.earned_edit)
        self.possible_edit = QLineEdit()
        form.addRow("Points possible", self.possible_edit)
        self.percent_edit = QLineEdit()
        form.addRow("Percent", self.percent_edit)

        self.planned_check = QCheckBox("Planned / what-if (not in current standing)")
        form.addRow("", self.planned_check)

        hint = QLabel(
            "Use points earned/possible OR a percentage (percentage wins).\n"
            "In a weighted course, weight is the item's share inside its category,\n"
            "or its course weight if no category is given."
        )
        hint.setStyleSheet(f"color:{MUTED};")
        form.addRow(hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

        if mode == "weights":
            self.weight_edit.setText(str((block.get("_example_item") or {}).get("weight", 10)))

    def _accept(self) -> None:
        name = self.name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Missing name", "Give the item a name.")
            return
        try:
            weight = parse_optional_float(self.weight_edit.text())
            earned = parse_optional_float(self.earned_edit.text())
            possible = parse_optional_float(self.possible_edit.text())
            percent = parse_optional_float(self.percent_edit.text())
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid number", str(exc))
            return
        if percent is None and not (earned is not None and possible not in (None, 0)):
            QMessageBox.warning(
                self, "Missing score", "Enter points earned and possible, or a percentage."
            )
            return

        entry = {"name": name, "planned": self.planned_check.isChecked()}
        category = self.category_combo.currentText().strip()
        if category:
            entry["category"] = category
        if weight is not None:
            entry["weight"] = weight
        if percent is not None:
            entry["percentage"] = percent
        else:
            entry["points_earned"] = earned
            entry["points_possible"] = possible
        self.entry = entry
        self.accept()


class OverrideDialog(QDialog):
    """Patch (or count as zero) one existing D2L item."""

    def __init__(self, course: dict, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Override an existing item")
        self.item_name = ""
        self.patch: dict = {}

        form = QFormLayout(self)
        self.item_combo = QComboBox()
        for item in course.get("items") or []:
            name = str(item.get("name") or "").strip()
            if not name or item.get("source") == "manual":
                continue
            current = fmt_number(item.get("percentage"), 2, "ungraded")
            self.item_combo.addItem(f"{name}  ({current}%)", name)
        form.addRow("Item", self.item_combo)

        self.earned_edit = QLineEdit()
        form.addRow("Points earned", self.earned_edit)
        self.possible_edit = QLineEdit()
        form.addRow("Points possible", self.possible_edit)
        self.percent_edit = QLineEdit()
        form.addRow("Percent", self.percent_edit)

        hint = QLabel(
            "Blank fields stay unchanged. Percentage overrides points.\n"
            "Set points earned to 0 to count a missing submission as zero."
        )
        hint.setStyleSheet(f"color:{MUTED};")
        form.addRow(hint)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._accept)
        buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _accept(self) -> None:
        if self.item_combo.currentIndex() < 0:
            QMessageBox.warning(self, "No item", "This course has no D2L items to override.")
            return
        try:
            earned = parse_optional_float(self.earned_edit.text())
            possible = parse_optional_float(self.possible_edit.text())
            percent = parse_optional_float(self.percent_edit.text())
        except ValueError as exc:
            QMessageBox.warning(self, "Invalid number", str(exc))
            return
        patch = {}
        if earned is not None:
            patch["points_earned"] = earned
        if possible is not None:
            patch["points_possible"] = possible
        if percent is not None:
            patch["percentage"] = percent
            patch.pop("points_earned", None)
            patch.pop("points_possible", None)
        if not patch:
            QMessageBox.warning(self, "Nothing to apply", "Fill in at least one field.")
            return
        self.item_name = str(self.item_combo.currentData())
        self.patch = patch
        self.accept()


# --------------------------------------------------------------------------- window


class Dashboard(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("D2L Grade Dashboard")
        self.resize(1150, 720)

        self.raw_courses: list[dict] = []
        self.courses: list[dict] = []
        self.manual: dict = {}
        self.generated_at = "unknown"
        self.proc: QProcess | None = None
        self._updating = False

        self._build_ui()
        self.load_data()

    # ------------------------------------------------------------------ UI setup
    def _build_ui(self) -> None:
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)

        header = QHBoxLayout()
        title = QLabel("D2L Grade Dashboard")
        title_font = QFont()
        title_font.setPointSize(15)
        title_font.setBold(True)
        title.setFont(title_font)
        header.addWidget(title)
        header.addStretch(1)
        self.sync_button = QPushButton("Sync grades")
        self.sync_button.clicked.connect(self.start_sync)
        header.addWidget(self.sync_button)
        reload_button = QPushButton("Reload")
        reload_button.clicked.connect(self.load_data)
        header.addWidget(reload_button)
        root.addLayout(header)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        root.addWidget(splitter, 1)

        left = QGroupBox("Courses")
        left_layout = QVBoxLayout(left)
        self.course_list = QListWidget()
        self.course_list.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.course_list.currentRowChanged.connect(self._show_course)
        left_layout.addWidget(self.course_list)
        left.setMinimumWidth(250)
        left.setMaximumWidth(360)
        splitter.addWidget(left)

        right = QWidget()
        right_layout = QVBoxLayout(right)
        splitter.addWidget(right)
        splitter.setStretchFactor(1, 1)

        summary = QGroupBox("Course")
        summary_grid = QGridLayout(summary)
        self.course_name_label = QLabel("—")
        name_font = QFont()
        name_font.setPointSize(11)
        name_font.setBold(True)
        self.course_name_label.setFont(name_font)
        self.course_name_label.setWordWrap(True)
        summary_grid.addWidget(self.course_name_label, 0, 0, 1, 4)

        self.stat_labels: dict[str, QLabel] = {}
        pairs = [
            ("standing", "Standing"),
            ("letter", "Letter"),
            ("graded", "Graded weight"),
            ("remaining", "Remaining weight"),
            ("target", "A+ minimum"),
            ("needed", "Needed for target"),
            ("d2l", "D2L final"),
        ]
        for index, (key, caption) in enumerate(pairs):
            row = 1 + index // 2
            col = (index % 2) * 2
            caption_label = QLabel(caption)
            caption_label.setStyleSheet(f"color:{MUTED};")
            summary_grid.addWidget(caption_label, row, col)
            if key == "target":
                self.target_spin = QDoubleSpinBox()
                self.target_spin.setRange(0.0, 150.0)
                self.target_spin.setDecimals(1)
                self.target_spin.setSingleStep(0.5)
                self.target_spin.setSuffix(" %")
                self.target_spin.setFixedWidth(110)
                self.target_spin.editingFinished.connect(self._target_changed)
                summary_grid.addWidget(self.target_spin, row, col + 1)
            else:
                value_label = QLabel("—")
                self.stat_labels[key] = value_label
                summary_grid.addWidget(value_label, row, col + 1)

        projection_row = 1 + (len(pairs) + 1) // 2
        projection_caption = QLabel("Worst / expected / best")
        projection_caption.setStyleSheet(f"color:{MUTED};")
        summary_grid.addWidget(projection_caption, projection_row, 0)
        projection_label = QLabel("—")
        self.stat_labels["projection"] = projection_label
        summary_grid.addWidget(projection_label, projection_row, 1, 1, 3)

        summary_grid.setColumnStretch(1, 1)
        summary_grid.setColumnStretch(3, 1)
        right_layout.addWidget(summary)

        self.warning_label = QLabel("")
        self.warning_label.setWordWrap(True)
        self.warning_label.setFixedHeight(34)
        self.warning_label.setStyleSheet(f"color:{WARN};")
        self.warning_label.hide()
        right_layout.addWidget(self.warning_label)

        tabs = QTabWidget()
        right_layout.addWidget(tabs, 1)

        items_tab = QWidget()
        items_layout = QVBoxLayout(items_tab)
        self.items_tree = QTreeWidget()
        self.items_tree.setColumnCount(7)
        self.items_tree.setHeaderLabels(
            ["Category", "Item", "Weight", "Points", "Percent", "Source", "Counts"]
        )
        self.items_tree.setRootIsDecorated(False)
        self.items_tree.setAlternatingRowColors(True)
        self.items_tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        for column in (0, 2, 3, 4, 5, 6):
            self.items_tree.header().setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents
            )
        self.items_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        items_layout.addWidget(self.items_tree, 1)

        exclude_row = QHBoxLayout()
        exclude_button = QPushButton("Exclude / include selected")
        exclude_button.clicked.connect(self.toggle_item_exclusion)
        exclude_row.addWidget(exclude_button)
        exclude_row.addStretch(1)
        items_layout.addLayout(exclude_row)
        exclude_hint = QLabel(
            "Excluding an item removes it from the standing and renormalises its category, "
            "which matches drop-lowest / dropped-assessment rules. Excluded items stay listed."
        )
        exclude_hint.setWordWrap(True)
        exclude_hint.setStyleSheet(f"color:{MUTED};")
        items_layout.addWidget(exclude_hint)
        tabs.addTab(items_tab, "Grade items")

        manual_tab = QWidget()
        manual_layout = QVBoxLayout(manual_tab)
        manual_hint = QLabel(
            "Extra work D2L does not know about, plus overrides for existing items. "
            "Changes save immediately and are applied to the numbers above."
        )
        manual_hint.setWordWrap(True)
        manual_hint.setStyleSheet(f"color:{MUTED};")
        manual_layout.addWidget(manual_hint)

        self.manual_tree = QTreeWidget()
        self.manual_tree.setColumnCount(7)
        self.manual_tree.setHeaderLabels(
            ["Type", "Name", "Category", "Weight", "Points", "Percent", "Planned"]
        )
        self.manual_tree.setRootIsDecorated(False)
        self.manual_tree.setAlternatingRowColors(True)
        self.manual_tree.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.manual_tree.header().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        manual_layout.addWidget(self.manual_tree, 1)

        buttons_row = QHBoxLayout()
        add_item_button = QPushButton("Add manual item…")
        add_item_button.clicked.connect(self.add_manual_item)
        buttons_row.addWidget(add_item_button)
        add_override_button = QPushButton("Add override…")
        add_override_button.clicked.connect(self.add_override)
        buttons_row.addWidget(add_override_button)
        buttons_row.addStretch(1)
        delete_button = QPushButton("Delete selected")
        delete_button.clicked.connect(self.delete_manual_entry)
        buttons_row.addWidget(delete_button)
        manual_layout.addLayout(buttons_row)
        tabs.addTab(manual_tab, "Manual grades")

        self.log_dock = QDockWidget("Sync log", self)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(4000)
        self.log_dock.setWidget(self.log)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self.log_dock)
        self.log_dock.hide()

        self.statusBar().showMessage("Ready")

    # ------------------------------------------------------------------ loading
    def load_data(self) -> None:
        if not ALL_GRADES_PATH.exists():
            QMessageBox.warning(
                self,
                "No grades yet",
                f"{ALL_GRADES_PATH} does not exist.\nRun the sync once (Main.py --mode grades).",
            )
            return
        try:
            payload = json.loads(ALL_GRADES_PATH.read_text(encoding="utf-8"))
            self.raw_courses = payload.get("courses") or []
            self.generated_at = payload.get("generated_at") or "unknown"
            self.manual = self._load_manual()
            self._recompute()
            self._refresh_courses(0)
            self.statusBar().showMessage(
                f"Loaded {len(self.courses)} courses · snapshot {self.generated_at}"
            )
        except Exception as exc:
            QMessageBox.critical(self, "Could not load grades", str(exc))

    def _load_manual(self) -> dict:
        data = None
        if MANUAL_PATH.exists():
            try:
                data = load_manual_lenient(MANUAL_PATH)
            except ValueError as exc:
                backup = MANUAL_PATH.with_name(
                    f"{MANUAL_PATH.stem}.broken-{datetime.now():%Y%m%d_%H%M%S}{MANUAL_PATH.suffix}"
                )
                shutil.copy2(MANUAL_PATH, backup)
                QMessageBox.warning(
                    self,
                    "Manual grades file",
                    f"{exc}\n\nA copy was saved as {backup.name} and a fresh file was started.",
                )

        if data is None:
            data = {"default_target_percentage": Main.DEFAULT_TARGET_PCT, "courses": {}}
        data.setdefault("default_target_percentage", Main.DEFAULT_TARGET_PCT)
        data["_help"] = list(Main.MANUAL_HELP) + [
            "'a_plus_minimum' is where an A+ starts in that course; the GUI keeps "
            "'target_percentage' equal to it so projections aim at an A+."
        ]

        courses_cfg = data.get("courses")
        if not isinstance(courses_cfg, dict):
            courses_cfg = data["courses"] = {}

        for course in self.raw_courses:
            key = Main.find_manual_key(courses_cfg, course)
            if key is None:
                courses_cfg[str(course.get("org_unit_id"))] = Main.build_course_manual_entry(course)
                continue
            block = courses_cfg.get(key)
            if not isinstance(block, dict):
                block = {}
            block.setdefault("target_percentage", Main.DEFAULT_TARGET_PCT)
            block.setdefault("items", [])
            block.setdefault("overrides", {})
            block.setdefault("category_weights", {})
            minimum = Main.as_float(block.get("a_plus_minimum"))
            if minimum is None:
                minimum = Main.as_float(block.get("target_percentage"))
            if minimum is None:
                minimum = Main.DEFAULT_TARGET_PCT
            block["a_plus_minimum"] = minimum
            block["target_percentage"] = minimum
            if not isinstance(block["items"], list):
                block["items"] = []
            if not isinstance(block["overrides"], dict):
                block["overrides"] = {}
            block["_course"] = course.get("course_name")
            courses_cfg[key] = block

        self.manual = data
        self.save_manual()
        return data

    def save_manual(self) -> None:
        MANUAL_PATH.parent.mkdir(parents=True, exist_ok=True)
        MANUAL_PATH.write_text(json.dumps(self.manual, indent=2), encoding="utf-8")

    def _block(self, course: dict) -> dict:
        courses_cfg = self.manual.setdefault("courses", {})
        key = Main.find_manual_key(courses_cfg, course)
        if key is None:
            key = str(course.get("org_unit_id"))
            courses_cfg[key] = Main.build_course_manual_entry(course)
        block = courses_cfg.get(key)
        if not isinstance(block, dict):
            block = courses_cfg[key] = {}
        block.setdefault("target_percentage", Main.DEFAULT_TARGET_PCT)
        block.setdefault("items", [])
        block.setdefault("overrides", {})
        block.setdefault("category_weights", {})
        # The target is always the minimum for an A+ in that course.
        minimum = Main.as_float(block.get("a_plus_minimum"))
        if minimum is None:
            minimum = Main.as_float(block.get("target_percentage"))
        if minimum is None:
            minimum = Main.DEFAULT_TARGET_PCT
        block["a_plus_minimum"] = minimum
        block["target_percentage"] = minimum
        return block

    def _recompute(self) -> None:
        """Apply the manual file on top of the snapshot and recompute totals."""
        courses = copy.deepcopy(self.raw_courses)
        for course in courses:
            # The snapshot already includes manual items; drop them before re-applying.
            course["items"] = [
                item for item in course.get("items") or [] if item.get("source") != "manual"
            ]
            # Restore exclusions that are no longer in the manual file (removed overrides),
            # so un-excluding an item takes effect without waiting for the next sync.
            overrides = self._block(course).get("overrides") or {}
            for item in course["items"]:
                # Aggregate/formula items were already ignored on fetch; keep them out so
                # excluding another item cannot trip the "weights over 100%" safety valve.
                if item.get("excluded_rollup"):
                    item["counts_toward_final"] = False
                if item.get("source") != "manual-override":
                    continue
                patch = self._override_patch(overrides, item)
                if not isinstance(patch, dict) or "counts_toward_final" not in patch:
                    item["counts_toward_final"] = True
        with contextlib.redirect_stdout(io.StringIO()):
            Main.apply_manual_grades(courses, self.manual, Main.DEFAULT_TARGET_PCT)
        for course in courses:
            course["standing_delta"] = None
            course["changed_items"] = []
        self.courses = courses

    # ------------------------------------------------------------------ view
    def _refresh_courses(self, select: int | None = None) -> None:
        index = self.course_list.currentRow() if select is None else select
        self._updating = True
        self.course_list.clear()
        for course in self.courses:
            standing = course.get("standing_percentage")
            letter = letter_for_course(
                course, Main.as_float(self._block(course).get("a_plus_minimum"))
            )
            standing_text = f"{fmt_number(standing, 2)}%" if standing is not None else "not graded"
            entry = QListWidgetItem(
                f"{course.get('course_name', 'Course')}\n{standing_text}  ·  {letter}"
            )
            entry.setSizeHint(QSize(0, 46))
            entry.setForeground(QColor(Main.standing_color(standing)))
            self.course_list.addItem(entry)
        self._updating = False

        if not self.courses:
            self._clear_course_view()
            return
        index = min(max(index, 0), len(self.courses) - 1)
        self.course_list.setCurrentRow(index)
        self._show_course(index)

    def _clear_course_view(self) -> None:
        self.course_name_label.setText("—")
        for label in self.stat_labels.values():
            label.setText("—")
        self.warning_label.setText("")
        self.warning_label.hide()
        self.items_tree.clear()
        self.manual_tree.clear()

    def _show_course(self, index: int) -> None:
        if self._updating or not (0 <= index < len(self.courses)):
            return
        course = self.courses[index]
        block = self._block(course)
        weights_mode = (course.get("weighting_mode") or "points") == "weights"

        self._updating = True
        self.target_spin.setValue(
            Main.as_float(block.get("a_plus_minimum")) or Main.DEFAULT_TARGET_PCT
        )
        self._updating = False

        self.course_name_label.setText(str(course.get("course_name") or "Course"))

        standing = Main.as_float(course.get("standing_percentage"))
        standing_label = self.stat_labels["standing"]
        standing_label.setText(f"{fmt_number(standing, 2)}%")
        standing_label.setStyleSheet(
            f"color:{Main.standing_color(standing)}; font-weight:600;"
        )
        minimum = Main.as_float(block.get("a_plus_minimum"))
        self.stat_labels["letter"].setText(letter_for_course(course, minimum))
        self.stat_labels["letter"].setToolTip(
            f"A+ starts at {minimum:g}% in this course" if minimum is not None else ""
        )

        unit = "%" if weights_mode else " pts"
        graded = Main.as_float(course.get("weight_completed_pct"))
        remaining = Main.as_float(course.get("weight_remaining_pct"))
        self.stat_labels["graded"].setText(
            f"{fmt_number(graded, 1)}{unit}" if graded is not None else "—"
        )
        self.stat_labels["remaining"].setText(
            f"{fmt_number(remaining, 1)}{unit}" if remaining is not None else "—"
        )

        projection = course.get("projection") or {}
        needed = Main.as_float(projection.get("needed_for_target_pct"))
        self.stat_labels["needed"].setText(
            f"{fmt_number(needed, 1)}% on remaining" if needed is not None else "—"
        )
        self.stat_labels["projection"].setText(
            " / ".join(
                fmt_number(projection.get(key), 1) + "%"
                for key in ("worst_case_pct", "expected_pct", "best_case_pct")
            )
        )
        d2l_final = Main.as_float(course.get("d2l_final_percentage"))
        self.stat_labels["d2l"].setText(
            f"{fmt_number(d2l_final, 2)}%" if d2l_final is not None else "—"
        )

        warnings = list(course.get("warnings") or [])
        if course.get("invalid"):
            warning_text = f"Result suppressed: {course.get('invalid_reason') or 'invalid weights'}"
            self.warning_label.setStyleSheet(f"color:{BAD};")
        elif warnings:
            warning_text = "Warning: " + "; ".join(str(w) for w in warnings)
            self.warning_label.setStyleSheet(f"color:{WARN};")
        else:
            warning_text = ""
        self.warning_label.setText(warning_text)
        self.warning_label.setToolTip(warning_text)
        self.warning_label.setVisible(bool(warning_text))

        self._fill_items(course)
        self._fill_manual(course, block)

    def _fill_items(self, course: dict) -> None:
        weights_mode = (course.get("weighting_mode") or "points") == "weights"
        self.items_tree.clear()
        for item in course.get("items") or []:
            name = str(item.get("name") or "—")
            if item.get("planned"):
                name += "  (planned)"
            counts = bool(item.get("counts_toward_final", True))
            weight = Main.as_float(item.get("effective_weight"))
            weight_text = (
                f"{weight:.2f}{'%' if weights_mode else ' pt'}" if weight is not None else "—"
            )
            percent = Main.as_float(item.get("percentage"))
            source = str(item.get("source") or "d2l")
            row = QTreeWidgetItem(
                [
                    str(item.get("category") or "—"),
                    name,
                    weight_text,
                    fmt_points(item.get("points_earned"), item.get("points_possible")),
                    fmt_number(percent, 2) + "%" if percent is not None else "—",
                    source,
                    "yes" if counts else "no",
                ]
            )
            if percent is not None:
                row.setForeground(4, QColor(Main.standing_color(percent)))
            if source in {"manual", "manual-override"}:
                row.setForeground(5, QColor(Main.DASH_BONUS))
            if item.get("planned"):
                font = row.font(1)
                font.setItalic(True)
                row.setFont(1, font)
            if not counts:
                for column in range(7):
                    row.setForeground(column, QColor("#94A3B8"))
                font = row.font(1)
                font.setStrikeOut(True)
                row.setFont(1, font)
            row.setData(
                0,
                Qt.ItemDataRole.UserRole,
                ("item", item.get("grade_object_id"), item.get("name"), counts, source),
            )
            self.items_tree.addTopLevelItem(row)

    def _fill_manual(self, course: dict, block: dict) -> None:
        self.manual_tree.clear()
        weights_mode = (course.get("weighting_mode") or "points") == "weights"

        for index, entry in enumerate(block.get("items") or []):
            if not isinstance(entry, dict):
                continue
            earned = Main.as_float(entry.get("points_earned"))
            possible = Main.as_float(entry.get("points_possible"))
            percent = Main.as_float(entry.get("percentage"))
            if percent is None and earned is not None and possible not in (None, 0):
                percent = earned / possible * 100.0
            weight = Main.as_float(entry.get("weight", entry.get("item_weight")))
            row = QTreeWidgetItem(
                [
                    "Item",
                    str(entry.get("name") or "—"),
                    str(entry.get("category") or "—"),
                    f"{weight:.2f}{'%' if weights_mode else ''}" if weight is not None else "—",
                    fmt_points(earned, possible),
                    fmt_number(percent, 2) + "%" if percent is not None else "—",
                    "yes" if entry.get("planned") else "",
                ]
            )
            row.setData(0, Qt.ItemDataRole.UserRole, ("item", index))
            self.manual_tree.addTopLevelItem(row)

        for key, patch in (block.get("overrides") or {}).items():
            if not isinstance(patch, dict):
                continue
            earned = Main.as_float(patch.get("points_earned"))
            possible = Main.as_float(patch.get("points_possible"))
            percent = Main.as_float(patch.get("percentage"))
            weight = Main.as_float(patch.get("weight", patch.get("item_weight")))
            row = QTreeWidgetItem(
                [
                    "Override",
                    str(key),
                    str(patch.get("category") or "—"),
                    f"{weight:.2f}{'%' if weights_mode else ''}" if weight is not None else "—",
                    fmt_points(earned, possible),
                    fmt_number(percent, 2) + "%" if percent is not None else "—",
                    "",
                ]
            )
            row.setData(0, Qt.ItemDataRole.UserRole, ("override", key))
            self.manual_tree.addTopLevelItem(row)

    # ------------------------------------------------------------------ exclusions
    @staticmethod
    def _override_key(overrides: dict, object_id, name) -> str:
        """Reuse an existing override key for an item, otherwise use its grade object id."""
        for key in overrides:
            if str(key) == str(object_id) or str(key).strip().lower() == str(name or "").strip().lower():
                return str(key)
        return str(object_id or name)

    def _override_patch(self, overrides: dict, item: dict) -> dict | None:
        key = self._override_key(overrides, item.get("grade_object_id"), item.get("name"))
        patch = overrides.get(key)
        return patch if isinstance(patch, dict) else None

    def toggle_item_exclusion(self) -> None:
        row = self.items_tree.currentItem()
        data = row.data(0, Qt.ItemDataRole.UserRole) if row is not None else None
        if not data:
            QMessageBox.information(
                self, "Exclude item", "Select an item in the Grade items table first."
            )
            return
        _kind, object_id, name, counts, source = data
        if source == "manual":
            QMessageBox.information(
                self,
                "Manual item",
                "Manual items are yours already; delete the entry in the Manual grades tab instead.",
            )
            return
        index = self.course_list.currentRow()
        if not (0 <= index < len(self.courses)):
            return
        block = self._block(self.courses[index])
        overrides = block.setdefault("overrides", {})
        key = self._override_key(overrides, object_id, name)

        if counts:
            patch = self._override_patch(overrides, {"grade_object_id": object_id, "name": name})
            if patch is None:
                patch = {}
            patch["counts_toward_final"] = False
            patch.setdefault("_excluded_original", True)
            overrides[key] = patch
        else:
            patch = overrides.get(key)
            if isinstance(patch, dict):
                patch.pop("counts_toward_final", None)
                patch.pop("_excluded_original", None)
                if not patch:
                    overrides.pop(key, None)
            else:
                overrides[key] = {"counts_toward_final": True}

        self.save_manual()
        self._recompute()
        self._refresh_courses(index)
        for row_index in range(self.items_tree.topLevelItemCount()):
            candidate = self.items_tree.topLevelItem(row_index)
            data = candidate.data(0, Qt.ItemDataRole.UserRole)
            if data and (str(data[1]) == str(object_id) or str(data[2]) == str(name)):
                self.items_tree.setCurrentItem(candidate)
                break
        self.statusBar().showMessage(
            f"{name}: {'excluded from final grade' if counts else 'counted toward final grade'}"
        )

    # ------------------------------------------------------------------ actions
    def _target_changed(self) -> None:
        if self._updating:
            return
        index = self.course_list.currentRow()
        if not (0 <= index < len(self.courses)):
            return
        block = self._block(self.courses[index])
        minimum = round(self.target_spin.value(), 1)
        block["a_plus_minimum"] = minimum
        block["target_percentage"] = minimum
        self.save_manual()
        self._recompute()
        self._refresh_courses(index)

    def add_manual_item(self) -> None:
        index = self.course_list.currentRow()
        if not (0 <= index < len(self.courses)):
            return
        course = self.courses[index]
        block = self._block(course)
        dialog = ManualItemDialog(course, block, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            block.setdefault("items", []).append(dialog.entry)
            self.save_manual()
            self._recompute()
            self._refresh_courses(index)

    def add_override(self) -> None:
        index = self.course_list.currentRow()
        if not (0 <= index < len(self.courses)):
            return
        course = self.courses[index]
        block = self._block(course)
        dialog = OverrideDialog(course, self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            block.setdefault("overrides", {})[dialog.item_name] = dialog.patch
            self.save_manual()
            self._recompute()
            self._refresh_courses(index)

    def delete_manual_entry(self) -> None:
        row = self.manual_tree.currentItem()
        if row is None:
            return
        data = row.data(0, Qt.ItemDataRole.UserRole)
        if not data:
            return
        kind, key = data
        index = self.course_list.currentRow()
        if not (0 <= index < len(self.courses)):
            return
        block = self._block(self.courses[index])
        label = "manual item" if kind == "item" else "override"
        if (
            QMessageBox.question(self, "Delete entry", f"Delete this {label}?")
            != QMessageBox.StandardButton.Yes
        ):
            return
        if kind == "item":
            items = block.get("items") or []
            if 0 <= key < len(items):
                del items[key]
        else:
            (block.get("overrides") or {}).pop(key, None)
        self.save_manual()
        self._recompute()
        self._refresh_courses(index)

    # ------------------------------------------------------------------ sync
    def start_sync(self) -> None:
        if self.proc is not None and self.proc.state() != QProcess.ProcessState.NotRunning:
            return
        self.save_manual()
        self.log.clear()
        self.log_dock.show()
        self.sync_button.setEnabled(False)
        self.statusBar().showMessage("Syncing grades from D2L…")

        self.proc = QProcess(self)
        self.proc.setWorkingDirectory(str(BASE_DIR))
        self.proc.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.proc.readyReadStandardOutput.connect(self._drain_sync_log)
        self.proc.finished.connect(self._sync_finished)
        self.proc.start(
            sys.executable,
            [str(BASE_DIR / "Main.py"), "--mode", "grades", "--headless", "--no-prompt"],
        )

    def _drain_sync_log(self) -> None:
        if self.proc is None:
            return
        chunk = bytes(self.proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        self.log.moveCursor(QTextCursor.MoveOperation.End)
        self.log.insertPlainText(chunk)

    def _sync_finished(self, exit_code: int, _status) -> None:
        self.sync_button.setEnabled(True)
        if exit_code == 0:
            self.statusBar().showMessage("Sync complete")
            self.load_data()
        else:
            self.statusBar().showMessage(f"Sync failed (exit code {exit_code})")
            self.log.appendPlainText(
                "\nSync failed. If the D2L login expired, run `python Main.py` once in a "
                "terminal to sign in again, then retry."
            )


def main() -> None:
    app = QApplication(sys.argv)
    app.setApplicationName("D2L Grade Dashboard")
    app.setStyle("Fusion")
    window = Dashboard()
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
