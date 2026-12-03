# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console snippet definitions (#429).

A definition is one strict, versioned YAML document that declares which
console a snippet runs on, typed variables, the prompt it expects, how to
recognise errors and paging, its limits, an ordered list of steps and the
steps that restore changed session settings. Everything that can reach a
console is validated here, before any run exists:

* the YAML is parsed with a safe loader that rejects duplicate keys, anchors,
  aliases, tags, deep nesting and oversized documents;
* every field is checked against a closed schema — unknown keys are errors;
* patterns must compile and stay simple (no nested quantifiers), because they
  are matched on the server's event loop against device output;
* variables are typed and rendered by one literal pass over the command
  string only. Prompts, patterns, labels and file names are never expanded.

The module has no I/O: :mod:`app.services.snippet_library` stores parsed
definitions and :mod:`app.services.console_snippets` executes them.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import re
import unicodedata
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping, NoReturn

import yaml

MAX_SNIPPET_BYTES = 64 * 1024
MAX_DOCUMENTS = 64
MAX_DEPTH = 8
MAX_NODES = 2000
MAX_TOKENS = 10_000
SCHEMA_VERSION = 1

SNIPPET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
RESERVED_SNIPPET_IDS = frozenset({"export", "import"})
CAPTURE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VARIABLE_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,31}$")
MODE_NAME_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
IMAGE_PATTERN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:*?!\[\]-]{0,127}$")
IMAGE_REGEX_PREFIX = "regex:/"
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z][A-Za-z0-9_]*)\s*\}\}")
# One CLI token: letters, digits and the punctuation interface names and
# ranges use. No whitespace, quotes, separators or shell metacharacters.
STRING_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")
STRING_VALUE_MAX = 64
COMMAND_MAX = 256
PATTERN_MAX = 512
MAX_REPEATS = 16
MAX_LINE_FOR_PATTERN = 512

CONSOLE_ROLES = ("primary", "second")
# The engine reports the expected prompt under this name, so a definition
# cannot declare a mode with it. ``exec`` and ``login`` are reserved for the
# modes that mean "not privileged enough" and "waiting for credentials".
PROMPT_MODE = "prompt"
REFUSED_MODES = ("login", "exec")
VARIABLE_TYPES = ("integer", "float", "string")

DEFAULT_STEP_TIMEOUT = 30
DEFAULT_RUN_TIMEOUT = 120
DEFAULT_MAX_OUTPUT_BYTES = 1_048_576
DEFAULT_SETTLE_SECONDS = 0.5


class SnippetDefinitionError(ValueError):
    """A definition is invalid; ``str()`` says where and why."""


def snippet_id_problem(value: object) -> str | None:
    """Why ``value`` is not a usable snippet id, or ``None`` when it is."""
    if not isinstance(value, str) or not SNIPPET_ID_RE.fullmatch(value):
        return "must match ^[a-z0-9][a-z0-9-]{0,63}$"
    if value in RESERVED_SNIPPET_IDS:
        return f"{value!r} is reserved"
    return None


# ---------------------------------------------------------------------------
# Strict YAML loading
# ---------------------------------------------------------------------------

_NULL_RE = re.compile(r"^(?: ~ | null | Null | NULL | )$", re.X)
_BOOL_RE = re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$")
_INT_RE = re.compile(r"^[-+]?[0-9]+$")
_FLOAT_RE = re.compile(
    r"^(?:[-+]?(?:\.[0-9]+|[0-9]+(?:\.[0-9]*)?)(?:[eE][-+]?[0-9]+)?"
    r"|[-+]?\.(?:inf|Inf|INF)|\.(?:nan|NaN|NAN))$"
)
_DIGITS = [chr(code) for code in range(0x30, 0x3B)]


class _StrictLoader(yaml.SafeLoader):
    """``SafeLoader`` restricted to the core YAML schema.

    Plain scalars resolve as null, true/false, decimal integers, floats or
    strings — never timestamps, ``yes``/``on`` booleans, octals, ``1_000``
    or ``1:30`` sexagesimals. Duplicate keys and non-string keys are errors,
    merge keys are not expanded and every node is counted so one document
    cannot nest deeply or explode into thousands of nodes.
    """

    def construct_document(self, node):  # noqa: D102 — see yaml.SafeLoader
        self._node_count = 0
        self._depth = 0
        return super().construct_document(node)

    def construct_object(self, node, deep=False):  # noqa: D102
        self._node_count = getattr(self, "_node_count", 0) + 1
        if self._node_count > MAX_NODES:
            raise SnippetDefinitionError(f"The definition has more than {MAX_NODES} values.")
        return super().construct_object(node, deep=deep)

    def construct_mapping(self, node, deep=False):  # noqa: D102
        self._depth = getattr(self, "_depth", 0) + 1
        if self._depth > MAX_DEPTH:
            raise SnippetDefinitionError(f"The definition nests deeper than {MAX_DEPTH} levels.")
        try:
            mapping: dict[str, Any] = {}
            for key_node, value_node in node.value:
                key = self.construct_object(key_node, deep=deep)
                if not isinstance(key, str):
                    raise SnippetDefinitionError("Mapping keys must be names, not numbers or lists.")
                if key in mapping:
                    raise SnippetDefinitionError(f"Duplicate key {key!r}.")
                mapping[key] = self.construct_object(value_node, deep=deep)
            return mapping
        finally:
            self._depth -= 1


