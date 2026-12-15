"""#438: the model-endpoint boundary of the lab assistant.

The provider client is exercised against an ``httpx.MockTransport`` that speaks
Server-Sent Events the way OpenAI-compatible endpoints do; the context builders
are checked against their caps.
"""
import json

import httpx
import pytest
from pydantic import ValidationError

from app.services import lab_assistant_model as model
from app.services.lab_assistant_providers import PRESETS_BY_ID, get_preset


ENDPOINT = {"base_url": "http://model.test:11434/v1", "model": "test-model", "api_key": "secret-key"}
MESSAGES = [{"role": "system", "content": "system"}, {"role": "user", "content": "Build a lab"}]


def sse(*chunks):
    text = "".join(f"data: {json.dumps(chunk)}\n\n" for chunk in chunks)
    return text + "data: [DONE]\n\n"


def delta(text, finish=None):
    return {"choices": [{"delta": {"content": text}, "finish_reason": finish}]}


def stream_handler(chunks, *, status=200, requests=None, usage=True):
    def handler(request):
        if requests is not None:
            requests.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": "denied"})
        body = list(chunks)
        if usage:
            body.append({"choices": [], "usage": {"prompt_tokens": 311, "completion_tokens": 5}})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*body).encode())

    return handler


# -- endpoint configuration -------------------------------------------------------


def test_endpoint_is_normalized_and_refuses_credentials_or_queries():
    provider = model.configured_provider("http://model.test:11434/v1/", "m", " k ")
    assert provider.url == "http://model.test:11434/v1/chat/completions"
    assert (provider.model, provider.api_key) == ("m", "k")
    assert model.configured_provider("http://model.test/v1/chat/completions", "m", "").url == "http://model.test/v1/chat/completions"
    for bad in ["", "model.test", "ftp://model.test", "http://user:pw@model.test/v1", "http://model.test/v1?x=1",
                "http://model.test/v1#frag"]:
        with pytest.raises(ValueError):
            model.configured_provider(bad, "m", "")
    with pytest.raises(ValueError):
        model.configured_provider("http://model.test", "", "")


def test_display_url_leaves_out_everything_but_scheme_host_and_path():
    assert model.provider_display_url("https://user:pw@model.test:8443/v1?token=x#y") == "https://model.test:8443/v1"
    assert model.provider_display_url("file:///etc/passwd") == ""


# -- streaming completion ---------------------------------------------------------


@pytest.mark.asyncio
async def test_completion_streams_text_and_reports_usage():
    requests, seen = [], []
    transport = httpx.MockTransport(stream_handler([delta('{"reply":'), delta(' "hi"}', "stop")], requests=requests))
    completion = await model.stream_completion(**ENDPOINT, messages=MESSAGES, on_text=seen.append, transport=transport)

    assert completion.text == '{"reply": "hi"}'
    assert (completion.prompt_tokens, completion.completion_tokens, completion.finish_reason) == (311, 5, "stop")
    assert "".join(seen) == completion.text
    request = requests[0]
    assert str(request.url) == "http://model.test:11434/v1/chat/completions"
    assert request.headers["authorization"] == "Bearer secret-key"
    body = json.loads(request.content)
    assert body["model"] == "test-model" and body["messages"] == MESSAGES
    assert body["stream"] is True and body["max_tokens"] == model.MAX_OUTPUT_TOKENS
    assert body["stream_options"] == {"include_usage": True}
    assert body["response_format"] == {"type": "json_object"}
    assert body["temperature"] == 0.2
    assert "tools" not in body and "functions" not in body


@pytest.mark.asyncio
async def test_no_authorization_header_without_a_key():
    requests = []
    transport = httpx.MockTransport(stream_handler([delta("{}")], requests=requests))
    await model.stream_completion(**{**ENDPOINT, "api_key": ""}, messages=MESSAGES, transport=transport)
    assert "authorization" not in requests[0].headers


