"""#438: the link-shaping wrappers of ``app.services.host_net``.

The backend's only way to shape a link is ``tap_shape_set`` / ``tap_shape_show``:
one helper verb with a TAP name and four validated integers. These tests
replace ``_invoke_helper`` so no ``sudo`` is ever run, and check the argv
each wrapper builds and the replies it accepts.
"""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace

import pytest

from app.schemas import link_impairment
from app.services import host_net


TAP = "nveabcdd12i3"
READBACK = '{"bandwidth_kbps": 10000, "delay_ms": 50, "jitter_ms": 5, "loss_pct": 1, "qdisc": "netem"}'


@pytest.fixture
def invoked(monkeypatch):
    calls: list[tuple[str, tuple[str, ...]]] = []
    answer = {"stdout": READBACK, "returncode": 0, "error": None}

    def invoke(verb, *args, input_text=None):
        calls.append((verb, args))
        if answer["error"] is not None:
            raise answer["error"]
        return subprocess.CompletedProcess([], answer["returncode"], stdout=answer["stdout"], stderr="")

    monkeypatch.setattr(host_net, "_invoke_helper", invoke)
    return SimpleNamespace(calls=calls, answer=answer)


# -- capability ----------------------------------------------------------------


def test_support_is_reported_by_the_installed_helper(invoked):
    invoked.answer["stdout"] = "netem-v1\n"

    assert host_net.link_shaping_supported() is True
    assert invoked.calls == [("link-shape-version", ())]


@pytest.mark.parametrize(("layout", "advanced"), [("netem-v1", False), ("netem-v2", True)])
def test_advanced_support_requires_the_v2_helper(invoked, layout, advanced):
    invoked.answer["stdout"] = layout + "\n"

    assert host_net.link_shaping_supported() is True
    assert host_net.link_advanced_shaping_supported() is advanced


@pytest.mark.parametrize("answer", ["", "netem-v3", "netem-v1 extra"])
def test_another_layout_is_not_support(invoked, answer):
    invoked.answer["stdout"] = answer

    assert host_net.link_shaping_supported() is False


@pytest.mark.parametrize("error", [
    host_net.HostNetValidationError("usage: ... invalid choice", returncode=2),  # an older helper
    host_net.HostNetError("sudo: a password is required", returncode=1),
    OSError("No such file or directory"),
])
def test_a_helper_that_cannot_answer_is_not_support(invoked, error):
    invoked.answer["error"] = error

    assert host_net.link_shaping_supported() is False


def test_sandbox_mode_is_not_support(invoked, monkeypatch):
    monkeypatch.setenv("NOVA_VE_SANDBOX_MODE", "1")

    assert host_net.link_shaping_supported() is False
    assert invoked.calls == []


# -- the two verbs -------------------------------------------------------------


def test_set_passes_the_tap_and_four_integers_and_nothing_else(invoked):
    observed = host_net.tap_shape_set(TAP, delay_ms=50, jitter_ms=5, loss_pct=1, bandwidth_kbps=10000)

    assert invoked.calls == [("tap-shape-set", (TAP, "--delay-ms", "50", "--jitter-ms", "5", "--loss-pct", "1", "--bandwidth-kbps", "10000"))]
    assert observed == {"qdisc": "netem", "delay_ms": 50, "jitter_ms": 5, "loss_pct": 1, "bandwidth_kbps": 10000}


def test_set_passes_validated_advanced_options_as_one_json_argument(invoked):
    advanced = {"version": 1, "jitter_distribution": "normal", "duplicate_pct": 0.25}

    host_net.tap_shape_set(TAP, delay_ms=50, jitter_ms=5, loss_pct=1, bandwidth_kbps=0, advanced=advanced)

    verb, args = invoked.calls[0]
    assert verb == "tap-shape-set"
    assert args[-2] == "--advanced-json"
    assert json.loads(args[-1]) == link_impairment.AdvancedImpairment.model_validate(advanced).model_dump()


def test_default_advanced_options_interoperate_with_a_v1_helper(invoked):
    host_net.tap_shape_set(TAP, delay_ms=50, jitter_ms=5, loss_pct=1, bandwidth_kbps=0, advanced={"version": 1})

    assert "--advanced-json" not in invoked.calls[0][1]


@pytest.mark.parametrize("advanced", [
    {"version": True}, {"version": 2}, {"duplicate_pct": 0.001}, {"duplicate_pct": True},
    {"duplicate_pct": float("inf")}, {"duplicate_pct": float("nan")}, {"queue_limit_packets": 100_001},
    {"jitter_distribution": "../normal"}, {"jitter_distribution": "normal"}, {"reorder_pct": 5},
    {"loss_correlation_pct": 5}, {"corrupt_pct": 101}, {"loss_correlation_pct": "5"},
    {"burst_loss": {"enter_pct": 1, "exit_pct": 0, "bad_loss_pct": 90, "good_loss_pct": 0}},
])
def test_set_rejects_bad_advanced_input_before_invoking_the_helper(invoked, advanced):
    with pytest.raises(host_net.HostNetValidationError):
        host_net.tap_shape_set(TAP, delay_ms=0, jitter_ms=0, loss_pct=0, bandwidth_kbps=0, advanced=advanced)
    assert invoked.calls == []


