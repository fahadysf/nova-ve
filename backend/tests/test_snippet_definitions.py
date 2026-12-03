# Copyright (c) 2026 Fahad Yousuf <fahadysf@gmail.com>
# SPDX-License-Identifier: Apache-2.0

"""Console snippet definitions (#429): strict YAML, typed variables, rendering."""

import json
import math
import re

import pytest

from app.services import snippet_definitions as sd

PROMPT = r"(?m)^[A-Za-z0-9_.-]+#[ \t]*$"
ERROR = r"(?m)^[ \t]*% .*$"


def definition(**overrides) -> str:
    """A minimal valid definition as a YAML mapping rendered to text."""
    fields = {
        "version": 1,
        "id": "ios-running-config",
        "name": "Capture running configuration",
        "console": "primary",
        "prompt": PROMPT,
        "errors": [ERROR],
        "steps": [{"command": "terminal length 0"}, {"command": "show running-config", "capture": "running-config"}],
    }
    fields.update(overrides)

    def scalar(value) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if value is None:
            return "null"
        if isinstance(value, (int, float)):
            return repr(value)
        # A JSON string is a valid YAML double-quoted scalar, so backslashes
        # and control characters survive exactly as written.
        return json.dumps(value)

    def emit(value, indent=0) -> str:
        pad = " " * indent
        if isinstance(value, (dict, list)) and not value:
            return f"{pad}{'{}' if isinstance(value, dict) else '[]'}\n"
        if isinstance(value, dict):
            return "".join(
                f"{pad}{key}:\n{emit(item, indent + 2)}" if isinstance(item, (dict, list))
                else f"{pad}{key}: {scalar(item)}\n"
                for key, item in value.items()
            )
        if isinstance(value, list):
            return "".join(emit_item(item, indent) for item in value)
        return f"{pad}{scalar(value)}\n"

    def emit_item(item, indent) -> str:
        pad = " " * indent
        if isinstance(item, dict):
            if not item:
                return f"{pad}- {{}}\n"
            return "".join(
                f"{pad}{'' if index == 0 else '  '}{'' if index == 0 else ''}{prefix}{key}: {scalar(value)}\n"
                for index, (key, value) in enumerate(item.items())
                for prefix in (["- "] if index == 0 else [""])
            )
        return f"{pad}- {scalar(item)}\n"

    return emit(fields)


def parse(**overrides) -> sd.SnippetDefinition:
    return sd.parse_snippet_definition(definition(**overrides))


# ---------------------------------------------------------------------------
# Happy path and revision
# ---------------------------------------------------------------------------


def test_minimal_definition_parses_with_defaults():
    snippet = parse()
    assert snippet.id == "ios-running-config"
    assert snippet.console == "primary"
    assert snippet.images is None
    assert snippet.variables == ()
    assert dict(snippet.modes) == {}
    assert snippet.errors == (ERROR,)
    assert snippet.pager is None
    assert [step.kind for step in snippet.steps] == ["command", "command"]
    assert snippet.captures == ("running-config",)
    assert snippet.restore == ()
    assert snippet.limits == sd.SnippetLimits()
    assert re.fullmatch(r"[0-9a-f]{16}", snippet.revision)


