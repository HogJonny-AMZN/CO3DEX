#!/usr/bin/env python3
"""Run the editorial pipeline's narrow steps on a local model (Ollama) instead of a paid one.

Usage::

    python local.py reader <draft> --output report.md                       # devblog pass 4, a cold read
    python local.py rhythm <draft> --output draft.rhythm.md                 # Layer 5, paragraph breaks only
    python local.py scorecard <draft> --baselines BASELINES.md --output scorecard.md    # Layer 8

One small job at a time, with the text in the prompt and a time limit. The result is a first draft: the
coordinator checks it. The draft itself is never written to. For ``rhythm`` the model only names break points;
this script makes the breaks and refuses the result if a single word changed. Only a loopback address is
accepted, so a draft never leaves the machine. Standard library only.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import urlparse

import measure

MODEL = "qwen3.8:27b"
HOST = "http://127.0.0.1:11434"
CONTEXT = 32768
TIMEOUT = 600
NEEDED_MIB = 20000  # free graphics memory the default model wants; below it Ollama spills to the CPU and crawls
SKILLS = Path(__file__).resolve().parents[2]
READER_BRIEF = SKILLS / "devblog" / "references" / "passes" / "4-fresh-reader.md"
SCORECARD_BRIEF = SKILLS / "edit" / "references" / "layers" / "8-scorecard.md"
STOP_SLOP = SKILLS / "stop-slop" / "SKILL.md"
SENTENCE_GAP = re.compile(r"(?<=[.!?])\s+(?=[A-Z\"'“‘])")
BREAKS_SCHEMA = {
    "type": "object",
    "properties": {
        "breaks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"paragraph": {"type": "integer"}, "after_sentence": {"type": "integer"}},
                "required": ["paragraph", "after_sentence"],
            },
        }
    },
    "required": ["breaks"],
}


# ----------------------------------------------------------------------------------------------------------------------
class LocalError(RuntimeError):
    """The local step could not be done; the coordinator runs it on its usual model."""


# ----------------------------------------------------------------------------------------------------------------------
def check_host(host: str) -> str:
    if urlparse(host).hostname not in ("127.0.0.1", "localhost", "::1"):
        raise LocalError(f"{host} is not this machine; drafts stay local")
    return host.rstrip("/")


# ----------------------------------------------------------------------------------------------------------------------
def free_graphics_mib() -> int | None:
    """Free memory on the emptiest NVIDIA card, or None when it cannot be read."""
    try:
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout
        return max(int(line) for line in out.split())
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


# ----------------------------------------------------------------------------------------------------------------------
def _request(url: str, payload: dict | None, timeout: float) -> dict:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode("utf-8"))
    except TimeoutError as error:
        raise LocalError(f"no answer within {timeout:.0f} s") from error
    except (urllib.error.URLError, OSError, ValueError) as error:
        raise LocalError(f"Ollama at {url}: {error}") from error


# ----------------------------------------------------------------------------------------------------------------------
def check_room(host: str, model: str) -> None:
    """Refuse to start on a full card, unless the model is already loaded."""
    loaded = [m.get("name") for m in _request(f"{host}/api/ps", None, 15).get("models", [])]
    free = free_graphics_mib()
    if model not in loaded and free is not None and free < NEEDED_MIB:
        raise LocalError(f"only {free} MiB of graphics memory free, {NEEDED_MIB} wanted; close what holds it, or --force")


# ----------------------------------------------------------------------------------------------------------------------
def ask(host: str, model: str, system: str, user: str, timeout: float, schema: dict | None = None) -> str:
    payload = {
        "model": model,
        "stream": False,
        "think": "low",
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "options": {"num_ctx": CONTEXT, "temperature": 0.3},
    }
    if schema:
        payload["format"] = schema
    reply = _request(f"{host}/api/chat", payload, timeout)
    text = (reply.get("message") or {}).get("content", "").strip()
    if not text:
        raise LocalError("the model returned nothing")
    if reply.get("done_reason") == "length":
        raise LocalError("the answer was cut off at the context limit")
    return text


# ----------------------------------------------------------------------------------------------------------------------
def sentences(paragraph: str) -> list[str]:
    return SENTENCE_GAP.split(paragraph)


# ----------------------------------------------------------------------------------------------------------------------
def rhythm_prompt(markdown: str) -> str:
    """Every paragraph with its word count; the ones long enough to break, sentence by sentence."""
    out = []
    for i, p in enumerate(measure.paragraphs(measure.body_text(markdown)), start=1):
        out.append(f"[paragraph {i}, {len(p.split())} words]")
        parts = sentences(p)
        out += [f"  ({n}) {s}" for n, s in enumerate(parts, start=1)] if len(parts) > 1 else [f"  {p}"]
    return "\n".join(out)


# ----------------------------------------------------------------------------------------------------------------------
def apply_breaks(markdown: str, breaks: list[dict]) -> tuple[str, int, int]:
    """(the draft with the breaks made, how many were made, how many were refused). No word can change."""
    paras = measure.paragraphs(measure.body_text(markdown))
    wanted: dict[int, set[int]] = {}
    for b in breaks:
        wanted.setdefault(b["paragraph"], set()).add(b["after_sentence"])
    text, made, refused = markdown, 0, 0
    for number, places in wanted.items():
        if not 1 <= number <= len(paras) or text.count(paras[number - 1]) != 1:
            refused += len(places)
            continue
        paragraph = paras[number - 1]
        gaps = list(SENTENCE_GAP.finditer(paragraph))
        good = sorted(n for n in places if 1 <= n <= len(gaps))
        refused += len(places) - len(good)
        broken = paragraph
        for n in reversed(good):
            broken = broken[: gaps[n - 1].start()] + "\n\n" + broken[gaps[n - 1].end() :]
        text = text.replace(paragraph, broken)
        made += len(good)
    if measure.words_fingerprint(text) != measure.words_fingerprint(markdown):
        raise LocalError("the words changed; result refused")
    return text, made, refused


# ----------------------------------------------------------------------------------------------------------------------
def run_reader(markdown: str, call) -> str:
    system = (
        READER_BRIEF.read_text(encoding="utf-8")
        + "\n\nFor this run you have only the draft: there is no AUDIENCE.md and no ledger, so leave out the section "
        "on repeats. Your reply IS the Markdown report. Quote word for word. If nothing lost you, say so."
    )
    return call(system, markdown)


# ----------------------------------------------------------------------------------------------------------------------
def run_rhythm(markdown: str, call) -> tuple[str, int, int]:
    found = measure.rhythm(markdown)
    system = (
        "You place paragraph breaks in a finished essay. You never change, add or remove a word. Break a long "
        "paragraph where the thought already turns, or to let a short closing sentence stand alone after a heavy "
        "build. Use few breaks: isolating every punch kills the effect. Leave short paragraphs alone. An empty list "
        "is a good answer when the rhythm already works. Reply in JSON: the paragraph number, and the number of the "
        "sentence the break comes after."
    )
    user = (
        f"Flat runs of long paragraphs: {found.flat_runs or 'none'}\n"
        f"Paragraphs whose short last sentence may deserve its own line: {found.isolation_candidates or 'none'}\n\n"
        + rhythm_prompt(markdown)
    )
    try:
        breaks = json.loads(call(system, user, BREAKS_SCHEMA))["breaks"]
        return apply_breaks(markdown, breaks)
    except (ValueError, KeyError, TypeError) as error:
        raise LocalError(f"the model's break list could not be read: {error}") from error


# ----------------------------------------------------------------------------------------------------------------------
def run_scorecard(markdown: str, baselines_md: str, call) -> str:
    numbers = "\n".join(f"{k}: {v}" for k, v in vars(measure.scorecard(markdown)).items())
    table = measure.draft_report(markdown, measure.parse_ranges(baselines_md))
    system = (
        SCORECARD_BRIEF.read_text(encoding="utf-8")
        + "\n\nThe stop-slop rubric:\n\n"
        + STOP_SLOP.read_text(encoding="utf-8")
        + "\n\nFor this run there is no plan file, so write 'first round' under History. Your reply IS the Markdown "
        "scorecard. Cite the measured numbers exactly as given and never estimate one."
    )
    return call(system, f"Measured:\n{numbers}\n\n{table}\n\nThe draft:\n\n{markdown}")


# ----------------------------------------------------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=("reader", "rhythm", "scorecard"))
    parser.add_argument("draft", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--baselines", type=Path)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--timeout", type=float, default=TIMEOUT, help="seconds")
    parser.add_argument("--force", action="store_true", help="run even when the graphics card is nearly full")
    args = parser.parse_args(argv)
    if args.output.resolve() == args.draft.resolve():
        parser.error("--output must not be the draft")
    if args.step == "scorecard" and not args.baselines:
        parser.error("scorecard needs --baselines")

    started = time.monotonic()
    note = ""
    try:
        host = check_host(args.host)
        markdown = args.draft.read_text(encoding="utf-8")
        if not args.force:
            check_room(host, args.model)

        def call(system: str, user: str, schema: dict | None = None) -> str:
            return ask(host, args.model, system, user, args.timeout, schema)

        if args.step == "reader":
            result = run_reader(markdown, call)
        elif args.step == "rhythm":
            result, made, refused = run_rhythm(markdown, call)
            note = f"\tbreaks {made}\trefused {refused}\tfingerprint unchanged"
        else:
            result = run_scorecard(markdown, args.baselines.read_text(encoding="utf-8"), call)
        args.output.write_text(result.rstrip("\n") + "\n", encoding="utf-8", newline="\n")
    except (LocalError, OSError) as error:
        print(f"local {args.step} not done: {error}", file=sys.stderr)
        return 1
    print(f"{args.output}\t{args.model}\t{time.monotonic() - started:.0f} s{note}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