_StrictLoader.yaml_implicit_resolvers = {
    character: []
    for character in [*"\t \n\r", *(chr(code) for code in range(0x20, 0x7F))]
}
_StrictLoader.add_implicit_resolver("tag:yaml.org,2002:null", _NULL_RE, ["~", "n", "N", ""])
_StrictLoader.add_implicit_resolver("tag:yaml.org,2002:bool", _BOOL_RE, ["t", "T", "f", "F"])
_StrictLoader.add_implicit_resolver("tag:yaml.org,2002:int", _INT_RE, ["-", "+", *_DIGITS])
_StrictLoader.add_implicit_resolver(
    "tag:yaml.org,2002:float", _FLOAT_RE, ["-", "+", ".", *_DIGITS]
)


def _construct_int(loader: _StrictLoader, node: yaml.ScalarNode) -> int:
    # PyYAML's int constructor reads a leading 0 as octal (YAML 1.1).
    return int(loader.construct_scalar(node), 10)


def _construct_float(loader: _StrictLoader, node: yaml.ScalarNode) -> float:
    value = loader.construct_scalar(node)
    return float(value.replace(".inf", "inf").replace(".Inf", "inf").replace(".INF", "inf"))


_StrictLoader.add_constructor("tag:yaml.org,2002:int", _construct_int)
_StrictLoader.add_constructor("tag:yaml.org,2002:float", _construct_float)


def _check_stream(text: str, source: str) -> None:
    if not isinstance(text, str):
        raise SnippetDefinitionError(f"{source} must be YAML text.")
    if len(text.encode("utf-8")) > MAX_SNIPPET_BYTES:
        raise SnippetDefinitionError(f"{source} is larger than {MAX_SNIPPET_BYTES // 1024} KiB.")
    if "\x00" in text:
        raise SnippetDefinitionError(f"{source} contains a NUL character.")
    tokens = 0
    try:
        for token in yaml.scan(text):
            tokens += 1
            if tokens > MAX_TOKENS:
                raise SnippetDefinitionError(f"{source} is too complex.")
            if isinstance(token, (yaml.AnchorToken, yaml.AliasToken, yaml.TagToken)):
                raise SnippetDefinitionError(
                    f"{source} must not use anchors, aliases or tags."
                )
    except yaml.YAMLError as exc:
        raise SnippetDefinitionError(f"{source} is not valid YAML: {exc}") from exc


def _load_documents(text: str, source: str) -> list[Any]:
    _check_stream(text, source)
    documents: list[Any] = []
    try:
        for document in yaml.load_all(text, Loader=_StrictLoader):
            if document is None:
                continue
            documents.append(document)
            if len(documents) > MAX_DOCUMENTS:
                raise SnippetDefinitionError(f"{source} has more than {MAX_DOCUMENTS} documents.")
    except yaml.YAMLError as exc:
        raise SnippetDefinitionError(f"{source} is not valid YAML: {exc}") from exc
    except RecursionError as exc:
        raise SnippetDefinitionError(f"{source} nests too deeply.") from exc
    return documents


# ---------------------------------------------------------------------------
# Field validators
# ---------------------------------------------------------------------------


def _fail(where: str, problem: str) -> NoReturn:
    raise SnippetDefinitionError(f"{where} {problem}")


def _mapping(value: object, where: str, *, allowed: tuple[str, ...], required: tuple[str, ...]) -> dict:
    if not isinstance(value, dict):
        _fail(where, "must be a mapping.")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        _fail(where, f"has unknown key{'s' if len(unknown) > 1 else ''} {', '.join(map(repr, unknown))}.")
    missing = [key for key in required if key not in value]
    if missing:
        _fail(where, f"is missing {', '.join(missing)}.")
    return value


def _sequence(value: object, where: str, *, low: int, high: int) -> list:
    if not isinstance(value, list):
        _fail(where, "must be a list.")
    if not low <= len(value) <= high:
        _fail(where, f"must have between {low} and {high} entries.")
    return value


def _has_control(value: str) -> bool:
    """C0/C1 control characters other than tab — CR and LF included."""
    return any(unicodedata.category(char) == "Cc" and char != "\t" for char in value)


def _text(
    value: object, where: str, *, max_length: int, min_length: int = 1, allow_empty: bool = False
) -> str:
    if not isinstance(value, str):
        _fail(where, "must be text.")
    if _has_control(value):
        _fail(where, "must not contain control characters or line breaks.")
    if len(value) < min_length or len(value) > max_length:
        if allow_empty and value == "":
            return value
        _fail(where, f"must be {min_length} to {max_length} characters.")
    return value


def _command(value: object, where: str) -> str:
    if not isinstance(value, str):
        _fail(where, "must be text.")
    if not 1 <= len(value) <= COMMAND_MAX:
        _fail(where, f"must be 1 to {COMMAND_MAX} characters.")
    if any(not 0x20 <= ord(char) <= 0x7E for char in value):
        _fail(where, "must use printable ASCII without control characters, CR or LF.")
    return value


