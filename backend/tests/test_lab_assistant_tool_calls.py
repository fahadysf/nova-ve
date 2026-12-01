"""#560: provider-neutral tool calling for the lab assistant model boundary.

Both protocols are exercised against ``httpx.MockTransport`` SSE bodies.
"""
import json

import httpx
import pytest
from pydantic import BaseModel, Field

from app.services import lab_assistant_model as model


OPENAI = model.configured_provider("http://model.test/v1", "test-model", "secret-key")
ANTHROPIC = model.configured_provider("http://model.test/v1", "test-model", "secret-key", protocol="anthropic")
TOOLS = [model.ToolSpec("get_node", "Read a node.", {"type": "object", "properties": {"id": {"type": "integer"}}})]
MESSAGES = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]


def sse(*events, done=True):
    text = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return text + ("data: [DONE]\n\n" if done else "")


def respond(events, *, requests=None, status=200, done=True):
    def handler(request):
        if requests is not None:
            requests.append(request)
        if status != 200:
            return httpx.Response(status, json={"error": "nope"})
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*events, done=done).encode())

    return httpx.MockTransport(handler)


def oai(delta=None, finish=None, usage=None):
    event = {"choices": [{"delta": delta or {}, "finish_reason": finish}] if (delta is not None or finish) else []}
    if usage:
        event["usage"] = usage
    return event


def oai_call(index, *, id=None, name=None, arguments=None):
    function = {key: value for key, value in (("name", name), ("arguments", arguments)) if value is not None}
    piece = {"index": index, "function": function}
    if id:
        piece["id"] = id
        piece["type"] = "function"
    return {"tool_calls": [piece]}


async def run(provider, events, **kwargs):
    seen = []
    requests = []
    completion = await model.complete_with_tools(
        provider=provider, messages=kwargs.pop("messages", MESSAGES), tools=kwargs.pop("tools", TOOLS),
        max_tokens=1024, on_text=seen.append,
        transport=respond(events, requests=requests, done=provider.protocol == "openai_compat"),
    )
    return completion, seen, requests


# -- openai_compat ---------------------------------------------------------------


@pytest.mark.asyncio
async def test_openai_text_only():
    completion, seen, requests = await run(OPENAI, [
        oai({"content": "Hel"}), oai({"content": "lo"}, finish="stop"),
        oai(usage={"prompt_tokens": 20, "completion_tokens": 3}),
    ])
    assert completion == model.ToolCompletion("Hello", (), 20, 3, "stop")
    assert seen == ["Hel", "lo"]
    request = requests[0]
    assert request.headers["authorization"] == "Bearer secret-key"
    body = json.loads(request.content)
    assert body["stream"] is True and body["tool_choice"] == "auto"
    assert body["stream_options"] == {"include_usage": True}
    assert body["tools"] == [{"type": "function", "function": {
        "name": "get_node", "description": "Read a node.", "parameters": TOOLS[0].parameters}}]
    assert "response_format" not in body


@pytest.mark.asyncio
async def test_openai_single_tool_call_arguments_split_over_chunks():
    completion, seen, _ = await run(OPENAI, [
        oai(oai_call(0, id="call_1", name="get_node", arguments="")),
        oai(oai_call(0, arguments='{"id"')),
        oai(oai_call(0, arguments=": 7}")),
        oai({}, finish="tool_calls"),
        oai(usage={"prompt_tokens": 9, "completion_tokens": 4}),
    ])
    assert completion.tool_calls == (model.ToolCall("call_1", "get_node", '{"id": 7}'),)
    assert (completion.text, completion.finish_reason, completion.prompt_tokens) == ("", "tool_calls", 9)
    assert seen == []


@pytest.mark.asyncio
async def test_openai_parallel_tool_calls_interleaved_by_index():
    completion, _, _ = await run(OPENAI, [
        oai({"content": "Checking."}),
        oai(oai_call(0, id="a", name="get_node", arguments="")),
        oai(oai_call(1, id="b", name="get_node", arguments="")),
        oai(oai_call(0, arguments='{"id":')),
        oai(oai_call(1, arguments='{"id":')),
        oai(oai_call(1, arguments="2}")),
        oai(oai_call(0, arguments="1}")),
        oai({}, finish="tool_calls"),
    ])
    assert completion.text == "Checking."
    assert completion.tool_calls == (
        model.ToolCall("a", "get_node", '{"id":1}'),
        model.ToolCall("b", "get_node", '{"id":2}'),
    )


