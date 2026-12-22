"""Short item ids in the library chat: what the tools show, how a marker is
matched back to an item, and what happens when two items could be meant."""

from __future__ import annotations

import json

import pytest

from merlin.services import chat, library

# The id a local model miscopied, and the ways it wrote it.
TGS = "4e79a600-aedf-4770-8815-990290f8bd06"
OTHER = "b2f78759-231b-4096-91b2-225b618a9b77"
# Two items sharing their first 8 characters.
TWIN_A = "aaaaaaaa-1111-4111-8111-111111111111"
TWIN_B = "aaaaaaaa-2222-4222-8222-222222222222"


class _Ctx:
    def __init__(self, deps=None):
        self.deps = deps or chat.ChatDeps()


def _items(body: str, part_type: str) -> set[str]:
    return {
        c["item_id"]
        for line in body.splitlines()
        if line.startswith("data: {")
        and (part := json.loads(line[len("data: ") :]))["type"] == part_type
        for c in part["data"]["items"]
    }


def _answer(monkeypatch, text: str) -> None:
    from pydantic_ai.models.function import FunctionModel

    async def stream(_messages, _info):
        yield text

    model = FunctionModel(stream_function=stream)
    monkeypatch.setattr("merlin.services.chat.build_chat_model", lambda: model)


def _user(text: str) -> dict:
    return {"id": text, "role": "user", "parts": [{"type": "text", "text": text}]}


def _follow_up(*earlier_parts: dict) -> dict:
    """A second question, after an answer made of `earlier_parts`."""
    return {
        "id": "conv-short",
        "trigger": "submit-message",
        "messages": [
            _user("first"),
            {"id": "a1", "role": "assistant", "parts": list(earlier_parts)},
            _user("second"),
        ],
    }


def _sources(*ids: str, part_type: str = "data-citations") -> dict:
    items = [
        {"item_id": i, "title": "T", "source_type": "youtube", "snippet": ""}
        for i in ids
    ]
    return {"type": part_type, "data": {"items": items}}


@pytest.mark.parametrize(
    "ref",
    [
        TGS,
        TGS.upper(),
        "4e79a600",
        "4e79a600-...",
        "4e79a600-aedf",
        "4e79a600-aad",
        "4e79a600-aadf-4770-8815-990290f8bd06",
        "[#4e79a600]",
    ],
)
def test_match_tolerates_shortened_and_miscopied_ids(ref):
    assert library.match_item_id(ref, [OTHER, TGS]) == TGS


def test_match_refuses_unknown_short_and_ambiguous_ids():
    assert library.match_item_id("deadbeef", [TGS]) is None
    assert library.match_item_id("4e79a60", [TGS]) is None
    twins = [TWIN_A, TWIN_B]
    assert library.match_item_id("aaaaaaaa", twins) is None
    assert library.match_item_id("aaaaaaaa-3333", twins) is None
    assert library.match_item_id("aaaaaaaa-2222", twins) == TWIN_B


def test_short_ids_grow_on_a_collision(make_item):
    for i in (TGS, TWIN_A, TWIN_B):
        make_item(id=i, source_id=i)
    assert library.short_ids([TGS, TWIN_A, TWIN_B]) == {
        TGS: "4e79a600",
        TWIN_A: "aaaaaaaa-1111",
        TWIN_B: "aaaaaaaa-2222",
    }
    # The twin counts even when it isn't among the results being shown.
    assert library.short_ids([TWIN_A]) == {TWIN_A: "aaaaaaaa-1111"}


def test_tools_show_and_accept_short_ids(make_item):
    from merlin.rag import agent

    make_item(id=TGS, title="Moat guide", summary="moat", raw_content="the moat")
    outputs = [
        agent.search_library(_Ctx(), "moat"),
        agent.search_library(_Ctx(), "moat", include_summaries=True),
        agent.browse_library(_Ctx(), search="moat"),
    ]
    for tool, args in (
        (agent.get_item, ("4e79a600",)),
        (agent.get_items, (["4e79a600", TGS],)),
        (agent.search_transcript, ("4e79a600", "moat")),
    ):
        ctx = _Ctx()
        outputs.append(tool(ctx, *args))
        assert set(ctx.deps.cited) == {TGS}
    for out in outputs:
        assert "4e79a600" in out and TGS not in out
    assert "never fetched" in agent.get_comments(_Ctx(), "4e79a600")


@pytest.mark.parametrize(
    "marker", ["[#4e79a600]", "[#4e79a600-...]", "[#4e79a600-aad... ]", "[#4e79a600…]"]
)
def test_answer_can_cite_an_earlier_turns_source(
    client, monkeypatch, make_item, marker
):
    """No tool ran this turn; the source was only retrieved by the first one."""
    make_item(id=TGS)
    _answer(monkeypatch, f"As TGS said {marker}.")
    body = _follow_up(_sources(TGS), _sources(OTHER, part_type="data-sources-viewed"))
    resp = client.post("/api/chat", json=body)
    assert _items(resp.text, "data-citations") == {TGS}
    # Uncited earlier items aren't listed again under this answer.
    assert _items(resp.text, "data-sources-viewed") == set()


def test_uncited_follow_up_lists_no_earlier_sources(client, monkeypatch, make_item):
    make_item(id=TGS)
    _answer(monkeypatch, "You're welcome.")
    resp = client.post("/api/chat", json=_follow_up(_sources(TGS)))
    assert _items(resp.text, "data-citations") == set()


def test_ambiguous_marker_is_checked_against_the_whole_conversation(
    client, monkeypatch, make_item
):
    make_item(id=TWIN_A, source_id="a")
    make_item(id=TWIN_B, source_id="b")
    earlier = (_sources(TWIN_A), _sources(TWIN_B, part_type="data-sources-viewed"))

    _answer(monkeypatch, "Unclear [#aaaaaaaa].")
    resp = client.post("/api/chat", json=_follow_up(*earlier))
    assert _items(resp.text, "data-citations") == set()

    _answer(monkeypatch, "Clear [#aaaaaaaa-2222].")
    resp = client.post("/api/chat", json=_follow_up(*earlier))
    assert _items(resp.text, "data-citations") == {TWIN_B}


def test_conversation_items_reads_back_listed_items(make_item):
    """`browse_library` results aren't saved as sources, only in its output."""
    from merlin.rag import agent

    make_item(id=TGS, title="Moat guide")
    out = agent.browse_library(_Ctx())
    tool = {"type": "tool-browse_library", "output": out + "\n[deadbeef] Gone"}
    known = chat.conversation_items([{"role": "assistant", "parts": [tool]}])
    assert set(known) == {TGS} and known[TGS]["title"] == "Moat guide"
    assert chat.conversation_items(None) == {}
    # A user can't smuggle one in by typing it.
    assert chat.conversation_items([{"role": "user", "parts": [tool]}]) == {}