def _integer(value: object, where: str, *, low: int, high: int) -> int:
    if type(value) is not int:
        _fail(where, "must be an integer (true/false is not a number).")
    if not low <= value <= high:
        _fail(where, f"must be between {low} and {high}.")
    return value


def _number(value: object, where: str) -> int | float:
    if type(value) is int:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    _fail(where, "must be a finite number (true/false is not a number).")


def _choice(value: object, where: str, options: tuple[str, ...]) -> str:
    if not isinstance(value, str) or value not in options:
        _fail(where, f"must be one of {', '.join(options)}.")
    return value


def _is_variable(low: int, high: int | None) -> bool:
    """Whether a quantified atom can consume a varying number of items."""
    return high is None or high > low


def _repeat_count(tree: Any) -> tuple[int, int]:
    """Every repeat in a parsed pattern, and its star height.

    Star height counts only unbounded repeats (``*``, ``+``, ``{n,}``) nested
    inside each other — the shape that backtracks exponentially. A bounded
    ``{0,3}`` or ``?`` wrapped around a repeat stays linear.
    """
    import re._parser as sre_parser

    def unbounded(high: object) -> bool:
        # ``{n,}`` parses with the MAXREPEAT sentinel as its upper bound.
        return high is None or high is sre_parser.MAXREPEAT or high == sre_parser.MAXREPEAT

    repeats = 0
    height = 0
    for operator, argument in tree:
        inner: Any = None
        nests = False
        if operator in (sre_parser.MAX_REPEAT, sre_parser.MIN_REPEAT, sre_parser.POSSESSIVE_REPEAT):
            inner = argument[2]
            nests = unbounded(argument[1])
            repeats += 1
        elif operator is sre_parser.SUBPATTERN:
            inner = argument[-1]
        elif operator is sre_parser.BRANCH:
            for branch in argument[1]:
                branch_repeats, branch_height = _repeat_count(branch)
                repeats += branch_repeats
                height = max(height, branch_height)
        elif operator in (sre_parser.ASSERT, sre_parser.ASSERT_NOT):
            inner = argument[-1]
        elif operator is sre_parser.GROUPREF_EXISTS:
            for branch in argument[1:]:
                if branch is not None:
                    branch_repeats, branch_height = _repeat_count(branch)
                    repeats += branch_repeats
                    height = max(height, branch_height)
        elif operator is sre_parser.ATOMIC_GROUP:
            inner = argument
        if inner is not None:
            inner_repeats, inner_height = _repeat_count(inner)
            repeats += inner_repeats
            height = max(height, inner_height + (1 if nests else 0))
    return repeats, height


def _adjacent_identical_repeats(pattern: str) -> bool:
    """Two side-by-side unbounded repeats of the very same atom.

    ``a*a*``, ``\\d+\\d+`` or ``-*-*`` make a regular expression try every
    way of splitting the text between the repeats. Combined with a long line
    that is polynomial time on the event loop, so they are refused.
    """

    def atom_end(position: int) -> int:
        char = pattern[position]
        if char == "\\":
            return min(position + 2, len(pattern))
        if char == "[":
            position += 1
            if position < len(pattern) and pattern[position] in "!^":
                position += 1
            if position < len(pattern) and pattern[position] == "]":
                position += 1
            while position < len(pattern) and pattern[position] != "]":
                position += 2 if pattern[position] == "\\" else 1
            return min(position + 1, len(pattern))
        if char in "([":
            depth = 0
            while position < len(pattern):
                if pattern[position] == "\\":
                    position += 2
                    continue
                if pattern[position] == "(":
                    depth += 1
                elif pattern[position] == ")":
                    depth -= 1
                    if depth == 0:
                        return position + 1
                position += 1
            return position
        return position + 1

    def quantifier_end(position: int) -> tuple[int, bool]:
        if position >= len(pattern):
            return position, False
        char = pattern[position]
        if char == "{":
            close = pattern.find("}", position)
            if close == -1:
                return position, False
            bounds = pattern[position + 1 : close].split(",")
            high = None if len(bounds) == 2 and bounds[1] == "" else None
            try:
                low = int(bounds[0])
                high = low if len(bounds) == 1 else (int(bounds[1]) if bounds[1] else None)
            except ValueError:
                return position, False
            position = close + 1
            unbounded = _is_variable(low, high)
        elif char in "*+?":
            unbounded = char in "*+"
            position += 1
        else:
            return position, False
        if position < len(pattern) and pattern[position] in "?+":
            position += 1
        return position, unbounded

    position = 0
    previous: tuple[str, bool] | None = None
    while position < len(pattern):
        if pattern[position] == "|":
            previous = None
            position += 1
            continue
        if pattern.startswith("(?", position) and not pattern.startswith("(?:", position):
            # Flags and lookaround are not atoms that consume input.
            close = pattern.find(")", position)
            if close == -1:
                return False
            position = close + 1
            continue
        start = position
        end = atom_end(position)
        atom = pattern[start:end]
        position, unbounded = quantifier_end(end)
        if atom in ("^", "$") or atom.startswith("\\") and atom[-1] in "AbBZz":
            continue
        if previous is not None and previous[1] and unbounded and previous[0] == atom:
            return True
        previous = (atom, unbounded)
    return False