@pytest.mark.asyncio
async def test_openai_call_without_arguments_gets_empty_object():
    completion, _, _ = await run(OPENAI, [
        oai(oai_call(0, id="a", name="ping", arguments="")), oai({}, finish="tool_calls"),
    ])
    assert completion.tool_calls == (model.ToolCall("a", "ping", "{}"),)


@pytest.mark.asyncio
async def test_openai_length_is_output_limit_without_tool_calls():
    with pytest.raises(model.ProviderError) as caught:
        await run(OPENAI, [
            oai(oai_call(0, id="a", name="get_node", arguments='{"id"')),
            oai({}, finish="length"),
            oai(usage={"prompt_tokens": 5, "completion_tokens": 6}),
        ])
    assert caught.value.reason == "output_limit"
    assert caught.value.completion == model.ToolCompletion("", (), 5, 6, "length")


@pytest.mark.asyncio
async def test_openai_output_cap_counts_text_and_arguments(monkeypatch):
    monkeypatch.setattr(model, "MAX_OUTPUT_CHARS", 20)
    with pytest.raises(model.ProviderError) as caught:
        await run(OPENAI, [
            oai({"content": "x" * 10}), oai(oai_call(0, id="a", name="get_node", arguments="y" * 11)),
        ])
    assert caught.value.reason == "output_limit"


@pytest.mark.asyncio
async def test_openai_400_with_tools_retries_without_stream_options_then_tools_unsupported():
    requests = []
    transport = respond([], requests=requests, status=400)
    with pytest.raises(model.ProviderError) as caught:
        await model.complete_with_tools(provider=OPENAI, messages=MESSAGES, tools=TOOLS, max_tokens=512,
                                        transport=transport)
    assert (caught.value.reason, caught.value.status) == ("tools_unsupported", 400)
    assert caught.value.message == "The model endpoint does not accept tool definitions."
    first, second = (json.loads(request.content) for request in requests)
    assert "stream_options" in first and "stream_options" not in second
    assert "tools" in second


@pytest.mark.asyncio
async def test_openai_400_retry_succeeds_without_stream_options():
    requests = []

    def handler(request):
        requests.append(json.loads(request.content))
        if "stream_options" in requests[-1]:
            return httpx.Response(400, json={})
        return httpx.Response(200, content=sse(oai({"content": "ok"}, finish="stop")).encode())

    completion = await model.complete_with_tools(
        provider=OPENAI, messages=MESSAGES, tools=TOOLS, max_tokens=512, transport=httpx.MockTransport(handler))
    assert completion.text == "ok" and len(requests) == 2


@pytest.mark.asyncio
async def test_http_errors_map_like_stream_completion():
    expected = {401: "provider_rejected", 403: "provider_rejected", 404: "provider_rejected",
                429: "provider_busy", 500: "provider_error"}
    for provider in (OPENAI, ANTHROPIC):
        for status, reason in expected.items():
            with pytest.raises(model.ProviderError) as caught:
                await model.complete_with_tools(provider=provider, messages=MESSAGES, tools=TOOLS, max_tokens=512,
                                                transport=respond([], status=status))
            assert caught.value.reason == reason and caught.value.status == status


@pytest.mark.asyncio
async def test_400_without_tools_is_a_plain_provider_error():
    with pytest.raises(model.ProviderError) as caught:
        await model.complete_with_tools(provider=OPENAI, messages=MESSAGES, tools=[], max_tokens=512,
                                        transport=respond([], status=400))
    assert caught.value.reason == "provider_error"


@pytest.mark.asyncio
async def test_empty_tools_list_sends_no_tools_key():
    _, _, requests = await run(OPENAI, [oai({"content": "x"}, finish="stop")], tools=[])
    body = json.loads(requests[0].content)
    assert "tools" not in body and "tool_choice" not in body and "response_format" not in body


TRANSCRIPT = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "inspect"},
    {"role": "assistant", "content": "Looking.", "tool_calls": [
        {"id": "c1", "name": "get_node", "arguments": '{"id": 1}'},
        {"id": "c2", "name": "get_node", "arguments": "not json"},
    ]},
    {"role": "tool", "tool_call_id": "c1", "content": "node one"},
    {"role": "tool", "tool_call_id": "c2", "content": "boom", "is_error": True},
    {"role": "user", "content": "thanks"},
]