def test_full_definition_parses_every_field():
    snippet = sd.parse_snippet_definition(
        """
version: 1
id: ios-interface-config
name: Capture interface configuration
description: Saves one interface's running configuration.
console: second
images: [iosv*, CSR1000V*]
variables:
  interface:
    type: string
    description: Interface name as entered on the device
    default: GigabitEthernet0/0
    pattern: '[A-Za-z]+[0-9/:.]+'
  unit:
    type: integer
    min: 1
    max: 4095
    default: 10
  threshold:
    type: float
    min: 0
    max: 1
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \\t]*$'
modes:
  exec: '(?m)^[A-Za-z0-9_.-]+>[ \\t]*$'
  config: '(?m)^[A-Za-z0-9_.-]+\\(config(-[^)]*)?\\)?#?[ \\t]*$'
  login: '(?im)^[ \\t]*(username|password)[^\\n]*:[ \\t]*$'
errors:
  - '(?m)^[ \\t]*% .*$'
pager: '(?im)^[ \\t]*--more.*$'
limits:
  step_timeout: 20
  run_timeout: 90
  max_output_bytes: 65536
  settle_seconds: 1.25
steps:
  - command: end
    when_mode: config
  - command: terminal length 0
  - wait: 2
  - command: show running-config interface {{interface}}.{{unit}}
    capture: interface-config
    ends_with: '^end$'
restore:
  - command: terminal length 24
    label: terminal length
"""
    )
    assert snippet.description == "Saves one interface's running configuration."
    assert snippet.console == "second"
    assert snippet.images == ("iosv*", "csr1000v*")
    assert [variable.name for variable in snippet.variables] == ["interface", "unit", "threshold"]
    assert snippet.variables[0].required is False and snippet.variables[2].required is True
    assert snippet.variables[1].minimum == 1 and snippet.variables[1].maximum == 4095
    assert set(snippet.modes) == {"exec", "config", "login"}
    assert snippet.pager is not None
    assert snippet.limits == sd.SnippetLimits(20, 90, 65536, 1.25)
    assert [(step.kind, step.command, step.seconds, step.capture, step.when_mode) for step in snippet.steps] == [
        ("command", "end", None, None, "config"),
        ("command", "terminal length 0", None, None, None),
        ("wait", None, 2, None, None),
        ("command", "show running-config interface {{interface}}.{{unit}}", None, "interface-config", None),
    ]
    assert snippet.steps[3].ends_with == "^end$"
    assert snippet.restore[0].label == "terminal length"


def test_revision_depends_on_content_not_formatting_or_key_order():
    first = parse()
    reordered = sd.parse_snippet_definition(
        """
steps:
  - command: terminal length 0
  - command: show running-config
    capture: running-config
errors:
  - '(?m)^[ \\t]*% .*$'
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \\t]*$'
console: primary
name: Capture running configuration
id: ios-running-config
version: 1
"""
    )
    assert reordered.revision == first.revision
    assert reordered.canonical() == first.canonical()
    renamed = parse(name="Capture running config")
    assert renamed.revision != first.revision
    assert parse(steps=[{"command": "terminal length 0"}]).revision != first.revision


def test_echo_requirement_defaults_off_and_strict_changes_revision():
    default = parse()
    explicit_optional = parse(require_echo=False)
    strict = parse(require_echo=True)

    assert not default.require_echo
    assert not explicit_optional.require_echo
    assert "require_echo" not in default.canonical()
    assert explicit_optional.revision == default.revision
    assert strict.require_echo
    assert strict.canonical()["require_echo"] is True
    assert strict.revision != default.revision


@pytest.mark.parametrize("value", [None, 0, 1, "false", "true", [], {}])
def test_require_echo_rejects_non_boolean_values(value):
    with pytest.raises(sd.SnippetDefinitionError, match="require_echo must be a boolean"):
        parse(require_echo=value)


def test_summary_and_capture_file_name():
    summary = parse().summary()
    assert summary == {
        "id": "ios-running-config",
        "name": "Capture running configuration",
        "description": None,
        "revision": parse().revision,
        "console": "primary",
        "images": None,
        "captures": ["running-config"],
        "variables": [],
        "limits": {
            "step_timeout": 30,
            "run_timeout": 120,
            "max_output_bytes": 1_048_576,
            "settle_seconds": 0.5,
        },
    }
    assert sd.capture_filename("running-config") == "running-config.txt"
    with pytest.raises(ValueError):
        sd.capture_filename("../escape")


@pytest.mark.parametrize(
    ("images", "image", "applies"),
    [
        (None, "anything", True),
        (["iosv*"], "iosv-15.6", True),
        (["csr1000v*"], "CSR1000V-17.03", True),
        (["iosv*"], "csr1000v", False),
        (["regex:/iosv-[0-9]+/"], " IOSv-17 ", True),
        (["regex:/iosv-[0-9]+/"], "vios-iosv-17", False),
        (["regex:/iosv-[0-9]+/", "csr1000v*"], "csr1000v-16", True),
        (["regex:/csr[0-9]+.*/"], "CSR1000vng", True),
        (["regex:legacy*"], "regex:legacy-image", True),
        (["iosv"], "iosv-extra", False),
    ],
)
def test_image_narrowing_is_case_insensitive_and_whole_name(images, image, applies):
    snippet = parse(images=images)
    assert snippet.matches_image(image) is applies
    assert snippet.matches_image("") is (images is None)