def _compile_pattern(value: object, where: str) -> re.Pattern[str]:
    pattern = _text(value, where, max_length=PATTERN_MAX)
    if _has_control(pattern):
        _fail(where, "must not contain control characters.")
    try:
        compiled = re.compile(pattern)
    except (re.error, OverflowError) as exc:
        _fail(where, f"is not a valid regular expression ({exc}).")
    import re._parser as sre_parser

    try:
        tree = sre_parser.parse(pattern)
    except re.error as exc:  # pragma: no cover — compile already validated it
        _fail(where, f"is not a valid regular expression ({exc}).")
    repeats, height = _repeat_count(tree)
    if height > 1:
        _fail(where, "must not nest one repetition inside another (for example (a+)+).")
    if repeats > MAX_REPEATS:
        _fail(where, f"must use at most {MAX_REPEATS} repetitions.")
    if _adjacent_identical_repeats(pattern):
        _fail(where, "must not repeat the same atom twice in a row (for example a*a*).")
    return compiled


def _matches_line(compiled: re.Pattern[str], line: str) -> bool:
    """Whole-line match; long lines are never handed to a definition pattern."""
    if len(line) > MAX_LINE_FOR_PATTERN:
        return False
    return compiled.fullmatch(line) is not None


def _validate_image_regex(pattern: str, where: str) -> None:
    """Bound the backtracking work when discovery matches many lab images."""
    import re._parser as parser

    _compile_pattern(pattern, where)
    single_char = (parser.LITERAL, parser.NOT_LITERAL, parser.ANY, parser.IN, parser.CATEGORY)
    repeat = (parser.MAX_REPEAT, parser.MIN_REPEAT, parser.POSSESSIVE_REPEAT)

    def complexity(tree: Any) -> tuple[int, int]:
        repeats, paths = 0, 1
        for operator, arg in tree:
            if operator in single_char or operator is parser.AT:
                continue
            if operator in repeat and len(arg[2]) == 1 and arg[2][0][0] in single_char:
                repeats += 1
            elif operator is parser.SUBPATTERN and not arg[2] & re.IGNORECASE:
                count, choices = complexity(arg[-1])
                repeats += count
                paths *= choices
            elif operator is parser.BRANCH:
                branches = [complexity(branch) for branch in arg[1]]
                repeats += max(count for count, _ in branches)
                paths *= sum(choices for _, choices in branches)
            else:
                _fail(where, "image regular expressions may only repeat single characters or character classes "
                      "and must not use lookarounds, backreferences or turn off case-insensitive matching.")
        return repeats, paths

    repeats, paths = complexity(parser.parse(pattern))
    if repeats > 2 or paths > 8:
        _fail(where, "image regular expressions may use at most two repetitions in each alternative "
              "and at most eight alternative paths.")


# ---------------------------------------------------------------------------
# Definition model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class VariableSpec:
    name: str
    type: str
    description: str | None
    default: int | float | str | None
    minimum: int | float | None = None
    maximum: int | float | None = None
    min_length: int | None = None
    max_length: int | None = None
    pattern: re.Pattern[str] | None = None
    pattern_text: str | None = None

    @property
    def required(self) -> bool:
        return self.default is None

    def schema(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "type": self.type,
            "description": self.description,
            "default": self.default,
            "required": self.required,
            "min": self.minimum,
            "max": self.maximum,
            "min_length": self.min_length,
            "max_length": self.max_length,
            "pattern": self.pattern_text,
        }


@dataclass(frozen=True)
class Step:
    index: int
    kind: str
    command: str | None
    seconds: int | None
    capture: str | None
    ends_with: str | None
    when_mode: str | None

    def as_json(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "kind": self.kind,
            "command": self.command,
            "seconds": self.seconds,
            "capture": self.capture,
            "when_mode": self.when_mode,
        }


@dataclass(frozen=True)
class RestoreStep:
    index: int
    command: str
    label: str | None


@dataclass(frozen=True)
class SnippetLimits:
    step_timeout: int = DEFAULT_STEP_TIMEOUT
    run_timeout: int = DEFAULT_RUN_TIMEOUT
    max_output_bytes: int = DEFAULT_MAX_OUTPUT_BYTES
    settle_seconds: float = DEFAULT_SETTLE_SECONDS

    def as_json(self) -> dict[str, Any]:
        return {
            "step_timeout": self.step_timeout,
            "run_timeout": self.run_timeout,
            "max_output_bytes": self.max_output_bytes,
            "settle_seconds": self.settle_seconds,
        }