@pytest.mark.asyncio
async def test_openai_message_conversion():
    _, _, requests = await run(OPENAI, [oai({"content": "x"}, finish="stop")], messages=TRANSCRIPT)
    assert json.loads(requests[0].content)["messages"] == [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "inspect"},
        {"role": "assistant", "content": "Looking.", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "get_node", "arguments": '{"id": 1}'}},
            {"id": "c2", "type": "function", "function": {"name": "get_node", "arguments": "not json"}},
        ]},
        {"role": "tool", "tool_call_id": "c1", "content": "node one"},
        {"role": "tool", "tool_call_id": "c2", "content": "boom"},
        {"role": "user", "content": "thanks"},
    ]


# -- anthropic -------------------------------------------------------------------


def block_start(index, **block):
    return {"type": "content_block_start", "index": index, "content_block": block}


def block_delta(index, **delta):
    return {"type": "content_block_delta", "index": index, "delta": delta}


def message_end(stop, output_tokens=7):
    return [
        {"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": output_tokens}},
        {"type": "message_stop"},
    ]


START = {"type": "message_start", "message": {"usage": {"input_tokens": 31}}}


@pytest.mark.asyncio
async def test_anthropic_text_and_tool_use_with_input_json_pieces():
    completion, seen, requests = await run(ANTHROPIC, [
        START,
        block_start(0, type="text", text=""),
        block_delta(0, type="text_delta", text="Let me "),
        block_delta(0, type="text_delta", text="look."),
        {"type": "content_block_stop", "index": 0},
        block_start(1, type="tool_use", id="toolu_1", name="get_node", input={}),
        block_delta(1, type="input_json_delta", partial_json=""),
        block_delta(1, type="input_json_delta", partial_json='{"id"'),
        block_delta(1, type="input_json_delta", partial_json=": 4}"),
        {"type": "content_block_stop", "index": 1},
        *message_end("tool_use"),
    ])
    assert completion == model.ToolCompletion(
        "Let me look.", (model.ToolCall("toolu_1", "get_node", '{"id": 4}'),), 31, 7, "tool_calls",
        ({"type": "text", "text": "Let me look."},
         {"type": "tool_use", "id": "toolu_1", "name": "get_node", "input": {"id": 4}}))
    assert seen == ["Let me ", "look."]
    request = requests[0]
    assert request.headers["x-api-key"] == "secret-key"
    body = json.loads(request.content)
    assert body["tools"] == [{"name": "get_node", "description": "Read a node.", "input_schema": TOOLS[0].parameters}]
    assert body["system"] == "sys" and body["stream"] is True


@pytest.mark.asyncio
async def test_anthropic_two_tool_use_blocks():
    completion, _, _ = await run(ANTHROPIC, [
        START,
        block_start(0, type="tool_use", id="t1", name="get_node", input={}),
        block_start(1, type="tool_use", id="t2", name="ping", input={}),
        block_delta(1, type="input_json_delta", partial_json=""),
        block_delta(0, type="input_json_delta", partial_json='{"id": 1}'),
        *message_end("tool_use"),
    ])
    assert completion.tool_calls == (
        model.ToolCall("t1", "get_node", '{"id": 1}'),
        model.ToolCall("t2", "ping", "{}"),
    )


@pytest.mark.asyncio
async def test_anthropic_max_tokens_is_output_limit_without_tool_calls():
    with pytest.raises(model.ProviderError) as caught:
        await run(ANTHROPIC, [
            START,
            block_start(0, type="tool_use", id="t1", name="get_node", input={}),
            block_delta(0, type="input_json_delta", partial_json='{"id'),
            *message_end("max_tokens", 99),
        ])
    assert caught.value.reason == "output_limit"
    assert caught.value.completion == model.ToolCompletion("", (), 31, 99, "length")


@pytest.mark.asyncio
async def test_anthropic_400_with_tools_is_tools_unsupported():
    with pytest.raises(model.ProviderError) as caught:
        await model.complete_with_tools(provider=ANTHROPIC, messages=MESSAGES, tools=TOOLS, max_tokens=512,
                                        transport=respond([], status=422))
    assert (caught.value.reason, caught.value.status) == ("tools_unsupported", 422)


@pytest.mark.asyncio
async def test_anthropic_message_conversion_merges_tool_results():
    _, _, requests = await run(ANTHROPIC, [START, *message_end("end_turn")], messages=TRANSCRIPT)
    body = json.loads(requests[0].content)
    assert body["system"] == "sys"
    assert body["messages"] == [
        {"role": "user", "content": "inspect"},
        {"role": "assistant", "content": [
            {"type": "text", "text": "Looking."},
            {"type": "tool_use", "id": "c1", "name": "get_node", "input": {"id": 1}},
            {"type": "tool_use", "id": "c2", "name": "get_node", "input": {}},
        ]},
        {"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": "c1", "content": "node one", "is_error": False},
            {"type": "tool_result", "tool_use_id": "c2", "content": "boom", "is_error": True},
        ]},
        {"role": "user", "content": "thanks"},
    ]


