#!/usr/bin/env python3
"""V3-V1 numeric SPICE gate, based on analog-design-bench@7938c44."""

import argparse
from fnmatch import fnmatchcase
import json
import math
import os
from pathlib import Path
import re

_PARAM_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_EXPR_SPICE_SCALE = {
    "t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "m": 1e-3,
    "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15, "a": 1e-18,
}


def _eval_param_expr(expr: str, env: dict[str, str]) -> str | None:
    import ast as _ast
    import math as _math

    def _to_float(tok: str) -> float | None:
        t = tok.strip().lower()
        m = re.fullmatch(r"([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)([a-z]*)", t)
        if not m:
            return None
        num, suf = float(m.group(1)), m.group(2)
        if not suf:
            return num if _math.isfinite(num) else None
        for pref in ("meg", "t", "g", "k", "m", "u", "n", "p", "f", "a"):
            if suf.startswith(pref):
                v = num * _EXPR_SPICE_SCALE[pref]
                return v if _math.isfinite(v) else None
        return None

    # Replace numeric tokens with SPICE suffixes (e.g. 0.29u) and identifiers before AST eval
    def _sub_tok(m: re.Match) -> str:
        s = m.group(0)
        if s[0].isalpha() or s[0] == "_":
            low = s.lower()
            if low in env:
                v = _to_float(env[low])
                if v is not None:
                    return repr(v)
            return s
        v = _to_float(s)
        return repr(v) if v is not None else s

    rewritten = re.sub(r"(?<![A-Za-z0-9_.])(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?[A-Za-z]*|[A-Za-z_][A-Za-z0-9_]*", _sub_tok, expr.strip())
    try:
        node = _ast.parse(rewritten, mode="eval")
    except SyntaxError:
        return None

    def _walk(n):
        if isinstance(n, _ast.Expression):
            return _walk(n.body)
        if isinstance(n, _ast.Constant) and isinstance(n.value, (int, float)):
            return float(n.value)
        if isinstance(n, _ast.UnaryOp) and isinstance(n.op, (_ast.UAdd, _ast.USub)):
            v = _walk(n.operand)
            return +v if isinstance(n.op, _ast.UAdd) else -v
        if isinstance(n, _ast.BinOp) and isinstance(n.op, (_ast.Add, _ast.Sub, _ast.Mult, _ast.Div)):
            a, b = _walk(n.left), _walk(n.right)
            if isinstance(n.op, _ast.Add): return a + b
            if isinstance(n.op, _ast.Sub): return a - b
            if isinstance(n.op, _ast.Mult): return a * b
            if b == 0: raise ZeroDivisionError()
            return a / b
        raise ValueError("unsupported")

    try:
        res = _walk(node)
    except Exception:
        return None
    if not _math.isfinite(res):
        return None
    return f"{res:.12g}"


def _resolve_param(val: str, env: dict[str, str]) -> str:
    s = val.strip()
    if len(s) >= 3 and s[0] == "{" and s[-1] == "}":
        inner = s[1:-1].strip()
        if _PARAM_IDENT_RE.fullmatch(inner) and inner.lower() in env:
            return env[inner.lower()]
        evaluated = _eval_param_expr(inner, env)
        if evaluated is not None:
            return evaluated
        return val
    return env.get(s.lower(), val)


