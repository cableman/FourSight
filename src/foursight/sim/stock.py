"""The stock for one run: what the program header says about it, and how to name it to the user.

The stock is not a machine setting. The blank changes from job to job on one machine, so the CLI and
the GUI set `MachineProfile.stock` for each run. This module holds the two parts they share.

**The header gives the diameter and nothing else.** A wrapped-rotary post writes
`( Diameter = 42.800 mm)`. It does not write the length of the blank or where the blank starts. The
length here is the extent of *all* motion along the rotary axis, and that is the safe completion: no
move of the program is then outside the two flat ends, so the check judges each rapid against the
radius only. A real blank that is longer changes nothing, and one that is shorter gives a warning
that is not necessary. The alternative, a silent "no stock", gives no warning at all.

A box has no such line in a header, because the header gives its size and not its position.

**Z zero on the surface moves the rotary axis.** An operator who zeroes Z on the top of a round blank
has the axis one radius below Z0, so `[kinematics].centerline_offset` follows the diameter. That is
the second value of the job that the profile cannot hold. `apply_stock` is the one place that puts
the stock into a profile, so that the stock and the axis cannot disagree.

**The header names the cutters.** The same post writes one line for each tool, for example
`(9 = V-Bit {60.0° - 6 mm})`. The name is free text from the tool database of the CAM program, so a
name that this module does not know gives no cutter, and never a flat end mill in its place.
"""

import re
from dataclasses import replace

from foursight.machine.profile import (
    INCH_TO_MM,
    Kinematics,
    MachineProfile,
    StockCylinder,
    StockEnvelope,
    Tool,
)
from foursight.sim.segments import SegmentStore

#: The header is the comment block at the top of the file. A `Diameter` comment further down is a
#: remark about some other thing, for example a tool.
HEADER_CHARS = 4096

# The unit is mandatory. A diameter with no unit cannot be read safely before G20 or G21 is known.
_DIAMETER = re.compile(r"\(\s*Diameter\s*=\s*(\d+(?:\.\d+)?)\s*(mm|inch)", re.IGNORECASE)

# `(9 = V-Bit {60.0° - 6 mm})`: tool number, name, and the dimensions between the braces.
_TOOL_LINE = re.compile(r"^\(\s*\d+\s*=\s*([^{}]+?)\s*\{([^{}]*)\}\s*\)\s*$", re.MULTILINE)
# The diameter is the last number, and its unit is mandatory for the reason above.
_TOOL_DIAMETER = re.compile(r"(\d+(?:\.\d+)?)\s*(mm|inch|\")\s*$", re.IGNORECASE)
# The angle of a V-bit comes first, before a dash. The degree sign is not matched: the files are
# not UTF-8, and the sign arrives as one character or as two.
_TOOL_ANGLE = re.compile(r"^\s*(\d+(?:\.\d+)?)\D*-")
_TOOL_NAMES = (("ball", "ball"), ("v-bit", "vee"), ("v bit", "vee"), ("end mill", "flat"))
# Names that contain a known word and are a different cutter: a "Radiused End Mill" is a bull nose,
# and a "Tapered Ball Nose" is a cone with a ball on its tip.
_REFUSED_NAMES = ("radius", "bull", "taper")


def tools_from_header(text: str) -> list[Tool | None]:
    """One entry for each tool line of the header. None is a tool that the carve cannot model.

    The caller uses the result only when the header names exactly one tool, because the solid view
    has one cutter. A None entry then means "this job has a cutter and it is not one of ours", and
    the cutter of the previous job must not stay.
    """
    return [_tool(name, spec) for name, spec in _TOOL_LINE.findall(text[:HEADER_CHARS])]


def _tool(name: str, spec: str) -> Tool | None:
    lowered = name.lower()
    shape = next((shape for word, shape in _TOOL_NAMES if word in lowered), None)
    if any(word in lowered for word in _REFUSED_NAMES):
        shape = None
    diameter = _TOOL_DIAMETER.search(spec)
    angle = _TOOL_ANGLE.match(spec)
    if shape is None or diameter is None or (shape == "vee" and angle is None):
        return None
    scale = 1.0 if diameter[2].lower() == "mm" else INCH_TO_MM
    try:
        return Tool(
            diameter=float(diameter[1]) * scale,
            shape=shape,
            angle=float(angle[1]) if shape == "vee" else None,
        )
    except ValueError:  # a zero diameter or an angle of 180 degrees: no cutter
        return None


def stock_from_header(
    text: str, store: SegmentStore, kinematics: Kinematics
) -> StockCylinder | None:
    """The round blank that the program header declares, or None when the header declares none."""
    match = _DIAMETER.search(text[:HEADER_CHARS])
    if match is None or len(store) == 0:
        return None
    diameter = float(match[1]) * (INCH_TO_MM if match[2].lower() == "inch" else 1.0)
    axial = store.lin[:, :, "xyz".index(kinematics.rotary_axis)]
    start, end = float(axial.min()), float(axial.max())
    if diameter <= 0.0 or end <= start:
        return None
    return StockCylinder(diameter=diameter, length=end - start, axis_min=start)


def apply_stock(profile: MachineProfile, stock: StockEnvelope | None) -> MachineProfile:
    """``profile`` with ``stock`` as the blank of this run.

    ``profile`` must carry the kinematics of the profile file. With `z_zero_on_surface` the Z of the
    centreline becomes minus the radius, which assumes a work offset with zero Z. Under a rotary axis
    along Z, Z is not radial and the choice has no meaning: the stock comes back with it cleared, so
    that no status line states a thing that was not done.
    """
    kinematics = profile.kinematics
    if isinstance(stock, StockCylinder) and stock.z_zero_on_surface:
        if kinematics.rotary_axis == "z":
            stock = replace(stock, z_zero_on_surface=False)
        else:
            x, y, _ = kinematics.centerline_offset
            kinematics = replace(kinematics, centerline_offset=(x, y, -stock.radius))
    return replace(profile, stock=stock, kinematics=kinematics)


def describe(stock: StockEnvelope, units: str) -> str:
    """One line that names ``stock`` in the profile's units, for a status bar or a terminal."""
    scale, unit = (INCH_TO_MM, "in") if units == "inch" else (1.0, "mm")
    if isinstance(stock, StockCylinder):
        zero = ", Z zero on its surface" if stock.z_zero_on_surface else ""
        return (
            f"cylinder, diameter {stock.diameter / scale:g} {unit}, from {stock.axis_min / scale:g} "
            f"to {stock.axis_max / scale:g} {unit} along the rotary axis{zero}"
        )
    low, high = (
        ", ".join(f"{value / scale:g}" for value in corner) for corner in (stock.min, stock.max)
    )
    return f"box, from [{low}] to [{high}] {unit}"