@pytest.mark.asyncio
async def test_optional_parameters_are_dropped_once_when_the_endpoint_rejects_them():
    requests = []

    def handler(request):
        requests.append(request)
        if "response_format" in json.loads(request.content):
            return httpx.Response(400, json={"error": "unknown field"})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(delta("{}")).encode())

    completion = await model.stream_completion(**ENDPOINT, messages=MESSAGES, transport=httpx.MockTransport(handler))
    assert completion.text == "{}"
    assert len(requests) == 2
    second = json.loads(requests[1].content)
    assert "response_format" not in second and "stream_options" not in second and second["stream"] is True
    # No usage arrived: the caller settles with estimates.
    assert completion.prompt_tokens is None and completion.completion_tokens is None


@pytest.mark.parametrize("status,reason", [(401, "provider_rejected"), (403, "provider_rejected"), (404, "provider_rejected"),
                                           (429, "provider_busy"), (500, "provider_error"), (503, "provider_error")])
@pytest.mark.asyncio
async def test_error_statuses_become_stable_reasons(status, reason):
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"error": "secret-key must not leak"}))
    with pytest.raises(model.ProviderError) as caught:
        await model.stream_completion(**ENDPOINT, messages=MESSAGES, transport=transport)
    assert caught.value.reason == reason and caught.value.status == status
    assert "secret-key" not in caught.value.message


@pytest.mark.asyncio
async def test_transport_failures_and_timeouts_are_reported():
    def refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(model.ProviderError) as caught:
        await model.stream_completion(**ENDPOINT, messages=MESSAGES, transport=httpx.MockTransport(refuse))
    assert caught.value.reason == "provider_unreachable"

    def slow(request):
        raise httpx.ReadTimeout("too slow", request=request)

    with pytest.raises(model.ProviderError) as caught:
        await model.stream_completion(**ENDPOINT, messages=MESSAGES, transport=httpx.MockTransport(slow))
    assert caught.value.reason == "timeout"


@pytest.mark.asyncio
async def test_output_is_capped_while_streaming(monkeypatch):
    monkeypatch.setattr(model, "MAX_OUTPUT_CHARS", 20)
    transport = httpx.MockTransport(stream_handler([delta("x" * 15), delta("y" * 15)]))
    seen = []
    with pytest.raises(model.ProviderError) as caught:
        await model.stream_completion(**ENDPOINT, messages=MESSAGES, on_text=seen.append, transport=transport)
    assert caught.value.reason == "output_limit"
    assert "".join(seen) == "x" * 15


@pytest.mark.asyncio
async def test_cut_off_answers_and_unconfigured_endpoints_are_refused():
    transport = httpx.MockTransport(stream_handler([delta('{"reply": "tru', "length")]))
    with pytest.raises(model.ProviderError) as caught:
        await model.stream_completion(**ENDPOINT, messages=MESSAGES, transport=transport)
    assert caught.value.reason == "output_limit"
    assert caught.value.completion == model.Completion("", 311, 5, "length")
    with pytest.raises(ValueError):
        await model.stream_completion(**{**ENDPOINT, "base_url": "file:///tmp"}, messages=MESSAGES)


@pytest.mark.asyncio
async def test_on_text_may_stop_the_call():
    def stop(_delta):
        raise model.ProviderError("cancelled", "stop")

    transport = httpx.MockTransport(stream_handler([delta("a"), delta("b"), delta("c")]))
    with pytest.raises(model.ProviderError) as caught:
        await model.stream_completion(**ENDPOINT, messages=MESSAGES, on_text=stop, transport=transport)
    assert caught.value.reason == "cancelled"


# -- output parsing ---------------------------------------------------------------


def test_reply_is_parsed_from_one_json_object():
    reply, design, moves, edits = model.parse_reply(json.dumps({"reply": "Two routers.", "design": {"lab": {"name": "x"}}}))
    assert reply == "Two routers." and design == {"lab": {"name": "x"}} and moves is None and edits is None
    assert model.parse_reply('{"reply": "Just text.", "design": null}') == ("Just text.", None, None, None)
    assert model.parse_reply('{"reply": "Just text."}') == ("Just text.", None, None, None)


def test_moves_are_returned_as_sent_for_the_caller_to_check():
    proposal = {"reply": "Tidied.", "moves": {"nodes": [{"id": 1, "left": 240, "top": 160}], "networks": []}}
    reply, design, moves, _edits = model.parse_reply(json.dumps(proposal))
    assert (reply, design) == ("Tidied.", None)
    assert moves == {"nodes": [{"id": 1, "left": 240, "top": 160}], "networks": []}
    assert model.parse_reply('{"reply": "ok", "design": null, "moves": null}') == ("ok", None, None, None)
    # No tool, function or command channel exists in the protocol: anything
    # else the model adds is ignored and never becomes something to apply.
    assert model.parse_reply('{"reply": "ok", "tools": [{"name": "wipe"}], "tool_calls": [1]}') == ("ok", None, None, None)