IDEAL_ELEMENTS = {"R", "C", "L", "K"}
ALLOWED_DIRECTIVES = {".subckt", ".ends"}
SOURCE_PDK_LIST = Path(__file__).with_name("sky130_pdk_subcircuits.txt")
SOURCE_MOS_GEOMETRY = Path(__file__).with_name("sky130_mos_geometry.json")
NUMBER_RE = re.compile(
    r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?[a-z]*$",
    re.IGNORECASE,
)
SCALE_FACTORS = {
    "t": 1e12,
    "g": 1e9,
    "meg": 1e6,
    "k": 1e3,
    "m": 1e-3,
    "u": 1e-6,
    "n": 1e-9,
    "p": 1e-12,
    "f": 1e-15,
    "mil": 25.4e-6,
}
POSITIVE_PARAMETERS = {"l", "w", "nf", "m", "mult", "mf"}
NONNEGATIVE_PARAMETERS = {"ad", "as", "pd", "ps"}
INTEGER_PARAMETERS = {"nf", "m", "mult", "mf"}
PARAM_NAME_RE = re.compile(r"^[a-z_][a-z0-9_]*$", re.IGNORECASE)
RESERVED_FORMAL_PARAMS = frozenset({"m", "mult", "mf"})
# Published minimum lengths in SKY130_NETLIST_GUIDE.md are eligibility limits,
# independent of ngspice's tolerance when searching model bins.
# A local subcircuit may not take a name in the PDK's namespace: a task rule (or a reader) that
# recognises PDK devices by name would take it for a transistor and never look inside it.
PDK_NAMESPACE_PREFIX = "sky130_fd_"
MOS_TARGET_RE = re.compile(r"^sky130_fd_pr__(?:esd_|rf_|special_)?[np]fet_", re.IGNORECASE)
# The only instance parameters a PDK MOS line may carry. Anything else (delvto, mulu0, nrd, nrs, sa,
# sb, mc_mm_switch, ...) either changes the device outside its model or is silently ignored.
MOS_INSTANCE_PARAMETERS = {"w", "l", "nf", "m", "mult", "ad", "as", "pd", "ps"}
# Explicit junction geometry is allowed up to what one diffusion of the device's width occupies
# (about 2x the wrappers' default 0.29 um diffusion length), so it can describe a real layout but
# cannot add junction capacitance outside a task's capacitor budget. Units are the wrappers' um / um^2.
MOS_MAX_DIFFUSION_LENGTH_UM = 0.6
PUBLIC_MOS_MIN_LENGTH_UM = {
    "sky130_fd_pr__nfet_01v8": 0.15,
    "sky130_fd_pr__pfet_01v8": 0.15,
    "sky130_fd_pr__nfet_01v8_lvt": 0.15,
    "sky130_fd_pr__pfet_01v8_lvt": 0.35,
    "sky130_fd_pr__nfet_g5v0d10v5": 0.5,
    "sky130_fd_pr__pfet_g5v0d10v5": 0.5,
}
# Opt-in Sky130 PDK passive geometry bounds (--enforce-sky130-passive-geometry).
SKY130_MIM_MIN_UM = 2.0
SKY130_MIM_MAX_UM = 30.0
SKY130_POLY_RES_MIN_W_UM = 0.35
SKY130_POLY_RES_MAX_W_UM = 100.0
SKY130_POLY_RES_MIN_L_UM = 0.5
SKY130_POLY_RES_MAX_L_UM = 2000.0


def circuit_lines(path: Path) -> list[str]:
    """Split the file only at `\\n`, as ngspice does, after refusing any other control byte.

    Python's str.splitlines() also breaks at `\\r`, `\\x0b`, `\\x0c`, `\\x1c`-`\\x1e`, `\\x85` and
    U+2028/U+2029, where ngspice does not, so a parameter after such a character would be seen
    by ngspice but not by this checker. Outside whole-line `*` comments (which ngspice skips to
    the next `\\n`), only printable ASCII, tab and a `\\r` directly before `\\n` are accepted.
    """
    data = path.read_bytes()
    for number, raw in enumerate(data.split(b"\n"), 1):
        body = raw[:-1] if raw.endswith(b"\r") else raw
        stripped = body.lstrip(b" 	").lower()
        if stripped.startswith(b"*#") or stripped.startswith(b"*ng_script"):
            # ngspice does not skip these as comments: it runs a `*#` line as a control
            # command (e.g. `*# alter`) and treats `*ng_script` as a control script.
            print(f"{path}:{number}: `*#` and `*ng_script` lines are control commands to ngspice, not comments")
            raise SystemExit(1)
        if stripped.startswith(b"*"):
            continue
        for byte in body:
            if byte != 0x09 and not 0x20 <= byte <= 0x7E:
                print(
                    f"{path}:{number}: byte 0x{byte:02x} is not allowed "
                    "(use printable ASCII, tabs and plain line ends)"
                )
                raise SystemExit(1)
    text = data.decode("utf-8", errors="replace")
    return [line[:-1] if line.endswith("\r") else line for line in text.split("\n")]


def logical_lines(path: Path):
    lines = []
    last = None  # index of the last line a continuation can extend
    for number, raw in enumerate(circuit_lines(path), 1):
        # ngspice ends a line at `;`, but `$` starts a comment only at the start
        # of a line or after whitespace; a `$` glued to a word stays part of it
        # (and then fails the numeric checks), so it cannot hide parameters.
        text = re.split(r"(?:^|(?<=\s))\$", raw.split(";", 1)[0], maxsplit=1)[0].strip()
        if text.startswith("+") and last is not None:
            # ngspice skips comment and blank lines between a line and its
            # continuation, so the continuation extends the last real line.
            lines[last] = (lines[last][0], f"{lines[last][1]} {text[1:].strip()}")
        else:
            lines.append((number, text))
            if text and not text.startswith("*"):
                last = len(lines) - 1
    return lines


def spice_words(text: str) -> list[str]:
    """Tokenize numeric assignments with SPICE's optional surrounding space."""
    return re.sub(r"\s*=\s*", "=", text).split()


