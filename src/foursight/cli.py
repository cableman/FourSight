"""Headless CLI: ``foursight parse`` and ``foursight check``.

Imports **no Qt**, and must not start to: this is M1's deliverable and has to work from a
`.[dev]`-only install. CI enforces it with a job that installs without the `[gui]` extra.

Diagnostics and the summary go to **stdout**, as linters do; **stderr** carries problems with the
tool's own inputs (an unreadable file, an unusable profile, a profile key we do not recognize).
Mixing the two interleaves unpredictably the moment stdout is piped.

Exit codes:

- ``0`` — ran successfully, no errors found
- ``1`` — errors found in the program
- ``2`` — could not run: unreadable file, unusable profile, bad usage

``check`` simulates the program by default so travel limits are tested over interpolated points; an
arc can bulge past a limit mid-sweep while both of its endpoints sit inside it. ``--no-simulate``
falls back to endpoint-only checking, which is faster and weaker.

``unsupported`` and ``warning`` diagnostics are reported but do **not** fail the run. A program that
legitimately contains canned cycles should still pass a build pipeline; refusing it would push users
toward suppressing the whole check.
"""

import argparse
import sys
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from foursight.fileio.loader import FileLoadError, LoadedFile, load
from foursight.machine.profile import (
    INCH_TO_MM,
    MachineProfile,
    ProfileError,
    StockBox,
    StockCylinder,
    StockEnvelope,
    default_profile_path,
    load_profile,
    with_arc_centre,
    with_dialect,
)
from foursight.parser.dialect import ARC_CENTRE_CODES, DIALECT_NAMES
from foursight.parser.model import Command
from foursight.parser.resolver import ParseResult, parse
from foursight.sim.segments import SegmentStore
from foursight.sim.simulator import simulate
from foursight.sim.stock import apply_stock, describe, stock_from_header
from foursight.verify.report import Diagnostic, Severity
from foursight.verify.rules import Program, verify

EXIT_OK = 0
EXIT_ERRORS_FOUND = 1
EXIT_CANNOT_RUN = 2

PROGRAM_NAME = "foursight"