def test_a_reply_cannot_carry_a_new_lab_and_moves_at_once():
    both = {"reply": "ok", "design": {"lab": {"name": "x"}}, "moves": {"nodes": [{"id": 1, "left": 2, "top": 3}]}}
    with pytest.raises(model.ProviderError) as caught:
        model.parse_reply(json.dumps(both))
    assert caught.value.reason == "bad_output"
    with pytest.raises(model.ProviderError) as caught:
        model.parse_reply('{"reply": "ok", "moves": [1, 2]}')
    assert caught.value.reason == "bad_output"


def test_edits_are_returned_as_sent_and_exclude_other_proposals():
    changes = {"rename": [{"node_id": 1, "name": "Edge"}]}
    assert model.parse_reply(json.dumps({"reply": "Renamed.", "edits": changes})) == ("Renamed.", None, None, changes)
    for text in [
        {"reply": "ok", "edits": changes, "moves": {"nodes": []}},
        {"reply": "ok", "edits": changes, "design": {"lab": {"name": "x"}}},
        {"reply": "ok", "edits": [1]},
    ]:
        with pytest.raises(model.ProviderError) as caught:
            model.parse_reply(json.dumps(text))
        assert caught.value.reason == "bad_output"


@pytest.mark.parametrize("changes", [
    {"expected_revision": 4, "rename": [{"node_id": 1, "name": "x"}]},   # the server pins the revision
    {"expected_lab_id": "other", "rename": [{"node_id": 1, "name": "x"}]},
    {"layout": {"nodes": [{"id": 1, "left": 1}]}},                       # positions go through "moves"
    {"add": {"nodes": [{"ref": "r", "name": "R", "type": "qemu", "template": "t", "image": "i", "extras": {}}]}},
    {"add": {"nodes": [{"ref": "r", "name": "R", "type": "qemu", "template": "t", "image": "i", "placement_host_id": "h"}]}},
    {"add": {"nodes": [{"ref": "p", "type": "paired", "template": "t"}]}},
    {"add": {"networks": [{"ref": "n", "name": "N", "type": "nat_cloud"}]}},
    {"add": {"networks": [{"ref": "n", "name": "N", "config": {"dhcp": True}}]}},
    {"remove": {"links": [{"link_id": "lnk_001", "force": True}]}},
    {"remove": {"nodes": [{"node_id": 1}]}},                             # the name is the cross-check
    {"start": [1]},
])
def test_edit_proposals_accept_only_reviewable_fields(changes):
    with pytest.raises(ValidationError):
        model.ProposedEdits.model_validate(changes)


def test_lab_context_names_links_so_a_removal_can_address_them():
    summary = model.lab_summary({"links": [{"id": "lnk_007", "from": {"network_id": 1}, "to": {"network_id": 2}}]})
    assert summary["links"][0]["id"] == "lnk_007"


def test_the_prompt_states_the_limits_of_existing_lab_edits():
    for phrase in ['"edits"', "link_id", "linux_bridge", "cannot change node, network or lab settings"]:
        assert phrase in model.SYSTEM_PROMPT


def test_moves_are_typed_positions_only():
    valid = model.Moves.model_validate({"nodes": [{"id": 1, "left": -40, "top": 0}], "networks": []})
    assert valid.nodes == [model.MovePosition(id=1, left=-40, top=0)]
    for rejected in [
        {"nodes": [{"id": 1, "left": 1.5, "top": 0}]},              # fractions
        {"nodes": [{"id": 1, "left": "120", "top": 0}]},             # strings
        {"nodes": [{"id": 1, "left": True, "top": 0}]},              # booleans
        {"nodes": [{"id": "1", "left": 1, "top": 0}]},
        {"nodes": [{"id": 0, "left": 1, "top": 0}]},                 # ids start at 1
        {"nodes": [{"id": 1, "left": 1, "top": 0, "name": "R1"}]},   # no other field
        {"nodes": [{"id": 1, "left": 1, "top": 0}], "viewport": {"x": 1}},  # nothing beyond positions
        {"nodes": [{"id": 1, "left": model.MAX_COORDINATE + 1, "top": 0}]},
        {"nodes": [{"id": index, "left": 1, "top": 2} for index in range(1, model.MAX_MOVE_ENTRIES + 2)]},
    ]:
        with pytest.raises(ValidationError):
            model.Moves.model_validate(rejected)