def test_image_regular_expressions_bound_candidate_length_without_changing_globs():
    name = "iosv-" + "x" * sd.MAX_LINE_FOR_PATTERN
    assert not parse(images=["regex:/iosv-.*/"]).matches_image(name)
    assert parse(images=["iosv-*"]).matches_image(name)


@pytest.mark.parametrize(
    "pattern",
    [
        "regex:/iosv-([0-9]+)+/",
        "regex:/([ab]|abc)+/",
        "regex:/.*[0-9]+[a-z]+/",
        "regex:/foo(?=bar)/",
        "regex:/[invalid/",
        "regex:/x{4294967295}/",
    ],
)
def test_image_regular_expressions_refuse_invalid_or_costly_patterns(pattern):
    with pytest.raises(sd.SnippetDefinitionError, match=r"images\[0\]"):
        parse(images=[pattern])


# ---------------------------------------------------------------------------
# Strict YAML
# ---------------------------------------------------------------------------


def test_duplicate_keys_are_rejected():
    with pytest.raises(sd.SnippetDefinitionError, match="Duplicate key 'name'"):
        sd.parse_snippet_definition(definition().replace("name:", "name: 'a'\nname:", 1))


@pytest.mark.parametrize(
    ("text", "reason"),
    [
        ("version: 1\nid: x\n", "is missing"),
        ("version: 2\nid: ios-running-config\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps: [{command: a}]\n", "must be 1"),
        ("version: true\nid: ios-running-config\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps: [{command: a}]\n", "must be 1"),
        ("- a\n- b\n", "mapping"),
        ("just text\n", "mapping"),
        ("", "empty"),
        ("---\n---\n", "empty"),
        ("version: 1\nid: ios-running-config\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps: [{command: a}]\nextra: 1\n", "unknown key 'extra'"),
        ("version: 1\nid: ios-running-config\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps: [{command: a, shell: rm}]\n", "unknown key 'shell'"),
        ("version: 1\nid: &anchor ios-running-config\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps: [{command: a}]\n", "anchors, aliases or tags"),
        ("version: !!int 1\nid: ios-running-config\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps: [{command: a}]\n", "anchors, aliases or tags"),
        ("1: one\n", "names, not numbers"),
        ("version: 1\nid: ios-running-config\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps: [{command: a}]\n" + "x" * (sd.MAX_SNIPPET_BYTES), "larger than"),
        ("version: 1\nid: ios-running-config\x00\n", "NUL"),
        ("[unterminated\n", "not valid YAML"),
    ],
)
def test_invalid_documents_are_rejected_with_a_reason(text, reason):
    with pytest.raises(sd.SnippetDefinitionError, match=reason):
        sd.parse_snippet_definition(text)


def test_core_schema_only_no_yaml11_coercion_or_timestamps():
    snippet = sd.parse_snippet_definition(
        """
version: 1
id: dated
name: 2001-12-14
console: primary
prompt: '(?m)^on$'
errors: ['a']
steps: [{command: show clock}]
variables:
  flag:
    type: string
    default: yes
  count:
    type: integer
    default: 012
"""
    )
    assert snippet.name == "2001-12-14"
    assert snippet.variables[0].default == "yes"
    assert snippet.variables[1].default == 12


def test_nested_documents_are_bounded():
    nested = "version: 1\nid: deep\nname: n\nconsole: primary\nprompt: 'a'\nerrors: ['a']\nsteps:\n"
    value = "x"
    for _ in range(12):
        value = f"{{{value}}}"
    with pytest.raises(sd.SnippetDefinitionError, match="valid regular expression|deeper|more than|names, not numbers"):
        sd.parse_snippet_definition(nested + f"  - {{command: {value}}}\n")


def test_single_parse_rejects_a_stream_and_stream_parse_rejects_duplicates():
    text = definition() + "---\n" + definition(id="second-one")
    with pytest.raises(sd.SnippetDefinitionError, match="2 documents"):
        sd.parse_snippet_definition(text)
    assert [item.id for item in sd.parse_snippet_stream(text)] == ["ios-running-config", "second-one"]
    with pytest.raises(sd.SnippetDefinitionError, match="twice"):
        sd.parse_snippet_stream(definition() + "---\n" + definition())
    with pytest.raises(sd.SnippetDefinitionError, match="no definitions"):
        sd.parse_snippet_stream("# only a comment\n")
    with pytest.raises(sd.SnippetDefinitionError, match=r"snippets\[1\]"):
        sd.parse_snippet_stream(definition() + "---\nversion: 1\n")


