"""Unfinished sentences and false starts, cut at word level.

Silence and filler cuts only remove pauses. People also start a sentence, drop it and start again:
    "so what we need to - so the main thing is ..."      (restart: the same words said again)
    "I think the the problem is ..."                      (stutter)
    "and then we basi- we just render it"                 (cut-off word)
    "the reason this works is because the. Okay, look."   (abandoned clause, then a new sentence)
Those words are removed, keeping the finished version. The editor LLM adds the ones that need judgement;
everything is checked against the actual words and timings before anything is cut."""
from __future__ import annotations

import re
from typing import Callable

from .cuts import flatten_words, norm

# a sentence practically never ends on these words: stopping on one (then pausing and starting a new
# sentence) means the speaker abandoned it
FUNC_END = set("""a an the to of and or but so because than if when while with for from in on at by into about as
my our your their his her its we're you're they're i'm we you they gonna wanna gotta should could would can will
must might is are was were been being""".split()) | {
    # Hinglish / Hindi in Roman letters
    "ki", "ka", "ke", "ko", "se", "aur", "toh", "jo", "ye", "yeh", "mein", "par"}
STUTTER_OK = set("i the a an we so and to it this that you is my our in of for on but if what how".split())
NEW_START = set("so anyway anyways okay ok actually basically now well look see listen right alright".split())
_END = re.compile(r"[.?!…]\s*$")
_CUTOFF = re.compile(r"[-–—]\s*$")


def _ends_sentence(w: dict) -> bool:
    return bool(_END.search(w["w"].strip()))


def detect(transcript: dict, llm_items: list[dict] | None = None, skip_segments: set[int] | None = None,
           log: Callable[[str], None] | None = None) -> list[dict]:
    words = flatten_words(transcript)
    skip_segments = skip_segments or set()
    n = len(words)
    nw = [norm(w["w"]) for w in words]
    found: list[tuple[int, int, str]] = []  # (first word index, end word index exclusive, why)

    def add(i: int, j: int, why: str) -> None:
        if j <= i or j > n:
            return
        if any(words[k]["seg"] in skip_segments for k in range(i, j)):
            return
        if j - i > 14 or words[j - 1]["e"] - words[i]["s"] > 7.0:  # too long to be a false start
            return
        found.append((i, j, why))

    # 1) cut-off words: "basi-", "wh—"
    for i, w in enumerate(words):
        raw = w["w"].strip()
        if _CUTOFF.search(raw) and 0 < len(nw[i]) <= 7 and i + 1 < n:
            add(i, i + 1, "cut-off word")

    # 2) restarts: the same 2-4 words said again within a few seconds (keep the later, finished take)
    i = 0
    while i < n:
        hit = None
        for k in (4, 3, 2):
            if i + k > n or not all(nw[i:i + k]):
                continue
            for j in range(i + k, min(n - k + 1, i + 15)):
                if words[j]["s"] - words[i]["s"] > 5.0:
                    break
                if nw[j:j + k] == nw[i:i + k]:
                    tail = j - (i + k)  # words said after the repeated part in the first attempt
                    # "you can do this, you can do that" is a parallel list, not a restart
                    parallel = tail >= 1 and any(words[q]["w"].strip().endswith((",", ";", ":"))
                                                 for q in range(max(0, i - 1), j))
                    long_tail = tail > 4 and nw[j - 1] not in FUNC_END
                    crosses = any(_ends_sentence(words[q]) for q in range(i, j - 1))  # two separate sentences
                    if not parallel and not long_tail and not crosses:
                        hit = j
                    break
            if hit:
                break
        if hit:
            add(i, hit, "restart")
            i = hit
            continue
        # single-word stutter: "the the", "I I"
        if i + 1 < n and nw[i] and nw[i] == nw[i + 1] and nw[i] in STUTTER_OK and \
                words[i + 1]["s"] - words[i]["e"] < 0.7:
            add(i, i + 1, "stutter")
        i += 1

    # 3) abandoned clause: stops on a word no sentence ends with, pauses, then a new sentence starts
    start = 0
    for m in range(n - 1):
        if m > 0 and (_ends_sentence(words[m - 1]) or words[m]["s"] - words[m - 1]["e"] >= 1.0):
            start = m
        if _ends_sentence(words[m]) or words[m]["w"].strip().endswith(","):
            continue  # Whisper only writes a full stop / comma there when the thought was finished
        gap = words[m + 1]["s"] - words[m]["e"]
        nxt = words[m + 1]["w"].strip()
        fresh = (nxt[:1].isupper() and norm(nxt) != "i") or norm(nxt) in NEW_START
        if nw[m] in FUNC_END and gap >= 0.35 and fresh and 1 <= m - start + 1 <= 9:
            add(start, m + 1, "unfinished sentence")

    # 4) the editor model's picks (exact words inside a segment)
    by_seg: dict[int, list[int]] = {}
    for idx, w in enumerate(words):
        by_seg.setdefault(w["seg"], []).append(idx)
    for it in llm_items or []:
        ids = by_seg.get(it.get("segment_id"))
        target = norm(str(it.get("text", ""))).split()
        if not ids or not target or len(target) > 14:
            continue
        seg_words = [nw[k] for k in ids]
        if len(target) >= 0.8 * len(seg_words):
            continue  # that's a whole retake, handled elsewhere
        for p in range(len(ids) - len(target) + 1):
            if seg_words[p:p + len(target)] == target:
                add(ids[p], ids[p + len(target) - 1] + 1, "unfinished sentence (editor model)")
                break

    # merge and turn into cuts (start of the first removed word -> start of the next kept word)
    found.sort()
    if log:
        for i, j, why in found:
            log(f"  candidate {why}: " + " ".join(w["w"] for w in words[i:j]))
    merged: list[list] = []
    for i, j, why in found:
        if merged and i <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], j)
            if why not in merged[-1][2]:
                merged[-1][2] += f" + {why}"
        else:
            merged.append([i, j, why])
    cuts = []
    for i, j, why in merged:
        s = words[i]["s"] - 0.02
        e = words[j]["s"] - 0.04 if j < n else words[j - 1]["e"] + 0.1
        if e - s < 0.12:
            continue
        cuts.append({"s": round(max(0.0, s), 3), "e": round(e, 3), "kind": "false_start", "enabled": True,
                     "text": " ".join(w["w"].strip() for w in words[i:j]) + f"  ({why})",
                     "words": list(range(i, j))})
    if log and cuts:
        log(f"Unfinished sentences / false starts: {len(cuts)} found "
            f"({sum(c['e'] - c['s'] for c in cuts):.1f}s)")
    return cuts
