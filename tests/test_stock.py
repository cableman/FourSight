"""Stock tests (M18): the blank is set for each run, and a program header can supply its diameter.

The property that matters most is the one about the length. A header gives the diameter only, and the
length that goes with it must cover all motion of the program, or a rapid outside the two flat ends
passes the check with no warning.
"""

from dataclasses import replace

from foursight.cli import EXIT_CANNOT_RUN, main
from foursight.machine.profile import (
    INCH_TO_MM,
    Kinematics,
    MachineProfile,
    StockBox,
    StockCylinder,
    Tool,
)
from foursight.parser.resolver import parse
from foursight.sim.simulator import simulate
from foursight.sim.stock import apply_stock, describe, stock_from_header, tools_from_header

# The header of the Vectric wrapped-rotary post, and a path that moves along Y from 10 to 120.
HEADER = "( Material Size)\n( X= 134.460, Z= 21.400)\n( Diameter = 42.800 mm)\n"
BODY = "G21 G90 G94 G54\nG0 Z20\nG0 Y10 A0\nG1 Z-2 F200\nG1 Y120 A-360 F600\nG0 Z20\nM30\n"

ON_Y = replace(MachineProfile(), kinematics=Kinematics(rotary_axis="y"))


def header_stock(text: str, profile: MachineProfile = ON_Y):
    store = simulate(parse(text).commands, profile).store
    return stock_from_header(text, store, profile.kinematics)


def test_the_header_diameter_becomes_a_cylinder_over_all_motion() -> None:
    """The length starts at Y0, where the first rapid starts, and not at Y10, where the cut starts."""
    assert header_stock(HEADER + BODY) == StockCylinder(diameter=42.8, length=120.0, axis_min=0.0)


def test_the_length_follows_the_rotary_axis_of_the_profile() -> None:
    along_x = BODY.replace("Y", "X")
    stock = header_stock(HEADER + along_x, MachineProfile())
    assert stock == StockCylinder(diameter=42.8, length=120.0, axis_min=0.0)
    assert header_stock(HEADER + along_x) is None, "no motion along Y, so no length"


def test_an_inch_header_is_converted() -> None:
    stock = header_stock("( Diameter = 2.000 inches)\n" + BODY)
    assert stock is not None and stock.diameter == 2.0 * INCH_TO_MM


def test_a_header_with_no_usable_diameter_gives_no_stock() -> None:
    assert header_stock(BODY) is None
    assert header_stock("( Diameter = 42.800)\n" + BODY) is None, "no unit, so no safe reading"
    assert header_stock("( Diameter = 0.000 mm)\n" + BODY) is None


def test_the_header_names_the_cutter() -> None:
    vee = Tool(diameter=6.0, shape="vee", angle=60.0)
    # The degree sign as the post writes it, and as a wrong decoder leaves it.
    assert tools_from_header("(9 = V-Bit {60.0\xb0 - 6 mm})\r\nG21\n") == [vee]
    assert tools_from_header("(9 = V-Bit {60.0\xc2\xb0 - 6 mm})\nG21\n") == [vee]
    assert tools_from_header("(1 = End Mill {6 mm})\n(2 = Ball Nose {0.25 inch})\n") == [
        Tool(diameter=6.0),
        Tool(diameter=0.25 * INCH_TO_MM, shape="ball"),
    ]
    assert tools_from_header(HEADER + BODY) == []


def test_a_tool_that_the_carve_cannot_model_is_none_and_not_a_flat_end_mill() -> None:
    assert tools_from_header("(3 = Form Tool {12 mm})\n") == [None], "an unknown name"
    assert tools_from_header("(1 = End Mill {6})\n") == [None], "no unit"
    assert tools_from_header("(9 = V-Bit {6 mm})\n") == [None], "a V-bit with no angle"
    assert tools_from_header("(4 = Radiused End Mill {6 mm})\n") == [None], "a bull nose"
    assert tools_from_header("(5 = Tapered Ball Nose {3 mm})\n") == [None], "a cone with a ball tip"


def test_the_description_uses_the_given_units() -> None:
    rod = StockCylinder(diameter=50.8, length=254.0, axis_min=0.0)
    assert describe(rod, "inch") == "cylinder, diameter 2 in, from 0 to 10 in along the rotary axis"
    box = StockBox(min=(0.0, 0.0, -20.0), max=(100.0, 80.0, 0.0))
    assert describe(box, "mm") == "box, from [0, 0, -20] to [100, 80, 0] mm"


