"""The stock dialog: the blank and the cutter for this run.

Neither is in the machine profile, because both change from job to job on one machine. The window
shows this dialog when a file opens with no stock in its header, and from File → Stock and tool.

All lengths are in the profile's units, and positions are in machine coordinates, the same as
`[axes]` and `[offsets]`. The dialog holds no rules of its own: `StockBox`, `StockCylinder` and `Tool`
refuse values that describe no solid or no cutter, and the dialog shows that refusal.
"""

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QWidget,
)

from foursight.machine.profile import (
    INCH_TO_MM,
    TOOL_SHAPES,
    StockBox,
    StockCylinder,
    StockEnvelope,
    Tool,
)

_NONE, _CYLINDER, _BOX = range(3)

_HELP = (
    "The blank for this job, in machine coordinates. A cylinder is on the rotary axis that the "
    "machine profile gives, and is the shape to use when the part turns. With no stock, the "
    "rapid-into-stock check and the solid view are off."
)
_SURFACE_HELP = (
    "Set this when you zero Z on the top of the round blank. The rotary axis is then one radius "
    "below Z0, and this run uses that position and not the centreline of the machine profile. "
    "It assumes a work offset with zero Z."
)
_TOOL_HELP = (
    "The cutter that the solid view carves with. No check reads it. There is no tool table: one "
    "cutter carves the whole program. A V-bit is carved as a sharp cone."
)
_CUTTERS = {"flat": "Flat end", "ball": "Ball end", "vee": "V-bit"}


class StockDialog(QDialog):
    """Edit one stock envelope and one cutter. `stock()` and `tool()` give the results in mm."""

    def __init__(
        self,
        stock: StockEnvelope | None,
        tool: Tool | None,
        units: str,
        *,
        z_is_radial: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Stock and tool")
        self._scale = INCH_TO_MM if units == "inch" else 1.0
        self._suffix = " in" if units == "inch" else " mm"
        #: False under a rotary axis along Z, where a Z zero says nothing about the radius.
        self._z_is_radial = z_is_radial

        self.shape = QComboBox()
        self.shape.addItems(["No stock", "Cylinder on the rotary axis", "Box"])
        self.diameter, self.length, self.start = (self._spin() for _ in range(3))
        self.surface_zero = QCheckBox("Z zero is on the surface of the blank")
        self.low = [self._spin() for _ in "xyz"]
        self.high = [self._spin() for _ in "xyz"]
        self.cutter = QComboBox()
        self.cutter.addItems(["No cutter", *(_CUTTERS[shape] for shape in TOOL_SHAPES)])
        self.cutter_diameter = self._spin()
        self.cutter_angle = QDoubleSpinBox()
        self.cutter_angle.setRange(0.0, 180.0)
        self.cutter_angle.setDecimals(1)
        self.cutter_angle.setSuffix(" °")

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        form = QFormLayout(self)
        form.addRow(self._note(_HELP))
        form.addRow("Shape", self.shape)
        form.addRow("Diameter", self.diameter)
        form.addRow("Length", self.length)
        form.addRow("Start, along the rotary axis", self.start)
        form.addRow(self.surface_zero)
        form.addRow(self._note(_SURFACE_HELP))
        form.addRow("Minimum corner X, Y, Z", self._row(self.low))
        form.addRow("Maximum corner X, Y, Z", self._row(self.high))
        form.addRow(self._note(_TOOL_HELP))
        form.addRow("Cutter", self.cutter)
        form.addRow("Cutter diameter", self.cutter_diameter)
        form.addRow("V-bit included angle", self.cutter_angle)
        form.addRow(buttons)

        self.shape.currentIndexChanged.connect(self._enable)
        self.cutter.currentIndexChanged.connect(self._enable)
        self._show(stock)
        if tool is not None:
            self.cutter.setCurrentIndex(1 + TOOL_SHAPES.index(tool.shape))
            self.cutter_diameter.setValue(tool.diameter / self._scale)
            self.cutter_angle.setValue(tool.angle or 0.0)
        self._enable()

    def stock(self) -> StockEnvelope | None:
        """The stock that the form holds, in mm. Raises `ValueError` when it describes no solid."""
        shape = self.shape.currentIndex()
        if shape == _CYLINDER:
            return StockCylinder(
                *self._values([self.diameter, self.length, self.start]),
                z_zero_on_surface=self._z_is_radial and self.surface_zero.isChecked(),
            )
        if shape == _BOX:
            return StockBox(min=self._values(self.low), max=self._values(self.high))
        return None

    def tool(self) -> Tool | None:
        """The cutter that the form holds, in mm. Raises `ValueError` when it is no cutter."""
        index = self.cutter.currentIndex()
        if index == 0:
            return None
        shape = TOOL_SHAPES[index - 1]
        angle = self.cutter_angle.value() if shape == "vee" else None
        return Tool(*self._values([self.cutter_diameter]), shape=shape, angle=angle)

    def accept(self) -> None:
        """Close only on a real solid and a real cutter. A refusal stays on screen with its reason."""
        try:
            self.stock()
            self.tool()
        except ValueError as error:
            QMessageBox.warning(self, "Cannot use these values", str(error))
            return
        super().accept()

    def _show(self, stock: StockEnvelope | None) -> None:
        if isinstance(stock, StockCylinder):
            self.shape.setCurrentIndex(_CYLINDER)
            self.surface_zero.setChecked(stock.z_zero_on_surface)
            shown = zip(
                (self.diameter, self.length, self.start),
                (stock.diameter, stock.length, stock.axis_min),
                strict=True,
            )
        elif isinstance(stock, StockBox):
            self.shape.setCurrentIndex(_BOX)
            shown = zip(self.low + self.high, stock.min + stock.max, strict=True)
        else:
            return
        for spin, value in shown:
            spin.setValue(value / self._scale)

    def _enable(self) -> None:
        """Grey out the controls that do not apply to the selected shape and cutter."""
        shape = self.shape.currentIndex()
        for spin in (self.diameter, self.length, self.start):
            spin.setEnabled(shape == _CYLINDER)
        self.surface_zero.setEnabled(shape == _CYLINDER and self._z_is_radial)
        for spin in self.low + self.high:
            spin.setEnabled(shape == _BOX)
        cutter = self.cutter.currentIndex()
        self.cutter_diameter.setEnabled(cutter != 0)
        self.cutter_angle.setEnabled(cutter != 0 and TOOL_SHAPES[cutter - 1] == "vee")

    def _values(self, spins) -> tuple[float, ...]:
        return tuple(spin.value() * self._scale for spin in spins)

    def _spin(self) -> QDoubleSpinBox:
        spin = QDoubleSpinBox()
        spin.setRange(-1_000_000.0, 1_000_000.0)
        # Four decimals: 0.0001 in is 2.5 µm, below what a blank is measured to.
        spin.setDecimals(4)
        spin.setSuffix(self._suffix)
        return spin

    def _note(self, text: str) -> QLabel:
        label = QLabel(text)
        label.setWordWrap(True)
        return label

    def _row(self, spins: list[QDoubleSpinBox]) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        for spin in spins:
            layout.addWidget(spin)
        return row