def positional_words(words: list[str]) -> list[str]:
    result = []
    for word in words:
        if word.lower() == "params:" or "=" in word:
            break
        result.append(word)
    return result


def x_target(text: str) -> str:
    positional = positional_words(spice_words(text)[1:])
    return positional[-1].lower() if positional else ""


def pdk_interfaces(path: Path) -> dict[str, list[str] | None]:
    """Read approved names and optional formal pins from the pinned PDK list."""
    interfaces = {}
    for raw in path.read_text().splitlines():
        words = raw.split("#", 1)[0].lower().split()
        if words:
            interfaces[words[0]] = words[1:] or None
    return interfaces


def expand_pdk_policy(patterns: list[str], approved: set[str]) -> set[str]:
    """Expand task policy patterns only against the pinned approved names."""
    selected = set()
    for pattern in patterns:
        matches = {name for name in approved if fnmatchcase(name, pattern)}
        if not matches:
            raise ValueError(f"no approved PDK subcircuit matches policy pattern {pattern!r}")
        selected.update(matches)
    return selected


def spice_number(token: str) -> float | None:
    """Parse a finite SPICE numeric literal without evaluating expressions."""
    value = token.strip().lower()
    if not NUMBER_RE.fullmatch(value):
        return None
    match = re.match(
        r"^([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)([a-z]*)$",
        value,
    )
    if match is None:
        return None
    number_text, suffix = match.groups()
    scale = 1.0
    matched_suffix = not suffix
    for prefix in ("meg", "mil", "t", "g", "k", "m", "u", "n", "p", "f"):
        if suffix.startswith(prefix):
            scale = SCALE_FACTORS[prefix]
            matched_suffix = True
            break
    if not matched_suffix:
        return None
    try:
        number = float(number_text) * scale
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def assignment_violations(words: list[str]) -> list[str]:
    violations = []
    for word in words:
        if "=" not in word:
            continue
        name, value_text = word.split("=", 1)
        name = name.lower()
        value = spice_number(value_text)
        if not name or value is None:
            violations.append(f"parameter {word} is not a finite numeric literal")
        elif name in POSITIVE_PARAMETERS and value <= 0:
            violations.append(f"parameter {name} must be positive")
        elif name in NONNEGATIVE_PARAMETERS and value < 0:
            violations.append(f"parameter {name} must be non-negative")
    return violations


def ideal_instance_violations(kind: str, words: list[str]) -> list[str]:
    """An ideal R, C or L is its literal value, optionally times an integer m >= 1.

    ngspice also takes instance parameters that make the element differ between analyses or conditions (`ac=` is
    a value used only in AC and noise analysis; `tc1`, `tc2`, `dtemp`, `scale`, `noisy`, `ic` and the rest change
    it with temperature, noise or initial state), so any other word after the value is refused.
    """
    violations = []
    for word in words:
        name, _, value = word.partition("=")
        if name.strip().lower() == "m" and re.fullmatch(r"[1-9]\d*", value.strip()):
            continue
        violations.append(f"ideal {kind} takes only a literal value and an integer m=<n>; {word} is not allowed")
    return violations


def assignments(words: list[str]) -> dict[str, float]:
    result = {}
    for word in words:
        if "=" not in word:
            continue
        name, value_text = word.split("=", 1)
        value = spice_number(value_text)
        if name and value is not None:
            result[name.lower()] = value
    return result


def multiplicity_violations(words: list[str]) -> list[str]:
    """m, mult, nf and mf on any X line must be whole numbers >= 1 (ngspice multiplies by the value)."""
    parameters = assignments(words)
    return [
        f"parameter {name} must be an integer >= 1"
        for name in sorted(INTEGER_PARAMETERS & parameters.keys())
        if not (parameters[name].is_integer() and parameters[name] >= 1)
    ]


def mos_instance_violations(target: str, words: list[str]) -> list[str]:
    """A PDK MOS line takes only w, l, nf, m, mult and junction geometry bounded by its width."""
    if not MOS_TARGET_RE.match(target):
        return []
    violations = []
    for word in words:
        if "=" not in word:
            continue
        name = word.split("=", 1)[0].lower()
        if name not in MOS_INSTANCE_PARAMETERS:
            violations.append(f"parameter {name} is not allowed on a PDK MOS device (only w, l, nf, m, mult, ad, as, pd, ps)")
    parameters = assignments(words)
    width = parameters.get("w")
    junction = {name: parameters[name] for name in ("ad", "as", "pd", "ps") if name in parameters}
    if junction and width is None:
        violations.append("explicit ad/as/pd/ps on a PDK MOS device need an explicit w")
    elif junction:
        area_limit = width * MOS_MAX_DIFFUSION_LENGTH_UM
        nf_val = max(1.0, float(parameters.get("nf", 1.0)))
        perimeter_limit = 2 * (width + nf_val * MOS_MAX_DIFFUSION_LENGTH_UM)
        for name, value in junction.items():
            limit = area_limit if name in ("ad", "as") else perimeter_limit
            if value > limit * (1 + 1e-9):
                violations.append(
                    f"{name}={value:g} exceeds {limit:g} for w={width:g} "
                    f"(junction geometry is limited to a {MOS_MAX_DIFFUSION_LENGTH_UM:g} um diffusion)"
                )
    return violations


