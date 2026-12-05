"""Main window: menus, file open, and the viewport. Thin by design — logic lives in `session.py`.

M2's scope is exactly "open a file, see the toolpath, orbit/pan/zoom". The editor, diagnostics panel
and timeline are M3 and M4, and are deliberately absent rather than stubbed in.

One thing here is not cosmetic. When the simulator **suppresses** geometry — a canned cycle it will
not draw as a straight line through the hole positions — the viewer is looking at an incomplete
toolpath, and a status-bar line is too easy to miss for something that changes what the picture means.
So a banner appears above the viewport and stays until a program loads without suppression. PLAN.md:
*"A previewer that refuses to draw is recoverable; one that draws the wrong path is worse than no
previewer"* — a refusal nobody notices forfeits that.

Loading runs on a background thread (T2.9), so a 100k-line file no longer freezes the window for the
~4.6 s parse-and-simulate takes. `open_file` therefore **returns immediately** and the outcome arrives
on a signal; `open_file_and_wait` is the synchronous wrapper for tests and for a path given on the
command line. Whatever was loaded before stays on screen until a *successful* load replaces it —
through the wait, a failure, or a cancellation.
"""

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QDeadlineTimer, QEventLoop, QSettings, Qt, QThread
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QInputDialog,
    QLabel,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from foursight.fileio.loader import LoadedFile, to_bytes
from foursight.fix.engine import FixContext, apply_fix, get_fix, registered_fixes
from foursight.gui.background import BufferLoader, ProgramLoader, SolidCarver
from foursight.gui.diagnostics_panel import DiagnosticsPanel
from foursight.gui.diff_dialog import DiffDialog, RefusalDialog
from foursight.gui.editor import CodeEditor
from foursight.gui.profile_dialog import ProfileDialog
from foursight.gui.selection import LineSelection, select_line
from foursight.gui.session import OpenedProgram
from foursight.gui.stock_dialog import StockDialog
from foursight.gui.timeline_bar import TimelineBar
from foursight.gui.viewport3d import ToolpathViewport
from foursight.machine.kinematics import KinematicsError, apply_display_transform
from foursight.machine.profile import (
    Kinematics,
    MachineProfile,
    StockCylinder,
    StockEnvelope,
    Tool,
    default_profile_path,
)
from foursight.machine.profile_doc import ProfileDocument
from foursight.sim.stock import apply_stock, describe, stock_from_header, tools_from_header

GCODE_FILTER = "G-code (*.nc *.ngc *.gcode *.tap *.cnc);;All files (*)"
_BANNER_STYLE = "background: #7a2a12; color: #ffe9c9; padding: 5px 9px; font-weight: 600;"


def _tool_numbers(commands) -> tuple[int, ...]:
    """Every distinct T word in the program, in the order they first appear.

    The solid carve has exactly one cutter, so more than one of these is a caveat it has to state. Read
    from the *commands* rather than from the store, which carries no tool information at all — a segment
    knows its source line and its motion type, and deliberately nothing about what was in the spindle.
    """
    seen: dict[int, None] = {}
    for command in commands:
        value = command.words.get("T")
        if value is not None:
            seen.setdefault(int(value), None)
    return tuple(seen)