@pytest.mark.asyncio
async def test_anthropic_assistant_tool_call_without_text_has_only_tool_use_block():
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [{"id": "c1", "name": "ping", "arguments": "{}"}]},
        {"role": "tool", "tool_call_id": "c1", "content": "pong"},
    ]
    _, _, requests = await run(ANTHROPIC, [START, *message_end("end_turn")], messages=messages)
    sent = json.loads(requests[0].content)["messages"]
    assert sent[1]["content"] == [{"type": "tool_use", "id": "c1", "name": "ping", "input": {}}]
    assert sent[2]["content"][0]["type"] == "tool_result"


# -- tool_parameters -------------------------------------------------------------


class Endpoint(BaseModel):
    node_id: int = Field(ge=1, le=100, description="Node id")
    title: str | None = None


class Link(BaseModel):
    source: Endpoint
    targets: list[Endpoint]
    kind: str = Field(pattern="^(a|b)$")


def test_tool_parameters_inlines_refs_and_drops_titles():
    raw = Link.model_json_schema()
    assert "$defs" in raw and raw["title"] == "Link"
    cleaned = model.tool_parameters(raw)
    text = json.dumps(cleaned)
    assert "$ref" not in text and "$defs" not in text
    assert "Link" not in text and "Endpoint" not in text
    assert cleaned["required"] == ["source", "targets", "kind"]
    endpoint = cleaned["properties"]["source"]
    assert endpoint["properties"]["node_id"] == {
        "type": "integer", "minimum": 1, "maximum": 100, "description": "Node id"}
    # A property that is merely called "title" survives; its schema title does not.
    assert "title" in endpoint["properties"]
    assert cleaned["properties"]["targets"]["items"] == endpoint
    assert cleaned["properties"]["kind"]["pattern"] == "^(a|b)$"
    assert "anyOf" in endpoint["properties"]["title"]
    assert raw["properties"]["source"] == {"$ref": "#/$defs/Endpoint"}  # input untouched


def test_tool_parameters_survives_recursive_schemas():
    schema = {
        "$defs": {"Node": {"type": "object", "properties": {"child": {"$ref": "#/$defs/Node"}}}},
        "type": "object", "properties": {"root": {"$ref": "#/$defs/Node"}},
    }
    cleaned = model.tool_parameters(schema)
    assert cleaned["properties"]["root"]["properties"]["child"] == {"type": "object"}
    assert model.tool_parameters({"properties": {"x": {"$ref": "#/$defs/missing"}}}) == {
        "properties": {"x": {"type": "object"}}}


# -- connection test -------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("protocol", ["openai_compat", "anthropic"])
async def test_connection_reports_tool_support(protocol):
    requests = []
    accept_tools = True

    def handler(request):
        body = json.loads(request.content)
        requests.append(body)
        if "tools" in body and not accept_tools:
            return httpx.Response(400, json={})
        return httpx.Response(200, json={})

    options = {"base_url": "http://model.test/v1", "model": "m", "api_key": "k", "protocol": protocol,
               "transport": httpx.MockTransport(handler)}
    probe = await model.test_provider_connection(**options)
    assert probe["ok"] is True and probe["supports_tools"] is True
    tool = requests[1]["tools"][0]
    assert (tool["name"] if protocol == "anthropic" else tool["function"]["name"]) == "ping"
    assert "tools" not in requests[0]

    accept_tools = False
    probe = await model.test_provider_connection(**options)
    assert probe["ok"] is True and probe["supports_tools"] is False


@pytest.mark.asyncio
async def test_connection_tool_support_unknown_when_probe_cannot_run():
    def handler(request):
        if "tools" in json.loads(request.content):
            raise httpx.ConnectError("down")
        return httpx.Response(200, json={})

    options = {"base_url": "http://model.test/v1", "model": "m", "api_key": "k"}
    probe = await model.test_provider_connection(**options, transport=httpx.MockTransport(handler))
    assert probe["ok"] is True and probe["supports_tools"] is None

    probe = await model.test_provider_connection(
        **options, transport=httpx.MockTransport(lambda request: httpx.Response(401, json={})))
    assert probe["ok"] is False and probe["supports_tools"] is None