def main(argv: Sequence[str] | None = None) -> int:
    """Console-script entry point declared in pyproject.toml."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except (FileLoadError, ProfileError) as exc:
        # Both are "we cannot proceed" conditions with a message written for a human. A traceback
        # here would bury the one line that matters.
        _fail(str(exc))
        return EXIT_CANNOT_RUN
    except OSError as exc:
        _fail(f"{exc.filename or ''}: {exc.strerror or exc}".lstrip(": "))
        return EXIT_CANNOT_RUN


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog=PROGRAM_NAME, description="Parse, verify and preview 4-axis CNC G-code."
    )
    subcommands = parser.add_subparsers(dest="command", required=True)

    parse_cmd = subcommands.add_parser("parse", help="dump the parsed commands")
    _add_common(parse_cmd)
    parse_cmd.add_argument(
        "--modal", action="store_true", help="also show each block's resolved modal state"
    )
    parse_cmd.set_defaults(handler=run_parse)

    check_cmd = subcommands.add_parser("check", help="run the verifier")
    _add_common(check_cmd)
    check_cmd.add_argument(
        "--no-simulate",
        action="store_true",
        help=(
            "check block endpoints only, skipping interpolation. Faster on very large files, but "
            "cannot see an arc that bulges past a travel limit mid-sweep"
        ),
    )
    # The stock is given for each run, because the blank changes from job to job on one machine. The
    # two shapes exclude each other, and argparse refuses both together with a usage error.
    stock = check_cmd.add_mutually_exclusive_group()
    stock.add_argument(
        "--stock-cylinder",
        nargs=3,
        type=float,
        metavar=("DIAMETER", "LENGTH", "START"),
        help=(
            "a round blank on the rotary axis, in the profile's units. START is the machine "
            "coordinate, along that axis, of the end nearer the axis minimum "
            "(default: the diameter in the program header, when the header has one)"
        ),
    )
    stock.add_argument(
        "--stock-box",
        nargs=6,
        type=float,
        metavar=("XMIN", "YMIN", "ZMIN", "XMAX", "YMAX", "ZMAX"),
        help="a rectangular blank as two corners in machine coordinates, in the profile's units",
    )
    check_cmd.add_argument(
        "--z-zero-on-surface",
        action="store_true",
        help=(
            "Z is zeroed on the top of the round blank, so the rotary axis is one radius below Z0. "
            "Replaces the Z of the profile's [kinematics].centerline_offset for this run. Needs a "
            "cylinder stock, from --stock-cylinder or from the program header"
        ),
    )
    check_cmd.set_defaults(handler=run_check)
    return parser


def _add_common(sub: argparse.ArgumentParser) -> None:
    sub.add_argument("file", type=Path, help="the .nc program to read")
    sub.add_argument(
        "--block-delete",
        action="store_true",
        help=(
            "treat /-prefixed blocks as deleted. Off by default, matching the common "
            "control-panel default, where deleted blocks still execute"
        ),
    )
    # `--profile` is common rather than `check`-only because the profile now carries the dialect,
    # and the dialect decides how arcs are read. Without it here, `foursight parse --modal` would
    # print arc=G91.1 for a file that `foursight check` reads as absolute — the two subcommands
    # disagreeing about the same file, which is exactly what --modal exists to rule out.
    sub.add_argument(
        "--profile",
        type=Path,
        default=None,
        help="machine profile TOML (default: the profile bundled with foursight)",
    )
    sub.add_argument(
        "--dialect",
        choices=DIALECT_NAMES,
        # Not "linuxcnc": a default here would silently beat every profile's [dialect].name.
        # `choices` also means argparse rejects an unknown name with a usage error and exit 2.
        default=None,
        help=(
            "controller dialect, overriding the profile's [dialect].name "
            "(default: the profile's, which is linuxcnc unless it says otherwise)"
        ),
    )
    sub.add_argument(
        "--arc-centre",
        choices=tuple(ARC_CENTRE_CODES),
        default=None,
        help=(
            "arc I/J mode, overriding the profile's [dialect].arc_centre. Applies only where the "
            "arc centre is a controller setting rather than a G-code, so it requires a "
            "non-linuxcnc dialect; under linuxcnc, G90.1/G91.1 in the program decide it"
        ),
    )


def run_parse(args: argparse.Namespace) -> int:
    profile = _load_profile(args)
    loaded = load(args.file)
    _report_load(loaded)
    result = parse(loaded.text, block_delete=args.block_delete, dialect=profile.parser_dialect)

    for command in result.commands:
        print(_format_command(command, show_modal=args.modal))
    for error in result.errors:
        _print_problem(args.file, error.line, "error", error.kind, error.message)

    # Findings and summary both go to stdout, as linters do; stderr is reserved for problems with
    # the tool itself. Mixing the two interleaves unpredictably as soon as stdout is piped.
    print(f"{len(result.commands)} command(s), {len(result.errors)} parse error(s)")
    return EXIT_ERRORS_FOUND if result.errors else EXIT_OK


def run_check(args: argparse.Namespace) -> int:
    profile = _load_profile(args)
    loaded = load(args.file)
    _report_load(loaded)
    result = parse(loaded.text, block_delete=args.block_delete, dialect=profile.parser_dialect)
    # Simulating by default is the more correct choice: without interpolated points the travel check
    # can pass a program whose arc leaves the machine's envelope mid-sweep. --no-simulate trades that
    # away for speed.
    segments = None
    if not args.no_simulate:
        segments = simulate(result.commands, profile).store
    stock = _stock(args, profile.declared_units)
    from_header = stock is None and segments is not None
    if from_header:
        stock = stock_from_header(loaded.text, segments, profile.kinematics)
    if args.z_zero_on_surface:
        if not isinstance(stock, StockCylinder) or profile.kinematics.rotary_axis == "z":
            # Refused, not ignored: a flag that looks set and does nothing leaves the axis wrong.
            raise ProfileError(
                "--z-zero-on-surface needs a cylinder stock and a rotary axis along X or Y, "
                "because only there is Z the distance from the axis"
            )
        stock = replace(stock, z_zero_on_surface=True)
    if from_header and stock is not None:
        # Said aloud, because the length is the toolpath's extent and not a value from the file.
        described = describe(stock, profile.declared_units)
        _note(f"stock diameter from the program header, length from the toolpath: {described}")
    effective = apply_stock(profile, stock)
    if segments is not None and effective.kinematics != profile.kinematics:
        # The rotary step size is measured from the axis, so a moved axis needs a new path.
        segments = simulate(result.commands, effective).store
    diagnostics = verify(_program(result, effective, args.block_delete, segments))

    for diagnostic in diagnostics:
        _print_problem(
            args.file,
            diagnostic.line,
            str(diagnostic.severity),
            diagnostic.rule_id,
            diagnostic.message,
        )
    print(_summary(diagnostics))
    return EXIT_ERRORS_FOUND if any(d.is_error for d in diagnostics) else EXIT_OK


def _stock(args: argparse.Namespace, units: str) -> StockEnvelope | None:
    """The blank given on the command line, converted to mm like every other length."""
    scale = INCH_TO_MM if units == "inch" else 1.0
    try:
        if args.stock_cylinder:
            return StockCylinder(*(value * scale for value in args.stock_cylinder))
        if args.stock_box:
            corners = tuple(value * scale for value in args.stock_box)
            return StockBox(min=corners[:3], max=corners[3:])
    except ValueError as exc:
        # The same exit as an unusable profile: the check cannot run on a blank that is no solid.
        raise ProfileError(str(exc)) from exc
    return None


def _program(
    result: ParseResult,
    profile: MachineProfile,
    block_delete: bool,
    segments: SegmentStore | None = None,
) -> Program:
    return Program(
        commands=result.commands,
        profile=profile,
        parse_errors=result.errors,
        block_delete=block_delete,
        segments=segments,
    )


def _load_profile(args: argparse.Namespace) -> MachineProfile:
    """Load the profile and apply the dialect overrides, producing the *effective* profile.

    Resolved once, here, so that every later stage reads the dialect off the profile it already
    carries. Precedence is ``--dialect``/``--arc-centre`` > ``[dialect]`` > ``linuxcnc``.
    """
    path = args.profile
    profile = load_profile(path if path is not None else default_profile_path())
    profile = with_arc_centre(with_dialect(profile, args.dialect), args.arc_centre)
    if profile.unknown_keys:
        # Loading tolerates unknown keys so a newer profile still works, but an unsurfaced typo
        # silently disables a check: `max_fed = 3000` would leave the feed limit unset.
        keys = ", ".join(profile.unknown_keys)
        _warn(f"profile has unrecognized keys, which are ignored: {keys}")
    return profile


def _report_load(loaded: LoadedFile) -> None:
    if loaded.used_fallback:
        _warn(
            f"{loaded.path}: not valid UTF-8, decoded as latin-1; "
            "non-ASCII text in comments may be wrong"
        )


def _format_command(command: Command, *, show_modal: bool) -> str:
    parts = [f"{command.ref.line_no:>6}:"]
    if command.gcodes:
        parts.append(" ".join(f"G{code}" for code in command.gcodes))
    if command.mcodes:
        parts.append(" ".join(f"M{code}" for code in command.mcodes))
    parts.append(f"motion={command.motion or '-'}")
    if command.words:
        parts.append(" ".join(f"{k}{v:g}" for k, v in sorted(command.words.items())))
    line = "  ".join(parts)
    if not show_modal:
        return line
    modal = command.modal_snapshot
    # Refused transforms are shown only while in force. They are the reason a span goes undrawn, and
    # a suppressed span with no visible cause is exactly what --modal exists to explain.
    transforms = " ".join(
        f"G{code}" for code in (modal.rotation, modal.scaling, modal.polar) if code is not None
    )
    return (
        f"{line}\n"
        f"         units={modal.units} plane=G{modal.plane} dist=G{modal.distance} "
        f"arc=G{modal.arc_distance} feed_mode=G{modal.feed_mode} "
        f"offset={f'G{modal.offset}' if modal.offset else '-'} feed={modal.feed} "
        f"spindle={modal.spindle_on or '-'}@{modal.spindle_rpm} tool={modal.tool} "
        f"comp={f'G{modal.cutter_comp}' if modal.cutter_comp else '-'} "
        f"transform={transforms or '-'}"
    )


def _print_problem(path: Path, line: int, severity: str, rule: object, message: str) -> None:
    """Compiler-style, so editors can jump to it and grep can filter it."""
    print(f"{path}:{line}: {severity} [{rule}] {message}")


def _summary(diagnostics: Sequence[Diagnostic]) -> str:
    if not diagnostics:
        return "no problems found"
    counts = {severity: 0 for severity in Severity}
    for diagnostic in diagnostics:
        counts[diagnostic.severity] += 1
    described = ", ".join(
        f"{counts[severity]} {severity}" for severity in Severity if counts[severity]
    )
    return f"{len(diagnostics)} diagnostic(s): {described}"


def _warn(message: str) -> None:
    print(f"{PROGRAM_NAME}: warning: {message}", file=sys.stderr)


def _note(message: str) -> None:
    print(f"{PROGRAM_NAME}: note: {message}", file=sys.stderr)


def _fail(message: str) -> None:
    print(f"{PROGRAM_NAME}: {message}", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