# ---------------------------------------------------------------------------
# Fields
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"id": "Bad_Id"}, "id must match"),
        ({"id": "export"}, "reserved"),
        ({"id": "import"}, "reserved"),
        ({"id": "-leading"}, "id must match"),
        ({"name": ""}, "name must be 1 to 80"),
        ({"name": "a\nb"}, "control characters"),
        ({"name": 5}, "name must be text"),
        ({"console": "third"}, "console must be one of"),
        ({"images": "iosv"}, "images must be a list"),
        ({"images": []}, "images must have between"),
        ({"images": ["iosv", "IOSV"]}, "repeats"),
        ({"images": ["ios v"]}, "images\\[0\\] must be an image filter"),
        ({"errors": []}, "errors must have between"),
        ({"errors": "x"}, "errors must be a list"),
        ({"prompt": "([a-z]"}, "not a valid regular expression"),
        ({"prompt": "(a+)+$"}, "nest one repetition"),
        ({"prompt": "a*a*$"}, "same atom twice in a row"),
        ({"prompt": "\\d+\\d+$"}, "same atom twice in a row"),
        ({"prompt": "(a|b|c)+"}, None),
        ({"prompt": "(?i)^[a-z]+#$"}, None),
        ({"prompt": "x" * 600}, "prompt must be 1 to 512"),
        ({"steps": []}, "steps must have between"),
        ({"steps": {"command": "x"}}, "steps must be a list"),
        ({"steps": [{"command": "a", "wait": 1}]}, "exactly one of command or wait"),
        ({"steps": [{}]}, "exactly one of command or wait"),
        ({"steps": [{"command": "show\r\nversion"}]}, "printable ASCII"),
        ({"steps": [{"command": "show\x1b[2J"}]}, "printable ASCII"),
        ({"steps": [{"command": ""}]}, "1 to 256"),
        ({"steps": [{"command": "show {{node}}"}]}, "undeclared variable 'node'"),
        ({"steps": [{"command": "show {{1}}"}]}, "malformed"),
        ({"steps": [{"command": "show {{ }}"}]}, "malformed"),
        ({"steps": [{"command": "show version }}"}]}, "malformed"),
        ({"steps": [{"wait": 0}]}, "between 1 and 60"),
        ({"steps": [{"wait": True}]}, "integer"),
        ({"steps": [{"wait": "5"}]}, "integer"),
        ({"steps": [{"wait": 2, "capture": "x"}]}, "belongs on a command step"),
        ({"steps": [{"command": "a", "capture": "../x"}]}, "capture must match"),
        ({"steps": [{"command": "a", "capture": ".hidden"}]}, "capture must match"),
        ({"steps": [{"command": "a", "capture": "same"}, {"command": "b", "capture": "same"}]}, "reuses the name"),
        ({"steps": [{"command": "a", "ends_with": "x"}]}, "needs a capture step"),
        ({"steps": [{"command": "a", "capture": "c", "ends_with": "("}]}, "not a valid regular expression"),
        ({"steps": [{"command": "end", "when_mode": "config"}]}, "must name a mode declared"),
        ({"modes": {"Bad": "x"}}, "invalid mode name"),
        ({"modes": {"exec": "("}}, "not a valid regular expression"),
        ({"modes": {"prompt": "(?m)^x#$"}}, "must not declare 'prompt'"),
        ({"modes": {"exec": "(?m)^r>$"}, "steps": [{"command": "end", "when_mode": "exec"}]}, None),
        ({"pager": "("}, "not a valid regular expression"),
        ({"limits": {"step_timeout": 0}}, "between 1 and 300"),
        ({"limits": {"run_timeout": 5}}, "at least step_timeout"),
        ({"limits": {"max_output_bytes": 10}}, "between 4096"),
        ({"limits": {"settle_seconds": 0}}, "between 0.1 and 5.0"),
        ({"limits": {"settle_seconds": True}}, "must be a number"),
        ({"limits": {"other": 1}}, "unknown key 'other'"),
        ({"restore": [{"label": "x"}]}, "is missing command"),
        ({"restore": [{"command": "terminal length 24", "label": "a\nb"}]}, "control characters"),
        ({"restore": [{"command": "x", "label": "y", "extra": 1}]}, "unknown key 'extra'"),
        ({"restore": [{"command": "show {{missing}}"}]}, "undeclared variable"),
        ({"restore": [{"command": "terminal length 24", "label": "terminal length"}]}, None),
    ],
)
def test_field_validation(overrides, reason):
    if reason is None:
        parse(**overrides)
        return
    with pytest.raises(sd.SnippetDefinitionError, match=reason):
        parse(**overrides)