class MainWindow(QMainWindow):
    """Open a G-code file and look at its toolpath."""

    def __init__(
        self,
        profile: MachineProfile,
        *,
        block_delete: bool = False,
        profile_document: ProfileDocument | None = None,
    ) -> None:
        super().__init__()
        self.profile = profile
        self.block_delete = block_delete
        # The profile as editable text. Passed in by `app.py`, which has already folded any --dialect
        # override into it; re-read from the file when absent, which is what a test constructing a
        # window from a bare profile gets.
        self._document = profile_document
        self._profile_dialog: ProfileDialog | None = None
        self.program: OpenedProgram | None = None
        self._last_directory = str(Path.home())
        self._loader: ProgramLoader | None = None
        self._loading_path: Path | None = None
        self.selection: LineSelection | None = None
        self.fix_history: list[tuple[str, str]] = []  # (fix_id, text before it)
        #: The carve currently in flight, or None. Compared by identity when a result arrives, so a
        #: superseded carve — the user switched frames, loaded another file, or turned the solid off —
        #: lands nowhere instead of drawing the previous program's surface.
        self._carver: SolidCarver | None = None
        #: What the last load from **disk** found: encoding, BOM and line ending. `program.loaded`
        #: cannot answer after a fix, because a buffer reload decodes LF UTF-8 text.
        self._on_disk: LoadedFile | None = None
        #: True only while `_on_solid_toggled` is flipping `Part coordinates` itself, so the frame
        #: toggle's own re-carve does not race the one that is about to follow it.
        self._switching_frame_for_solid = False
        #: True while the cursor is being moved by something other than the user, so the transport does
        #: not follow it back. See `_without_playback_seek` — this is what keeps T3.5 and T15.1 from
        #: forming a loop.
        self._suppress_playback_seek = False

        # `[*]` from the start: Qt warns on `setWindowModified` when the title has no placeholder, and
        # the first load toggles the flag before `_show` sets the program's title.
        self.setWindowTitle("FourSight[*]")
        self.resize(1280, 800)

        self.viewport = ToolpathViewport()
        self.editor = CodeEditor()
        self.diagnostics = DiagnosticsPanel()
        self.timeline = TimelineBar()
        self.banner = QLabel()
        self.banner.setStyleSheet(_BANNER_STYLE)
        self.banner.setWordWrap(True)
        self.banner.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.banner.hide()

        # Code on the left, toolpath on the right. A splitter rather than a fixed layout because the
        # useful ratio depends entirely on the task: reading code wants width, judging geometry wants it
        # all. Sizes are a starting point, not a constraint.
        # Code left, toolpath and diagnostics right. Diagnostics sit *under* the viewport rather than
        # beside the editor: a finding is read and then looked at, so the geometry has to stay in view
        # while the list is scanned.
        # The scrubber sits directly under the viewport, inside the same pane, because it is a control
        # *for* the view rather than a separate one.
        viewport_pane = QWidget()
        viewport_layout = QVBoxLayout(viewport_pane)
        viewport_layout.setContentsMargins(0, 0, 0, 0)
        viewport_layout.setSpacing(0)
        viewport_layout.addWidget(self.viewport, stretch=1)
        viewport_layout.addWidget(self.timeline)

        self.right = QSplitter(Qt.Vertical)
        self.right.addWidget(viewport_pane)
        self.right.addWidget(self.diagnostics)
        self.right.setStretchFactor(0, 4)
        self.right.setStretchFactor(1, 1)
        self.right.setSizes([560, 200])

        self.splitter = QSplitter(Qt.Horizontal)
        self.splitter.addWidget(self.editor)
        self.splitter.addWidget(self.right)
        self.splitter.setStretchFactor(0, 2)
        self.splitter.setStretchFactor(1, 3)
        self.splitter.setSizes([480, 800])

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self.banner)
        layout.addWidget(self.splitter, stretch=1)
        self.setCentralWidget(container)

        # Progress and Cancel live in the status bar so a long load never blocks the window (T2.9).
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(220)
        self.progress.setTextVisible(False)
        self.progress.hide()
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.clicked.connect(self.cancel_load)
        self.cancel_button.hide()
        # Added to the status bar only while a load is running; see `_set_busy` for why they cannot
        # simply be hidden in place.
        self._busy_shown = False

        # The cursor drives the highlight, not just a click: following it costs 0.8 ms at 500k segments
        # (T3.2), and arrow-keying down a program while watching the toolpath light up is the point.
        self.editor.cursorPositionChanged.connect(self._on_cursor_moved)
        # The reverse direction (T3.3). Together these close the sync loop, which is why the click
        # handler must not feed back: see `_on_segment_picked`.
        self.viewport.segment_picked.connect(self._on_segment_picked)
        self.diagnostics.line_activated.connect(self._on_diagnostic_activated)
        self.timeline.scrubbed.connect(self._on_scrubbed)
        # Two signals from the same bar: `scrubbed` names a segment and drives the editor, `advanced`
        # carries the sub-segment position and drives the tool marker. A segment index cannot express
        # where inside a move the tool is, which is the whole difference between scrubbing and playing.
        self.timeline.advanced.connect(self._on_advanced)
        # Qt owns the unsaved flag: typing sets it, and the `[*]` in the window title shows it.
        self.editor.document().modificationChanged.connect(self.setWindowModified)

        self._build_menus()
        self.statusBar().showMessage("Open a G-code file to begin  (Ctrl+O)")

    # ------------------------------------------------------------------ menus

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        self._add(file_menu, "&Open…", QKeySequence.Open, self.prompt_for_file)
        self.reload_action = self._add(file_menu, "&Reload", QKeySequence.Refresh, self.reload)
        self.reload_action.setEnabled(False)
        self._add(file_menu, "&Save", QKeySequence.Save, self.save)
        self._add(file_menu, "Save &as…", QKeySequence.SaveAs, self.save_as)
        file_menu.addSeparator()
        self._add(file_menu, "&Machine profile…", QKeySequence("Ctrl+M"), self.show_profile_dialog)
        self._add(file_menu, "S&tock and tool…", QKeySequence("Ctrl+K"), self.prompt_for_stock)
        file_menu.addSeparator()
        self._add(file_menu, "&Quit", QKeySequence.Quit, self.close)

        fix_menu = self.menuBar().addMenu("Fi&x")
        self.fix_actions: dict[str, QAction] = {}
        for fix_id, fix in sorted(registered_fixes().items(), key=lambda item: item[1].title):
            # A destructive fix is present but must never be the easy default: no shortcut, and the title
            # says so. PLAN.md keeps N-word stripping off by default for reasons the diff cannot show.
            label = f"{fix.title}…" if fix.needs_parameter else fix.title
            if fix.destructive:
                label += "  (destructive)"
            action = QAction(label, self)
            action.setStatusTip(fix.description)
            action.triggered.connect(lambda _checked=False, fix_id=fix_id: self.run_fix(fix_id))
            fix_menu.addAction(action)
            self.fix_actions[fix_id] = action
        fix_menu.addSeparator()
        self.undo_fix_action = self._add(
            fix_menu, "&Undo last fix", QKeySequence.Undo, self.undo_fix
        )
        self.undo_fix_action.setEnabled(False)

        view_menu = self.menuBar().addMenu("&View")
        self._add(view_menu, "&Fit to program", QKeySequence("Ctrl+0"), self.fit_view)
        # Ctrl+Space, not Space. The editor is a text pane that has the focus most of the time, and a
        # bare Space would have to stop inserting spaces for a play button to claim it. A focused
        # transport button still responds to Space on its own, which is where the habit is harmless.
        self._add(
            view_menu,
            "&Play / pause",
            QKeySequence("Ctrl+Space"),
            self.timeline.toggle_playback,
        )
        view_menu.addSeparator()
        # On by default. The viewport distinguishes everything it draws by colour alone — it has no
        # second channel to give the geometry, unlike the diagnostics panel's symbols or the editor's
        # wavy underline — so the key is the second channel, and red-against-green is exactly the
        # distinction that collapses for the commonest colour blindness.
        self.legend_action = QAction("&Legend", self)
        self.legend_action.setCheckable(True)
        self.legend_action.setShortcut(QKeySequence("Ctrl+L"))
        self.legend_action.setToolTip("Show what the toolpath colours mean")
        self.legend_action.toggled.connect(self.viewport.set_legend_visible)
        self.legend_action.setChecked(self.viewport.legend_visible)
        view_menu.addAction(self.legend_action)

        self.part_coordinates_action = QAction("&Part coordinates", self)
        self.part_coordinates_action.setCheckable(True)
        self.part_coordinates_action.setShortcut(QKeySequence("Ctrl+P"))
        self.part_coordinates_action.setToolTip(
            "Show the path as it lies on the part (table mount) or the tool tip (head mount), "
            "instead of machine coordinates"
        )
        self.part_coordinates_action.toggled.connect(self._on_part_coordinates_toggled)
        view_menu.addAction(self.part_coordinates_action)

        view_menu.addSeparator()
        # Ctrl+D, not Ctrl+S (which is Save) and emphatically not
        # Ctrl+P, which has meant "part coordinates" since T4.5. The two are related — a cylinder carve
        # *is* part coordinates — but they are separate questions and a user who has learned one
        # shortcut should not find it doing the other.
        self.solid_action = QAction("&Solid view", self)
        self.solid_action.setCheckable(True)
        self.solid_action.setShortcut(QKeySequence("Ctrl+D"))
        self.solid_action.setToolTip(
            "Carve the stock blank with the cutter and show the result as a shaded solid. "
            "A heightfield, so it cannot show undercuts, and it carves with one tool"
        )
        self.solid_action.toggled.connect(self._on_solid_toggled)
        view_menu.addAction(self.solid_action)

        # Independent of the solid, deliberately. Lines over a solid are the useful combination for
        # asking "which move left that mark", and lines alone is what the application has always been —
        # so neither toggle may imply the other.
        self.toolpath_action = QAction("&Toolpath", self)
        self.toolpath_action.setCheckable(True)
        self.toolpath_action.setShortcut(QKeySequence("Ctrl+T"))
        self.toolpath_action.setToolTip("Show the coloured toolpath lines")
        self.toolpath_action.toggled.connect(self.viewport.set_toolpath_visible)
        self.toolpath_action.setChecked(self.viewport.toolpath_visible)
        view_menu.addAction(self.toolpath_action)

    def _add(self, menu, text: str, shortcut, slot) -> QAction:
        action = QAction(text, self)
        if shortcut is not None:
            action.setShortcut(shortcut)
        action.triggered.connect(slot)
        menu.addAction(action)
        return action

    # ------------------------------------------------------------------ opening

    def prompt_for_file(self) -> None:
        if not self._confirm_discard():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "Open G-code", self._last_directory, GCODE_FILTER
        )
        if path:
            self.open_file(path)

    def open_file(self, path: str | Path) -> None:
        """Start loading ``path`` on a background thread (T2.9).

        Returns immediately; the outcome arrives on `_on_loaded`, `_on_failed` or `_on_cancelled`. At
        100k lines parse plus simulate takes ~4.6 s, and doing that inline made the window look hung.

        Whatever is already loaded stays **untouched and on screen** until a *successful* load replaces
        it — through a failure, a cancellation, or the wait itself. Clearing the viewport up front
        would lose the user's program to a mistyped filename, and drawing nothing under the new name
        would misrepresent what they are looking at.
        """
        path = Path(path)
        # A second Open while one is running: the newer request is what the user wants, so the older
        # load is cancelled rather than queued or refused. Cancelling is not instant — the worker
        # notices on its next progress tick — so the old thread is detached and left to exit on its
        # own, and its signals are disconnected first so a late `loaded` cannot draw the wrong file.
        self._cancel_running_load()

        self._loader = ProgramLoader(
            path, self.profile, block_delete=self.block_delete, parent=self
        )
        self._loader.progressed.connect(self._on_progress)
        self._loader.loaded.connect(self._on_file_loaded)
        self._loader.failed.connect(lambda message: self._on_failed(path, message))
        self._loader.cancelled.connect(lambda: self._on_cancelled(path))
        self._loader.verified.connect(self._on_verified)
        # `_loader` is cleared by the thread's own `finished`, not by `loaded`. Verification runs as a
        # second stage *after* `loaded`, so clearing it there left a live QThread with nothing holding it:
        # `closeEvent` would not wait for it, which is exactly the crash-on-shutdown it exists to prevent.
        # It also keeps Cancel working during the check, which is a 5.9 s stage at 100k lines.
        self._loader.finished.connect(self._on_loader_finished)
        self._loading_path = path

        self._set_busy(True, f"Loading {path.name}…")
        self._loader.start()

    def open_file_and_wait(self, path: str | Path, timeout_ms: int = 30_000) -> bool:
        """Synchronous wrapper: start a load and pump the event loop until it settles.

        For tests and for `foursight-gui part.nc`, where there is no user to wait for. Kept separate
        from `open_file` so the interactive path has no blocking branch to get wrong.
        """
        self.open_file(path)
        deadline = QDeadlineTimer(timeout_ms)
        while self._loader is not None and not deadline.hasExpired():
            QApplication.processEvents(QEventLoop.AllEvents, 20)
        return self.program is not None and self.program.path == Path(path)

    def cancel_load(self) -> None:
        """Cancel an in-flight load, leaving the previous program on screen."""
        if self._loader is not None:
            self.statusBar().showMessage("Cancelling…")
            self._loader.cancel()

    def _cancel_running_load(self) -> None:
        """Detach any running loader so its result can no longer reach the window."""
        if self._loader is None:
            return
        loader, self._loader = self._loader, None
        try:
            loader.progressed.disconnect()
            loader.loaded.disconnect()
            loader.failed.disconnect()
            loader.cancelled.disconnect()
            # Last, so that the four above are gone even if this one raises. Diagnostics from a
            # superseded check must not land: a change of stock supersedes a check on each open.
            loader.verified.disconnect()
        except RuntimeError:  # pragma: no cover - already disconnected
            pass
        loader.cancel()

    # ------------------------------------------------------------------ load outcomes

    def _on_progress(self, done: int, total: int, stage: str) -> None:
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(done)
            self.statusBar().showMessage(f"{stage} {self._loading_name()} — {done:,} of {total:,}")
        else:
            # Parsing has no measurable extent, so the bar runs indeterminate rather than sitting at
            # zero and reading as a stall.
            self.progress.setRange(0, 0)
            self.statusBar().showMessage(f"{stage} {self._loading_name()}…")

    def _on_loaded(self, program: OpenedProgram) -> None:
        self._set_busy(False)
        self._show(program)
        if program.path is not None:
            self._last_directory = str(program.path.parent)

    def _on_file_loaded(self, program: OpenedProgram) -> None:
        """A load from disk: the buffer now equals the file, and the file's format is known."""
        # A file that was not on screen before is a different job, and a different job has a
        # different blank. A reload of the same file keeps the stock that the user set.
        other_job = self._on_disk is None or program.path != self._on_disk.path
        self._on_loaded(program)
        self._on_disk = program.loaded
        self.editor.document().setModified(False)
        if other_job:
            self._choose_stock(program)

    # ------------------------------------------------------------------ stock and tool

    #: Where the stock on screen came from, for the status bar. Empty when the user gave it.
    _stock_origin = ""
    #: The kinematics of the profile file, while a stock with Z zero on its surface has moved the
    #: rotary axis of `self.profile`. None while the two are the same.
    _file_kinematics: Kinematics | None = None

    def _settings(self) -> QSettings:
        """The store for what the operator answers once and not for each job.

        A method so that a test can give the window a file of its own. A test that read the real
        store would pass or fail on what the developer last ticked.
        """
        return QSettings("FourSight", "FourSight")

    def _z_zero_habit(self) -> bool:
        """The last answer to "Z zero is on the surface". Where one zeroes Z is a habit of the
        operator and not a property of one blank, so it outlives the session."""
        return self._settings().value("stock/z_zero_on_surface", False, type=bool)

    def _choose_stock(self, program: OpenedProgram) -> None:
        """Set the stock and the cutter for a file that was not on screen before.

        The program header is the first source. With no header stock the window asks, and no answer
        means no stock: the blank of the previous job must not judge this program. A header that
        names exactly one tool sets the cutter, also to "none" when the carve cannot model that
        tool. With any other header the cutter stays, and the user sees it in the dialog.
        """
        text = program.loaded.text
        tools = tools_from_header(text)
        if len(tools) == 1:
            self.set_tool(tools[0])
        stock = stock_from_header(text, program.simulation.store, self.profile.kinematics)
        # The header gives the diameter only. The status bar says so, or the length reads as a fact
        # about the blank.
        origin = "" if stock is None else " (diameter from the header, length from the toolpath)"
        if stock is None:
            accepted, stock, tool = self._ask_stock()
            if accepted:
                self.set_tool(tool)
        else:
            # The header does not say where Z zero is, so the last answer stands.
            stock = replace(stock, z_zero_on_surface=self._z_zero_habit())
        self.set_stock(stock, origin)

    def prompt_for_stock(self) -> None:
        """Let the user change the stock and the cutter. Cancel changes nothing."""
        accepted, stock, tool = self._ask_stock()
        if accepted:
            self.set_tool(tool)
            self.set_stock(stock)

    def _ask_stock(self) -> tuple[bool, StockEnvelope | None, Tool | None]:
        """Show the stock dialog. Returns whether the user accepted it, the stock and the cutter.

        The dialog is modal, and a modal that no test answers blocks the whole suite. A test that
        opens a file through a window replaces this method for that reason.
        """
        dialog = StockDialog(
            self.profile.stock,
            self.profile.tool,
            self.profile.declared_units,
            z_is_radial=self.profile.kinematics.rotary_axis != "z",
            parent=self,
        )
        if not isinstance(self.profile.stock, StockCylinder):
            dialog.surface_zero.setChecked(self._z_zero_habit())
        if dialog.exec() != StockDialog.Accepted:
            return False, None, None
        return True, dialog.stock(), dialog.tool()

    def set_stock(self, stock: StockEnvelope | None, origin: str = "") -> None:
        """Change the stock and run the pipeline again.

        The stock goes into the profile that all stages read, the same way a dialect override does.
        Thus the verifier and the carve cannot disagree about the blank. A stock with Z zero on its
        surface also moves the rotary axis, which changes the geometry, so the full reload is the
        correct path and not only the available one.
        """
        if isinstance(stock, StockCylinder) and not origin:
            # The user gave this stock, so its Z zero is the answer to remember.
            self._settings().setValue("stock/z_zero_on_surface", stock.z_zero_on_surface)
        self._stock_origin = origin
        if stock == self.profile.stock:
            return
        self.profile = self._with_stock(self.profile, stock)
        if self.program is not None:
            self._reload_from_buffer(self.editor.toPlainText(), "Checking against the new stock…")

    def _with_stock(self, profile: MachineProfile, stock: StockEnvelope | None) -> MachineProfile:
        """``profile`` with ``stock``, and the rotary axis where that stock puts it.

        `apply_stock` starts from the kinematics of the profile file. Without that, a blank of a
        new diameter moves an axis that the last blank moved already, and switching the choice off
        leaves the axis where the last blank put it.
        """
        base = replace(profile, kinematics=self._file_kinematics or profile.kinematics)
        applied = apply_stock(base, stock)
        moved = applied.kinematics != base.kinematics
        self._file_kinematics = base.kinematics if moved else None
        return applied

    def set_tool(self, tool: Tool | None) -> None:
        """Change the cutter of the solid view. No verifier reads it, so only the carve runs again."""
        if tool == self.profile.tool:
            return
        self.profile = replace(self.profile, tool=tool)
        if self.solid_action.isChecked():
            if tool is None:
                self.solid_action.setChecked(False)
            else:
                self._start_carve()

    def _on_failed(self, path: Path, message: str) -> None:
        self._set_busy(False)
        self._report_failure(path, message)

    def _on_cancelled(self, path: Path) -> None:
        """A cancelled load draws nothing — `simulate` raises rather than returning a partial store."""
        self._set_busy(False)
        kept = self.program.path.name if self.program and self.program.path else "nothing"
        self.statusBar().showMessage(f"Cancelled {path.name} — still showing {kept}")

    def _on_loader_finished(self) -> None:
        """The thread has actually exited, so it is safe to forget it.

        Guarded against a superseded loader finishing later and clearing a *newer* one out from under the
        window — `_cancel_running_load` detaches the old thread but cannot make it stop instantly.
        """
        if self._loader is not None and self._loader.isFinished():
            self._loader = None

    def _loading_name(self) -> str:
        return self._loading_path.name if self._loading_path else ""

    def _set_busy(self, busy: bool, message: str = "") -> None:
        """Show or hide the progress bar and Cancel button together.

        Uses `addPermanentWidget`/`removeWidget` rather than `setVisible`, because **`setVisible(False)`
        does not work on a status-bar permanent widget**: `QStatusBar` re-shows everything it manages on
        every reformat, and showing a message causes one. The first version used `setVisible` and the
        widgets stayed on screen for the rest of the session — a finished application looking
        permanently busy, with a Cancel button that did nothing. `removeWidget` is Qt's documented way
        to hide one ("does not delete the widget but hides it").

        `_busy_shown` guards against adding the same widget twice, which would leave a duplicate slot
        in the layout.
        """
        bar = self.statusBar()
        if busy and not self._busy_shown:
            bar.addPermanentWidget(self.progress)
            bar.addPermanentWidget(self.cancel_button)
            self.progress.show()
            self.cancel_button.show()
            self._busy_shown = True
        elif not busy and self._busy_shown:
            bar.removeWidget(self.progress)
            bar.removeWidget(self.cancel_button)
            self._busy_shown = False
        if busy:
            self.progress.setRange(0, 0)
            bar.showMessage(message)

    def reload(self) -> None:
        """Re-read the current file from disk, for an edit made in another editor."""
        if self.program is not None and self.program.path is not None and self._confirm_discard():
            self.open_file(self.program.path)

    # ------------------------------------------------------------------ saving

    def save(self) -> bool:
        """Write the buffer over the loaded file. Returns whether it reached the disk.

        PLAN.md § Fix Engine forbids a *fix* to write the file. This is the user's explicit act.
        """
        if self.program is None:
            return False
        if self.program.path is None:
            return self.save_as()
        return self._write(self.program.path)

    def save_as(self) -> bool:
        """Write the buffer to a chosen file, then load that file so the window describes it."""
        if self.program is None:
            return False
        chosen, _ = QFileDialog.getSaveFileName(
            self, "Save G-code as", self._last_directory, GCODE_FILTER
        )
        if not chosen or not self._write(Path(chosen)):
            return False
        self.open_file(chosen)
        return True

    def _write(self, path: Path) -> bool:
        try:
            path.write_bytes(to_bytes(self.editor.toPlainText(), self._on_disk))
        except (OSError, UnicodeEncodeError) as error:
            QMessageBox.warning(self, "Cannot save file", f"{path}\n\n{error}")
            return False
        self.editor.document().setModified(False)
        self.statusBar().showMessage(f"Saved {path.name}")
        return True

    def _confirm_discard(self) -> bool:
        """Ask before unsaved changes are lost. Returns whether the caller may continue."""
        if self.program is None or not self.editor.document().isModified():
            return True
        answer = QMessageBox.question(
            self,
            "Unsaved changes",
            "The program has changes that are not saved.",
            QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel,
            QMessageBox.Save,
        )
        if answer == QMessageBox.Save:
            return self.save()
        return answer == QMessageBox.Discard

    def _show(self, program: OpenedProgram) -> None:
        self.program = program
        # The editor shows exactly the text that was parsed — `loaded.text`, after decoding and BOM
        # removal — not a re-read of the file. Anything else and the line numbers in the gutter could
        # disagree with the ones in `SourceRef`, which is what T3.2 and T3.4 sync on.
        self.selection = None
        # The timeline goes first. Clearing the toggle below redraws the marker from the timeline and the
        # new store, and `marker_point` refuses a timeline that still describes the previous program.
        self.timeline.set_simulation(program.simulation)
        # The transform belongs to the previous store, so the toggle resets rather than silently
        # displaying the new program untransformed while the menu still shows it checked.
        self.part_coordinates_action.setChecked(False)
        # And the solid, for the stronger version of the same argument: a surface carved from the
        # previous program looks exactly as authoritative as one carved from this one. `set_simulation`
        # below drops the geometry; this drops the claim in the menu that it is still there.
        self._carver = None
        self.solid_action.setChecked(False)
        # "Checking…" rather than an empty list: an empty diagnostics panel reads as "no problems found",
        # which is a claim we have not made yet at this point.
        self.diagnostics.set_pending()
        # Only rewrite the pane when the text actually differs. Re-setting identical text after a
        # buffer reload would reset the cursor and scroll position on every applied fix.
        if self.editor.toPlainText() != program.loaded.text:
            # Guarded: `setPlainText` drops the cursor on line 1, and `set_simulation` above has just
            # rewound the transport. A seek here would put a tool marker on screen for a program nobody
            # has played, on the strength of a cursor move the user did not make.
            with self._without_playback_seek():
                self.editor.setPlainText(program.loaded.text)
        self.viewport.set_simulation(program.simulation)
        self.reload_action.setEnabled(program.path is not None)

        name = program.path.name if program.path else "(buffer)"
        self.setWindowTitle(f"{name}[*] — FourSight")
        stock = self.profile.stock
        # The stock is always named, with its origin when the user did not give it.
        blank = (
            f"  ·  stock{self._stock_origin}: {describe(stock, self.profile.declared_units)}"
            if stock
            else ""
        )
        self.statusBar().showMessage(f"{name}  ·  {program.summary.headline}{blank}")
        self._update_banner(program)

    def _update_banner(self, program: OpenedProgram) -> None:
        """Show the banner only when geometry is *missing*, and always refresh its text.

        Hiding it without clearing the text would leave a stale warning to reappear on the next load.
        """
        warnings = program.summary.warnings()
        self.banner.setText("   ·   ".join(warnings))
        self.banner.setVisible(bool(warnings) and program.summary.incomplete)
        if warnings and not program.summary.incomplete:
            # Real but not about missing geometry: it belongs in the status bar, not a banner that
            # implies the picture cannot be trusted.
            self.statusBar().showMessage(f"{self.statusBar().currentMessage()}  ·  {warnings[0]}")

    def _report_failure(self, path: Path, message: str) -> None:
        QMessageBox.warning(self, "Cannot open file", f"{path.name}\n\n{message}")
        kept = self.program.path.name if self.program and self.program.path else "nothing"
        self.statusBar().showMessage(f"Could not open {path.name} — still showing {kept}")

    def closeEvent(self, event) -> None:
        """Ask about unsaved changes, then stop and join every worker thread.

        A QThread outliving its parent widget is how a clean exit turns into a crash on shutdown: the
        worker would emit into a deleted receiver. `wait` is bounded because the worker only notices
        cancellation on its next progress tick.

        The loop asks Qt for the threads instead of reading `_loader` and `_carver`. Those two fields
        name only the *current* worker, and three routes forget a worker that is still running: a
        superseded load, a solid switched off during the carve, and a carve replaced by a newer one.
        Each worker has the window as its parent, so `findChildren` sees all of them.
        """
        if not self._confirm_discard():
            event.ignore()
            return
        self._loader = self._carver = None
        workers = self.findChildren(QThread)
        for worker in workers:
            # Only the loaders have `cancel`. The carve is a handful of vectorised passes with no
            # progress ticks to notice a request at, so waiting is the whole mechanism for it.
            if isinstance(worker, ProgramLoader):
                worker.cancel()
        for worker in workers:
            worker.wait(5000)
        super().closeEvent(event)

    # ------------------------------------------------------------------ editor -> viewport (T3.2)

    def _on_cursor_moved(self) -> None:
        """Highlight the segments belonging to the line under the cursor.

        Silent when nothing is loaded. The status message deliberately distinguishes "no motion" from
        "not drawn": a user clicking a canned-cycle line and seeing nothing highlight would otherwise
        conclude the line does nothing, when in fact the simulator refused to draw it.
        """
        if self.program is None:
            return
        line_no = self.editor.current_line
        if line_no > self.editor.source_line_count:
            # The trailing block of a newline-terminated file is a real cursor position with no source
            # line behind it. Clearing beats highlighting line 0 or raising.
            self.selection = None
            self.viewport.clear_highlight()
            return

        self.selection = select_line(self.program.simulation, line_no)
        self.viewport.set_highlight(self.program.simulation.store, self.selection.mask)
        self.statusBar().showMessage(self.selection.describe())
        if not self._suppress_playback_seek:
            self._seek_playback_to_cursor()

    def _on_verified(self, diagnostics) -> None:
        """Stage two arrived. Ignored if a different program has since been loaded."""
        if self.program is None:
            return
        self.diagnostics.set_diagnostics(diagnostics)

    def _on_diagnostic_activated(self, line_no: int) -> None:
        """Clicking a finding jumps the editor there, which highlights the line via the T3.2 path.

        Unguarded, like `_on_segment_picked`: activating a diagnostic means "take me to this", and having
        the transport ready to play from it is what the user would ask for next.
        """
        self.editor.goto_line(line_no)

    # ------------------------------------------------------------------ editor -> transport (T15.1)

    @contextmanager
    def _without_playback_seek(self):
        """Move the cursor without the transport following it.

        Cursor → play head (T15.1) and play head → cursor (T3.5) are both wanted, and together they are a
        loop. The loop is not merely redundant. Playback moves the cursor on every frame that changes
        line, and a seek back to the *start* of the line under it would drag the position backwards ~30
        times a second: the player would stall inside the first long move and never leave it. Setting the
        buffer's text is the same problem in slower motion — it drops the cursor on line 1, which is Qt
        rewriting a document rather than a user asking to start there.

        Re-entrant by saving the previous value, so a nested move cannot switch the guard off early.
        """
        previous = self._suppress_playback_seek
        self._suppress_playback_seek = True
        try:
            yield
        finally:
            self._suppress_playback_seek = previous

    def _seek_playback_to_cursor(self) -> None:
        """Park the play head at the start of the line under the cursor, so play starts there.

        A line with **no geometry leaves the position alone** rather than jumping to a neighbouring
        line's move. Nothing here can tell which neighbour was meant, and a play head that starts
        somewhere other than the line that was clicked is the transport's version of drawing a path the
        program does not command. `_on_cursor_moved` has already put the reason in the status bar — "no
        motion", or "not drawn" for a span the simulator refused — so the silence is explained rather
        than mysterious.
        """
        if self.selection is None:
            return
        index = self.selection.first_segment
        if index is None:
            return
        self.timeline.seek_to_segment(index, line_no=self.selection.line_no)

    # ------------------------------------------------------------------ fixes (T5.1)

    def run_fix(self, fix_id: str) -> bool:
        """Apply exactly one fix, then re-run the whole pipeline. Returns whether it was applied.

        **This is the one-fix contract, and the reload is the contract.** A fix that inserts or removes a
        line shifts every line number after it, so every `Diagnostic.line` and every `SegmentStore.line`
        entry is stale the moment it applies. Rather than trying to rebase anything, the buffer goes back
        through load → parse → simulate → verify exactly as if it had been opened again. T2.9 made that
        cheap enough to be practical: it is the same threaded, cancellable path.
        """
        if self.program is None:
            return False
        fix = get_fix(fix_id)
        if fix is None:
            return False

        parameter = None
        if fix.needs_parameter:
            # Prompted, never invented. A feed rate is a machining decision about tool, material and
            # depth of cut; choosing one here would put a number in the program that nobody chose.
            value, accepted = QInputDialog.getDouble(
                self, fix.title, fix.parameter_prompt, 600.0, 0.0001, 1_000_000.0, 4
            )
            if not accepted:
                return False
            parameter = value

        text = self.editor.toPlainText()
        result = apply_fix(
            fix_id,
            FixContext(
                text=text,
                profile=self.profile,
                line=self.selection.line_no if self.selection else self.editor.current_line,
                parameter=parameter,
                block_delete=self.block_delete,
            ),
        )

        if result.refused:
            RefusalDialog(fix, result, self).exec()
            self.statusBar().showMessage(f"{fix.title}: not applied")
            return False
        if result.changed_nothing:
            self.statusBar().showMessage(f"{fix.title}: {result.note or 'nothing to change'}")
            return False
        if DiffDialog(fix, result, self).exec() != DiffDialog.Accepted:
            self.statusBar().showMessage(f"{fix.title}: cancelled")
            return False

        self.fix_history.append((fix_id, text))
        self.undo_fix_action.setEnabled(True)
        self._reload_from_buffer(result.text, f"{fix.title} applied")
        return True

    def undo_fix(self) -> None:
        """Restore the buffer to before the last fix.

        Snapshots, not reversed diffs — reversing a diff is exactly the rebasing the one-fix contract
        forbids, and a snapshot cannot be applied to the wrong place.
        """
        if not self.fix_history:
            return
        fix_id, previous = self.fix_history.pop()
        self.undo_fix_action.setEnabled(bool(self.fix_history))
        fix = get_fix(fix_id)
        self._reload_from_buffer(previous, f"undid {fix.title if fix else fix_id}")

    def _reload_from_buffer(self, text: str, message: str) -> None:
        """Re-run the pipeline over edited text, off the GUI thread.

        The file on disk is untouched: PLAN.md requires fixes to modify the editor buffer with the user
        saving explicitly. So this loads from *text*, and the path is kept only for the title bar.
        """
        # Guarded for `_show`'s reason, and one more: the program still on screen is the *old* one, so a
        # seek here would move the play head using the pre-fix store's line numbers.
        # `setPlainText` clears the document's modified flag, and a fix is exactly an unsaved change.
        # A profile re-check passes the same text, so the flag only ever turns on here.
        document = self.editor.document()
        modified = document.isModified() or text != self.editor.toPlainText()
        with self._without_playback_seek():
            self.editor.setPlainText(text)
        document.setModified(modified)
        self._cancel_running_load()
        self._loader = BufferLoader(
            text,
            self.profile,
            path=self.program.path if self.program else None,
            block_delete=self.block_delete,
            parent=self,
        )
        self._loader.progressed.connect(self._on_progress)
        self._loader.loaded.connect(self._on_loaded)
        self._loader.failed.connect(lambda reason: self._on_failed(Path("buffer"), reason))
        self._loader.cancelled.connect(lambda: self._on_cancelled(Path("buffer")))
        self._loader.verified.connect(self._on_verified)
        self._loader.finished.connect(self._on_loader_finished)
        self._loading_path = self.program.path if self.program else None
        self._set_busy(True, message)
        self._loader.start()

    # ------------------------------------------------------------------ machine profile (T8.2)

    def show_profile_dialog(self) -> ProfileDialog:
        """Open the profile editor, reusing the one instance so unapplied edits survive a peek.

        Non-modal on purpose: the whole point is to change a limit and watch the diagnostics list
        respond, which a modal dialog would hide behind itself.
        """
        if self._profile_dialog is None:
            self._profile_dialog = ProfileDialog(
                self._profile_document(), self.profile.path, parent=self
            )
            self._profile_dialog.applied.connect(self._on_profile_applied)
        self._profile_dialog.show()
        self._profile_dialog.raise_()
        return self._profile_dialog

    def _profile_document(self) -> ProfileDocument:
        """The loaded profile as editable text.

        Prefers the document `app.py` resolved, which already carries any `--dialect` override. Falls
        back to re-reading the file, so the editor shows the comments and the *as-written* values — an
        inch profile's `max_feed = 100.0`, not the 2540.0 the loaded profile holds. A profile with no
        readable path falls back to the shipped file, which is where a pathless profile came from.
        """
        if self._document is not None:
            return self._document
        source = self.profile.path or default_profile_path()
        try:
            self._document = ProfileDocument.from_text(source.read_text(encoding="utf-8"))
        except OSError:
            self._document = ProfileDocument.from_text(
                default_profile_path().read_text(encoding="utf-8")
            )
        return self._document

    def _on_profile_applied(self, document: ProfileDocument) -> None:
        """Swap the profile and re-run everything, exactly as applying a fix does.

        A profile change is not a display setting: `[dialect]` decides how the text is *parsed*,
        `[kinematics]` decides the geometry, and every verifier limit reads from it. Re-running the
        whole pipeline is the only way to keep the picture, the diagnostics and the profile describing
        one machine — and it is the same threaded path T2.9 already made cheap.

        `lin_part` from the old profile's kinematics dies with the old store, and `_show` clears the
        part-coordinates toggle, so a changed rotary mount cannot leave a stale transform on screen.
        """
        source = (
            self._profile_dialog.path if self._profile_dialog is not None else self.profile.path
        )
        # The profile text has no stock and no cutter in it. Those of this run move to the new
        # profile, and the stock puts the rotary axis of the new file where it must be.
        self._file_kinematics = None
        fresh = replace(document.profile(path=source), tool=self.profile.tool)
        self.profile = self._with_stock(fresh, self.profile.stock)
        self._document = document
        name = self.profile.name
        if self.program is None:
            self.statusBar().showMessage(f"Machine profile: {name}")
            return
        self._reload_from_buffer(self.editor.toPlainText(), f"Re-checking against {name}…")

    # ------------------------------------------------------------------ display transform (T4.5)

    def _on_part_coordinates_toggled(self, enabled: bool) -> None:
        """Switch the viewport between machine and part coordinates.

        The transform is computed **on demand**, not at load: it costs a second (N, 2, 3) float64 array —
        24 MB at 500k segments — and most sessions never ask for it.

        A profile that cannot describe the transform (head mount with no `pivot_to_tip`) is reported and
        the toggle reverts, rather than drawing machine coordinates while the menu claims otherwise. A
        checkbox that lies about what is on screen is worse than one that refuses.
        """
        if self.program is None:
            return
        store = self.program.simulation.store
        if enabled and store.lin_part is None:
            try:
                apply_display_transform(store, self.profile.kinematics)
            except (KinematicsError, ValueError) as error:
                QMessageBox.warning(self, "Cannot show part coordinates", str(error))
                self.part_coordinates_action.setChecked(False)
                return

        self.viewport.set_simulation(self.program.simulation, use_part_coordinates=enabled)
        # The selection survives the switch — it is a set of segment indices, not coordinates — but has to
        # be redrawn in the new frame.
        if self.selection is not None:
            self.viewport.set_highlight(store, self.selection.mask)
        # And the marker, for the same reason. A *playing* marker would heal itself on the next frame;
        # a paused one would simply vanish, which reads as the toggle having cleared the position.
        if self.timeline.timeline is not None:
            self.viewport.set_marker(store, self.timeline.timeline, self.timeline.seconds)
        mode = "part" if enabled else "machine"
        self.statusBar().showMessage(f"Showing {mode} coordinates")
        # `set_simulation` above dropped the solid, because a carved surface is frame-bound and one from
        # the other frame would sit where the part is not. Re-carve in the new frame if the solid is on —
        # unless we are already inside `_on_solid_toggled`, which switched the frame itself and will
        # start the carve as its own next step.
        if self.solid_action.isChecked() and not self._switching_frame_for_solid:
            self._start_carve()

    # ------------------------------------------------------------------ solid view (T12.7)

    def _solid_needs_part_coordinates(self) -> bool | None:
        """Which frame this profile's stock must be carved in, or None when it cannot be carved.

        The stock shape decides, not the user: a cylinder is carved as a radial map in part coordinates
        because that is the frame it is rotation-invariant in, and a box is a top-down Z map in machine
        coordinates. A solid drawn in the other frame is not a rougher picture, it is a picture of
        somewhere the part is not.
        """
        if self.profile.stock is None or self.profile.tool is None:
            return None
        return isinstance(self.profile.stock, StockCylinder)

    def _on_solid_toggled(self, enabled: bool) -> None:
        """Carve and show the solid, or take it off screen.

        Switching it on may flip `Part coordinates` — see `_solid_needs_part_coordinates`. That is
        deliberate and visible: the checkbox moves, so the frame change is something the user can see
        happen rather than something they have to infer from the picture.
        """
        if not enabled:
            self.viewport.clear_solid()
            # Forgetting the carver is what makes a superseded result droppable: `_on_carved` compares
            # identity, so a carve still running when the user switches off simply lands nowhere.
            self._carver = None
            return

        if self.program is None:
            self.solid_action.setChecked(False)
            return

        required = self._solid_needs_part_coordinates()
        if required is None:
            self._refuse_solid(
                "The solid view needs a stock blank and a cutter. "
                "Neither is guessed: a solid carved from an invented blank or an invented cutter is a "
                "confident picture of the wrong part.\n\nSet both under File → Stock and tool."
            )
            return

        if self.part_coordinates_action.isChecked() != required:
            self._switching_frame_for_solid = True
            try:
                self.part_coordinates_action.setChecked(required)
            finally:
                self._switching_frame_for_solid = False
            if self.part_coordinates_action.isChecked() != required:
                # The part-coordinates toggle refused and reverted itself — a head mount with no
                # `pivot_to_tip`, say. It has already said why; adding a second dialog would not help.
                self.solid_action.setChecked(False)
                return

        self._start_carve()

    def _start_carve(self) -> None:
        """Kick off a carve on a background thread, replacing any carve already running."""
        if self.program is None:
            return
        required = self._solid_needs_part_coordinates()
        if required is None or self.viewport.part_coordinates != required:
            # Reached when the user changed the frame by hand under a live solid. Switching the solid off
            # beats redrawing it somewhere it does not belong, and the message says which it was.
            frame = "part" if required else "machine"
            self.viewport.clear_solid()
            self.solid_action.setChecked(False)
            self.statusBar().showMessage(f"Solid view switched off: it needs {frame} coordinates")
            return

        simulation = self.program.simulation
        carver = SolidCarver(
            simulation.store,
            self.profile,
            untrusted=simulation.unverified_mask(),
            tool_numbers=_tool_numbers(self.program.commands),
            parent=self,
        )
        carver.carved.connect(lambda field, source=carver: self._on_carved(field, source))
        carver.failed.connect(lambda message, source=carver: self._on_carve_failed(message, source))
        self._carver = carver
        self.statusBar().showMessage("Carving the solid…")
        carver.start()

    def _on_carved(self, field, source) -> None:
        """Put a finished carve on screen, unless it has been superseded."""
        if self._carver is not source or not self.solid_action.isChecked():
            return
        self._carver = None
        try:
            self.viewport.set_solid(field)
        except ValueError as error:
            # The frame moved under the carve while it was running. Refusing beats drawing it.
            self._refuse_solid(str(error))
            return
        removed = "nothing was removed" if not field.carved else "showing the machined result"
        self.statusBar().showMessage(f"Solid view: {removed}")

    def _on_carve_failed(self, message: str, source) -> None:
        if self._carver is not source:
            return
        self._carver = None
        self._refuse_solid(message)

    def _refuse_solid(self, message: str) -> None:
        """Report why there is no solid and put the menu back where the picture is."""
        self.viewport.clear_solid()
        self.solid_action.setChecked(False)
        QMessageBox.warning(self, "Cannot show the solid", message)

    # ------------------------------------------------------------------ timeline (T3.5)

    def _on_scrubbed(self, index: int) -> None:
        """Move the editor to the line of the segment at the scrub position.

        The cursor move highlights the line through the T3.2 path, so the scrubber needs no highlight
        machinery of its own — and watching the code scroll past as the tool advances is what makes a
        timeline worth having in an editor rather than a player.
        """
        if self.program is None:
            return
        store = self.program.simulation.store
        if not 0 <= index < len(store):
            return
        line_no = int(store.line[index])
        # Only when the line actually changes. `goto_line` calls `centerCursor()`, and playback emits
        # this ~30 times a second: recentring every frame makes the editor twitch under a tool that is
        # still working its way along one long move. Compared against the editor's own cursor rather
        # than a remembered value, so a click in the editor mid-playback cannot leave it stale.
        if line_no != self.editor.current_line:
            # Under the guard, or the cursor move would seek the clock back to the *start* of this
            # segment's line on every frame and playback would never leave it (T15.1).
            with self._without_playback_seek():
                self.editor.goto_line(line_no)
        # Fed back so the readout can name the line. Safe from a loop: `show_line` only sets a label.
        self.timeline.show_line(line_no)

    def _on_advanced(self, seconds: float) -> None:
        """Move the tool marker to the playback position (T10.5)."""
        if self.program is None or self.timeline.timeline is None:
            return
        self.viewport.set_marker(self.program.simulation.store, self.timeline.timeline, seconds)

    # ------------------------------------------------------------------ viewport -> editor (T3.3)

    def _on_segment_picked(self, index: int) -> None:
        """Move the editor to the source line of the clicked segment.

        `SegmentStore.line[index]` is the whole mechanism — every segment has carried its source line
        since T2.1 precisely so this is a lookup rather than a search.

        Moving the cursor fires `cursorPositionChanged`, which runs `_on_cursor_moved` and highlights the
        line. That is deliberate reuse rather than an accident: a click should light up **the whole line**
        the segment belongs to, not the single segment under the cursor, because that is what tells the
        user how far the block they clicked actually travels. It also terminates — `goto_line` moves the
        cursor once, and the resulting selection does not move it again.

        **Unguarded on purpose**, unlike `_on_scrubbed`'s move: a click in the viewport is as explicit a
        "start here" as a click in the text, so the play head follows it too (T15.1).
        """
        if self.program is None:
            return
        store = self.program.simulation.store
        if not 0 <= index < len(store):
            return
        self.editor.goto_line(int(store.line[index]))
        self.editor.setFocus()

    # ------------------------------------------------------------------ view

    def fit_view(self) -> None:
        if self.program is not None:
            self.viewport.fit_to(self.program.simulation.store)
