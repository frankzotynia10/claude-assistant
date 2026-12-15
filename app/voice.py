"""Talking to the assistant through Siri: one spoken message in, one answer to read aloud back.

Each shortcut has a short memory, so "What time?" ... "10" and "actually make it 4" work. Through
here the owner can only ask, add reminders, and change or cancel ones added in the same talk.
Everything else needs the app.
"""
from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from . import brief, memory
from .db import utcnow
from .llm import LLMError

log = logging.getLogger(__name__)

FORGET_AFTER = timedelta(minutes=10)
TURNS = 10
ONLY_IN_APP = "You can only change that in the app."
QUESTION = re.compile(r"^(what|when|who|where|why|how|which|is|are|am|do|does|did|can|could|will|would|should|"
                      r"any|anything|have|has|tell|show|read|list)\b|\?$", re.I)
GOODBYE = re.compile(r"^(no|nope|nothing|stop|done|bye|ok|okay|(no )?(that'?s|that is) (all|it)|(no )?thanks?( you)?)\W*$", re.I)

SYSTEM = brief.ASK_SYSTEM + """

The owner is talking to you through their phone and your reply is read aloud. Work out what they want:
- A question: answer it in one or two short spoken sentences. No lists, symbols, links or ids.
- Something to do, buy or be told later ("call Dana tomorrow at 3", "milk"): set a reminder, even if they \
don't say "remind me".
- An answer to what you just asked, or a correction ("10", "actually make it 4", "cancel that"): use the \
conversation so far. To correct a reminder, cancel it and set the new one.
If you need something from them, ask one short question and end with it. Otherwise don't ask anything."""


@dataclass
class Talk:
    at: datetime
    turns: list[tuple[bool, str]] = field(default_factory=list)  # (from the owner?, text)
    made: set[int] = field(default_factory=set)  # reminders added in this talk


class Voice:
    def __init__(self, assistant):
        self.a = assistant
        self.talks: dict[str, Talk] = {}
        self.lock = threading.Lock()  # one message at a time

    def hear(self, who: str, said: str) -> str:
        """`who` tells shortcuts apart."""
        said, now = " ".join(said.split())[:500], utcnow()
        if not said:
            return "I didn't catch that."
        with self.lock:
            talk = self.talks.get(who)
            if talk is None or now - talk.at > FORGET_AFTER:
                talk = self.talks[who] = Talk(now)
            answer = aloud(self._answer(talk, said, now)) or "I didn't get an answer. Try saying it another way."
            talk.at = now
            talk.turns = [*talk.turns, (True, said), (False, answer)][-TURNS:]
            return answer

    def _answer(self, talk: Talk, said: str, now: datetime) -> str:
        db, cfg = self.a.db, self.a.cfg
        waiting = bool(talk.turns) and talk.turns[-1][1].endswith("?")  # we asked something
        if GOODBYE.match(said) and not waiting:
            return "OK."
        try:
            text, actions = self.a.consult(said, now, talk.turns, system=SYSTEM, purpose="siri")
        except LLMError as e:
            log.warning("Siri: Claude is unavailable: %s", e)
            if waiting or QUESTION.search(said) or " " not in said:
                return "I can't answer right now. Try again later."
            added = memory.add_reminder(db, cfg, said, None, None, now)  # better kept than lost
            return f"I couldn't check that for a time. {added}"

        mine = [t for me, t in talk.turns if me][-3:] + [said]
        asked = "\n".join(mine[-2:])
        new, gone, refused = [], [], False
        for a in actions:
            do = a.get("do")
            if do == "remind":
                # The digest holds other people's words, so a reminder has to be made of the owner's.
                if memory.INTENT["remind"].search(asked) or echoes(a.get("text", ""), " ".join(mine)):
                    new.append(a)
                else:
                    log.warning("Siri: dropped a reminder the owner didn't ask for")
            elif do == "cancel" and str(a.get("id")) in {str(i) for i in talk.made}:
                gone.append(a)
            elif do == "cancel" or (do in memory.INTENT and memory.INTENT[do].search(asked)):
                refused = True
        if refused and (new or any(memory.INTENT[d].search(asked) for d in ("cancel", "remember", "forget"))):
            return ONLY_IN_APP  # before anything is done, so moving an older one can't leave two

        before = {r["id"] for r in memory.reminders(db)}
        done = memory.apply(db, cfg, new, asked, now, allowed={"remind"})
        added = {r["id"] for r in memory.reminders(db)} - before
        talk.made |= added
        if gone and (not new or added):  # a correction that didn't work leaves the old one alone
            out = memory.apply(db, cfg, gone, asked, now, allowed={"cancel"})
            if not new:
                done += out
        return " ".join([text, *done]).strip()


def echoes(text: str, said: str) -> bool:
    """Are at least half of the words in `text` ones the owner said?"""
    words = set(re.findall(r"\w{2,}", str(text).lower()))
    heard = set(re.findall(r"\w{2,}", said.lower()))
    return bool(words) and len(words & heard) * 2 >= len(words)


def aloud(text: str) -> str:
    """Without the symbols Siri would read out."""
    return " ".join(re.sub(r"[✓⏰⚠\ufe0f*#`]|^\s*-\s+", "", text, flags=re.M).split())