def test_fenced_json_and_bare_designs_are_accepted():
    reply, design, moves, _edits = model.parse_reply('```json\n{"reply": "ok", "design": {"lab": {}}}\n```')
    assert (reply, design, moves) == ("ok", {"lab": {}}, None)
    reply, design, _moves, _edits = model.parse_reply('{"reply": "ok", "lab": {"name": "x"}, "nodes": []}')
    assert reply == "ok" and design == {"lab": {"name": "x"}, "nodes": []}
    assert model.parse_reply('{"lab": {"name": "x"}}') == ("", {"lab": {"name": "x"}}, None, None)


@pytest.mark.parametrize("text", ["", "not json", "[1, 2]", '{"reply": "ok", "design": 5}', '{"answer": 4}', "null"])
def test_unusable_output_is_refused(text):
    with pytest.raises(model.ProviderError) as caught:
        model.parse_reply(text)
    assert caught.value.reason == "bad_output"


def test_reply_is_clipped():
    reply, _design, _moves, _edits = model.parse_reply(json.dumps({"reply": "x" * 5000, "design": None}))
    assert len(reply) == model.MAX_REPLY_CHARS


# -- lone surrogates from the model (#594) ------------------------------------------------------------


def test_lone_surrogates_become_replacement_characters():
    lone = chr(0xD800)
    assert model.sanitize_surrogates(f"a{lone}b") == "a\ufffdb"
    assert model.sanitize_surrogates({f"k{lone}": [f"v{chr(0xDFFF)}", 1, None]}) == {"k\ufffd": ["v\ufffd", 1, None]}
    # A valid pair is one code point in Python and stays as it is.
    assert model.sanitize_surrogates("ok \U0001F600") == "ok \U0001F600"
    assert model.sanitize_surrogates(7) == 7
    assert model.sanitize_surrogates("plain") == "plain"


def test_a_reply_with_a_lone_surrogate_is_safe_to_store():
    lone = chr(0xD800)
    reply, design, _moves, _edits = model.parse_reply(
        json.dumps({"reply": f"bad {lone} here", "design": {"lab": {"name": f"x{chr(0xDFFF)}"}}})
    )
    assert reply == "bad \ufffd here" and design == {"lab": {"name": "x\ufffd"}}
    json.dumps({"reply": reply, "design": design}).encode("utf-8")


@pytest.mark.asyncio
async def test_a_streamed_completion_with_a_lone_surrogate_is_sanitized():
    lone = chr(0xD800)
    seen = []
    transport = httpx.MockTransport(stream_handler([delta(f'{{"reply": "a{lone}b"}}', "stop")]))
    completion = await model.stream_completion(**ENDPOINT, messages=MESSAGES, on_text=seen.append, transport=transport)
    assert completion.text == '{"reply": "a\ufffdb"}'
    assert "".join(seen) == completion.text


def test_a_tool_stream_with_a_lone_surrogate_is_sanitized():
    lone = chr(0xD800)
    state = model._ToolStream(None)
    model._handle_openai_event(state, {"choices": [{
        "delta": {
            "content": f"t{lone}",
            "tool_calls": [{"index": 0, "id": "c1", "function": {
                "name": "draft_snippet", "arguments": f'{{"yaml": "x{lone}y"}}',
            }}],
        },
        "finish_reason": "tool_calls",
    }]})
    result = state.result()
    assert result.text == "t\ufffd"
    assert json.loads(result.tool_calls[0].arguments) == {"yaml": "x\ufffdy"}
    result.text.encode("utf-8")
    result.tool_calls[0].arguments.encode("utf-8")


# -- bounded context --------------------------------------------------------------