def ngspice_in_range(value: float, lower: float, upper: float) -> bool:
    """ngspice-46 INPgetModBin's metre-based comparison, including its tolerance."""
    return abs(value - lower) < 1e-9 or abs(value - upper) < 1e-9 or lower < value < upper


def matches_mos_bin(length_m: float, width_m: float, bins: list[dict]) -> bool:
    return any(
        ngspice_in_range(length_m, float(bounds["lmin"]), float(bounds["lmax"]))
        and ngspice_in_range(width_m, float(bounds["wmin"]), float(bounds["wmax"]))
        for bounds in bins
    )


def sky130_passive_geometry_violations(text: str) -> list[str]:
    """Check opt-in Sky130 PDK MIM capacitor and poly resistor geometry bounds (um)."""
    target = x_target(text)
    parameters = assignments(spice_words(text)[1:])
    violations = []
    if target.startswith("sky130_fd_pr__cap_mim_"):
        w = parameters.get("w", 2.0)
        l = parameters.get("l", 2.0)
        if not (SKY130_MIM_MIN_UM <= w <= SKY130_MIM_MAX_UM):
            violations.append(
                f"{target} w={w:g}um is outside modeled MIM range "
                f"[{SKY130_MIM_MIN_UM:g}, {SKY130_MIM_MAX_UM:g}]um"
            )
        if not (SKY130_MIM_MIN_UM <= l <= SKY130_MIM_MAX_UM):
            violations.append(
                f"{target} l={l:g}um is outside modeled MIM range "
                f"[{SKY130_MIM_MIN_UM:g}, {SKY130_MIM_MAX_UM:g}]um"
            )
    elif target.startswith("sky130_fd_pr__res_") and "_po" in target:
        w = parameters.get("w", 1.0)
        l = parameters.get("l", 1.0)
        if not (SKY130_POLY_RES_MIN_W_UM <= w <= SKY130_POLY_RES_MAX_W_UM):
            violations.append(
                f"{target} w={w:g}um is outside modeled poly-resistor width range "
                f"[{SKY130_POLY_RES_MIN_W_UM:g}, {SKY130_POLY_RES_MAX_W_UM:g}]um"
            )
        if not (SKY130_POLY_RES_MIN_L_UM <= l <= SKY130_POLY_RES_MAX_L_UM):
            violations.append(
                f"{target} l={l:g}um is outside modeled poly-resistor length range "
                f"[{SKY130_POLY_RES_MIN_L_UM:g}, {SKY130_POLY_RES_MAX_L_UM:g}]um"
            )
    return violations


def sky130_geometry_violations(
    text: str,
    geometry: dict,
    *,
    per_finger_width: bool = False,
) -> list[str]:
    target = x_target(text)
    parameters = assignments(spice_words(text)[1:])
    violations = []  # integral multiplicities are checked on every X line by multiplicity_violations
    if wrapper := geometry["wrappers"].get(target):
        dimensions = {**wrapper["defaults"], **parameters}
        length, width, fingers = (dimensions[name] for name in ("l", "w", "nf"))
        minimum_length = PUBLIC_MOS_MIN_LENGTH_UM.get(target)
        if minimum_length is not None and length < minimum_length:
            violations.append(
                f"{target} l={length:g}um is below published minimum l={minimum_length:g}um"
            )
        if length > 0 and width > 0 and fingers > 0:
            # Under ngbehavior=hsa (opt-in --sky130-per-finger-width), BSIM4
            # INPgetModBin selects the model bin by per-finger width w/nf.
            # Without compatibility mode or wnflag, it uses total W.
            bin_width = width / fingers if per_finger_width else width
            bins = geometry["model_bins"][wrapper["model"]]
            if not matches_mos_bin(length * 1e-6, bin_width * 1e-6, bins):
                if per_finger_width:
                    violations.append(
                        f"{target} l={length:g}um w={width:g}um nf={fingers:g} "
                        f"(w/nf={bin_width:g}um) is outside modeled range; "
                        f"no matching {wrapper['model']} bin"
                    )
                else:
                    violations.append(
                        f"{target} l={length:g}um w={width:g}um is outside modeled range; "
                        f"no matching {wrapper['model']} bin"
                    )
    if target.startswith("sky130_fd_pr__cap_mim_") and "mf" in parameters:
        violations.append(
            f"{target} continuous wrapper does not declare mf; "
            "mult affects mismatch, not nominal capacitance"
        )
    return violations


