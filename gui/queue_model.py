"""Qt table model and multi-criteria live filter proxy for the compression queue."""

from __future__ import annotations

import fnmatch
from collections.abc import Callable
from pathlib import Path
from typing import Any

from PySide6.QtCore import (
    QAbstractTableModel,
    QModelIndex,
    QPersistentModelIndex,
    QSortFilterProxyModel,
    Qt,
    Slot,
)
from PySide6.QtGui import QColor

from core.models import FileTask, TaskStatus
from core.utils import human_size

COL_CHECK = 0
COL_FILE = 1
COL_CATEGORY = 2
COL_ORIG = 3
COL_COMP = 4
COL_SAVED = 5
COL_ENGINE = 6
COL_STATUS = 7

COLUMNS: tuple[str, ...] = (
    "",
    "File",
    "Category",
    "Original Size",
    "Compressed Size",
    "Saved (%)",
    "Engine",
    "Status",
)

_STATUS_COLORS: dict[TaskStatus, QColor] = {
    TaskStatus.PENDING: QColor("#cbd5e1"),
    TaskStatus.RUNNING: QColor("#60a5fa"),
    TaskStatus.DONE: QColor("#4ade80"),
    TaskStatus.BUNDLED: QColor("#34d399"),
    TaskStatus.SKIPPED_OPTIMAL: QColor("#facc15"),
    TaskStatus.SKIPPED_DISABLED: QColor("#a1a1aa"),
    TaskStatus.FAILED: QColor("#f87171"),
    TaskStatus.CANCELLED: QColor("#9ca3af"),
}