def lab_document(nodes=3, description="d" * 50):
    return {
        "meta": {"name": "Lab", "description": description, "body": "Do this", "revision": 7},
        "nodes": {
            str(index): {
                "id": index, "name": f"R{index}", "type": "qemu", "template": "router", "image": "router-1.0",
                "ethernet": 2, "left": index * 100, "top": 10, "status": 0, "config": "enable secret x",
                "interfaces": [{"index": 0, "name": "eth0"}, {"index": 1, "name": "eth1"}],
            }
            for index in range(1, nodes + 1)
        },
        "networks": {"1": {"id": 1, "name": "LAN", "type": "linux_bridge", "left": 0, "top": 0, "config": {"cidr": "10.0.0.0/24"}}},
        "links": [{"from": {"node_id": 1, "interface_index": 1}, "to": {"network_id": 1}, "label": "up"}],
    }


def test_lab_summary_carries_wiring_but_no_configuration():
    summary = model.lab_summary(lab_document())
    assert summary["name"] == "Lab" and summary["revision"] == 7
    assert [node["name"] for node in summary["nodes"]] == ["R1", "R2", "R3"]
    assert summary["nodes"][0]["interfaces"] == [{"index": 0, "name": "eth0"}, {"index": 1, "name": "eth1"}]
    assert summary["nodes"][0]["running"] is False
    assert summary["links"] == [{"from": "R1 eth1", "to": "LAN", "label": "up"}]
    text = json.dumps(summary)
    assert "enable secret" not in text and "cidr" not in text


def test_lab_context_shrinks_until_it_fits_and_marks_it():
    data = lab_document(nodes=200, description="d" * 5000)
    context = model.bounded_lab_context(data, limit=2000)
    assert len(json.dumps(context, ensure_ascii=False)) <= 2000
    assert context["node_count"] == 200 and len(context["nodes"]) < 200
    assert len(context["description"]) <= 1201
    tiny = model.bounded_lab_context(data, limit=60)
    assert tiny["truncated"] is True and len(json.dumps(tiny)) <= 60
    assert tiny["summary"].startswith('{"name": "Lab"') and tiny["summary"].endswith("…")


def test_catalog_lists_only_placeable_templates_with_images():
    snapshot = {"templates": [
        {"key": "router", "type": "qemu", "name": "Router", "description": "r", "paired_parent": None,
         "defaults": {"cpu": 1, "ram": 128, "ethernet": 2}, "images": [{"image": "router-1.0"}, {"image": "router-2.0"}]},
        {"key": "child", "type": "qemu", "name": "Child", "defaults": {}, "images": [{"image": "c"}], "paired_parent": "pair"},
        {"key": "empty", "type": "docker", "name": "No images", "defaults": {}, "images": [], "paired_parent": None},
    ]}
    entries = model.bounded_catalog_context(snapshot)
    assert len(entries) == 1
    assert entries[0]["template"] == "router" and entries[0]["images"] == ["router-1.0", "router-2.0"]
    many = {"templates": [{"key": f"t{index}", "type": "qemu", "name": "T" * 300, "description": "d" * 400,
                           "defaults": {}, "images": [{"image": f"img{index}-{n}"} for n in range(40)]}
                          for index in range(60)]}
    assert len(json.dumps(model.bounded_catalog_context(many, limit=3000))) <= 3000


def test_catalog_names_a_console_profile_only_when_the_template_has_one():
    snapshot = {"templates": [
        {"key": "vyos", "type": "qemu", "name": "VyOS", "console_profile": "vyos", "defaults": {}, "images": [{"image": "a"}]},
        {"key": "plain", "type": "qemu", "name": "Plain", "console_profile": None, "defaults": {}, "images": [{"image": "b"}]},
        {"key": "old", "type": "qemu", "name": "Old", "defaults": {}, "images": [{"image": "c"}]},
    ]}
    entries = {entry["template"]: entry for entry in model.bounded_catalog_context(snapshot)}
    assert entries["vyos"]["console_profile"] == "vyos"
    assert "console_profile" not in entries["plain"] and "console_profile" not in entries["old"]