def test_repeat_budget():
    with pytest.raises(sd.SnippetDefinitionError, match="at most 16 repetitions"):
        parse(prompt="^" + "a?".join("x" * 18) + "$")


def test_variables_are_typed_and_constrained():
    with pytest.raises(sd.SnippetDefinitionError, match=r"variables\.unit\.default must be a whole number"):
        parse(variables={"unit": {"type": "integer", "default": 1.5}})
    with pytest.raises(sd.SnippetDefinitionError, match=r"variables\.unit\.default must be a whole number"):
        parse(variables={"unit": {"type": "integer", "default": True}})
    with pytest.raises(sd.SnippetDefinitionError, match=r"variables\.ratio\.min must be a finite"):
        parse(variables={"ratio": {"type": "float", "min": ".nan"}})
    with pytest.raises(sd.SnippetDefinitionError, match="min greater than max"):
        parse(variables={"ratio": {"type": "float", "min": 2, "max": 1}})
    with pytest.raises(sd.SnippetDefinitionError, match="min_length greater than max_length"):
        parse(variables={"name": {"type": "string", "min_length": 5, "max_length": 2}})
    with pytest.raises(sd.SnippetDefinitionError, match="not valid for a string"):
        parse(variables={"name": {"type": "string", "min": 1}})
    with pytest.raises(sd.SnippetDefinitionError, match="not valid for integer"):
        parse(variables={"count": {"type": "integer", "pattern": "x"}})
    with pytest.raises(sd.SnippetDefinitionError, match="invalid name '9lives'"):
        parse(variables={"9lives": {"type": "string"}})
    with pytest.raises(sd.SnippetDefinitionError, match="invalid name"):
        parse(variables={"bad-key": {"type": "string"}})
    with pytest.raises(sd.SnippetDefinitionError, match="unknown key 'regex'"):
        parse(variables={"name": {"type": "string", "regex": "x"}})
    with pytest.raises(sd.SnippetDefinitionError, match="at most 32 variables"):
        parse(variables={f"v{index}": {"type": "string"} for index in range(33)})
    with pytest.raises(sd.SnippetDefinitionError, match=r"variables\.name\.default may use only"):
        parse(variables={"name": {"type": "string", "default": "two words"}})
    with pytest.raises(sd.SnippetDefinitionError, match=r"variables\.name\.default must be at least"):
        parse(variables={"name": {"type": "string", "default": "ab", "min_length": 3}})
    with pytest.raises(sd.SnippetDefinitionError, match=r"variables\.name\.default does not match"):
        parse(variables={"name": {"type": "string", "default": "abc", "pattern": "[0-9]+"}})
    assert parse(variables={"name": {"type": "string", "default": "Gi0/0:1", "max_length": 8}}).variables[0].default == "Gi0/0:1"


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


TYPED = """
version: 1
id: typed
name: Typed variables
console: primary
prompt: '(?m)^[A-Za-z0-9_.-]+#[ \\t]*$'
errors: ['(?m)^% .*$']
variables:
  interface:
    type: string
    default: GigabitEthernet0/0
  unit:
    type: integer
    min: 1
    max: 4095
    default: 10
  ratio:
    type: float
    min: 0
    max: 1
    default: 0.5
  short:
    type: string
    min_length: 2
    max_length: 4
    default: abc
steps:
  - command: show running-config interface {{ interface }}.{{unit}}
  - command: show interfaces {{interface}} | include {{ ratio }}
restore:
  - command: terminal length {{unit}}
"""


def test_render_substitutes_every_variable_once():
    plan = sd.render_plan(sd.parse_snippet_definition(TYPED), {"interface": "Gi0/1", "unit": 20})
    assert plan.values == {"interface": "Gi0/1", "unit": 20, "ratio": 0.5, "short": "abc"}
    assert [step.command for step in plan.steps] == [
        "show running-config interface Gi0/1.20",
        "show interfaces Gi0/1 | include 0.5",
    ]
    assert plan.restore == ("terminal length 20",)
    assert [step.index for step in plan.steps] == [0, 1]
    assert plan.steps[0].capture is None