def test_readback_validates_the_advanced_payload(invoked):
    advanced = link_impairment.AdvancedImpairment().model_dump()
    advanced.update(jitter_distribution=None, duplicate_pct=0.25, corrupt_pct=None, queue_limit_packets=400)
    invoked.answer["stdout"] = json.dumps(dict(json.loads(READBACK), advanced=advanced))

    assert host_net.tap_shape_show(TAP)["advanced"] == advanced

    advanced["reorder_pct"] = "0.5"
    invoked.answer["stdout"] = json.dumps(dict(json.loads(READBACK), advanced=advanced))
    assert "advanced" not in host_net.tap_shape_show(TAP)


@pytest.mark.parametrize("owned", [True, False, "true", 1])
def test_readback_accepts_only_boolean_ownership(invoked, owned):
    invoked.answer["stdout"] = json.dumps(dict(json.loads(READBACK), owned=owned))

    observed = host_net.tap_shape_show(TAP)

    if type(owned) is bool:
        assert observed["owned"] is owned
    else:
        assert "owned" not in observed


def test_show_passes_the_tap_positionally(invoked):
    invoked.answer["stdout"] = '{"qdisc": "pfifo_fast", "delay_ms": 0, "jitter_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0}'

    observed = host_net.tap_shape_show(TAP)

    assert invoked.calls == [("tap-shape-show", (TAP,))]
    assert observed["qdisc"] == "pfifo_fast"


@pytest.mark.parametrize("field", list(host_net.LINK_SHAPE_LIMITS))
def test_set_refuses_a_value_past_its_bound_before_any_host_command(invoked, field):
    values = {"delay_ms": 1, "jitter_ms": 0, "loss_pct": 0, "bandwidth_kbps": 0}
    values[field] = host_net.LINK_SHAPE_LIMITS[field] + 1

    with pytest.raises(host_net.HostNetValidationError):
        host_net.tap_shape_set(TAP, **values)
    assert invoked.calls == []


@pytest.mark.parametrize("value", [-1, True, 1.0, "5", None])
def test_set_refuses_anything_but_a_plain_integer(invoked, value):
    with pytest.raises(host_net.HostNetValidationError):
        host_net.tap_shape_set(TAP, delay_ms=value, jitter_ms=0, loss_pct=0, bandwidth_kbps=0)
    assert invoked.calls == []


def test_set_refuses_jitter_above_delay(invoked):
    with pytest.raises(host_net.HostNetValidationError, match="jitter_ms exceeds delay_ms"):
        host_net.tap_shape_set(TAP, delay_ms=5, jitter_ms=6, loss_pct=0, bandwidth_kbps=0)
    assert invoked.calls == []


def test_set_accepts_every_value_at_its_bound(invoked):
    limits = host_net.LINK_SHAPE_LIMITS
    host_net.tap_shape_set(
        TAP, delay_ms=limits["delay_ms"], jitter_ms=0,
        loss_pct=limits["loss_pct"], bandwidth_kbps=limits["bandwidth_kbps"],
    )
    assert invoked.calls[0][1][-1] == str(limits["bandwidth_kbps"])


@pytest.mark.parametrize("reply", [
    "", "not json", "[]", '{"qdisc": 1}', '{"delay_ms": 50}',
    '{"qdisc": "netem", "delay_ms": -1}', '{"qdisc": "netem", "delay_ms": 1.5}',
    '{"qdisc": "netem", "delay_ms": "50"}', '{"qdisc": "netem", "delay_ms": true}',
])
def test_a_reply_that_is_not_whole_units_is_refused(invoked, reply):
    invoked.answer["stdout"] = reply

    with pytest.raises(host_net.HostNetError, match="Invalid link shaping reply"):
        host_net.tap_shape_show(TAP)


def test_unknown_values_are_kept_as_none(invoked):
    invoked.answer["stdout"] = '{"qdisc": null, "delay_ms": null, "jitter_ms": null, "loss_pct": null, "bandwidth_kbps": null, "error": "tc failed"}'

    observed = host_net.tap_shape_show(TAP)

    assert observed["qdisc"] is None and observed["delay_ms"] is None


def test_the_helper_bears_the_same_bounds_as_the_backend():
    """One set of numbers, stated twice: nothing can drift between them."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "deploy" / "nova-ve-net.py"
    spec = importlib.util.spec_from_file_location("nova_ve_net_bounds", path)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)

    assert host_net.LINK_SHAPE_LIMITS == {
        "delay_ms": helper.MAX_DELAY_MS, "jitter_ms": helper.MAX_JITTER_MS,
        "loss_pct": helper.MAX_LOSS_PCT, "bandwidth_kbps": helper.MAX_BANDWIDTH_KBPS,
    }
    assert host_net.LINK_SHAPE_LAYOUT == helper.LINK_SHAPE_LAYOUT
    assert link_impairment.ADVANCED_IMPAIRMENT_VERSION == helper.ADVANCED_IMPAIRMENT_VERSION
    assert link_impairment.MAX_QUEUE_LIMIT_PACKETS == helper.MAX_QUEUE_LIMIT_PACKETS
    assert link_impairment.DEFAULT_QUEUE_LIMIT_PACKETS == helper.NETEM_LIMIT_PACKETS