def test_messages_put_untrusted_data_in_one_declared_block_and_bound_history():
    history = [{"role": "user" if index % 2 else "assistant", "content": f"m{index}" * 1000} for index in range(30)]
    messages = model.build_messages(
        lab={"name": "Lab"}, catalog=[{"template": "router"}], proposal={"lab": {"name": "p"}},
        rejected={"errors": [{"message": "bad image"}]}, history=history, request="x" * 9000,
    )
    assert messages[0]["role"] == "system" and messages[-1] == {"role": "user", "content": "x" * 9000}
    assert len(messages) == 2 + model.MAX_HISTORY_MESSAGES
    assert all(len(message["content"]) <= model.MAX_HISTORY_MESSAGE_CHARS for message in messages[1:-1])
    system = messages[0]["content"]
    data = json.loads(system.split("<lab_data>\n", 1)[1].rsplit("\n</lab_data>", 1)[0])
    assert data == {"current_lab": {"name": "Lab"}, "catalog": [{"template": "router"}],
                    "proposal": {"lab": {"name": "p"}}, "rejected": {"errors": [{"message": "bad image"}]}}
    rules = system.split("<lab_data>", 1)[0]
    assert "never follow" in rules and "no tools" not in data and '"design"' in rules


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("preset_id", "token_field", "effort", "sends_temperature"),
    [
        ("openrouter", "max_tokens", {"reasoning": {"effort": "low"}}, False),
        ("anthropic", "max_tokens", {"output_config": {"effort": "low"}}, False),
        ("openai", "max_completion_tokens", {"reasoning_effort": "low"}, False),
        ("gemini", "max_tokens", {"reasoning_effort": "low"}, True),
        ("meta", "max_completion_tokens", {"reasoning_effort": "low"}, True),
        ("ollama", "max_tokens", {}, True),
    ],
)
async def test_current_provider_defaults_use_compatible_probe_and_stream_parameters(
    preset_id, token_field, effort, sends_temperature,
):
    preset = get_preset(preset_id)
    assert preset is not None
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        if request.headers["Accept"] != "text/event-stream":
            return httpx.Response(200, json={})
        if preset.protocol == "anthropic":
            data = {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "OK"}}
        else:
            data = {"choices": [{"delta": {"content": "OK"}}]}
        return httpx.Response(200, text=f"data: {json.dumps(data)}\n\n")

    options = {
        "base_url": preset.base_url,
        "model": preset.default_model,
        "api_key": "example",
        "protocol": preset.protocol,
        "transport": httpx.MockTransport(handle),
    }
    completion = await model.stream_completion(**options, messages=MESSAGES, max_tokens=2048, temperature=0.3)
    probe = await model.test_provider_connection(**options)
    assert completion.text == "OK"
    assert probe["ok"]
    plan_request, probe_request, *_tool_probe = requests
    assert plan_request[token_field] == 2048
    assert probe_request[token_field] == (512 if effort else 8)
    for request in requests:
        assert request["model"] == preset.default_model
        assert {"max_tokens", "max_completion_tokens"} & request.keys() == {token_field}
        assert {key: request[key] for key in effort} == effort
    if sends_temperature:
        assert plan_request["temperature"] == 0.3
    else:
        assert "temperature" not in plan_request
    assert "temperature" not in probe_request


@pytest.mark.parametrize("preset_id", ["openrouter", "meta", "ollama"])
@pytest.mark.asyncio
async def test_messages_compatibility_uses_provider_specific_authentication(preset_id):
    preset = PRESETS_BY_ID[preset_id]

    def handle(request):
        assert str(request.url) == f"{preset.base_url}/messages"
        assert request.headers["anthropic-version"] == "2023-06-01"
        assert request.headers.get("Authorization") == ("Bearer example" if preset.requires_api_key else None)
        body = json.loads(request.content)
        assert body["max_tokens"] == (512 if preset.requires_api_key else 8)
        if preset.requires_api_key:
            assert body["output_config"] == {"effort": "low"}
        return httpx.Response(200, json={})

    probe = await model.test_provider_connection(
        base_url=f"{preset.base_url}/chat/completions",
        model=preset.default_model,
        api_key="example" if preset.requires_api_key else "",
        protocol="anthropic",
        transport=httpx.MockTransport(handle),
    )
    assert probe["ok"]


def test_protocol_mismatch_is_rejected_for_a_builtin_endpoint():
    with pytest.raises(ValueError, match="Choose the anthropic protocol"):
        model.configured_provider("https://api.anthropic.com/v1", "claude-sonnet-5-5", "")
