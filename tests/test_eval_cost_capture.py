"""Cached-token accounting in the provider adapters.

The two providers report the same fact in opposite directions: OpenAI's
`prompt_tokens` INCLUDES the cached prefix, Anthropic's `input_tokens` excludes
it. Both adapters normalise to one shape so a single pricing table can serve
both — and getting the direction wrong is silent, producing a bill that is
wrong by exactly the cached amount with nothing to notice it.

This lives apart from tests/test_eval_adapters.py because that module stubs out
both turn functions for every test in the file; these have to call the real
ones.
"""

from types import SimpleNamespace

from eval import runner as E
from tests.stubs import const


def openai_response(
    prompt_tokens: int, completion_tokens: int = 5, cached: int | None = None, written: int | None = None
) -> SimpleNamespace:
    usage = SimpleNamespace(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens)
    if cached is not None:
        usage.prompt_tokens_details = SimpleNamespace(cached_tokens=cached)
    if written is not None:
        usage.prompt_tokens_details = SimpleNamespace(cached_tokens=cached or 0, cache_write_tokens=written)
    msg = SimpleNamespace(content="ok", tool_calls=None)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")], usage=usage)


def anthropic_response(input_tokens: int, output_tokens: int = 5, cache_read: int | None = None) -> SimpleNamespace:
    usage = SimpleNamespace(input_tokens=input_tokens, output_tokens=output_tokens)
    if cache_read is not None:
        usage.cache_read_input_tokens = cache_read
    return SimpleNamespace(content=[], usage=usage, stop_reason="end_turn")


def client_returning(response: SimpleNamespace, provider: str) -> SimpleNamespace:
    if provider == "openai":
        return SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=const(response))))
    return SimpleNamespace(messages=SimpleNamespace(create=const(response)))


def test_openai_cached_tokens_are_subtracted_from_the_full_price_bucket() -> None:
    """OpenAI's prompt_tokens INCLUDES the cached prefix. Not subtracting would
    bill the same tokens twice — once at full price and once at the discount."""
    E._OUTPUT_CAP_PARAM.clear()
    turn = E.openai_turn(client_returning(openai_response(1000, cached=800), "openai"), "m", None, [], [])

    assert turn["tokens"] == {"input": 200, "cached_input": 800, "output": 5, "cache_write": 0}


def test_anthropic_cached_tokens_are_not_subtracted() -> None:
    """Anthropic's input_tokens is already the uncached remainder. Subtracting
    here — the mirror of the OpenAI bug — would under-count the bill."""
    turn = E.anthropic_turn(client_returning(anthropic_response(200, cache_read=800), "anthropic"), "m", None, [], [])

    assert turn["tokens"] == {"input": 200, "cached_input": 800, "output": 5, "cache_write": 0}


def test_both_providers_normalise_to_the_same_shape() -> None:
    """Same real usage, opposite wire conventions, identical buckets out — this
    is what lets one pricing table serve both."""
    E._OUTPUT_CAP_PARAM.clear()
    openai = E.openai_turn(client_returning(openai_response(1000, cached=800), "openai"), "m", None, [], [])
    anthropic = E.anthropic_turn(
        client_returning(anthropic_response(200, cache_read=800), "anthropic"), "m", None, [], []
    )

    assert openai["tokens"] == anthropic["tokens"]


def test_a_provider_reporting_no_cache_detail_bills_everything_at_full_price() -> None:
    """Third-party OpenAI-compatible endpoints omit the field entirely."""
    E._OUTPUT_CAP_PARAM.clear()
    turn = E.openai_turn(client_returning(openai_response(300), "openai"), "m", None, [], [])
    assert turn["tokens"] == {"input": 300, "cached_input": 0, "output": 5, "cache_write": 0}

    turn = E.anthropic_turn(client_returning(anthropic_response(300), "anthropic"), "m", None, [], [])
    assert turn["tokens"] == {"input": 300, "cached_input": 0, "output": 5, "cache_write": 0}


def test_openai_cache_writes_get_their_own_bucket() -> None:
    """Measured on gpt-6-luna: a cold call reports 2410 of 2413 prompt tokens as
    `cache_write_tokens`, and they are inside `prompt_tokens`. Leaving them in
    `input` prices them at the input rate, 20% under what they are billed."""
    E._OUTPUT_CAP_PARAM.clear()
    turn = E.openai_turn(client_returning(openai_response(2413, written=2410), "openai"), "m", None, [], [])

    assert turn["tokens"] == {"input": 3, "cached_input": 0, "output": 5, "cache_write": 2410}


def _tool_call_response(**extra: object) -> SimpleNamespace:
    call = SimpleNamespace(id="c1", function=SimpleNamespace(name="t", arguments="{}"), **extra)
    msg = SimpleNamespace(content=None, tool_calls=[call])
    usage = SimpleNamespace(prompt_tokens=10, completion_tokens=5)
    return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="tool_calls")], usage=usage)


def test_gemini_thought_signatures_go_back_with_their_tool_call() -> None:
    """Gemini 3 refuses the next request with HTTP 400 when a call comes back
    without the signature it was given."""
    E._OUTPUT_CAP_PARAM.clear()
    extra = {"google": {"thought_signature": "sig"}}
    turn = E.openai_turn(client_returning(_tool_call_response(extra_content=extra), "openai"), "m", None, [], [])

    assert turn["assistant_message"]["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}, "extra_content": extra}
    ]


def test_a_tool_call_without_extra_content_goes_back_without_it() -> None:
    E._OUTPUT_CAP_PARAM.clear()
    turn = E.openai_turn(client_returning(_tool_call_response(), "openai"), "m", None, [], [])

    assert turn["assistant_message"]["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "t", "arguments": "{}"}}
    ]