class QueueTableModel(QAbstractTableModel):
    """Table model storing queued FileTasks with O(1) lookup by task ID."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._tasks: list[FileTask] = []
        self._id_to_row: dict[int, int] = {}
        self._seen_paths: set[Path] = set()

    def rowCount(
        self,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),
    ) -> int:
        if parent.isValid():
            return 0
        return len(self._tasks)

    def columnCount(
        self,
        parent: QModelIndex | QPersistentModelIndex = QModelIndex(),
    ) -> int:
        if parent.isValid():
            return 0
        return len(COLUMNS)

    def headerData(
        self,
        section: int,
        orientation: Qt.Orientation,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if (
            orientation == Qt.Orientation.Horizontal
            and role == Qt.ItemDataRole.DisplayRole
            and 0 <= section < len(COLUMNS)
        ):
            return COLUMNS[section]
        return None

    def flags(self, index: QModelIndex | QPersistentModelIndex) -> Qt.ItemFlag:
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        base = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if index.column() == COL_CHECK:
            return base | Qt.ItemFlag.ItemIsUserCheckable
        return base

    def data(
        self,
        index: QModelIndex | QPersistentModelIndex,
        role: int = Qt.ItemDataRole.DisplayRole,
    ) -> Any:
        if not index.isValid():
            return None
        row = index.row()
        col = index.column()
        if not (0 <= row < len(self._tasks)):
            return None
        task = self._tasks[row]

        if role == Qt.ItemDataRole.CheckStateRole and col == COL_CHECK:
            return Qt.CheckState.Checked if task.checked else Qt.CheckState.Unchecked

        if role == Qt.ItemDataRole.DisplayRole:
            if col == COL_CHECK:
                return ""
            if col == COL_FILE:
                return task.path.name
            if col == COL_CATEGORY:
                return task.category.value
            if col == COL_ORIG:
                return human_size(task.size)
            if col == COL_COMP:
                return (
                    human_size(task.compressed_size)
                    if task.compressed_size is not None
                    else "—"
                )
            if col == COL_SAVED:
                if task.compressed_size is None:
                    return "—"
                return f"{task.saved_pct:.1f}%"
            if col == COL_ENGINE:
                return task.engine or "—"
            if col == COL_STATUS:
                return task.status.value

        if role == Qt.ItemDataRole.UserRole:
            if col == COL_CHECK:
                return 1 if task.checked else 0
            if col == COL_FILE:
                return task.path.name.lower()
            if col == COL_CATEGORY:
                return task.category.value
            if col == COL_ORIG:
                return task.size
            if col == COL_COMP:
                return (
                    task.compressed_size if task.compressed_size is not None else -1
                )
            if col == COL_SAVED:
                return task.saved_pct
            if col == COL_ENGINE:
                return task.engine.lower()
            if col == COL_STATUS:
                return task.status.value

        if role == Qt.ItemDataRole.ForegroundRole and col == COL_STATUS:
            return _STATUS_COLORS.get(task.status)

        if role == Qt.ItemDataRole.TextAlignmentRole and col in (
            COL_ORIG,
            COL_COMP,
            COL_SAVED,
        ):
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)

        if role == Qt.ItemDataRole.ToolTipRole:
            lines = [
                str(task.path),
                f"Detected: {task.category.value} ({task.fmt} · {task.mime})",
            ]
            if task.output_path is not None:
                lines.append(f"Output: {task.output_path}")
            if task.message:
                lines.append(f"Note: {task.message}")
            return "\n".join(lines)

        return None

    def setData(
        self,
        index: QModelIndex | QPersistentModelIndex,
        value: Any,
        role: int = Qt.ItemDataRole.EditRole,
    ) -> bool:
        if not index.isValid() or index.column() != COL_CHECK:
            return False
        if role == Qt.ItemDataRole.CheckStateRole:
            row = index.row()
            if 0 <= row < len(self._tasks):
                checked = (
                    value == Qt.CheckState.Checked
                    or value == Qt.CheckState.Checked.value
                    or bool(value)
                )
                if self._tasks[row].checked != checked:
                    self._tasks[row].checked = checked
                    self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
                return True
        return False

    @Slot(list)
    def add_tasks(self, tasks: list[FileTask]) -> int:
        fresh = [t for t in tasks if t.path not in self._seen_paths]
        if not fresh:
            return 0
        start = len(self._tasks)
        end = start + len(fresh) - 1
        self.beginInsertRows(QModelIndex(), start, end)
        for offset, task in enumerate(fresh):
            self._tasks.append(task)
            self._id_to_row[task.id] = start + offset
            self._seen_paths.add(task.path)
        self.endInsertRows()
        return len(fresh)

    @Slot(int)
    def update_task(self, task_id: int) -> None:
        row = self._id_to_row.get(task_id)
        if row is None or not (0 <= row < len(self._tasks)):
            return
        left = self.index(row, 0)
        right = self.index(row, len(COLUMNS) - 1)
        self.dataChanged.emit(left, right)

    def remove_where(self, predicate: Callable[[FileTask], bool]) -> int:
        kept = [t for t in self._tasks if not predicate(t)]
        removed = len(self._tasks) - len(kept)
        if removed == 0:
            return 0
        self.beginResetModel()
        self._tasks = kept
        self._id_to_row = {t.id: idx for idx, t in enumerate(self._tasks)}
        self._seen_paths = {t.path for t in self._tasks}
        self.endResetModel()
        return removed

    def task_at(self, row: int) -> FileTask | None:
        if 0 <= row < len(self._tasks):
            return self._tasks[row]
        return None

    def all_tasks(self) -> list[FileTask]:
        return list(self._tasks)

    def checked_tasks(self) -> list[FileTask]:
        return [t for t in self._tasks if t.checked]

    def set_checked(self, rows: list[int], checked: bool) -> None:
        if not rows:
            return
        changed_rows: list[int] = []
        for row in rows:
            if 0 <= row < len(self._tasks) and self._tasks[row].checked != checked:
                self._tasks[row].checked = checked
                changed_rows.append(row)
        if changed_rows:
            top = self.index(min(changed_rows), COL_CHECK)
            bottom = self.index(max(changed_rows), COL_CHECK)
            self.dataChanged.emit(top, bottom, [Qt.ItemDataRole.CheckStateRole])


class QueueFilterProxy(QSortFilterProxyModel):
    """Live multi-filter proxy supporting glob/substring query, category, and min size."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent)
        self._query: str = ""
        self._category: str = "All"
        self._min_size: int = 0
        self.setDynamicSortFilter(True)

    @Slot(str)
    def set_query(self, query: str) -> None:
        cleaned = query.strip().lower()
        if cleaned != self._query:
            self._query = cleaned
            self.invalidateFilter()

    @Slot(str)
    def set_category(self, category: str) -> None:
        if category != self._category:
            self._category = category
            self.invalidateFilter()

    def set_min_size(self, min_bytes: int) -> None:
        if min_bytes != self._min_size:
            self._min_size = min_bytes
            self.invalidateFilter()

    def filterAcceptsRow(
        self,
        source_row: int,
        source_parent: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        model = self.sourceModel()
        if not isinstance(model, QueueTableModel):
            return True
        task = model.task_at(source_row)
        if task is None:
            return False

        if self._category != "All" and task.category.value != self._category:
            return False

        if self._min_size > 0 and task.size < self._min_size:
            return False

        if self._query:
            name_low = task.path.name.lower()
            if "*" in self._query or "?" in self._query:
                if not fnmatch.fnmatchcase(name_low, self._query):
                    return False
            else:
                if self._query not in name_low and self._query not in str(task.path).lower():
                    return False

        return True

    def lessThan(
        self,
        source_left: QModelIndex | QPersistentModelIndex,
        source_right: QModelIndex | QPersistentModelIndex,
    ) -> bool:
        left_val = self.sourceModel().data(source_left, Qt.ItemDataRole.UserRole)
        right_val = self.sourceModel().data(source_right, Qt.ItemDataRole.UserRole)
        if left_val is None:
            return True
        if right_val is None:
            return False
        try:
            return bool(left_val < right_val)
        except TypeError:
            return str(left_val) < str(right_val)