# -- thinking blocks, provider_blocks replay -------------------------------------


THINKING_STREAM = [
    START,
    block_start(0, type="thinking", thinking="", signature=""),
    block_delta(0, type="signature_delta", signature="sig-abc=="),
    {"type": "content_block_stop", "index": 0},
    block_start(1, type="redacted_thinking", data="opaque-data"),
    {"type": "content_block_stop", "index": 1},
    block_start(2, type="thinking", thinking=""),
    block_delta(2, type="thinking_delta", thinking="Plan: "),
    block_delta(2, type="thinking_delta", thinking="inspect."),
    block_delta(2, type="signature_delta", signature="sig-"),
    block_delta(2, type="signature_delta", signature="two"),
    block_start(3, type="text", text=""),
    block_delta(3, type="text_delta", text="Looking."),
    block_start(4, type="tool_use", id="t1", name="get_node", input={}),
    block_delta(4, type="input_json_delta", partial_json='{"id": 1}'),
    block_start(5, type="mystery", payload={"k": 1}),
    block_start(6, type="tool_use", id="t2", name="ping", input={}),
    block_delta(6, type="input_json_delta", partial_json=""),
    *message_end("tool_use"),
]


@pytest.mark.asyncio
async def test_anthropic_stream_captures_every_block_in_order():
    completion, seen, _ = await run(ANTHROPIC, THINKING_STREAM)
    assert completion.assistant_blocks == (
        {"type": "thinking", "thinking": "", "signature": "sig-abc=="},
        {"type": "redacted_thinking", "data": "opaque-data"},
        {"type": "thinking", "thinking": "Plan: inspect.", "signature": "sig-two"},
        {"type": "text", "text": "Looking."},
        {"type": "tool_use", "id": "t1", "name": "get_node", "input": {"id": 1}},
        {"type": "mystery", "payload": {"k": 1}},
        {"type": "tool_use", "id": "t2", "name": "ping", "input": {}},
    )
    assert completion.tool_calls == (
        model.ToolCall("t1", "get_node", '{"id": 1}'), model.ToolCall("t2", "ping", "{}"))
    assert completion.text == "Looking." and seen == ["Looking."]


@pytest.mark.asyncio
async def test_openai_has_no_assistant_blocks():
    completion, _, _ = await run(OPENAI, [oai({"content": "x"}, finish="stop")])
    assert completion.assistant_blocks == ()


@pytest.mark.asyncio
async def test_anthropic_replays_provider_blocks_verbatim():
    first, _, _ = await run(ANTHROPIC, THINKING_STREAM)
    blocks = list(first.assistant_blocks)
    messages = [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": first.text, "provider_blocks": blocks, "tool_calls": [
            {"id": call.id, "name": call.name, "arguments": call.arguments} for call in first.tool_calls]},
        {"role": "tool", "tool_call_id": "t1", "content": "one"},
        {"role": "tool", "tool_call_id": "t2", "content": "two"},
    ]
    _, _, requests = await run(ANTHROPIC, [START, *message_end("end_turn")], messages=messages)
    sent = json.loads(requests[0].content)["messages"]
    assert sent[1] == {"role": "assistant", "content": blocks}
    assert sent[1]["content"][0] == {"type": "thinking", "thinking": "", "signature": "sig-abc=="}
    assert sent[1]["content"][1] == {"type": "redacted_thinking", "data": "opaque-data"}
    assert [part["tool_use_id"] for part in sent[2]["content"]] == ["t1", "t2"]
    assert len(sent) == 3


@pytest.mark.asyncio
async def test_openai_ignores_provider_blocks():
    messages = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "hm", "provider_blocks": [{"type": "thinking", "thinking": "", "signature": "s"}]},
    ]
    _, _, requests = await run(OPENAI, [oai({"content": "x"}, finish="stop")], messages=messages)
    assert json.loads(requests[0].content)["messages"][1] == {"role": "assistant", "content": "hm"}


# -- tool_choice, progress, accumulation, caching, timeouts ----------------------