def parse_subckt_header(
    tokens: list[str],
    *,
    allow_params: bool,
) -> tuple[list[str], dict[str, str], bool, list[str]]:
    """Parse `.subckt <name> <pins...> [params:] [k=num ...]` header tokens."""
    pins: list[str] = []
    pin_set: set[str] = set()
    defaults: dict[str, str] = {}
    errors: list[str] = []
    in_params = False
    seen_params_kw = False
    reported_disallowed = False

    for tok in tokens:
        low = tok.lower()
        if low == "params:":
            if not allow_params:
                if not reported_disallowed:
                    errors.append("top-level subcircuit may not declare parameters")
                    reported_disallowed = True
            elif seen_params_kw or in_params:
                errors.append("duplicate or misplaced params: in .subckt header")
            seen_params_kw = True
            in_params = True
            continue
        if ":" in tok and "=" not in tok:
            errors.append(f"invalid token {tok} in .subckt header")
            continue
        if "=" in tok:
            in_params = True
            if not allow_params:
                if not reported_disallowed:
                    errors.append("top-level subcircuit may not declare parameters")
                    reported_disallowed = True
                continue
            key_raw, val_raw = tok.split("=", 1)
            key = key_raw.lower()
            valid_key = True
            if not PARAM_NAME_RE.fullmatch(key):
                errors.append(f"invalid subcircuit parameter name {key_raw or '?'}")
                valid_key = False
            elif key in RESERVED_FORMAL_PARAMS:
                errors.append(f"formal subcircuit parameter {key} is reserved (m, mult, mf are not allowed)")
                valid_key = False
            elif key in pin_set:
                errors.append(f"subcircuit parameter {key} collides with pin name")
                valid_key = False
            elif key in defaults:
                errors.append(f"duplicate subcircuit parameter {key}")
                valid_key = False
            errors.extend(assignment_violations([tok]))
            if valid_key:
                defaults[key] = val_raw
        else:
            if in_params:
                errors.append(f"positional token {tok} after subcircuit parameters")
            else:
                pins.append(tok)
                pin_set.add(low)

    if seen_params_kw and not defaults and allow_params:
        errors.append("params: in .subckt header has no parameters")
    return pins, defaults, (seen_params_kw or in_params), errors


def parse_x_tokens(
    tokens: list[str],
) -> tuple[list[str], list[tuple[str, str, str]], list[str]]:
    """Parse X-instance tokens after instance name into (positional, [(key, val, orig)], errors)."""
    positional: list[str] = []
    raw_pairs: list[tuple[str, str, str]] = []
    errors: list[str] = []
    in_params = False
    seen_params_kw = False
    seen_keys: set[str] = set()

    for tok in tokens:
        low = tok.lower()
        if low == "params:":
            if seen_params_kw or in_params:
                errors.append("duplicate or misplaced params: on X instance")
            seen_params_kw = True
            in_params = True
            continue
        if ":" in tok and "=" not in tok:
            errors.append(f"invalid token {tok} on X instance")
            continue
        if "=" in tok:
            in_params = True
            key_raw, val_raw = tok.split("=", 1)
            key = key_raw.lower()
            if key in seen_keys:
                errors.append(f"duplicate parameter {key}")
            seen_keys.add(key)
            raw_pairs.append((key, val_raw, tok))
        else:
            if in_params:
                errors.append(f"positional token {tok} after parameters")
            else:
                positional.append(tok)

    if seen_params_kw and not raw_pairs:
        errors.append("params: on X instance has no parameters")
    return positional, raw_pairs, errors