def test_z_zero_on_the_surface_moves_only_the_z_of_the_centreline() -> None:
    raised = replace(
        ON_Y, kinematics=Kinematics(rotary_axis="y", centerline_offset=(5.0, 0.0, -26.0))
    )
    rod = StockCylinder(diameter=42.8, length=120.0, axis_min=0.0)
    assert apply_stock(raised, rod).kinematics == raised.kinematics

    zeroed = apply_stock(raised, replace(rod, z_zero_on_surface=True))
    assert zeroed.kinematics.centerline_offset == (5.0, 0.0, -21.4)
    assert "Z zero on its surface" in describe(zeroed.stock, "mm")


def test_under_a_rotary_axis_along_z_the_choice_is_cleared() -> None:
    """Z is not radial there, so nothing moves and nothing claims that it did."""
    along_z = replace(ON_Y, kinematics=Kinematics(rotary_axis="z"))
    rod = StockCylinder(diameter=42.8, length=120.0, axis_min=0.0, z_zero_on_surface=True)
    applied = apply_stock(along_z, rod)
    assert applied.kinematics == along_z.kinematics
    assert applied.stock.z_zero_on_surface is False


# --------------------------------------------------------------------------- the command line

RAPID_AT_DEPTH = "G21 G90 G17 G94 G54\nS8000 M3\nG0 X50 Y40 Z10\nG1 Z-3 F200\nG0 X90 Y70\nM30\n"
# A 50 mm bar on the default profile's rotary axis, which is along X at Z50. Z70 is 20 mm from that
# axis, and thus 5 mm inside the bar.
RAPID_IN_THE_BAR = (
    "( Diameter = 50.000 mm)\nG21 G90 G17 G94 G54\nS8000 M3\n"
    "G0 X100 Y0 Z90\nG1 Z70 F200\nG0 X50\nM30\n"
)
RULE = "geometry.rapid-into-stock"


def check(tmp_path, text: str, *flags: str) -> int:
    program = tmp_path / "p.nc"
    program.write_text(text, encoding="utf-8")
    return main(["check", str(program), *flags])


def test_the_stock_flag_switches_the_check_on(tmp_path, capsys) -> None:
    check(tmp_path, RAPID_AT_DEPTH)
    assert RULE not in capsys.readouterr().out
    check(tmp_path, RAPID_AT_DEPTH, "--stock-box", "0", "0", "-20", "100", "80", "0")
    assert RULE in capsys.readouterr().out


def test_the_header_stock_is_used_and_announced(tmp_path, capsys) -> None:
    check(tmp_path, RAPID_IN_THE_BAR)
    captured = capsys.readouterr()
    assert RULE in captured.out
    assert "from the program header, length from the toolpath: cylinder, diameter 50 mm" in (
        captured.err
    )


def test_a_stock_flag_wins_over_the_header(tmp_path, capsys) -> None:
    check(tmp_path, RAPID_IN_THE_BAR, "--stock-cylinder", "30", "100", "0")
    captured = capsys.readouterr()
    assert RULE not in captured.out, "Z70 is 20 mm from the axis, outside a 15 mm radius"
    assert "program header" not in captured.err


def test_a_stock_that_is_no_solid_cannot_run(tmp_path, capsys) -> None:
    assert check(tmp_path, RAPID_AT_DEPTH, "--stock-cylinder", "0", "100", "0") == EXIT_CANNOT_RUN
    assert "greater than zero" in capsys.readouterr().err


def test_the_surface_flag_moves_the_axis_for_the_check(tmp_path, capsys) -> None:
    """The default profile's axis is at Z50. With Z0 on a 50 mm bar it is at Z-25, so a rapid at
    Z-5 is 20 mm from it and inside, and the same rapid at Z70 is far outside."""
    inside = RAPID_IN_THE_BAR.replace("Z90", "Z10").replace("Z70", "Z-5")
    check(tmp_path, inside, "--z-zero-on-surface")
    captured = capsys.readouterr()
    assert RULE in captured.out
    assert "Z zero on its surface" in captured.err
    check(tmp_path, RAPID_IN_THE_BAR, "--z-zero-on-surface")
    assert RULE not in capsys.readouterr().out


def test_the_surface_flag_with_no_cylinder_cannot_run(tmp_path, capsys) -> None:
    flags = ("--z-zero-on-surface", "--stock-box", "0", "0", "-20", "100", "80", "0")
    assert check(tmp_path, RAPID_AT_DEPTH, *flags) == EXIT_CANNOT_RUN
    assert "needs a cylinder stock" in capsys.readouterr().err
