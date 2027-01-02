"""Tests for local.py, the editorial pipeline's local-model steps. No model is called."""

from __future__ import annotations

import json

import pytest

import local
import measure

DRAFT = """---
title: "A post"
---

The first paragraph is one thought. It turns here. It lands.

## A heading. With a stop.

- a list item. Not prose.

A second paragraph, said once. Then again... and it keeps going. "Done," he said.
"""


def breaks(*pairs):
    return [{"paragraph": p, "after_sentence": s} for p, s in pairs]


def test_breaks_are_made_and_no_word_changes():
    text, made, refused = local.apply_breaks(DRAFT, breaks((1, 2), (2, 1)))
    assert (made, refused) == (2, 0)
    assert "It turns here.\n\nIt lands." in text
    assert "said once.\n\nThen again... and it keeps going." in text
    assert measure.words_fingerprint(text) == measure.words_fingerprint(DRAFT)


def test_two_breaks_in_one_paragraph():
    text, made, _ = local.apply_breaks(DRAFT, breaks((1, 1), (1, 2)))
    assert made == 2
    assert "one thought.\n\nIt turns here.\n\nIt lands." in text


def test_impossible_breaks_are_refused():
    text, made, refused = local.apply_breaks(DRAFT, breaks((9, 1), (1, 3), (1, 0), (0, 1)))
    assert (text, made, refused) == (DRAFT, 0, 4)


def test_a_paragraph_that_appears_twice_is_left_alone():
    twice = "Same words. Here again.\n\nSame words. Here again.\n"
    assert local.apply_breaks(twice, breaks((1, 1))) == (twice, 0, 1)


def test_changed_words_are_refused(monkeypatch):
    prints = iter(["before", "after"])
    monkeypatch.setattr(measure, "words_fingerprint", lambda _: next(prints))
    with pytest.raises(local.LocalError, match="words changed"):
        local.apply_breaks(DRAFT, breaks((1, 1)))


@pytest.mark.parametrize("reply", ["not json", "{}", '{"breaks": [{}]}', '{"breaks": null}'])
def test_an_unreadable_break_list_is_an_error(reply):
    with pytest.raises(local.LocalError, match="could not be read"):
        local.run_rhythm(DRAFT, lambda *_: reply)


@pytest.mark.parametrize("host", ["http://example.com:11434", "http://192.168.1.4:11434", "http://127.0.0.1.example.com"])
def test_only_this_machine_is_accepted(host):
    with pytest.raises(local.LocalError, match="not this machine"):
        local.check_host(host)


def test_a_full_card_is_refused_unless_the_model_is_loaded(monkeypatch):
    monkeypatch.setattr(local, "free_graphics_mib", lambda: 3000)
    monkeypatch.setattr(local, "_request", lambda *_: {"models": []})
    with pytest.raises(local.LocalError, match="3000 MiB"):
        local.check_room(local.HOST, "m")
    monkeypatch.setattr(local, "_request", lambda *_: {"models": [{"name": "m"}]})
    local.check_room(local.HOST, "m")


@pytest.mark.parametrize(
    ("reply", "message"),
    [({"message": {"content": " "}}, "nothing"), ({"message": {"content": "x"}, "done_reason": "length"}, "cut off")],
)
def test_empty_and_cut_answers_are_errors(monkeypatch, reply, message):
    monkeypatch.setattr(local, "_request", lambda *_: reply)
    with pytest.raises(local.LocalError, match=message):
        local.ask(local.HOST, "m", "s", "u", 1)


def test_the_scorecard_is_given_the_measured_numbers():
    ranges = {"body_words": [1, 2, 3, 4]}
    seen = {}

    def call(system, user):
        seen["user"] = user
        return "ok"

    assert local.run_scorecard(DRAFT, f"<!-- ranges: {json.dumps(ranges)} -->", call) == "ok"
    assert "ai_vocabulary: 0" in seen["user"]
    assert "| body_words |" in seen["user"]


def test_the_draft_is_never_the_output(tmp_path):
    draft = tmp_path / "d.md"
    draft.write_text(DRAFT, encoding="utf-8")
    with pytest.raises(SystemExit):
        local.main(["reader", str(draft), "--output", str(draft)])


def test_a_failure_exits_1_and_writes_nothing(tmp_path, monkeypatch, capsys):
    draft, out = tmp_path / "d.md", tmp_path / "o.md"
    draft.write_text(DRAFT, encoding="utf-8")

    def refuse(*_):
        raise local.LocalError("no room")

    monkeypatch.setattr(local, "check_room", refuse)
    assert local.main(["reader", str(draft), "--output", str(out)]) == 1
    assert not out.exists()
    assert "no room" in capsys.readouterr().err