@dataclass(frozen=True)
class SnippetDefinition:
    version: int
    id: str
    name: str
    description: str | None
    console: str
    images: tuple[str, ...] | None
    variables: tuple[VariableSpec, ...]
    prompt: str
    modes: Mapping[str, str]
    errors: tuple[str, ...]
    pager: str | None
    limits: SnippetLimits
    steps: tuple[Step, ...]
    restore: tuple[RestoreStep, ...]
    require_echo: bool = False

    @property
    def revision(self) -> str:
        """Content revision: identical definitions always share it."""
        canonical = json.dumps(self.canonical(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    @property
    def captures(self) -> tuple[str, ...]:
        return tuple(step.capture for step in self.steps if step.capture)

    def matches_image(self, image: object) -> bool:
        """Match the whole image name, case-insensitively."""
        if self.images is None:
            return True
        name = str(image or "").strip()
        if not name:
            return False
        lowered_name = name.lower()
        for pattern in self.images:
            if pattern.startswith(IMAGE_REGEX_PREFIX):
                compiled = re.compile(pattern[len(IMAGE_REGEX_PREFIX):-1], re.IGNORECASE)
                if _matches_line(compiled, name):
                    return True
            elif fnmatch.fnmatchcase(lowered_name, pattern):
                return True
        return False

    def canonical(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "console": self.console,
            "images": list(self.images) if self.images is not None else None,
            "variables": [variable.schema() for variable in self.variables],
            "prompt": self.prompt,
            "modes": dict(self.modes),
            "errors": list(self.errors),
            "pager": self.pager,
            **({"require_echo": True} if self.require_echo else {}),
            "limits": self.limits.as_json(),
            "steps": [
                {
                    **step.as_json(),
                    "ends_with": step.ends_with,
                }
                for step in self.steps
            ],
            "restore": [
                {"index": step.index, "command": step.command, "label": step.label}
                for step in self.restore
            ],
        }

    def summary(self) -> dict[str, Any]:
        """What the eligible-snippets API returns for one definition."""
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "revision": self.revision,
            "console": self.console,
            "images": list(self.images) if self.images is not None else None,
            "captures": list(self.captures),
            "variables": [variable.schema() for variable in self.variables],
            "limits": self.limits.as_json(),
        }


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_VARIABLE_KEYS = ("type", "description", "default", "min", "max", "min_length", "max_length", "pattern")
_STEP_KEYS = ("command", "wait", "capture", "ends_with", "when_mode")
_RESTORE_KEYS = ("command", "label")


def _parse_variable(name: object, body: object) -> VariableSpec:
    where = f"variables.{name}"
    if not isinstance(name, str) or not VARIABLE_NAME_RE.fullmatch(name):
        _fail("variables", f"has an invalid name {name!r}.")
    _mapping(body, where, allowed=_VARIABLE_KEYS, required=("type",))
    variable_type = _choice(body["type"], f"{where}.type", VARIABLE_TYPES)
    description = body.get("description")
    if description is not None:
        description = _text(description, f"{where}.description", max_length=200)
    minimum = maximum = min_length = max_length = None
    pattern = pattern_text = None
    if variable_type == "string":
        for key in ("min", "max"):
            if key in body:
                _fail(f"{where}.{key}", "is not valid for a string; use min_length and max_length.")
        if "min_length" in body:
            min_length = _integer(body["min_length"], f"{where}.min_length", low=0, high=STRING_VALUE_MAX)
        if "max_length" in body:
            max_length = _integer(body["max_length"], f"{where}.max_length", low=1, high=STRING_VALUE_MAX)
        if (min_length or 0) > (max_length if max_length is not None else STRING_VALUE_MAX):
            _fail(where, "has min_length greater than max_length.")
        if "pattern" in body:
            pattern_text = _text(body["pattern"], f"{where}.pattern", max_length=PATTERN_MAX)
            pattern = _compile_pattern(body["pattern"], f"{where}.pattern")
    else:
        for key in ("min_length", "max_length", "pattern"):
            if key in body:
                _fail(f"{where}.{key}", f"is not valid for {variable_type}; use min and max.")
        if "min" in body:
            minimum = _number(body["min"], f"{where}.min")
        if "max" in body:
            maximum = _number(body["max"], f"{where}.max")
        if minimum is not None and maximum is not None and minimum > maximum:
            _fail(where, "has min greater than max.")

    default = body.get("default")
    if default is not None:
        problem = _value_problem(
            variable_type, default, minimum=minimum, maximum=maximum,
            min_length=min_length, max_length=max_length, pattern=pattern,
        )
        if problem:
            _fail(f"{where}.default", problem[0].lower() + problem[1:] if problem[0].isupper() else problem)
    return VariableSpec(
        name=name,
        type=variable_type,
        description=description,
        default=default,
        minimum=minimum,
        maximum=maximum,
        min_length=min_length,
        max_length=max_length,
        pattern=pattern,
        pattern_text=pattern_text,
    )


def _parse_step(index: int, body: object, mode_names: tuple[str, ...], captures: set[str]) -> Step:
    where = f"steps[{index}]"
    _mapping(body, where, allowed=_STEP_KEYS, required=())
    if ("command" in body) == ("wait" in body):
        _fail(where, "must have exactly one of command or wait.")
    capture = ends_with = when_mode = command = None
    seconds = None
    if "command" in body:
        command = _command(body["command"], f"{where}.command")
        kind = "command"
    else:
        seconds = _integer(body["wait"], f"{where}.wait", low=1, high=60)
        kind = "wait"
    if "capture" in body:
        if kind != "command":
            _fail(f"{where}.capture", "belongs on a command step.")
        capture = body["capture"]
        if not isinstance(capture, str) or not CAPTURE_NAME_RE.fullmatch(capture):
            _fail(f"{where}.capture", "must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$.")
        if capture in captures:
            _fail(f"{where}.capture", f"reuses the name {capture!r}.")
        captures.add(capture)
    if "ends_with" in body:
        if capture is None:
            _fail(f"{where}.ends_with", "needs a capture step.")
        _compile_pattern(body["ends_with"], f"{where}.ends_with")
        ends_with = body["ends_with"]
    if "when_mode" in body:
        when_mode = body["when_mode"]
        if not isinstance(when_mode, str) or when_mode not in mode_names:
            _fail(f"{where}.when_mode", "must name a mode declared under modes.")
    return Step(
        index=index, kind=kind, command=command, seconds=seconds,
        capture=capture, ends_with=ends_with, when_mode=when_mode,
    )


def _parse_limits(body: object) -> SnippetLimits:
    where = "limits"
    _mapping(body, where, allowed=("step_timeout", "run_timeout", "max_output_bytes", "settle_seconds"), required=())
    step_timeout = _integer(body.get("step_timeout", DEFAULT_STEP_TIMEOUT), f"{where}.step_timeout", low=1, high=300)
    run_timeout = _integer(body.get("run_timeout", DEFAULT_RUN_TIMEOUT), f"{where}.run_timeout", low=1, high=900)
    if run_timeout < step_timeout:
        _fail(f"{where}.run_timeout", "must be at least step_timeout.")
    max_output = _integer(
        body.get("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES), f"{where}.max_output_bytes", low=4096, high=4_194_304
    )
    settle = body.get("settle_seconds", DEFAULT_SETTLE_SECONDS)
    if isinstance(settle, bool) or not isinstance(settle, (int, float)) or not math.isfinite(settle):
        _fail(f"{where}.settle_seconds", "must be a number.")
    settle = float(settle)
    if not 0.1 <= settle <= 5.0:
        _fail(f"{where}.settle_seconds", "must be between 0.1 and 5.0.")
    return SnippetLimits(
        step_timeout=step_timeout, run_timeout=run_timeout, max_output_bytes=max_output, settle_seconds=settle
    )


def _definition_from_mapping(document: object, source: str) -> SnippetDefinition:
    if not isinstance(document, dict):
        _fail(source, "must be a mapping at the document root.")
    _mapping(
        document, source,
        allowed=(
            "version", "id", "name", "description", "console", "images", "variables",
            "prompt", "modes", "errors", "pager", "require_echo", "limits", "steps", "restore",
        ),
        required=("version", "id", "name", "console", "prompt", "errors", "steps"),
    )
    if document["version"] is not True and document["version"] == SCHEMA_VERSION and type(document["version"]) is int:
        version = SCHEMA_VERSION
    else:
        _fail("version", f"must be {SCHEMA_VERSION}.")

    problem = snippet_id_problem(document["id"])
    if problem:
        _fail("id", problem)
    name = _text(document["name"], "name", max_length=80)
    description = document.get("description")
    if description is not None:
        description = _text(description, "description", max_length=500)
        if not description.strip():
            description = None
    console = _choice(document["console"], "console", CONSOLE_ROLES)

    images: tuple[str, ...] | None = None
    if document.get("images") is not None:
        entries = _sequence(document["images"], "images", low=1, high=64)
        patterns: list[str] = []
        for index, entry in enumerate(entries):
            where = f"images[{index}]"
            if not isinstance(entry, str):
                _fail(where, "must be an image filter such as iosv* or 'regex:/iosv-[0-9]+/'.")
            if entry.startswith(IMAGE_REGEX_PREFIX) and entry.endswith("/"):
                _validate_image_regex(entry[len(IMAGE_REGEX_PREFIX):-1], where)
            elif IMAGE_PATTERN_RE.fullmatch(entry):
                entry = entry.lower()
            else:
                _fail(where, "must be an image filter such as iosv* or 'regex:/iosv-[0-9]+/'.")
            if entry in patterns:
                _fail(where, f"repeats {entry!r}.")
            patterns.append(entry)
        images = tuple(patterns)

    variables: tuple[VariableSpec, ...] = ()
    if document.get("variables") is not None:
        declared = document["variables"]
        if not isinstance(declared, dict):
            _fail("variables", "must be a mapping of names to declarations.")
        if len(declared) > 32:
            _fail("variables", "must declare at most 32 variables.")
        variables = tuple(_parse_variable(key, body) for key, body in declared.items())
    known_names = frozenset(variable.name for variable in variables)

    prompt = _text(_compile_pattern(document["prompt"], "prompt").pattern, "prompt", max_length=PATTERN_MAX)

    modes: dict[str, str] = {}
    if document.get("modes") is not None:
        declared_modes = document["modes"]
        if not isinstance(declared_modes, dict):
            _fail("modes", "must be a mapping of mode names to patterns.")
        if len(declared_modes) > 16:
            _fail("modes", "must declare at most 16 modes.")
        for key, body in declared_modes.items():
            if not isinstance(key, str) or not MODE_NAME_RE.fullmatch(key):
                _fail("modes", f"has an invalid mode name {key!r}.")
            if key == PROMPT_MODE:
                _fail("modes", "must not declare 'prompt'; it already names the expected prompt.")
            modes[key] = _compile_pattern(body, f"modes.{key}").pattern

    error_entries = _sequence(document["errors"], "errors", low=1, high=32)
    errors = tuple(_compile_pattern(entry, f"errors[{index}]").pattern for index, entry in enumerate(error_entries))

    pager = None
    if document.get("pager") is not None:
        pager = _compile_pattern(document["pager"], "pager").pattern

    require_echo = document.get("require_echo", False)
    if not isinstance(require_echo, bool):
        _fail("require_echo", "must be a boolean (true or false).")

    limits = _parse_limits(document.get("limits", {}))

    step_bodies = _sequence(document["steps"], "steps", low=1, high=64)
    captures: set[str] = set()
    steps = tuple(
        _parse_step(index, body, tuple(modes), captures) for index, body in enumerate(step_bodies)
    )
    for step in steps:
        if step.command is not None:
            _check_command_template(step.command, f"steps[{step.index}].command", known_names)

    restore: tuple[RestoreStep, ...] = ()
    if document.get("restore") is not None:
        restore_bodies = _sequence(document["restore"], "restore", low=0, high=16)
        parsed: list[RestoreStep] = []
        for index, body in enumerate(restore_bodies):
            where = f"restore[{index}]"
            _mapping(body, where, allowed=_RESTORE_KEYS, required=("command",))
            command = _command(body["command"], f"{where}.command")
            _check_command_template(command, f"{where}.command", known_names)
            label = body.get("label")
            if label is not None:
                label = _text(label, f"{where}.label", max_length=80)
            parsed.append(RestoreStep(index=index, command=command, label=label))
        restore = tuple(parsed)

    return SnippetDefinition(
        version=version,
        id=document["id"],
        name=name,
        description=description,
        console=console,
        images=images,
        variables=variables,
        prompt=prompt,
        modes=MappingProxyType(modes),
        errors=errors,
        pager=pager,
        limits=limits,
        steps=steps,
        restore=restore,
        require_echo=require_echo,
    )


def parse_snippet_definition(text: str, *, source: str = "snippet") -> SnippetDefinition:
    """Parse exactly one definition from YAML ``text``."""
    documents = _load_documents(text, source)
    if not documents:
        raise SnippetDefinitionError(f"{source} is empty.")
    if len(documents) > 1:
        raise SnippetDefinitionError(f"{source} contains {len(documents)} documents; expected one.")
    return _definition_from_mapping(documents[0], source)


def parse_snippet_stream(text: str, *, source: str = "snippets") -> list[SnippetDefinition]:
    """Parse every definition in a YAML stream (one to :data:`MAX_DOCUMENTS`)."""
    documents = _load_documents(text, source)
    if not documents:
        raise SnippetDefinitionError(f"{source} contains no definitions.")
    definitions = [_definition_from_mapping(document, f"{source}[{index}]") for index, document in enumerate(documents)]
    seen: set[str] = set()
    for definition in definitions:
        if definition.id in seen:
            raise SnippetDefinitionError(f"{source} declares {definition.id!r} twice.")
        seen.add(definition.id)
    return definitions


# ---------------------------------------------------------------------------
# Values and rendering
# ---------------------------------------------------------------------------


class SnippetRenderError(ValueError):
    """A value does not satisfy the typed schema; nothing has been sent."""

    def __init__(self, field: str, problem: str) -> None:
        super().__init__(problem)
        self.field = field
        self.problem = problem


def _value_problem(
    variable_type: str,
    value: object,
    *,
    minimum: int | float | None,
    maximum: int | float | None,
    min_length: int | None,
    max_length: int | None,
    pattern: re.Pattern[str] | None,
) -> str | None:
    if variable_type == "string":
        if not isinstance(value, str):
            return "Must be text."
        if _has_control(value) or any(not 0x20 <= ord(char) <= 0x7E for char in value):
            return "Must be a single word of printable ASCII without line breaks."
        if not 1 <= len(value) <= STRING_VALUE_MAX:
            return f"Must be 1 to {STRING_VALUE_MAX} characters."
        if not STRING_VALUE_RE.fullmatch(value):
            return "May use only letters, digits and . _ : / -"
        if min_length is not None and len(value) < min_length:
            return f"Must be at least {min_length} characters."
        if max_length is not None and len(value) > max_length:
            return f"Must be at most {max_length} characters."
        if pattern is not None and not _matches_line(pattern, value):
            return "Does not match the required format."
        return None
    if type(value) is bool or not isinstance(value, (int, float)):
        return "Must be a whole number." if variable_type == "integer" else "Must be a number."
    if variable_type == "integer" and type(value) is not int:
        return "Must be a whole number."
    if isinstance(value, float) and not math.isfinite(value):
        return "Must be a finite number."
    if abs(value) > 2 ** 53:
        return "Is too large."
    if minimum is not None and value < minimum:
        return f"Must be at least {minimum}."
    if maximum is not None and value > maximum:
        return f"Must be at most {maximum}."
    return None


@dataclass(frozen=True)
class RenderedStep(Step):
    """A step with its variables substituted."""


def variable_problems(definition: SnippetDefinition, values: object) -> dict[str, str]:
    """Every problem with ``values`` at once: variable name and why it is refused.

    Used to point a form at each offending field. Empty when the values are
    acceptable; a value that is not an object at all is reported under
    ``""``. Performs no I/O.
    """
    if values is None:
        values = {}
    if not isinstance(values, Mapping):
        return {"": "Must be an object of variable names to values."}
    declared = {variable.name for variable in definition.variables}
    problems = {
        name: "This variable is not declared by the snippet."
        for name in values
        if name not in declared
    }
    for variable in definition.variables:
        supplied = values.get(variable.name)
        if supplied is None:
            supplied = variable.default
        if supplied is None:
            if variable.required:
                problems[variable.name] = f"Enter a value for {variable.name}."
            continue
        problem = _value_problem(
            variable.type, supplied, minimum=variable.minimum, maximum=variable.maximum,
            min_length=variable.min_length, max_length=variable.max_length, pattern=variable.pattern,
        )
        if problem:
            problems[variable.name] = problem
    return problems


@dataclass(frozen=True)
class RenderedPlan:
    steps: tuple[RenderedStep, ...]
    restore: tuple[str, ...]
    values: Mapping[str, int | float | str]


def _substitute(command: str, values: Mapping[str, int | float | str], where: str) -> str:
    pieces: list[str] = []
    position = 0
    for match in PLACEHOLDER_RE.finditer(command):
        pieces.append(command[position : match.start()])
        pieces.append(str(values[match.group(1)]))
        position = match.end()
    pieces.append(command[position:])
    rendered = "".join(pieces)
    # One literal pass: a value that itself looks like a placeholder is text.
    if "{{" in rendered or "}}" in rendered:
        raise SnippetRenderError(where, "The command leaves an unresolved {{placeholder}}.")
    if any(not 0x20 <= ord(char) <= 0x7E for char in rendered):
        raise SnippetRenderError(where, "The command must stay printable ASCII without line breaks.")
    if not 1 <= len(rendered) <= COMMAND_MAX:
        raise SnippetRenderError(where, f"The command must be 1 to {COMMAND_MAX} characters.")
    return rendered


def _check_command_template(command: str, where: str, known_names: frozenset[str]) -> None:
    for match in PLACEHOLDER_RE.finditer(command):
        if match.group(1) not in known_names:
            _fail(where, f"uses undeclared variable {match.group(1)!r}.")
    remainder = PLACEHOLDER_RE.sub("", command)
    if "{{" in remainder or "}}" in remainder:
        _fail(where, "has a malformed {{placeholder}}.")


def render_plan(definition: SnippetDefinition, values: object) -> RenderedPlan:
    """Resolve typed ``values`` into the definition's commands.

    Raises :class:`SnippetRenderError` for an unknown or missing variable, a
    value of the wrong type or outside its limits, or a command that stops
    being a single printable line. Rendering performs no I/O.
    """
    if values is None:
        values = {}
    if not isinstance(values, Mapping):
        raise SnippetRenderError("variables", "Must be an object of variable names to values.")
    known = {variable.name: variable for variable in definition.variables}
    for name in values:
        if name not in known:
            raise SnippetRenderError(f"variables.{name}", "This variable is not declared by the snippet.")
    resolved: dict[str, int | float | str] = {}
    for variable in definition.variables:
        field = f"variables.{variable.name}"
        supplied = values.get(variable.name)
        if supplied is None:
            supplied = variable.default
        if supplied is None:
            if variable.required:
                raise SnippetRenderError(field, f"Enter a value for {variable.name}.")
            continue
        problem = _value_problem(
            variable.type, supplied, minimum=variable.minimum, maximum=variable.maximum,
            min_length=variable.min_length, max_length=variable.max_length, pattern=variable.pattern,
        )
        if problem:
            raise SnippetRenderError(field, problem)
        resolved[variable.name] = supplied

    steps = tuple(
        RenderedStep(
            index=step.index, kind=step.kind,
            command=_substitute(step.command, resolved, f"steps[{step.index}].command") if step.command is not None else None,
            seconds=step.seconds, capture=step.capture, ends_with=step.ends_with, when_mode=step.when_mode,
        )
        for step in definition.steps
    )
    restore = tuple(_substitute(step.command, resolved, f"restore[{step.index}].command") for step in definition.restore)
    return RenderedPlan(steps=steps, restore=restore, values=MappingProxyType(resolved))


def capture_filename(capture: str) -> str:
    """Server-selected file name of one published capture."""
    if not CAPTURE_NAME_RE.fullmatch(capture):
        raise ValueError("Invalid capture name.")
    return f"{capture}.txt"
