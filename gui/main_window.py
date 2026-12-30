"""Main PySide6 Desktop GUI window for SmartCompress."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtCore import Qt, QTimer, Slot
from PySide6.QtGui import QAction, QCloseEvent, QDragEnterEvent, QDropEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QGridLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTableView,
    QToolBar,
    QVBoxLayout,
    QWidget,
)

from core.models import (
    BatchSummary,
    Category,
    CompressionSettings,
    ExecMode,
    FileTask,
    QualityProfile,
    ResourceMode,
    TaskStatus,
    VideoPreset,
)
from core.utils import human_size
from engines.base import Capabilities
from gui.queue_model import (
    COL_CATEGORY,
    COL_CHECK,
    COL_COMP,
    COL_ENGINE,
    COL_FILE,
    COL_ORIG,
    COL_SAVED,
    COL_STATUS,
    QueueFilterProxy,
    QueueTableModel,
)
from gui.workers import BatchController, CapabilityWorker, ScanWorker

_SIZE_FILTERS: tuple[tuple[str, int], ...] = (
    ("All Sizes", 0),
    ("> 10 MB", 10 * 1024 * 1024),
    ("> 100 MB", 100 * 1024 * 1024),
    ("> 500 MB", 500 * 1024 * 1024),
)

_BADGE_KEYS: tuple[tuple[str, str], ...] = (
    ("nvenc", "NVENC"),
    ("ffmpeg", "FFmpeg"),
    ("oxipng", "oxipng"),
    ("jpegtran", "jpegtran"),
    ("cjxl", "cjxl"),
    ("7z", "7z"),
    ("upx", "UPX"),
    ("gltfpack", "gltfpack"),
)


class MainWindow(QMainWindow):
    """SmartCompress main desktop window with live search, filtering, and safe governor."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("SmartCompress — Universal Lossless & Smart Compression")
        self.resize(1320, 800)
        self.setAcceptDrops(True)

        self.model = QueueTableModel(self)
        self.proxy = QueueFilterProxy(self)
        self.proxy.setSourceModel(self.model)

        self.controller = BatchController(self)
        self._caps: Capabilities | None = None
        self._active_workers: list[CapabilityWorker | ScanWorker] = []
        self._closing_timer: QTimer | None = None
        self._settings_widgets: list[QWidget] = []
        self._toolbar_actions: list[QAction] = []

        self._build_toolbar()
        self._build_body()
        self._connect_signals()

        self.statusBar().showMessage(self.controller.governor.status_text())
        self._start_capability_probe()

    # ------------------------------------------------------------------ UI Construction
    def _build_toolbar(self) -> None:
        tb = QToolBar("Main Toolbar", self)
        tb.setMovable(False)
        self.addToolBar(tb)

        self.act_add_files = QAction("Add Files", self)
        self.act_add_files.triggered.connect(self._on_add_files)
        tb.addAction(self.act_add_files)

        self.act_scan_folder = QAction("Scan Folder (Recursive)", self)
        self.act_scan_folder.triggered.connect(self._on_scan_folder)
        tb.addAction(self.act_scan_folder)

        tb.addSeparator()

        self.act_remove_checked = QAction("Remove Checked", self)
        self.act_remove_checked.triggered.connect(self._on_remove_checked)
        tb.addAction(self.act_remove_checked)

        self.act_clear_completed = QAction("Clear Completed", self)
        self.act_clear_completed.triggered.connect(self._on_clear_completed)
        tb.addAction(self.act_clear_completed)

        self._toolbar_actions = [
            self.act_add_files,
            self.act_scan_folder,
            self.act_remove_checked,
            self.act_clear_completed,
        ]

    def _build_body(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        root_layout = QVBoxLayout(central)
        root_layout.setContentsMargins(10, 10, 10, 8)
        root_layout.setSpacing(8)

        splitter = QSplitter(Qt.Orientation.Horizontal, central)
        root_layout.addWidget(splitter, stretch=1)

        # ---- Left pane: filter bar + queue table ----
        left_pane = QWidget(splitter)
        left_layout = QVBoxLayout(left_pane)
        left_layout.setContentsMargins(0, 0, 6, 0)
        left_layout.setSpacing(8)

        filter_row = QHBoxLayout()
        filter_row.setSpacing(6)

        self.search_input = QLineEdit(left_pane)
        self.search_input.setPlaceholderText("Search… e.g. *.mp4, kuliah")
        self.search_input.setClearButtonEnabled(True)
        filter_row.addWidget(self.search_input, stretch=3)

        self.category_combo = QComboBox(left_pane)
        self.category_combo.addItem("All")
        for cat in Category:
            self.category_combo.addItem(cat.value)
        filter_row.addWidget(self.category_combo, stretch=1)

        self.min_size_combo = QComboBox(left_pane)
        for label, byte_val in _SIZE_FILTERS:
            self.min_size_combo.addItem(label, byte_val)
        filter_row.addWidget(self.min_size_combo, stretch=1)

        self.btn_select_filtered = QPushButton("Select All Filtered", left_pane)
        filter_row.addWidget(self.btn_select_filtered)

        self.btn_deselect_all = QPushButton("Deselect All", left_pane)
        filter_row.addWidget(self.btn_deselect_all)

        self.lbl_selection_counter = QLabel("0 selected · 0 B", left_pane)
        self.lbl_selection_counter.setStyleSheet("color: #93c5fd; font-weight: 600; padding-left: 6px;")
        filter_row.addWidget(self.lbl_selection_counter)

        left_layout.addLayout(filter_row)

        self.table = QTableView(left_pane)
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.setAlternatingRowColors(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(28)

        hdr = self.table.horizontalHeader()
        hdr.setStretchLastSection(True)
        hdr.setSectionResizeMode(COL_CHECK, QHeaderView.ResizeMode.Fixed)
        self.table.setColumnWidth(COL_CHECK, 34)
        hdr.setSectionResizeMode(COL_FILE, QHeaderView.ResizeMode.Interactive)
        self.table.setColumnWidth(COL_FILE, 260)
        hdr.setSectionResizeMode(COL_CATEGORY, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_ORIG, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_COMP, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_SAVED, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_ENGINE, QHeaderView.ResizeMode.ResizeToContents)
        hdr.setSectionResizeMode(COL_STATUS, QHeaderView.ResizeMode.Stretch)

        left_layout.addWidget(self.table, stretch=1)

        # ---- Right pane: settings sidebar in scroll area ----
        scroll = QScrollArea(splitter)
        scroll.setWidgetResizable(True)
        scroll.setMinimumWidth(340)
        scroll.setMaximumWidth(420)

        sidebar = QWidget()
        sb_layout = QVBoxLayout(sidebar)
        sb_layout.setContentsMargins(6, 0, 6, 0)
        sb_layout.setSpacing(10)

        # 1. Execution Mode
        grp_exec = QGroupBox("Execution Mode", sidebar)
        exec_lay = QVBoxLayout(grp_exec)
        self.radio_individual = QRadioButton("Individual Optimize", grp_exec)
        self.radio_individual.setChecked(True)
        self.radio_bundle = QRadioButton(
            "Optimize && Bundle (Single Archive)", grp_exec
        )
        exec_lay.addWidget(self.radio_individual)
        exec_lay.addWidget(self.radio_bundle)

        arc_row = QHBoxLayout()
        arc_row.addWidget(QLabel("Archive Format:", grp_exec))
        self.archive_format_combo = QComboBox(grp_exec)
        self.archive_format_combo.addItem(".tar.zst (Zstandard Solid)", "tar.zst")
        self.archive_format_combo.addItem(".7z (LZMA2 Solid)", "7z")
        self.archive_format_combo.addItem(".zip (Universal ZIP Deflate)", "zip")
        self.archive_format_combo.setEnabled(False)
        arc_row.addWidget(self.archive_format_combo, stretch=1)
        exec_lay.addLayout(arc_row)

        gen_row = QHBoxLayout()
        gen_row.addWidget(QLabel("Catch-All Format:", grp_exec))
        self.generic_format_combo = QComboBox(grp_exec)
        self.generic_format_combo.addItem(".zst (Zstandard)", "zst")
        self.generic_format_combo.addItem(".zip (Universal ZIP)", "zip")
        self.generic_format_combo.addItem(".7z (LZMA2)", "7z")
        gen_row.addWidget(self.generic_format_combo, stretch=1)
        exec_lay.addLayout(gen_row)
        sb_layout.addWidget(grp_exec)

        # 2. Quality & Media Settings
        grp_qual = QGroupBox("Quality && Media Pipeline", sidebar)
        qual_lay = QVBoxLayout(grp_qual)
        qual_lay.setSpacing(6)

        qual_lay.addWidget(QLabel("Quality Profile:", grp_qual))
        self.profile_combo = QComboBox(grp_qual)
        self.profile_combo.addItem("Strictly Lossless", QualityProfile.LOSSLESS.value)
        self.profile_combo.addItem(
            "Smallest Size (Visually Lossless Media)",
            QualityProfile.SMALLEST.value,
        )
        qual_lay.addWidget(self.profile_combo)

        qual_lay.addWidget(QLabel("Video Preset:", grp_qual))
        self.video_preset_combo = QComboBox(grp_qual)
        self.video_preset_combo.addItem(
            "Zoom / Screen-Record Ultra Small", VideoPreset.ZOOM.value
        )
        self.video_preset_combo.addItem(
            "Visually Lossless (Media / Gameplay)", VideoPreset.MEDIA.value
        )
        self.video_preset_combo.addItem(
            "Mathematically True Lossless (FFV1)", VideoPreset.LOSSLESS.value
        )
        self.video_preset_combo.setItemData(
            2,
            "Warning: Re-encoding lossy MP4s to mathematically lossless will increase file size.",
            Qt.ItemDataRole.ToolTipRole,
        )
        self.video_preset_combo.setCurrentIndex(1)
        qual_lay.addWidget(self.video_preset_combo)

        self.lbl_lossless_video_warn = QLabel(
            "Warning: Re-encoding lossy MP4s to mathematically lossless will increase file size.",
            grp_qual,
        )
        self.lbl_lossless_video_warn.setWordWrap(True)
        self.lbl_lossless_video_warn.setProperty("warning", "true")
        self.lbl_lossless_video_warn.setVisible(False)
        qual_lay.addWidget(self.lbl_lossless_video_warn)

        fps_row = QHBoxLayout()
        fps_row.addWidget(QLabel("Zoom FPS Cap:", grp_qual))
        self.fps_cap_combo = QComboBox(grp_qual)
        self.fps_cap_combo.addItem("Off (Original / VFR)", None)
        self.fps_cap_combo.addItem("15 fps (Slides / Lectures)", 15)
        self.fps_cap_combo.addItem("24 fps (Screen Share)", 24)
        fps_row.addWidget(self.fps_cap_combo, stretch=1)
        qual_lay.addLayout(fps_row)

        self.chk_nvenc = QCheckBox("Use NVIDIA NVENC Hardware Encoder", grp_qual)
        self.chk_nvenc.setChecked(True)
        self.chk_nvenc.setEnabled(False)
        self.chk_nvenc.setToolTip("Probing NVIDIA NVENC hardware encoder availability...")
        qual_lay.addWidget(self.chk_nvenc)

        self.chk_upx = QCheckBox("Enable UPX Executable Packing (EXE/DLL)", grp_qual)
        self.chk_upx.setChecked(False)
        qual_lay.addWidget(self.chk_upx)

        self.chk_jxl = QCheckBox("Lossless JPEG → JXL (when cjxl installed)", grp_qual)
        self.chk_jxl.setChecked(False)
        qual_lay.addWidget(self.chk_jxl)

        self.chk_smart_q85 = QCheckBox(
            "Smart JPEG Q85 (Smallest Profile)", grp_qual
        )
        self.chk_smart_q85.setChecked(False)
        qual_lay.addWidget(self.chk_smart_q85)

        self.chk_lossless_webp = QCheckBox(
            "Convert PNG/BMP/TIFF → Lossless WebP", grp_qual
        )
        self.chk_lossless_webp.setChecked(False)
        qual_lay.addWidget(self.chk_lossless_webp)

        self.chk_voice_opus = QCheckBox(
            "Voice Opus 48 kbps (Smallest Profile)", grp_qual
        )
        self.chk_voice_opus.setChecked(False)
        qual_lay.addWidget(self.chk_voice_opus)

        self.chk_overwrite = QCheckBox(
            "Overwrite Originals (if format unchanged)", grp_qual
        )
        self.chk_overwrite.setChecked(False)
        qual_lay.addWidget(self.chk_overwrite)

        self.chk_verify = QCheckBox(
            "Verify Lossless Integrity (SHA-256 / Pixels)", grp_qual
        )
        self.chk_verify.setChecked(True)
        qual_lay.addWidget(self.chk_verify)

        qual_lay.addWidget(QLabel("Output Folder:", grp_qual))
        out_row = QHBoxLayout()
        self.output_dir_edit = QLineEdit(grp_qual)
        self.output_dir_edit.setPlaceholderText("Beside source (.min)")
        out_row.addWidget(self.output_dir_edit, stretch=1)
        self.btn_browse_out = QPushButton("Browse…", grp_qual)
        out_row.addWidget(self.btn_browse_out)
        self.btn_clear_out = QPushButton("×", grp_qual)
        self.btn_clear_out.setFixedWidth(28)
        self.btn_clear_out.setToolTip("Clear output folder (write beside source)")
        out_row.addWidget(self.btn_clear_out)
        qual_lay.addLayout(out_row)

        sb_layout.addWidget(grp_qual)

        # 3. Resource Governor (always live-switchable via atomic state machine!)
        grp_gov = QGroupBox("Resource Governor (Safe Atomic Switch)", sidebar)
        gov_lay = QVBoxLayout(grp_gov)
        seg_row = QHBoxLayout()
        seg_row.setSpacing(6)

        self.res_button_group = QButtonGroup(self)
        self.res_button_group.setExclusive(True)
        self._res_buttons: dict[ResourceMode, QPushButton] = {}

        for mode in (ResourceMode.LOW, ResourceMode.MEDIUM, ResourceMode.HIGH):
            btn = QPushButton(mode.label, grp_gov)
            btn.setCheckable(True)
            btn.setProperty("segment", "true")
            if mode == ResourceMode.MEDIUM:
                btn.setChecked(True)
            self.res_button_group.addButton(btn)
            self._res_buttons[mode] = btn
            seg_row.addWidget(btn)

        gov_lay.addLayout(seg_row)

        self.lbl_gov_lock = QLabel(self.controller.governor.status_text(), grp_gov)
        self.lbl_gov_lock.setWordWrap(True)
        self.lbl_gov_lock.setProperty("lockState", "normal")
        gov_lay.addWidget(self.lbl_gov_lock)
        sb_layout.addWidget(grp_gov)

        # 4. System Status Badges
        grp_sys = QGroupBox("Detected Accelerators && Tools", sidebar)
        sys_grid = QGridLayout(grp_sys)
        sys_grid.setSpacing(6)
        self._badges: dict[str, QLabel] = {}
        for idx, (key, title) in enumerate(_BADGE_KEYS):
            badge = QLabel(f"{title}: …", grp_sys)
            badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
            badge.setProperty("badge", "off")
            self._badges[key] = badge
            sys_grid.addWidget(badge, idx // 2, idx % 2)
        sb_layout.addWidget(grp_sys)

        sb_layout.addStretch(1)
        scroll.setWidget(sidebar)

        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)

        # Track settings widgets to disable while running (resource buttons stay live!)
        self._settings_widgets = [
            self.radio_individual,
            self.radio_bundle,
            self.archive_format_combo,
            self.generic_format_combo,
            self.profile_combo,
            self.video_preset_combo,
            self.fps_cap_combo,
            self.chk_nvenc,
            self.chk_upx,
            self.chk_jxl,
            self.chk_smart_q85,
            self.chk_lossless_webp,
            self.chk_voice_opus,
            self.chk_overwrite,
            self.chk_verify,
            self.output_dir_edit,
            self.btn_browse_out,
            self.btn_clear_out,
        ]

        # ---- Bottom control & progress bar ----
        bottom_row = QHBoxLayout()
        bottom_row.setSpacing(8)

        self.btn_start = QPushButton("Start Compression", central)
        self.btn_start.setProperty("primary", "true")
        self.btn_start.setMinimumWidth(150)
        bottom_row.addWidget(self.btn_start)

        self.btn_pause = QPushButton("Pause", central)
        self.btn_pause.setEnabled(False)
        self.btn_pause.setMinimumWidth(90)
        bottom_row.addWidget(self.btn_pause)

        self.btn_cancel = QPushButton("Cancel", central)
        self.btn_cancel.setProperty("danger", "true")
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.setMinimumWidth(90)
        bottom_row.addWidget(self.btn_cancel)

        self.progress_bar = QProgressBar(central)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.progress_bar.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        bottom_row.addWidget(self.progress_bar, stretch=1)

        self.lbl_savings_banner = QLabel(
            "Drag && drop files or folders to begin", central
        )
        self.lbl_savings_banner.setProperty("banner", "true")
        bottom_row.addWidget(self.lbl_savings_banner)

        root_layout.addLayout(bottom_row)

    # ------------------------------------------------------------------ Signal Wiring
    def _connect_signals(self) -> None:
        self.search_input.textChanged.connect(self.proxy.set_query)
        self.category_combo.currentTextChanged.connect(self.proxy.set_category)
        self.min_size_combo.currentIndexChanged.connect(self._on_min_size_changed)

        self.btn_select_filtered.clicked.connect(self._on_select_all_filtered)
        self.btn_deselect_all.clicked.connect(self._on_deselect_all)

        self.model.dataChanged.connect(self._refresh_selection_and_savings)
        self.model.rowsInserted.connect(self._refresh_selection_and_savings)
        self.model.rowsRemoved.connect(self._refresh_selection_and_savings)
        self.model.modelReset.connect(self._refresh_selection_and_savings)

        self.radio_bundle.toggled.connect(self.archive_format_combo.setEnabled)
        self.radio_individual.toggled.connect(self.generic_format_combo.setEnabled)
        self.video_preset_combo.currentIndexChanged.connect(
            self._on_video_preset_changed
        )
        self.btn_browse_out.clicked.connect(self._on_browse_output)
        self.btn_clear_out.clicked.connect(self.output_dir_edit.clear)

        for mode, btn in self._res_buttons.items():
            btn.clicked.connect(lambda _checked=False, m=mode: self._on_resource_clicked(m))

        self.btn_start.clicked.connect(self._on_start)
        self.btn_pause.clicked.connect(self._on_pause_resume)
        self.btn_cancel.clicked.connect(self._on_cancel)

        self.controller.task_updated.connect(
            self.model.update_task, Qt.ConnectionType.QueuedConnection
        )
        self.controller.state_changed.connect(
            self._on_governor_state_changed, Qt.ConnectionType.QueuedConnection
        )
        self.controller.transition_started.connect(
            self._on_transition_started, Qt.ConnectionType.QueuedConnection
        )
        self.controller.mode_changed.connect(
            self._on_mode_changed, Qt.ConnectionType.QueuedConnection
        )
        self.controller.progress.connect(
            self._on_progress, Qt.ConnectionType.QueuedConnection
        )
        self.controller.batch_finished.connect(
            self._on_batch_finished, Qt.ConnectionType.QueuedConnection
        )
        self.controller.log.connect(
            self._on_log_message, Qt.ConnectionType.QueuedConnection
        )

    # ------------------------------------------------------------------ Helpers
    def _repolish(self, widget: QWidget) -> None:
        widget.style().unpolish(widget)
        widget.style().polish(widget)
        widget.update()

    def _start_capability_probe(self) -> None:
        # Worker QObject stays on the GUI thread so PySide6 GlobalReceiverV2 always
        # dispatches QueuedConnection slots strictly on the main Qt GUI thread.
        worker = CapabilityWorker(self)
        worker.ready.connect(
            self._on_capabilities_ready, Qt.ConnectionType.QueuedConnection
        )
        self._active_workers.append(worker)
        worker.start()

    def _start_scan(self, paths: list[Path], recursive: bool = True) -> None:
        if not paths:
            return
        self._prune_finished_workers()
        worker = ScanWorker(paths, recursive=recursive, parent=self)
        worker.tasks_found.connect(
            self.model.add_tasks, Qt.ConnectionType.QueuedConnection
        )
        worker.finished.connect(
            self._on_scan_finished, Qt.ConnectionType.QueuedConnection
        )
        self._active_workers.append(worker)
        self.statusBar().showMessage("Scanning files…")
        worker.start()

    def _prune_finished_workers(self) -> None:
        self._active_workers = [w for w in self._active_workers if w.is_running()]

    @Slot(object)
    def _on_capabilities_ready(self, caps: Capabilities) -> None:
        self._caps = caps

        def _set_badge(key: str, title: str, active: bool, tip: str) -> None:
            lbl = self._badges[key]
            lbl.setText(f"{title}: {'ON' if active else 'OFF'}")
            lbl.setProperty("badge", "on" if active else "off")
            lbl.setToolTip(tip)
            self._repolish(lbl)

        nvenc_detail = (
            f"GPU: {caps.gpu_name or 'NVIDIA'} "
            f"(AV1={'yes' if caps.nvenc_av1 else 'no'}, "
            f"HEVC={'yes' if caps.nvenc_hevc else 'no'})"
            if caps.nvenc_available
            else "NVENC unavailable (requires FFmpeg + NVIDIA driver)"
        )
        _set_badge("nvenc", "NVENC", caps.nvenc_available, nvenc_detail)
        for key, title in _BADGE_KEYS[1:]:
            path = caps.binaries.get(key)
            _set_badge(
                key,
                title,
                path is not None,
                path if path else f"{key} not found on PATH (using Python fallback)",
            )

        self.chk_nvenc.setEnabled(
            caps.nvenc_available and not self.controller.is_running()
        )
        self.chk_nvenc.setChecked(caps.nvenc_available)
        self.chk_nvenc.setToolTip(nvenc_detail)

    @Slot(int)
    def _on_scan_finished(self, count: int) -> None:
        self.statusBar().showMessage(
            f"{self.controller.governor.status_text()} — scanned {count} file(s)"
        )
        self._refresh_selection_and_savings()

    def _on_min_size_changed(self, idx: int) -> None:
        byte_val = self.min_size_combo.itemData(idx)
        self.proxy.set_min_size(int(byte_val or 0))

    def _on_video_preset_changed(self, _idx: int) -> None:
        preset = self.video_preset_combo.currentData()
        self.lbl_lossless_video_warn.setVisible(preset == VideoPreset.LOSSLESS.value)
        self.fps_cap_combo.setEnabled(
            preset == VideoPreset.ZOOM.value and not self.controller.is_running()
        )

    def _on_add_files(self) -> None:
        files, _ = QFileDialog.getOpenFileNames(self, "Select Files to Compress")
        if files:
            self._start_scan([Path(f) for f in files], recursive=False)

    def _on_scan_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Folder to Scan")
        if folder:
            self._start_scan([Path(folder)], recursive=True)

    def _on_browse_output(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select Output Directory")
        if folder:
            self.output_dir_edit.setText(folder)

    def _on_remove_checked(self) -> None:
        self.model.remove_where(lambda t: t.checked)

    def _on_clear_completed(self) -> None:
        completed_states = {
            TaskStatus.DONE,
            TaskStatus.BUNDLED,
            TaskStatus.SKIPPED_OPTIMAL,
            TaskStatus.SKIPPED_DISABLED,
        }
        self.model.remove_where(lambda t: t.status in completed_states)

    def _on_select_all_filtered(self) -> None:
        source_rows = [
            self.proxy.mapToSource(self.proxy.index(r, 0)).row()
            for r in range(self.proxy.rowCount())
        ]
        self.model.set_checked(source_rows, True)

    def _on_deselect_all(self) -> None:
        all_rows = list(range(self.model.rowCount()))
        self.model.set_checked(all_rows, False)

    def _refresh_selection_and_savings(self, *_args: Any) -> None:
        checked = self.model.checked_tasks()
        total_sel = sum(t.size for t in checked)
        self.lbl_selection_counter.setText(
            f"{len(checked)} selected · {human_size(total_sel)}"
        )

        all_tasks = self.model.all_tasks()
        saved_total = sum(t.saved_bytes for t in all_tasks)
        done_count = sum(
            1 for t in all_tasks if t.status in (TaskStatus.DONE, TaskStatus.BUNDLED)
        )
        if done_count > 0:
            self.lbl_savings_banner.setText(
                f"Saved {human_size(saved_total)} across {done_count} file(s)"
            )

    def _collect_settings(self) -> CompressionSettings:
        out_text = self.output_dir_edit.text().strip()
        return CompressionSettings(
            profile=QualityProfile(self.profile_combo.currentData()),
            video_preset=VideoPreset(self.video_preset_combo.currentData()),
            use_nvenc=self.chk_nvenc.isChecked() and self.chk_nvenc.isEnabled(),
            resource_mode=self.controller.governor.mode,
            output_dir=Path(out_text) if out_text else None,
            overwrite=self.chk_overwrite.isChecked(),
            enable_upx=self.chk_upx.isChecked(),
            enable_jxl=self.chk_jxl.isChecked(),
            jpeg_smart_q85=self.chk_smart_q85.isChecked(),
            lossless_webp=self.chk_lossless_webp.isChecked(),
            audio_voice_opus=self.chk_voice_opus.isChecked(),
            fps_cap=self.fps_cap_combo.currentData(),
            archive_format=str(self.archive_format_combo.currentData()),
            generic_format=str(self.generic_format_combo.currentData()),
            verify=self.chk_verify.isChecked(),
        )

    def _set_running_ui_state(self, running: bool) -> None:
        self.btn_start.setEnabled(not running)
        self.btn_pause.setEnabled(running)
        self.btn_cancel.setEnabled(running)
        if not running:
            self.btn_pause.setText("Pause")
        for act in self._toolbar_actions:
            act.setEnabled(not running)
        for widget in self._settings_widgets:
            if widget is self.chk_nvenc:
                widget.setEnabled(
                    not running
                    and self._caps is not None
                    and self._caps.nvenc_available
                )
            elif widget is self.archive_format_combo:
                widget.setEnabled(not running and self.radio_bundle.isChecked())
            elif widget is self.generic_format_combo:
                widget.setEnabled(not running and self.radio_individual.isChecked())
            elif widget is self.fps_cap_combo:
                widget.setEnabled(
                    not running
                    and self.video_preset_combo.currentData() == VideoPreset.ZOOM.value
                )
            else:
                widget.setEnabled(not running)

    # ------------------------------------------------------------------ Execution & Governor Slots
    def _on_resource_clicked(self, mode: ResourceMode) -> None:
        ok = self.controller.request_mode(mode)
        if not ok:
            current = self.controller.governor.mode
            self._res_buttons[current].setChecked(True)

    @Slot(str)
    def _on_transition_started(self, target_label: str) -> None:
        for btn in self._res_buttons.values():
            btn.setEnabled(False)
        msg = f"Switching to {target_label} — waiting for active tasks to finish..."
        self.lbl_gov_lock.setText(msg)
        self.lbl_gov_lock.setProperty("lockState", "transitioning")
        self._repolish(self.lbl_gov_lock)
        self.statusBar().showMessage(msg)

    @Slot(str)
    def _on_mode_changed(self, mode_value: str) -> None:
        mode = ResourceMode(mode_value)
        for m, btn in self._res_buttons.items():
            btn.setEnabled(True)
            btn.setChecked(m == mode)
        text = self.controller.governor.status_text()
        self.lbl_gov_lock.setText(text)
        self.lbl_gov_lock.setProperty("lockState", "normal")
        self._repolish(self.lbl_gov_lock)
        self.statusBar().showMessage(text)

    @Slot(str)
    def _on_governor_state_changed(self, status_text: str) -> None:
        if not self.controller.governor.is_locked:
            self.lbl_gov_lock.setText(status_text)
            self.lbl_gov_lock.setProperty("lockState", "normal")
            self._repolish(self.lbl_gov_lock)
        self.statusBar().showMessage(status_text)

    def _on_start(self) -> None:
        runnable_states = {
            TaskStatus.PENDING,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
        }
        selected = [
            t for t in self.model.checked_tasks() if t.status in runnable_states
        ]
        if not selected:
            QMessageBox.information(
                self,
                "Nothing to Compress",
                "Check at least one Pending, Failed, or Cancelled file to compress.",
            )
            return

        for task in selected:
            task.status = TaskStatus.PENDING
            task.compressed_size = None
            task.engine = ""
            task.output_path = None
            task.message = ""
            self.model.update_task(task.id)

        settings = self._collect_settings()
        exec_mode = (
            ExecMode.BUNDLE if self.radio_bundle.isChecked() else ExecMode.INDIVIDUAL
        )
        self._set_running_ui_state(True)
        self.lbl_savings_banner.setText(f"Compressing {len(selected)} file(s)…")
        if not self.controller.start(selected, settings, exec_mode):
            self._set_running_ui_state(False)

    def _on_pause_resume(self) -> None:
        if self.controller.governor.paused:
            self.controller.resume()
            self.btn_pause.setText("Pause")
        else:
            self.controller.pause()
            self.btn_pause.setText("Resume")

    def _on_cancel(self) -> None:
        self.btn_cancel.setEnabled(False)
        self.statusBar().showMessage(
            "Cancelling — stopping active jobs and cleaning up temp files..."
        )
        self.controller.cancel()

    @Slot(int, int)
    def _on_progress(self, done: int, total: int) -> None:
        if total <= 0:
            self.progress_bar.setRange(0, 100)
            self.progress_bar.setValue(0)
            return
        self.progress_bar.setRange(0, total)
        self.progress_bar.setValue(min(done, total))
        self.progress_bar.setFormat(f"{min(done, total)} / {total} (%p%)")

    @Slot(object)
    def _on_batch_finished(self, summary: BatchSummary) -> None:
        self._set_running_ui_state(False)
        pct = (
            (summary.saved_bytes / summary.original_bytes) * 100.0
            if summary.original_bytes > 0
            else 0.0
        )
        if summary.archive_path is not None:
            self.lbl_savings_banner.setText(
                f"Bundled {summary.done} file(s) → {summary.archive_path.name} "
                f"(Saved {human_size(summary.saved_bytes)} / {pct:.1f}%)"
            )
        else:
            self.lbl_savings_banner.setText(
                f"Saved {human_size(summary.saved_bytes)} ({pct:.1f}%) · "
                f"{summary.done} done, {summary.skipped} skipped, {summary.failed} failed"
            )
        self._refresh_selection_and_savings()

    @Slot(str)
    def _on_log_message(self, message: str) -> None:
        self.statusBar().showMessage(message, 8000)

    # ------------------------------------------------------------------ Drag & Drop
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if event.mimeData().hasUrls() and not self.controller.is_running():
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        if self.controller.is_running():
            event.ignore()
            return
        paths = [
            Path(url.toLocalFile())
            for url in event.mimeData().urls()
            if url.isLocalFile()
        ]
        if paths:
            self._start_scan(paths, recursive=True)
            event.acceptProposedAction()

    # ------------------------------------------------------------------ Clean Shutdown
    def closeEvent(self, event: QCloseEvent) -> None:
        if self.controller.is_running():
            reply = QMessageBox.question(
                self,
                "Compression In Progress",
                "Compression tasks are still running. Cancel safely and exit?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            self.controller.cancel()
            event.ignore()
            if self._closing_timer is None:
                self._closing_timer = QTimer(self)
                self._closing_timer.timeout.connect(self._check_deferred_close)
                self._closing_timer.start(150)
            return

        # Stop and join any helper background workers (capability probe / folder scan) cleanly
        for worker in list(self._active_workers):
            if isinstance(worker, ScanWorker):
                worker.stop()
            worker.wait(timeout=3.0)
        self._active_workers.clear()
        event.accept()

    def _check_deferred_close(self) -> None:
        if not self.controller.is_running():
            if self._closing_timer is not None:
                self._closing_timer.stop()
                self._closing_timer = None
            self.close()