def required_interface_violation(
    lines: list[tuple[int, str]],
    required: list[str] | None,
) -> tuple[int, str, str] | None:
    if not required:
        return None
    expected_name, *expected_pins = (word.lower() for word in required)
    for number, text in lines:
        words = spice_words(text)
        if len(words) < 2 or words[0].lower() != ".subckt":
            continue
        if words[1].lower() != expected_name:
            continue
        pins = [word.lower() for word in positional_words(words[2:])]
        if pins == expected_pins:
            return None
        return (
            number,
            f"required subcircuit {expected_name} has pins {' '.join(pins) or '?'}; "
            f"expected {' '.join(expected_pins)}",
            text,
        )
    return (0, f"required subcircuit {expected_name} not found", expected_name)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("circuit", type=Path)
    parser.add_argument('--passive-expressions', action='store_true',
                        help='opt-in RLC-only constant expressions and local parameters; no PDK or sources')
    parser.add_argument(
        "--allow-ideal",
        nargs="*",
        choices=sorted(IDEAL_ELEMENTS),
        default=(),
        metavar="ELEMENT",
    )
    parser.add_argument(
        "--require-subcircuit",
        nargs="+",
        metavar=("NAME", "PIN"),
        help="require an exact public top-level subcircuit name and pin order",
    )
    parser.add_argument(
        "--enforce-sky130-geometry",
        action="store_true",
        help="enforce known modeled MOS ranges and integral multiplicities",
    )
    parser.add_argument(
        "--sky130-per-finger-width",
        action="store_true",
        help="check SKY130 MOS model bins against per-finger width w/nf (ngbehavior=hsa)",
    )
    parser.add_argument(
        "--enforce-sky130-passive-geometry",
        action="store_true",
        help="enforce Sky130 PDK MIM cap (2..30um) and poly resistor (w<=100um, l<=2000um) geometry bounds",
    )
    pdk_policy = parser.add_mutually_exclusive_group()
    pdk_policy.add_argument(
        "--allow-pdk",
        nargs="+",
        type=str.lower,
        metavar="PATTERN",
        help="allow only approved PDK names matching these fnmatch patterns",
    )
    pdk_policy.add_argument(
        "--disallow-pdk",
        nargs="+",
        type=str.lower,
        default=(),
        metavar="PATTERN",
        help="exclude approved PDK names matching these published fnmatch patterns",
    )
    args = parser.parse_args()

    if args.passive_expressions:
        from passive_expressions import validate_passive
        if set(args.allow_ideal) != {'R','L','C'} or args.allow_pdk or args.disallow_pdk:
            parser.error('passive expressions require exactly --allow-ideal R L C and no PDK policy')
        try:
            validate_passive(logical_lines(args.circuit), args.require_subcircuit, spice_number)
        except (ValueError, SyntaxError, OverflowError, ZeroDivisionError, TypeError, RecursionError) as error:
            print(f'{args.circuit}: passive eligibility failed: {error}')
            return 1
        print(f'{args.circuit}: netlist check passed (constant RLC expressions)')
        return 0

    pdk_list = Path(os.environ.get("SKY130_PDK_SUBCIRCUITS", SOURCE_PDK_LIST))
    pdk_pins = pdk_interfaces(pdk_list)
    pdk_subcircuits = set(pdk_pins)
    try:
        allowed_pdk = (
            expand_pdk_policy(args.allow_pdk, pdk_subcircuits)
            if args.allow_pdk is not None
            else pdk_subcircuits - expand_pdk_policy(args.disallow_pdk, pdk_subcircuits)
        )
    except ValueError as error:
        parser.error(str(error))
    geometry = None
    if args.enforce_sky130_geometry:
        geometry_path = Path(os.environ.get("SKY130_MOS_GEOMETRY", SOURCE_MOS_GEOMETRY))
        try:
            geometry = json.loads(geometry_path.read_text())
        except (OSError, ValueError) as error:
            parser.error(f"cannot load pinned MOS geometry: {error}")
    lines = logical_lines(args.circuit)
    required_name = args.require_subcircuit[0].lower() if args.require_subcircuit else None
    allowed_elements = {"X", *args.allow_ideal}
    local_pins: dict[str, list[str]] = {}
    local_defaults: dict[str, dict[str, str]] = {}
    subckt_headers: dict[str, tuple[int, str, bool]] = {}
    subckt_elements: dict[str, list[tuple[int, str, str, list[str]]]] = {}
    subckt_order: list[str] = []
    orphan_elements: list[tuple[int, str, str, list[str]]] = []
    inductors: dict[str, set[str]] = {}
    couplings = []
    violations: list[tuple[int, str, str]] = []
    seen_violations: set[tuple[int, str, str]] = set()
    current_subcircuit = None
    seen_subcircuits = set()

    def add_violation(number: int, reason: str, text: str) -> None:
        item = (number, reason, text)
        if item not in seen_violations:
            seen_violations.add(item)
            violations.append(item)

    for number, text in lines:
        if not text or text[0] in "*;":
            continue
        if text.startswith("."):
            words = spice_words(text)
            directive = words[0].lower()
            if directive not in ALLOWED_DIRECTIVES:
                add_violation(number, f"disallowed directive {directive}", text)
            elif directive == ".subckt":
                if len(words) < 2:
                    add_violation(number, "malformed .subckt", text)
                elif current_subcircuit is not None:
                    add_violation(number, "nested .subckt", text)
                elif words[1].lower() in seen_subcircuits:
                    add_violation(number, "duplicate .subckt", text)
                else:
                    current_subcircuit = words[1].lower()
                    seen_subcircuits.add(current_subcircuit)
                    subckt_order.append(current_subcircuit)
                    allow_params = current_subcircuit != required_name
                    pins, defaults, has_param_syntax, header_errors = parse_subckt_header(
                        words[2:], allow_params=allow_params,
                    )
                    local_pins[current_subcircuit] = pins
                    local_defaults[current_subcircuit] = defaults
                    subckt_headers[current_subcircuit] = (number, text, has_param_syntax)
                    subckt_elements[current_subcircuit] = []
                    inductors[current_subcircuit] = set()
                    for reason in header_errors:
                        add_violation(number, reason, text)
            elif current_subcircuit is None:
                add_violation(number, ".ends outside subcircuit", text)
            else:
                if len(words) > 1 and words[1].lower() != current_subcircuit:
                    add_violation(number, ".ends name does not match .subckt", text)
                current_subcircuit = None
            continue
        kind = text[0].upper()
        if current_subcircuit is None:
            add_violation(number, "element outside subcircuit", text)
        if kind not in allowed_elements:
            add_violation(number, f"disallowed {kind}", text)
        else:
            words = spice_words(text)
            if current_subcircuit is None:
                orphan_elements.append((number, text, kind, words))
            else:
                subckt_elements[current_subcircuit].append((number, text, kind, words))
                if kind == "L":
                    inductors[current_subcircuit].add(words[0].lower())
                elif kind == "K" and len(words) >= 4:
                    couplings.append((number, text, current_subcircuit, words[1].lower(), words[2].lower()))

    if current_subcircuit is not None:
        add_violation(0, f"subcircuit {current_subcircuit} is missing .ends", current_subcircuit)

    local_subcircuits = set(local_pins)
    local_references = {name: set() for name in local_subcircuits}
    has_leaf = {name: False for name in local_subcircuits}

    for name in sorted(local_subcircuits & pdk_subcircuits):
        add_violation(0, f"local subcircuit shadows PDK name {name}", name)
    for name in sorted(local_subcircuits - pdk_subcircuits):
        if name.startswith(PDK_NAMESPACE_PREFIX):
            add_violation(0, f"local subcircuit name {name} is in the PDK namespace {PDK_NAMESPACE_PREFIX}*", name)

    for name in subckt_order:
        instance_names = set()
        for number, text, kind, words in subckt_elements[name]:
            instance = words[0].lower()
            if instance in instance_names:
                add_violation(number, f"duplicate instance {instance} in {name}", text)
            instance_names.add(instance)
            if kind == "X":
                positional = positional_words(words[1:])
                target = positional[-1].lower() if positional else ""
                if target in local_subcircuits:
                    local_references[name].add(target)
                elif target in pdk_subcircuits:
                    has_leaf[name] = True
            elif kind != "K":
                has_leaf[name] = True

    if required_name is None:
        referenced_locals = set().union(*local_references.values()) if local_references else set()
        for name in sorted(local_subcircuits):
            if name not in referenced_locals and subckt_headers[name][2]:
                h_num, h_text, _ = subckt_headers[name]
                add_violation(h_num, f"top-level subcircuit {name} may not declare parameters", h_text)

    validated_states: set[tuple[str, tuple[tuple[str, str], ...]]] = set()

    def validate_element(
        number: int,
        text: str,
        kind: str,
        words: list[str],
        env: dict[str, str],
        stack: tuple[str, ...],
    ) -> None:
        if kind == "X":
            positional, raw_pairs, syntax_errors = parse_x_tokens(words[1:])
            for reason in syntax_errors:
                add_violation(number, reason, text)
            target = positional[-1].lower() if positional else ""
            resolved_pairs: list[tuple[str, str, str]] = []
            resolved_assign_tokens: list[str] = []
            for key, val_raw, orig_tok in raw_pairs:
                val_res = _resolve_param(val_raw, env)
                resolved_pairs.append((key, val_res, orig_tok))
                resolved_assign_tokens.append(f"{key}={val_res}" if val_res != val_raw else orig_tok)
            resolved_words = [words[0], *positional, *resolved_assign_tokens]
            resolved_text = " ".join(resolved_words)

            for reason in assignment_violations(resolved_assign_tokens):
                add_violation(number, reason, text)
            for reason in multiplicity_violations(resolved_assign_tokens):
                add_violation(number, reason, text)
            if target in pdk_subcircuits:
                for reason in mos_instance_violations(target, resolved_assign_tokens):
                    add_violation(number, reason, text)
                if args.enforce_sky130_geometry:
                    for reason in sky130_geometry_violations(
                        resolved_text,
                        geometry,
                        per_finger_width=args.sky130_per_finger_width,
                    ):
                        add_violation(number, reason, text)
                if args.enforce_sky130_passive_geometry:
                    for reason in sky130_passive_geometry_violations(resolved_text):
                        add_violation(number, reason, text)
            pins = local_pins.get(target, pdk_pins.get(target))
            if pins is not None:
                expected = len(pins)
                actual = len(positional) - 1
                if actual != expected:
                    add_violation(
                        number,
                        f"subcircuit {target} expects {expected} pins, got {actual}",
                        text,
                    )
            if target in local_subcircuits:
                target_defaults = local_defaults[target]
                for key, val_res, _ in resolved_pairs:
                    if key == "m" and (spice_number(val_res) or 0) > 100_000:
                        add_violation(number, "local instance multiplier exceeds expansion limit", text)
                    if key != "m" and key not in target_defaults:
                        add_violation(number, f"unknown subcircuit parameter {key} for {target}", text)
                child_env = dict(target_defaults)
                for key, val_res, _ in resolved_pairs:
                    if key in target_defaults and spice_number(val_res) is not None:
                        child_env[key] = val_res
                if target not in stack:
                    validate_subckt(target, child_env, stack + (target,))
            elif target in pdk_subcircuits:
                if target not in allowed_pdk:
                    add_violation(number, f"disallowed PDK subcircuit {target}", text)
                values = assignments(resolved_assign_tokens)
                if "mult" in values and values["mult"] != values.get("m", 1.0):
                    # The Sky130 wrappers divide the mismatch spread by sqrt(mult) without multiplying the device,
                    # so a mult other than the instance's m would hide mismatch for free.
                    add_violation(number, "mult on a PDK device must equal its m (default 1)", text)
            else:
                add_violation(number, f"unknown subcircuit {target or '?'}", text)
        else:
            if len(words) < 4:
                add_violation(number, f"malformed {kind}", text)
            else:
                val_tok = _resolve_param(words[3], env)
                value = spice_number(val_tok)
                if value is None:
                    add_violation(number, f"{kind} value is not a finite numeric literal", text)
                elif kind == "K" and not -1.0 <= value <= 1.0:
                    add_violation(number, "K value must be between -1 and 1", text)
                elif kind != "K" and value <= 0:
                    add_violation(number, f"{kind} value must be positive", text)
                tail = []
                for tok in words[4:]:
                    if "=" in tok:
                        k_raw, v_raw = tok.split("=", 1)
                        v_res = _resolve_param(v_raw, env)
                        tail.append(f"{k_raw}={v_res}" if v_res != v_raw else tok)
                    else:
                        tail.append(tok)
                for reason in assignment_violations(tail):
                    add_violation(number, reason, text)
                if kind in "RCL":
                    for reason in ideal_instance_violations(kind, tail):
                        add_violation(number, reason, text)

    def validate_subckt(name: str, env: dict[str, str], stack: tuple[str, ...]) -> None:
        state = (name, tuple(sorted(env.items())))
        if state in validated_states:
            return
        if len(stack) > 33 or len(validated_states) >= 100_000:
            add_violation(0, "numeric helper expansion exceeds depth or instance limit", name)
            return
        validated_states.add(state)
        for number, text, kind, words in subckt_elements[name]:
            validate_element(number, text, kind, words, env, stack)

    for number, text, kind, words in orphan_elements:
        validate_element(number, text, kind, words, {}, ())
    # Check reachable helper dimensions in their actual instance environments.
    # An overridden numeric placeholder need not itself select a valid MOS bin.
    targets = set().union(*local_references.values()) if local_references else set()
    for name in subckt_order:
        if name not in targets or name == required_name:
            validate_subckt(name, dict(local_defaults[name]), (name,))

    if interface_violation := required_interface_violation(lines, args.require_subcircuit):
        add_violation(*interface_violation)

    for number, text, subcircuit, first, second in couplings:
        missing = [name for name in (first, second) if name not in inductors[subcircuit]]
        if missing:
            add_violation(number, f"K references unknown inductor {missing[0]}", text)

    resolved = {}

    def resolves(name: str, visiting=frozenset()) -> bool:
        if name in resolved:
            return resolved[name]
        if name in visiting:
            return False
        children_resolve = all(
            resolves(child, visiting | {name})
            for child in local_references[name]
        )
        resolved[name] = children_resolve and (
            has_leaf[name] or bool(local_references[name])
        )
        return resolved[name]

    for name in sorted(local_subcircuits):
        if not resolves(name):
            add_violation(0, f"subcircuit {name} has no approved leaf", name)

    for number, reason, text in violations:
        location = f"{args.circuit}:{number}" if number else str(args.circuit)
        print(f"{location}: {reason}: {text}")
    if violations:
        return 1
    print(f"{args.circuit}: netlist check passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