@pytest.mark.asyncio
async def test_tool_choice_none_keeps_tools_in_both_protocols():
    for provider, expected in ((OPENAI, "none"), (ANTHROPIC, {"type": "none"})):
        requests = []
        await model.complete_with_tools(
            provider=provider, messages=MESSAGES, tools=TOOLS, max_tokens=512, tool_choice="none",
            transport=respond([START, *message_end("end_turn")] if provider is ANTHROPIC else [oai({"content": "x"}, finish="stop")],
                              requests=requests, done=provider is OPENAI))
        body = json.loads(requests[0].content)
        assert body["tool_choice"] == expected and len(body["tools"]) == 1
    _, _, requests = await run(ANTHROPIC, [START, *message_end("end_turn")])
    assert "tool_choice" not in json.loads(requests[0].content)


@pytest.mark.asyncio
async def test_on_progress_counts_text_arguments_and_thinking():
    sizes = []
    await model.complete_with_tools(
        provider=ANTHROPIC, messages=MESSAGES, tools=TOOLS, max_tokens=512, on_progress=sizes.append,
        transport=respond(THINKING_STREAM, done=False))
    # thinking 6 + 8, signatures 9 + 4 + 3, text 8, arguments 9
    assert sorted(sizes) == sorted([6, 8, 9, 4, 3, 8, 9])
    sizes.clear()
    await model.complete_with_tools(
        provider=OPENAI, messages=MESSAGES, tools=TOOLS, max_tokens=512, on_progress=sizes.append,
        transport=respond([oai({"content": "abc"}), oai(oai_call(0, id="a", name="get_node", arguments='{"id":1}'))]))
    assert sizes == [3, 8]


@pytest.mark.asyncio
async def test_openai_same_index_different_id_makes_two_calls():
    completion, _, _ = await run(OPENAI, [
        oai(oai_call(0, id="a", name="get_node", arguments='{"id":1}')),
        oai(oai_call(0, id="b", name="get_node", arguments='{"id":2}')),
        oai({}, finish="tool_calls"),
    ])
    assert completion.tool_calls == (
        model.ToolCall("a", "get_node", '{"id":1}'), model.ToolCall("b", "get_node", '{"id":2}'))


@pytest.mark.asyncio
async def test_openai_missing_index_splits_by_id_and_appends_to_last():
    def piece(id=None, name=None, arguments=None):
        function = {key: value for key, value in (("name", name), ("arguments", arguments)) if value is not None}
        return oai({"tool_calls": [{**({"id": id} if id else {}), "function": function}]})

    completion, _, _ = await run(OPENAI, [
        piece("a", "get_node", '{"id":'), piece("b", "ping", ""), piece("a", arguments="1}"),
        piece(arguments="{}"), oai({}, finish="tool_calls"),
    ])
    assert completion.tool_calls == (
        model.ToolCall("a", "get_node", '{"id":1}'), model.ToolCall("b", "ping", "{}"))


def test_output_chars_counts_text_and_arguments():
    completion = model.ToolCompletion("abcd", (model.ToolCall("a", "x", "12345"), model.ToolCall("b", "y", "{}")), None, None, "stop")
    assert model.output_chars(completion) == 4 + 5 + 2


@pytest.mark.asyncio
async def test_cache_control_only_for_direct_anthropic_preset():
    direct = model.configured_provider("https://api.anthropic.com/v1", "claude-sonnet-5-5", "k", protocol="anthropic")
    assert direct.preset is not None and direct.preset.id == "anthropic"
    stream = [START, *message_end("end_turn")]
    _, _, requests = await run(direct, stream)
    assert json.loads(requests[0].content)["cache_control"] == {"type": "ephemeral"}
    _, _, requests = await run(ANTHROPIC, stream)
    assert "cache_control" not in json.loads(requests[0].content)
    routed = model.configured_provider("https://openrouter.ai/api/v1", "m", "k", protocol="anthropic")
    assert routed.preset is not None and routed.preset.id != "anthropic"
    _, _, requests = await run(routed, stream)
    assert "cache_control" not in json.loads(requests[0].content)
    _, _, requests = await run(OPENAI, [oai({"content": "x"}, finish="stop")])
    assert "cache_control" not in json.loads(requests[0].content)


@pytest.mark.asyncio
async def test_tool_streams_use_the_long_read_timeout():
    assert model.TOOL_READ_TIMEOUT_SECONDS == 180.0 > model.READ_TIMEOUT_SECONDS
    _, _, requests = await run(OPENAI, [oai({"content": "x"}, finish="stop")])
    assert requests[0].extensions["timeout"]["read"] == model.TOOL_READ_TIMEOUT_SECONDS
    _, _, requests = await run(ANTHROPIC, [START, *message_end("end_turn")])
    assert requests[0].extensions["timeout"]["read"] == model.TOOL_READ_TIMEOUT_SECONDS