def test_render_is_one_literal_pass():
    # A value is text, never a template: the braces survive as text only when
    # they are legal, and they are not legal for a single-token string.
    with pytest.raises(sd.SnippetRenderError) as exc_info:
        sd.render_plan(sd.parse_snippet_definition(TYPED), {"interface": "a{{unit}}b"})
    assert exc_info.value.field == "variables.interface"


@pytest.mark.parametrize(
    ("values", "field", "problem"),
    [
        ({"unit": True}, "variables.unit", "whole number"),
        ({"unit": 2.0}, "variables.unit", "whole number"),
        ({"unit": "2"}, "variables.unit", "whole number"),
        ({"unit": 0}, "variables.unit", "at least 1"),
        ({"unit": 5000}, "variables.unit", "at most 4095"),
        ({"ratio": math.nan}, "variables.ratio", "finite"),
        ({"ratio": math.inf}, "variables.ratio", "finite"),
        ({"ratio": False}, "variables.ratio", "number"),
        ({"ratio": "0.5"}, "variables.ratio", "number"),
        ({"ratio": 1.5}, "variables.ratio", "at most 1"),
        ({"interface": "two words"}, "variables.interface", "May use only"),
        ({"interface": "a;b"}, "variables.interface", "May use only"),
        ({"interface": "a\nb"}, "variables.interface", "single word"),
        ({"interface": "a\x00b"}, "variables.interface", "single word"),
        ({"interface": "caf\u00e9"}, "variables.interface", "single word"),
        ({"interface": ""}, "variables.interface", "1 to 64"),
        ({"interface": "x" * 65}, "variables.interface", "1 to 64"),
        ({"interface": "-lead"}, "variables.interface", "May use only"),
        ({"interface": "/abs"}, "variables.interface", "May use only"),
        ({"short": "a"}, "variables.short", "at least 2"),
        ({"short": "toolong"}, "variables.short", "at most 4"),
        ({"other": 1}, "variables.other", "not declared"),
        ([], "variables", "object"),
    ],
)
def test_render_rejects_bad_values_before_any_console_write(values, field, problem):
    with pytest.raises(sd.SnippetRenderError) as exc_info:
        sd.render_plan(sd.parse_snippet_definition(TYPED), values)
    assert exc_info.value.field == field
    assert problem in exc_info.value.problem


def test_render_requires_required_variables_and_accepts_empty_values_for_defaults():
    required = sd.parse_snippet_definition(TYPED.replace("    default: 0.5\n", ""))
    with pytest.raises(sd.SnippetRenderError) as exc_info:
        sd.render_plan(required, {"interface": "Gi0/1", "unit": 3})
    assert exc_info.value.field == "variables.ratio"
    assert "ratio" in exc_info.value.problem
    # Other variables fall back to their defaults, an explicit null included.
    plan = sd.render_plan(required, {"ratio": 0.25, "unit": None})
    assert plan.values == {"interface": "GigabitEthernet0/0", "unit": 10, "short": "abc", "ratio": 0.25}


def test_rendered_command_must_stay_a_single_printable_line():
    long_value = "x" * 64
    template = "show " + "{{a}}{{b}}{{c}}{{d}} " + "y" * 200
    snippet = sd.parse_snippet_definition(
        TYPED.replace("variables:\n", "variables:\n  a: {type: string}\n  b: {type: string}\n  c: {type: string}\n  d: {type: string}\n").replace(
            "  - command: show running-config interface {{ interface }}.{{unit}}", f"  - command: {template}"
        )
    )
    with pytest.raises(sd.SnippetRenderError) as exc_info:
        sd.render_plan(snippet, {"interface": "Gi0/0", "unit": 1, "a": long_value, "b": long_value, "c": long_value, "d": long_value})
    assert exc_info.value.field == "steps[0].command"


def test_snippet_id_problem():
    assert sd.snippet_id_problem("ios-running-config") is None
    assert sd.snippet_id_problem("IOS") is not None
    assert sd.snippet_id_problem("export") is not None
    assert sd.snippet_id_problem(5) is not None
