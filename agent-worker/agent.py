"""
CoCally — LiveKit Agents voice worker.

Holds a real spoken conversation in a LiveKit room (streaming STT -> LLM -> TTS
with barge-in). Providers: Deepgram STT (Sydney host), Cerebras LLM (Groq as
fallback), Cartesia/Deepgram/ElevenLabs TTS.

Two ways it runs:
  • Demo (no phone): talk to it from https://agents-playground.livekit.io.
  • Real call: the CoCally API dials a lead via LiveKit SIP (Telvoq / Twilio) and passes
    the call id in the room metadata; the worker fetches the authoritative brief
    (prompt + disclosure + rebuttals) from the API so conversation content lives
    in one place. See claude-dev/2026-07-19-live-call-build-plan.md.

Run:
    pip install -r requirements.txt
    cp .env.example .env    # fill LiveKit + DEEPGRAM_API_KEY + GROQ_API_KEY
    python agent.py dev

Everything this worker sends to the API is best-effort: a failed HTTP call is
logged and swallowed, never allowed to end a live call. The one asymmetry is
the opt-out rail — see `Qualifier.close_for_opt_out` — where the *server* has
already recorded the suppression before we hear about it, so even a worker that
crashes on the response cannot un-suppress the customer.
"""
from __future__ import annotations

import array
import asyncio
import json
import logging
import math
import os
import re
import time
from collections import deque
from typing import AsyncIterator

import aiohttp
from dotenv import load_dotenv
from livekit import agents, rtc
from livekit.agents import Agent, AgentSession, RunContext, function_tool
from livekit.agents.voice.room_io import AudioInputOptions, AudioOutputOptions, RoomOptions
from livekit.agents import tts as _tts
from livekit.agents.llm import ChatChunk, ChoiceDelta, StopResponse
from livekit.plugins import deepgram, openai, silero

# Local end-of-turn model: decides "they finished speaking" from the words, not
# from a fixed silence gap, so `min_delay` can be short without cutting people
# off mid-sentence. Loaded once per process in `prewarm`.
import warnings

with warnings.catch_warnings():
    warnings.simplefilter("ignore", DeprecationWarning)
    from livekit.plugins.turn_detector.english import EnglishModel

try:  # optional: LiveKit Cloud background-voice cancellation tuned for PSTN audio
    from livekit.plugins import noise_cancellation as _nc
except Exception:  # noqa: BLE001
    _nc = None

load_dotenv()
logger = logging.getLogger("cocally-agent")

def _engine_base_url() -> str | None:
    """Accept both `http://api:4000` and `http://api:4000/api/v1` — the compose
    file set the former while every route here expects the versioned prefix,
    which would have made every brief fetch a 404 in production."""
    raw = (os.getenv("ENGINE_BASE_URL") or "").rstrip("/")
    if not raw:
        return None
    return raw if raw.endswith("/api/v1") else f"{raw}/api/v1"


ENGINE_BASE_URL = _engine_base_url()
ENGINE_SERVICE_TOKEN = os.getenv("ENGINE_SERVICE_TOKEN")

# ── Speech stack selection (env-driven so the floor can A/B without a deploy) ──
# 25 Oct: default moved from qwen3.8-27b to gpt-oss-120b. A text-only eval of
# the energy script against Cerebras (8 scenarios, the real prompt and tools)
# had qwen hang up on "Okay."/"I'm fine.", opt a customer out on "Hi." and
# miss the transfer; gpt-oss followed every path at the same speed (median
# turn 0.38-0.39 s vs 0.41-0.44 s for qwen). qwen stays as the fallback.
LLM_MODEL = os.getenv("LLM_MODEL") or "openai/gpt-oss-120b"
LLM_MAX_TOKENS = int(os.getenv("LLM_MAX_TOKENS", "160"))  # short spoken turns → TTS starts sooner
TTS_PROVIDER = os.getenv("TTS_PROVIDER", "deepgram").lower()  # deepgram | deepgram-flux | elevenlabs | cartesia
# A Cartesia websocket that takes longer than this to open is on a far
# back-end (~320 ms per sentence instead of ~70). The worker opens this many
# at once and keeps the fastest. See _CartesiaTTS in _build_tts.
CARTESIA_SLOW_CONNECT_MS = float(os.getenv("CARTESIA_SLOW_CONNECT_MS", "300"))
CARTESIA_CONNECT_TRIES = int(os.getenv("CARTESIA_CONNECT_TRIES", "4"))
# Rounds of CARTESIA_CONNECT_TRIES sockets to try for a fast one after a slow start.
CARTESIA_HUNT_ROUNDS = int(os.getenv("CARTESIA_HUNT_ROUNDS", "6"))
# STT + turn-taking. "flux" (default) is Deepgram's conversational model: it
# decides end-of-turn itself from the audio and words (~260 ms after the person
# stops) and emits an *eager* end-of-turn earlier still, which the framework
# uses to start the LLM before the turn is final. "nova" is the previous stack
# (nova-2-phonecall + the local end-of-turn model): measured on 28 Sep it spent
# ~450 ms per turn just waiting for the final transcript. Kept as a fallback.
STT_MODEL = (os.getenv("STT_MODEL") or "nova").lower()  # nova | flux
# 12 Oct: default moved from flux to nova. On 3 of 4 calls Flux heard the
# caller's first words after a long AI line (VAD fired, loud audio reached it)
# and emitted nothing, so the stall guard asked them to repeat 4.5 s later.
# Deepgram's community thread on Flux reports the same: short replies right
# after the agent stops are lost. Nova-3 streaming + LiveKit's end-of-turn
# model is the fallback stack below. STT_NOVA_MODEL picks the Deepgram model.
STT_NOVA_MODEL = os.getenv("STT_NOVA_MODEL") or "nova-3"
# Deepgram serves the same models from regional hosts: api.deepgram.com (US),
# api.au.deepgram.com (Sydney), api.eu.deepgram.com. The same key works on all.
DEEPGRAM_HOST = (os.getenv("DEEPGRAM_HOST") or "api.deepgram.com").strip()
# Who decides that the customer has *started* and *stopped* speaking when STT
# is Flux. "stt" (default, the documented Flux setup): Flux's own
# StartOfTurn/EndOfTurn drive the turn, its EagerEndOfTurn starts the draft
# reply (preemptive generation), and the local VAD handles interruptions
# only. "vad": the local VAD drives the turn and Flux only transcribes; the
# eager end-of-turn is wasted because the turn cannot commit before Flux's
# final anyway (measured 30 Sep: the gap equalled the plain sum of the stages).
# The 28 Sep failure in stt mode (replies paused mid-word after Flux raised a
# StartOfTurn on line noise) is the framework's false-interruption pause,
# which is switched off below (`resume_false_interruption: False`).
STT_TURN = (os.getenv("STT_TURN") or "stt").lower()  # stt | vad
# Seconds after the customer stops speaking before the worker forces the turn
# if no reply has started (see the stall guard in entrypoint). Normal turns
# start a reply within ~1 s, so 2.5 s only ever fires on an STT stall.
STALL_GUARD_S = float(os.getenv("STALL_GUARD_S", "2.5"))
# Longest end-of-turn wait for the customer's FIRST answer (to "How are you
# doing today?"), restored to the normal cap after it. That answer is short
# ("good", "who's this?"), but a garbled one reads as unfinished: 27 Oct
# "Yeah. One of those" waited the full 1.5 s. Mid-script answers keep the
# long cap so a customer pausing over their bill amount is not cut off.
FIRST_TURN_MAX_DELAY = float(os.getenv("FIRST_TURN_MAX_DELAY", "0.8"))
# If the model has not started answering within this long, the request is
# dropped and sent again (same model, fresh connection). 2 Nov: a Cerebras
# request hung, waited out the 2.5 s attempt timeout and fell to qwen, a 3.9 s
# gap. A retry is normally fast; the fallback chain still applies after it.
LLM_FIRST_WORD_DEADLINE_S = float(os.getenv("LLM_FIRST_WORD_DEADLINE_S", "1.2"))
# Voice loudness in dB (Nithin chose +4 on 3 Nov; Aura-2 has no volume control
# of its own). Applied to spoken lines only, not to hold music or background.
TTS_GAIN_DB = float(os.getenv("TTS_GAIN_DB", "4"))
# Phone clarity (9 Nov call recordings): half of the voice's energy sat under 300 Hz,
# which a handset barely plays, and 1-3.4 kHz, where words are understood, was weak.
TTS_CLARITY = os.getenv("TTS_CLARITY", "1") != "0"
CLARITY_HIGH_PASS_HZ = 200.0
CLARITY_PRESENCE_HZ = 2200.0
CLARITY_PRESENCE_DB = float(os.getenv("CLARITY_PRESENCE_DB", "5"))
# Cartesia sonic-3 delivery, e.g. "excited". Empty = the voice's natural read.
TTS_EMOTION = os.getenv("TTS_EMOTION", "")
# Takes over if the chosen voice vendor fails, so a customer never hears silence.
TTS_FALLBACK_VOICE = os.getenv("TTS_FALLBACK_VOICE", "aura-2-aries-en")
# First backup when Cartesia fails. Default is ElevenLabs "Charlie" (Australian).
TTS_FALLBACK_ELEVENLABS_VOICE = os.getenv("TTS_FALLBACK_ELEVENLABS_VOICE", "IKne3meq5aSn9XLyUdCD")


def _apply_gain(frame: rtc.AudioFrame, gain_db: float) -> rtc.AudioFrame:
    """Louder frame, with peaks above 0.8 of full scale rounded off rather
    than clipped, which would crackle on a phone line."""
    import numpy as np

    x = np.frombuffer(frame.data, dtype=np.int16).astype(np.float32) / 32768.0
    y = x * (10 ** (gain_db / 20))
    knee = 0.8
    over = np.abs(y) > knee
    y[over] = np.sign(y[over]) * (knee + (1 - knee) * np.tanh((np.abs(y[over]) - knee) / (1 - knee)))
    return rtc.AudioFrame(
        data=(y * 32767).astype(np.int16).tobytes(),
        sample_rate=frame.sample_rate,
        num_channels=frame.num_channels,
        samples_per_channel=frame.samples_per_channel,
    )


_CLARITY_FILTERS: dict[int, object] = {}


def _clarity_filter(sample_rate: int):  # noqa: ANN202 — numpy array
    """Linear-phase filter: cuts the rumble under CLARITY_HIGH_PASS_HZ and lifts the
    speech band around CLARITY_PRESENCE_HZ. About 10 ms long, so it adds no audible delay."""
    h = _CLARITY_FILTERS.get(sample_rate)
    if h is None:
        import numpy as np

        size = max(64, int(sample_rate * 0.0213) & ~1)
        f = np.fft.rfftfreq(size, 1 / sample_rate)
        high_pass = f**2 / np.sqrt(f**4 + CLARITY_HIGH_PASS_HZ**4)
        with np.errstate(divide="ignore"):
            octaves = np.where(f > 0, np.log2(f / CLARITY_PRESENCE_HZ), -99.0)
        presence = 10 ** (CLARITY_PRESENCE_DB * np.exp(-0.5 * (octaves / 0.8) ** 2) / 20)
        h = np.roll(np.fft.irfft(high_pass * presence, size), size // 2) * np.hanning(size)
        _CLARITY_FILTERS[sample_rate] = h
    return h


# The client's lines are full of "!" ("...help lower your bills!"). The voices
# read them with a salesy lift, and on the phone that is what sounds synthetic
# (18 Nov: 94 of 149 people hung up during the opening). The words stay the
# client's; only the voice reads "!" as a full stop. The transcript keeps "!".
TTS_CALM = os.getenv("TTS_CALM", "1") == "1"
_EXCLAIM_RE = re.compile(r"!+(\?)?")


def _calm_text(text: str) -> str:
    return _EXCLAIM_RE.sub(lambda m: m.group(1) or ".", text) if TTS_CALM else text


async def _calm_stream(text):  # noqa: ANN001, ANN201 — AsyncIterable[str]
    async for chunk in text:
        yield _calm_text(chunk)


class _VoiceShaper:
    """Clarity filter, then loudness, for one spoken line. It keeps the filter's
    memory between frames, so a frame edge makes no click."""

    def __init__(self) -> None:
        self._tail = None
        self._rate = 0

    def _clear(self, frame: rtc.AudioFrame) -> rtc.AudioFrame:
        import numpy as np

        h = _clarity_filter(frame.sample_rate)
        if self._rate != frame.sample_rate or self._tail is None:
            self._rate, self._tail = frame.sample_rate, np.zeros(len(h) - 1, dtype=np.float32)
        x = np.frombuffer(frame.data, dtype=np.int16).astype(np.float32)
        buf = np.concatenate([self._tail, x])
        self._tail = buf[-(len(h) - 1):]
        y = np.convolve(buf, h, mode="valid")
        return rtc.AudioFrame(
            data=np.clip(y, -32768, 32767).astype(np.int16).tobytes(),
            sample_rate=frame.sample_rate,
            num_channels=frame.num_channels,
            samples_per_channel=frame.samples_per_channel,
        )

    def shape(self, frame: rtc.AudioFrame) -> rtc.AudioFrame:
        try:
            if TTS_CLARITY and frame.num_channels == 1 and frame.samples_per_channel:
                frame = self._clear(frame)
            return _apply_gain(frame, TTS_GAIN_DB) if TTS_GAIN_DB else frame
        except Exception as e:  # noqa: BLE001 — a plain line beats no line
            logger.warning("voice shaping failed: %s", e)
            return frame


class _FirstWordTimeout(Exception):
    pass


async def _first_word_deadline(stream, deadline_s: float):  # noqa: ANN001, ANN201 — llm_node chunk stream
    """Yield `stream`, raising _FirstWordTimeout if its first chunk takes
    longer than `deadline_s` (<= 0 disables)."""
    it = stream.__aiter__()
    try:
        first = await (asyncio.wait_for(it.__anext__(), deadline_s) if deadline_s > 0 else it.__anext__())
    except StopAsyncIteration:
        return
    except asyncio.TimeoutError:
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:  # noqa: BLE001
                pass
        raise _FirstWordTimeout() from None
    yield first
    async for chunk in it:
        yield chunk
# Call-centre background under the AI's voice: a quiet office ambience for
# the whole call, plus keyboard typing while the AI is "thinking", so a pause
# sounds like a person checking something rather than a dead line. A separate
# audio track the customer hears mixed in; the STT only hears the customer.
# BACKGROUND_AUDIO=office turns it on; off (default) leaves the line as today.
BACKGROUND_AUDIO = (os.getenv("BACKGROUND_AUDIO") or "off").lower()
BG_AMBIENT_VOLUME = float(os.getenv("BG_AMBIENT_VOLUME", "0.30"))
BG_THINKING_VOLUME = float(os.getenv("BG_THINKING_VOLUME", "0.05"))  # 6 Nov: keyboard sound turned right down
# "phone" (default): the clips in assets/, cut to the phone voice band
# (300-3400 Hz) with the keyboard clicks rounded off, at the built-ins'
# loudness. The built-in clips are full-band room recordings and the typing
# peaks at ~48x its average level, so on a call they sounded harsher and
# brighter than the voice (2 Nov). "builtin" uses LiveKit's originals.
BG_CLIPS = (os.getenv("BG_CLIPS") or "phone").lower()
_ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")
# Fixed wait after the VAD's end-of-speech before the turn is committed, in
# STT_TURN=vad mode. The framework also waits for Flux's final transcript, so
# this is a floor, not the whole gap. Measured 28 Sep with 0.3: end of turn
# 0.48-0.66 s (VAD min silence 0.25 + this); 30 Sep with 0.2 and 0.25:
# 0.26-0.65 s, median 0.43. Flux's own end-of-turn lands ~0.3 s after the last
# word, so anything above that is pure waiting: 0.05 + 0.15 lets Flux be the
# gate. Raise them again if test calls show the AI cutting in on pauses.
ENDPOINT_MIN_DELAY = float(os.getenv("ENDPOINT_MIN_DELAY", "0.05"))
# Silence the voice detector needs before it reports end of speech.
VAD_MIN_SILENCE_S = float(os.getenv("VAD_MIN_SILENCE_S", "0.15"))
# How the customer talking over the AI is handled. "adaptive" sends the overlap
# to an ML detector and holds the transcript meanwhile, so "yeah"/"mm" does not
# cut the AI off. On the 29 Sep test calls that holding lost real answers: the
# customer answered as the AI's last word ended ("Around $400", "Both", "Yeah"),
# no transcript ever reached the turn and only the stall guard recovered the
# call ~5 s later. "vad" (default) never holds a transcript: speech longer than
# min_duration stops the AI, and a false stop resumes after 2 s of silence.
INTERRUPTION_MODE = (os.getenv("INTERRUPTION_MODE") or "vad").lower()  # vad | adaptive
INTERRUPTION = {
    "mode": INTERRUPTION_MODE if INTERRUPTION_MODE in ("vad", "adaptive") else "vad",
    # 0.3 s with the ML detector filtering backchannels; without it 0.5 s (the
    # framework default) keeps a cough or "mm" from stopping the AI.
    "min_duration": 0.3 if INTERRUPTION_MODE == "adaptive" else 0.5,
    # The framework feeds the STT silence instead of the caller's audio while
    # an uninterruptible line plays. On the first 1.8.5 call (6 Oct) the VAD
    # heard the customer three times and Flux never got a word, the signature
    # of that substitution staying on; the STT must always hear the caller.
    "discard_audio_if_uninterruptible": False,
    # An overlap must carry at least one transcribed word to stop the AI: a
    # cough, a breath or line noise trips the VAD but produces no words, and
    # with resume_false_interruption off (below) a cut line is lost for good.
    # 2 since 28 Oct (was 1): a lone "Okay." near the end of step 2 restarted
    # the whole 13-second line. The framework drops an overlapping turn
    # shorter than this only while the AI is still speaking; a one-word answer
    # said over the AI's last word ends after it, so it still gets through.
    "min_words": int(os.getenv("INTERRUPTION_MIN_WORDS", "2")),
    # Never pause a reply on a start-of-speech and wait for a transcript to
    # decide: on a phone line Flux/VAD raise starts on noise and echo, and a
    # paused reply with no resume is what the 28 Sep call sounded like. A real
    # interruption still stops the reply through the VAD (min_duration above).
    "resume_false_interruption": False,
}
# Approved line when a transfer finds nobody. Spoken by the worker, not the
# model, so the model cannot carry on the script after a failed hand-off.
# 23 Nov: a transfer nobody picks up within the campaign's wait (40 s) asks
# when the specialist should call back, instead of hanging up. The server has
# already booked a person's callback "as soon as possible"; a time the customer
# gives replaces it. No time -> the goodbye below, and the booking stands.
CALLBACK_AFTER_TRANSFER_LINE = (
    "Sorry, our specialist is still with another customer. "
    "When would be a good time for them to call you back?"
)
CALLBACK_AFTER_TRANSFER_PROBE = "good time for them to call you back"
CALLBACK_SOON_LINE = "No worries, our specialist will call you back shortly. Thanks for your time!"
NO_AGENT_LINE = (
    "I'm sorry, everyone's a little busy right now. "
    "I'll have someone call you back shortly. Thanks for your time today."
)
# Comma-separated words the STT should favour (brand/retailer names). Both
# Deepgram models accept them; fixes "Simply Energy" -> "simply an async".
STT_KEYTERMS = [k.strip() for k in (os.getenv("STT_KEYTERMS") or "").split(",") if k.strip()]
# nova-3 language. Empty = by the lead's number: +61 -> en-AU (the
# production callers), anything else -> plain "en" (the India test phones).
# Flux is English-only and takes no language.
STT_LANGUAGE = (os.getenv("STT_LANGUAGE") or "").strip()
TTS_VOICE = os.getenv("TTS_VOICE")  # provider-specific voice/model id; sensible default per provider
NOISE_CANCELLATION = os.getenv("NOISE_CANCELLATION", "1") not in ("0", "false", "no")
NOISE_CANCELLATION_AB = os.getenv("NOISE_CANCELLATION_AB", "0") in ("1", "true", "yes")
# livekit-agents 1.8 runs an automatic gain control stage on the room audio
# before the VAD and STT see it. Switchable without a code change for A/B.
AUTO_GAIN_CONTROL = os.getenv("AUTO_GAIN_CONTROL", "1") not in ("0", "false", "no")
WORKER_IDLE_PROCESSES = int(os.getenv("WORKER_IDLE_PROCESSES", "5"))
# Calls this worker takes at once. The library default refuses jobs at 70% CPU,
# and starting processes alone passes that: on 5 Nov the fifth of 5 calls got no
# AI until its line had already dropped. So capacity counts calls, not CPU.
WORKER_MAX_CALLS = int(os.getenv("WORKER_MAX_CALLS", "6"))

# Same variable the API reads (`config.floor.holdMusicUrl`). Set it in BOTH
# environments: the API hands it to the agent's browser for hold, this worker
# publishes it during the transfer hand-off.
HOLD_MUSIC_URL = os.getenv("HOLD_MUSIC_URL")


def _reasoning_effort(model: str) -> str | None:
    """Reasoning models think silently unless told not to; hidden thinking is
    dead air on a call. Names differ per provider: Groq `qwen/qwen3.8-27b`,
    Cerebras `qwen-3.8-27b`; Groq `openai/gpt-oss-120b`, Cerebras `gpt-oss-120b`.
    Both accept OpenAI's `reasoning_effort` (verified on Cerebras 2026-09-25)."""
    m = model.lower()
    if "qwen" in m:
        return "none"
    if "gpt-oss" in m:
        return "low"
    return None

# ── Timings ────────────────────────────────────────────────────────────────
#
# AMD_SILENCE_TIMEOUT_S: nothing said within this long of live audio is
# reported as SILENCE. Six seconds is past the point where a human would have
# said *something* — a genuinely silent answer is a dead line, a mailbox that
# beeped before we were listening, or a screening device.
AMD_SILENCE_TIMEOUT_S = 6.0
# Synthetic user turn that lets the LLM open a call (see the end of
# `entrypoint`). Never posted to the transcript.
CALL_CONNECTED_MARKER = "[call connected]"
# How long to keep comfort audio running while waiting for the human agent's
# WebRTC leg. The API's own accept window is `AGENT_TRANSFER_ACCEPT_SECONDS`
# (default 20s) but `_do_transfer` only returns BRIDGED *after* someone
# accepted, so what remains is browser token fetch + WebRTC handshake + mic
# permission. 15s covers a cold first-ever join with margin.
AGENT_AUDIO_TIMEOUT_S = 15.0
# Fallback if the session doesn't expose its output sample rate; matches
# livekit-agents' RoomOutputOptions default.
DEFAULT_OUTPUT_SAMPLE_RATE = 24000

# Fallback instructions for the no-phone playground demo (real calls override
# these with the API brief). Grounded in the seeded solar qualification flow.
DEFAULT_INSTRUCTIONS = """You are a warm, natural outbound assistant for Aurora \
Solar, qualifying homeowners for a free solar assessment.

- Your FIRST turn must disclose, in one friendly sentence, that you are an AI \
assistant and the call may be recorded for quality — then ask if now is a good \
moment.
- Qualify one question at a time, conversationally: home ownership, existing \
panels, rough quarterly electricity bill, house vs apartment, and interest in a \
free no-obligation assessment.
- Be brief and human, never pushy. Acknowledge objections and offer the free \
assessment; do not argue.
- When they clearly qualify and want to proceed, call the request_transfer tool \
to bring in a human specialist.
- If they ask to stop or say do-not-call, apologise, confirm removal, and end."""


# ── Answering-machine detection, from the first STT partial ────────────────
#
# WHY NOT A CARRIER AMD CLASSIFIER: the usual approach (Twilio AMD, or LiveKit
# waiting on beep detection) listens to 2–4 seconds of the answered call before
# it will commit to human-or-machine, and the dialer stays silent for that whole
# window because speaking early would talk over a greeting it hasn't classified
# yet. On a real outbound floor that is the single most expensive mistake
# available: a human who says "Hello?" into two seconds of nothing has already
# decided this is a robocall, and a meaningful share of them hang up before the
# agent's first word. We would be buying a slightly better voicemail-detection
# rate with the answers we actually wanted.
#
# So this classifies from the FIRST transcript the STT gives us — interim
# partials included, typically ~300-500ms after the person starts talking — and
# reports it. The classification is deliberately advisory: `POST /engine/calls/
# :id/amd` only records `amdClass`/`amdLatencyMs` on the Call, it does not
# advance or terminate anything. Voicemail policy (drop a message, hang up)
# belongs to whoever owns the flow, and the CLI-health heuristics finally get
# real data about *what* answered instead of inferring it from answer rates.
#
# FAX is in the shared AMD_CLASSES enum but is not reachable from here: a fax
# tone produces no transcript, so a fax answer lands in SILENCE. Detecting it
# properly needs tone analysis on the raw audio frames — out of scope, and rare
# enough on mobile-heavy AU lists to not be worth the false positives.
_VOICEMAIL_PATTERNS = re.compile(
    r"you'?ve reached"
    r"|you have reached"
    r"|is not available"
    r"|isn'?t available"
    r"|not available (right now|at the moment|to take)"
    r"|unable to take your call"
    r"|can'?t take your call"
    r"|leave (a|your) (message|name)"
    r"|after the (tone|beep)"
    r"|at the (tone|beep)"
    r"|please record"
    r"|record your message"
    r"|voice ?mail"
    r"|message bank",
    re.I,
)
# Can overturn an earlier HUMAN. Narrower than the patterns above: a person can
# say "he's not available", but not "after the tone". 4 Nov: "Hello. You've
# reached zero four..." was HUMAN from "Hello." and the AI talked to the mailbox.
_MACHINE_ONLY_PATTERNS = re.compile(
    r"you'?ve reached"
    r"|you have reached"
    r"|(leave|record) (me )?(a|your) ((text|voice|short|brief|quick) )?(message|name)"
    r"|after the (tone|beep)"
    r"|at the (tone|beep)"
    r"|please record"
    r"|unable to take your call"
    r"|can'?t take your call"
    r"|message bank"
    r"|(mobile|number|person|customer) you('?re|'?ve| are| have)? (called|calling|dialled|dialed|trying to reach) (is (not|un|switched|currently|busy)|isn'?t|has|cannot|can'?t)"
    r"|switched off or not answering"
    r"|(mobile|phone|number)( phone)? is not monitored"
    r"|thank you for getting in touch"
    r"|forwarded to (the )?(voicemail|message)"
    r"|no message can be left"
    r"|finished recording"
    r"|leave your number"
    r"|leave you a message"
    r"|not able to get to the phone"
    r"|welcome to the voice ?mail"
    r"|voice ?mail (system|service)"
    # 9 Nov: mailboxes and carrier messages recorded as people.
    r"|you'?ve called (?!(the |a )?wrong|me\b)"
    r"|i'?m not available (at the|to take)"
    r"|(get|call|ring)( right)? back to you as (soon|quickly)"
    r"|get right back to"
    r"|to you as quickly as"
    r"|try sending a text"
    r"|please text (me|your|us)"
    r"|i'?m out of service"
    r"|i'?ve missed your call"
    r"|leave a number"
    r"|please leave a\b"
    r"|(has been|is) disconnected"
    r"|not (currently )?connected"
    r"|(is|been) (switched|turned) off"
    r"|out of range"
    r"|please try (again|your call) later"
    r"|cannot be (connected|completed)"
    r"|check the number",
    re.I,
)
# Someone only answering the phone ("Hello, Jason speaking"), who usually goes on
# to answer "how are you". 5 Nov: the AI replied into that pause and stumbled.
_GREETING_ONLY = re.compile(
    r"^\W*(?:hello|hi|hey|hiya|g'?day)\b\W*(?:(?:it'?s|this is)\s+)?(?:[a-z']+)?\W*(?:(?:speaking|here)\b\W*)?(?:with you\W*)?$"
    r"|^\W*[a-z']+\s+(?:speaking|here)\b(?:\s+with you)?\W*$",
    re.I,
)
# "Just give me a minute, I'll check": 6 Nov, the AI echoed it back and asked
# "are you still there?" 8 s later while the customer looked for their bill.
_HOLD_REQUEST = re.compile(
    r"\b(give me a (minute|moment|sec(ond)?)|hold on|hang on|one (sec|second|moment|minute)|just a (sec|second|moment|minute)"
    r"|let me (check|have a look|look|find|get|see|grab))\b",
    re.I,
)
# "Hang on, it's AGL" is an answer, not a request to wait.
_HOLD_HAS_ANSWER = re.compile(r"\b(agl|origin|energy|power|electric\w*|gas|dollars?|bucks|\d+)\b", re.I)
HOLD_LINE = "Sure, take your time."
# A playbook answer is given once per call. 6 Nov: "You sound like a robot." twice
# got "Good question. Our specialist can explain that in detail." twice. The second
# time a person is offered instead, as a callback (the Q6 question, so a time they
# give is booked); once that was offered too, the goodbye.
OFFER_PERSON_PREFIX = "I can have one of our specialists call you instead."
REPEAT_TAG = "QR"
HOLD_WAIT_S = float(os.getenv("HOLD_WAIT_S", "30"))
# Step 2 (electricity only or gas) is not scored: asked once and repeated once at
# most. 6 Nov: "electricity also" got the question four times.
# 9 Nov: asked once only. "Electricity only" came out of the STT as "Alex, did you
# want me?" (same syllables), in every Deepgram language and with keyterms, and
# the repeat was the whole effect. The specialist confirms the fuel on the transfer.
MAX_ASKS = {"S2": 1}
# 17 Nov (John, Marong): "Oh," twice while he thought got "Are you the account
# holder?" three times, word for word. A thinking noise is not an answer: wait
# for the rest, and ask again only if nothing follows.
_FILLER_ONLY = re.compile(r"^\W*(?:(?:oh+|um+|uh+|erm*|ah+|hmm+|hm+|well|so|let me (?:think|see))\W*){1,3}$", re.I)
FILLER_WAIT_S = float(os.getenv("FILLER_WAIT_S", "4"))
# A step question asked twice already is asked a third time with this in front,
# not word for word again. The script line itself is unchanged.
REASK_PREFIX = "Sorry, just to check, "
# 18 Nov (Geoffrey, Morwell): "I am" twice came out of the STT as "Hi, Anne".
# A yes/no step asked twice is asked a third time as a bare yes/no, the
# easiest answer for the STT to catch.
YES_NO_REASK = "Sorry, the line's a bit unclear. Is that a yes?"
_YES_NO_QUESTION = re.compile(r"^\s*(are|do|does|is|would|can|could|shall|will|have)\b", re.I)
# The last step asks before transferring ("Would you like me to put you
# through...?"). 18 Nov: Geoffrey heard "please hold" without being asked and hung up.
_CONSENT_QUESTION = re.compile(r"\b(put you through|connect you|transfer you)\b", re.I)
_CONSENT_YES = re.compile(r"\b(yes|yeah|yep|yup|sure|ok(ay)?|alright|all right|go ahead|please|sounds good|why not|fine|no worries|no problem)\b", re.I)
_CONSENT_NO = re.compile(r"^\W*(no|nah|nope)\b(?![,.]?\s+(worries|problem))|^\W*(not (now|really|today|interested|at the moment)|maybe later|later)\b|\b(not interested|don'?t want|no thanks?|no thank you|not now|another time|call (me )?back)\b", re.I)
# 17 Nov (Rajni, Tarneit): talking to someone else in the room, she got "Are you
# the account holder?" ten times. After the reworded third ask, the callback
# question; once that was asked, the goodbye.
MAX_SAME_QUESTION = 3
# A playbook line (callback, rebuttal) begun this many times is not begun again.
MAX_LINE_STARTS = 2
# A lone name ("Amber.") is answering the phone too. 6 Nov: the AI spoke over
# "Yeah, good" that came right after it. Words that answer "how are you" do not count.
_ANSWER_WORDS = re.compile(
    r"\b(good|fine|great|well|ok|okay|alright|bad|thanks|thank|yes|yeah|yep|no|nah|nope|who|what|why|busy|sorry|sure)\b", re.I
)


def _just_answering_the_phone(text: str) -> bool:
    if _GREETING_ONLY.match(text):
        return True
    words = re.findall(r"[A-Za-z']+", text)
    return 0 < len(words) <= 3 and "?" not in text and not _ANSWER_WORDS.search(text)


# People answer the phone by speaking first ("Hello?", "Jason speaking"). 6 Nov:
# the AI greeted the instant the line opened, on top of that, on 3 of 4 real
# answers. Now it listens first: once they stop for HELLO_GAP_S, or after
# GREET_WAIT_S of silence, it greets. GREET_MAX_WAIT_S caps a long voicemail.
GREET_WAIT_S = float(os.getenv("GREET_WAIT_S", "3.0"))
HELLO_GAP_S = float(os.getenv("HELLO_GAP_S", "0.1"))
GREET_MAX_WAIT_S = float(os.getenv("GREET_MAX_WAIT_S", "8.0"))


# The opening is the same sentence on every call of a campaign. 18 Nov: making it
# afresh for every dial (voicemails and failed calls too) was two thirds of the
# Cartesia credits. Made once per text and voice, reused after.
# 19 Nov: the in-memory cache had 0 hits, because each call is its own process.
# So it is kept on disk as well, shared by every call in the worker container (a
# redeploy starts it empty, and the first call makes it again).
_PRERENDER_CACHE: dict[tuple[str, str], list] = {}
OPENING_CACHE_DIR = os.getenv("OPENING_CACHE_DIR", "/tmp/cocally-opening-cache")


def _opening_cache_path(text: str) -> str:
    import hashlib

    # Everything that changes how the line sounds is in the key.
    sig = "|".join(
        [text, TTS_PROVIDER, str(TTS_VOICE), TTS_EMOTION, str(TTS_GAIN_DB), str(TTS_CLARITY), str(TTS_CALM), "v1"]
    )
    return os.path.join(OPENING_CACHE_DIR, hashlib.sha256(sig.encode()).hexdigest()[:32] + ".pcm")


def _save_opening(path: str, frames: list) -> None:
    """Frames to one file: a JSON header line, then the 16-bit samples."""
    try:
        f0 = frames[0]
        if any(f.sample_rate != f0.sample_rate or f.num_channels != f0.num_channels for f in frames):
            return
        head = {"rate": f0.sample_rate, "channels": f0.num_channels, "sizes": [f.samples_per_channel for f in frames]}
        os.makedirs(OPENING_CACHE_DIR, exist_ok=True)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as fh:
            fh.write(json.dumps(head).encode() + b"\n")
            for f in frames:
                fh.write(bytes(f.data))
        os.replace(tmp, path)  # whole or not at all: a call starting meanwhile never reads half a file
    except Exception as e:  # noqa: BLE001 — the cache is only a saving
        logger.warning("opening not saved to disk (%s)", e)


def _load_opening(path: str) -> list | None:
    try:
        with open(path, "rb") as fh:
            head = json.loads(fh.readline())
            pcm = fh.read()
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001
        logger.warning("opening on disk unreadable (%s): making it again", e)
        return None
    rate, ch, frames, pos = head["rate"], head["channels"], [], 0
    for n in head["sizes"]:
        size = n * ch * 2
        if pos + size > len(pcm):
            return None  # cut short: make it again
        frames.append(rtc.AudioFrame(pcm[pos : pos + size], rate, ch, n))
        pos += size
    return frames or None


async def _prerender(tts_engine, text: str):  # noqa: ANN001, ANN202
    """The opening line as audio frames, or None (then it is synthesised live)."""
    key = (text, f"{TTS_PROVIDER}:{TTS_VOICE}")
    if key in _PRERENDER_CACHE:
        logger.info("opening from the cache")
        return _PRERENDER_CACHE[key]
    path = _opening_cache_path(text)
    frames = await asyncio.to_thread(_load_opening, path)
    if frames:
        logger.info("opening from the disk cache")
        _PRERENDER_CACHE[key] = frames
        return frames
    try:
        t0 = time.monotonic()
        frames = []
        shaper = _VoiceShaper()
        async with tts_engine.synthesize(_calm_text(text)) as stream:
            async for ev in stream:
                frame = ev.frame
                if isinstance(frame, rtc.AudioFrame):
                    frame = shaper.shape(frame)  # as tts_node does for live speech
                frames.append(frame)
        logger.info("opening pre-rendered in %.2fs", time.monotonic() - t0)
        if frames:
            _PRERENDER_CACHE[key] = frames
            # Only Emma's own voice is kept: a take made by a backup voice while
            # the main one was down would otherwise open every call after it.
            status = getattr(tts_engine, "_status", None)
            if not status or getattr(status[0], "available", True):
                await asyncio.to_thread(_save_opening, path, frames)
            else:
                logger.warning("opening made by a backup voice: not saved to disk")
        return frames or None
    except Exception as e:  # noqa: BLE001 — live synthesis is the fallback
        logger.warning("opening pre-render failed (%s): speaking it live", e)
        return None


# Every fixed line Emma says (the script lines, the callback and goodbye lines,
# the hold and re-ask lines) is the same audio on every call. 23 Nov: kept on
# disk the first time it is spoken, and served from there after, like the
# opening. Same voice and shaping, so it sounds the same; about 85% fewer
# Cartesia credits, and no wait for synthesis. Words the model makes up, and
# anything that differs by a character, are still spoken live.
LINE_CACHE = os.getenv("LINE_CACHE", "1") == "1"
STALL_LINE = "Sorry, I didn't quite catch that. Could you say it again?"
def _fixed_constants() -> tuple[str, ...]:
    """The worker's own fixed lines (a function: some are defined further down)."""
    return (
        HOLD_LINE,
        YES_NO_REASK,
        UNWELL_LINE,
        APOLOGY_LINE,
        AI_ANSWER_LINE_NO_CLIENT,
        PERSON_LINE,
        DEAD_AIR_REPROMPT_LINE,
        DEAD_AIR_GOODBYE_LINE,
        STALL_LINE,
        CALLBACK_AFTER_TRANSFER_LINE,
        CALLBACK_SOON_LINE,
        "No worries. Is he around for a quick chat, or is there a better time to call him?",
        "No worries. Is she around for a quick chat, or is there a better time to call her?",
        "No worries. Are they around for a quick chat, or is there a better time to call them?",
    )


def _split_fixed(chunk: str, lines: list[str]) -> list[tuple[bool, str]]:
    """A chunk of a reply cut into (is_fixed_line, text) pieces, in order. The
    longest line wins where two overlap (a line can contain a shorter one)."""
    out: list[tuple[bool, str]] = []
    rest = chunk
    while rest:
        best = None
        for line in lines:
            i = rest.find(line)
            if i >= 0 and (best is None or i < best[0] or (i == best[0] and len(line) > len(best[1]))):
                best = (i, line)
        if best is None:
            out.append((False, rest))
            break
        i, line = best
        if rest[:i]:
            out.append((False, rest[:i]))
        out.append((True, line))
        rest = rest[i + len(line):]
    return out


async def _wait_for_their_hello(session, qualifier) -> str:  # noqa: ANN001
    """'spoke' once they said something and paused, 'silent' if they said nothing,
    'skip' if the call is no longer ours to greet (a gate, a hang-up)."""
    t0 = time.monotonic()
    heard, quiet_since = False, None
    while True:
        if qualifier.closing or qualifier.awaiting_connect or qualifier._transfer_triggered or qualifier.gate_heard:
            # A carrier's "To connect your call, press one" is not their hello. 6 Nov:
            # the greeting started into the gate 70 ms before the digit went out.
            return "skip"
        now = time.monotonic()
        if getattr(session, "user_state", None) == "speaking":
            heard, quiet_since = True, None
        elif heard:
            quiet_since = quiet_since or now
            if now - quiet_since >= HELLO_GAP_S:
                return "spoke"
        elif now - t0 >= GREET_WAIT_S:
            return "silent"
        if now - t0 >= GREET_MAX_WAIT_S:
            return "spoke" if heard else "silent"
        await asyncio.sleep(0.05)


FIRST_GREETING_WAIT_S = float(os.getenv("FIRST_GREETING_WAIT_S", "0.6"))
# 18 Nov (test): "I'm good. Are you?" got no "I'm doing well" back. A short
# "you?" after their own answer is the question too; "Who are you?" is not.
_ASKED_HOW_WE_ARE = re.compile(
    r"how (are|r) (you|ya)|how'?s it going|how about you|and you\b|yourself\b|how'?s your day"
    r"|\b(good|fine|well|great|okay|ok|alright|all right|not bad|pretty good|doing good)\b[^?]*\b(are|and|how about)?\s*(you|ya)\s*\?",
    re.I,
)
# 18 Nov (6:07pm): "I'm in hospital at the moment... nearly asleep" got the
# bill question and six tries at the callback question. Someone in hospital, ill,
# or looking after someone who is, gets a kind goodbye and nothing else.
_UNWELL = re.compile(
    r"\b(in (the )?hospital|hospitali[sz]ed|having (an )?operation|(had|having) surgery|heart attack|chemo(therapy)?"
    r"|(i'?m|i am|been|feeling) (really |very |quite |a bit )?(sick|unwell|ill|crook)\b|not feeling (very |too )?well"
    r"|passed away|funeral|just lost (my|our))",
    re.I,
)
UNWELL_LINE = "Oh, I'm sorry to hear that. We'll leave you to it. Take care!"
# Abuse or "go away": say sorry once and hang up. 6 Nov: "F*** off, Daniel."
# Asking not to be called again is an opt-out, handled by the engine, not here.
_HOSTILE = re.compile(
    r"\bf+u+c*k+(ing|in)?\b|\bf\*{2,}|\bpiss off\b|\bbugger off\b|\bget lost\b|\bgo away\b|\bleave me alone\b"
    r"|\bshut up\b|\bscam(mer)?s?\b.*\b(off|away)\b|\bp\*+ off\b|\bpack off\b",
    re.I,
)
APOLOGY_LINE = "Sorry to have bothered you. Have a great day."
# Same wording as OPT_OUT_PATTERN in apps/api/src/modules/engine/lines.ts: keep in
# step. 9 Nov: "I don't want you ringing me up" matched nothing and got the next
# script line. Decided before the model gets the turn; it never talks through one.
_OPT_OUT_REQUEST = re.compile(
    r"\b(?:don'?t (call|ring|contact|phone)( me)?( again| back)?"
    r"|do not (call|ring|contact|phone)"
    r"|(don'?t|do not) want (you |anyone |any ?body |people |them )?(to )?(call|ring|contact|phon|bother)\w*"
    r"|stop (calling|ringing|phoning|bothering)"
    r"|quit (calling|ringing|phoning)"
    r"|leave me alone"
    r"|you (can'?t|cannot|can not|shouldn'?t|should not|are not allowed to|aren'?t allowed to) (call|ring|phone|contact)\w* (me|this number|here)"
    r"|never (call|ring) (me|here|this number)"
    r"|remove (me|my (number|details))"
    r"|take (me|my (number|details)) off"
    r"|lose my number"
    r"|unsubscribe"
    r"|no more calls"
    r"|delete my (number|details)"
    r"|d\.? ?n\.? ?c\b"
    r"|do[ -]not[ -]call"
    r"|not interested in (any|being) call"
    r"|(make|lodge|file|put in|raise|making|lodging) a complaint"
    r"|(i'?ll|i will|i'?m going to|gonna|going to) (complain|report)"
    r"|report (you|this|your company)"
    r"|\bacma\b"
    r"|ombudsman)",
    re.I,
)
# Asked whether they are talking to an AI: always answered truthfully, by code.
_AI_WORDS = r"(a\.? ?i\.?|bot|robot|chat ?bot|machine|computer|recording|automated( \w+)?|human|real( person| human)?|person)"
_AI_QUESTION = re.compile(
    rf"\b(are|r) (you|u) (an? |really |actually |even |just |some )*{_AI_WORDS}(?! (who|that|from|with|of)\b)\b"
    r"|\b(is|was) (this|that|it) (an? |really |actually |just |some )*(a\.? ?i\.?|bot|robot|chat ?bot|machine|computer|recording|automated( \w+)?|human|real person|person)\b"
    r"|\bam i (talking|speaking) (to|with) (an? |a real |some |real )*(a\.? ?i\.?|bot|robot|chat ?bot|machine|computer|recording|human|person)\b"
    r"|\byou (sound|sounds) like (an? )(a\.? ?i\.?|bot|robot|machine|computer|recording)\b"
    # 10 Nov: "You're AI. You're not a real person." got "Good..." and a cut-off line.
    r"|\byou'?re (an? |just |only |obviously |clearly )*(a\.? ?i\.?|bot|robot|chat ?bot|machine|computer|recording)\b"
    r"|\byou('?re| are) not (a |an )?(real|human|person|real person)\b"
    r"|\b(this|that|it)('s| is) (an? |just |only )*(a\.? ?i\.?|robot|bot|chat ?bot|machine|computer|recording|automated)\b"
    # 3 Dec: "This sounds like AI." got the bill question, and they hung up.
    r"|\bsounds? (\w+ ){0,3}like (an? |some |some kind of |one of those )*(a\.? ?i\.?|bot|robot|chat ?bot|machine|computer|recording)\b"
    r"|\bsounds? (\w+ ){0,2}(automated|robotic|computeri[sz]ed|pre-?recorded)\b"
    r"|\bi'?m (talking|speaking) (to|with) (an? |some )*(a\.? ?i\.?|bot|robot|chat ?bot|machine|computer|recording)\b",
    re.I,
)
_NOT_AN_AI = re.compile(
    r"\b(don'?t|do not) (want to|wanna) (talk|speak) (to|with) (an? |some )?(a\.? ?i\.?|bot|robot|machine|computer)\b",
    re.I,
)
AI_ANSWER_LINE = "Yes, I'm an AI assistant calling for {client}. I can connect you with one of our specialists."
AI_ANSWER_LINE_NO_CLIENT = "Yes, I'm an AI assistant. I can connect you with one of our specialists."
PERSON_LINE = "No problem, I'll connect you with a specialist now."
# They said goodbye. 9 Nov: "Goodbye." let the model try to hang up, the guard
# refused because the AI had not said goodbye, and the model made up a reply.
_CUSTOMER_GOODBYE = re.compile(
    r"^\W*(?:(?:ok(?:ay)?|right|alright|thanks?|thank you|no thanks?|no thank you|cheers|yeah|nah)\W+)*"
    r"(?:good ?bye|bye(?:\W+bye)*|see ya|see you)(?:\W+(?:now|then|mate|for now|thanks?|thank you))*\W*$",
    re.I,
)
# Words the model may not put in front of a script line: 9 Nov, "You just ended the
# call on me, I didn't say goodbye." Promises and numbers are never its to make.
_BAD_REACTION = re.compile(
    r"\b(you (just|did|said|ended|hung|never|didn'?t)|i didn'?t|i did not|what do you|hung up|end(ed)? the call"
    r"|goodbye|bye|saves?|saving|savings|discount|cheap\w*|guarantee\w*|free|percent|dollars?|cents?|\d+)\b|\$",
    re.I,
)
# Words from the model that are not a script line, in a row, before the call is closed.
MAX_BLOCKED_LINES = 3
# "I'm fine with my bills": the vendor wants a rebuttal, then a callback offer,
# then a goodbye, in that order. Decided here because the model did not keep to
# it (5 Nov eval: "No. My bill is fine" went straight to the goodbye). A plain
# "I'm fine" answers "how are you" and is not an objection.
_BILL_OBJECTION = re.compile(
    r"\b(fine|happy|good|satisfied) with (my|the|our|what)\b"
    r"|\b(bills?|offer|plan|deal|provider|retailer|company)\b[^.?!]{0,20}\b(is|are|'s)\b[^.?!]{0,10}\b(fine|ok|okay|good|alright)\b"
    r"|\bnot interested\b(?! in (any|being) call)"
    r"|\brecently (changed|switched)\b"
    # 6 Nov: "No, mate. I don't need it." got the goodbye, not the rebuttal.
    r"|\bdon'?t (really )?(need|want) (it|this|that|anything|any of (it|that)|attention)\b",
    re.I,
)
# Asking not to be called is an opt-out, never a rebuttal.
_OPT_OUT_WORDS = re.compile(r"don'?t call|do not call|stop calling|remove me|take me off|\bDNC\b|register|complaint|not interested in (any|being) call", re.I)
_OBJECTION_DECLINE = re.compile(
    r"^\W*(no|nah|nope)\b|\b(i'?m|we'?re|it'?s) (fine|good|right|okay|ok)\b|not interested|no thanks|no thank you|no need|not now|don'?t (need|want)",
    re.I,
)
# The carrier's gate in front of the handset, agreed with the vendor: "To connect
# your call, press two." The digit changes on every prompt.
# With the noise filter on, or the greeting playing over it, often only the tail
# survives ("press seven.", 5 Nov, 8 calls) and no final transcript ever comes.
# So a short phrase ending in "press <digit>" counts too, partials included.
_GATE_PROMPT = re.compile(r"to connect (your|the) call", re.I)
_GATE_DIGIT = re.compile(r"\bpress (zero|one|two|three|four|five|six|seven|eight|nine|\d)[.!?]?\s*$", re.I)
GATE_PROMPT_MAX_WORDS = 9
# After the digit, the carrier's own words while it connects. 9 Nov (Stuart): "Thanks,
# Emma. Please stay on the line." took the greeting, and the person who then said
# "Hello?" only got "Are you the account holder?" with no idea who was calling.
_GATE_CONNECTING = re.compile(
    r"\bstay on the line\b|\bplease (hold|wait)\b|\bconnecting (you|your call)\b|\bputting you through\b|^\W*thanks?\b[^.?!]{0,12}\W*$",
    re.I,
)
# The gate re-prompts about every 9 s. A partial and its final are one prompt.
GATE_REPRESS_S = 4.0
_GATE_WORDS = {w: str(i) for i, w in enumerate("zero one two three four five six seven eight nine".split())}
GATE_MAX_PRESSES = 3
# After pressing: no word from anyone in this long means nobody picked up.
GATE_ANSWER_TIMEOUT_S = float(os.getenv("GATE_ANSWER_TIMEOUT_S", "45"))
# How long after pick-up later words can still overturn a HUMAN verdict.
AMD_REVISE_WINDOW_S = 20.0
# Silence after the AI stops talking before it checks, then before it cuts the call.
DEAD_AIR_REPROMPT_S = float(os.getenv("DEAD_AIR_REPROMPT_S", "8"))
DEAD_AIR_HANG_UP_S = float(os.getenv("DEAD_AIR_HANG_UP_S", "7"))
DEAD_AIR_REPROMPT_LINE = "Hello, are you still there?"
DEAD_AIR_GOODBYE_LINE = "I can't hear you, so I'll try another time. Goodbye."
_IVR_PATTERNS = re.compile(
    r"press (one|two|three|four|five|six|seven|eight|nine|zero|[0-9*#])"
    r"|for (sales|service|support|accounts|billing|enquiries|reception)"
    r"|your call is important"
    r"|please (listen carefully|hold|stay on the line|select)"
    r"|main menu"
    r"|all of our operators"
    r"|calls may be (monitored|recorded) for",
    re.I,
)


class _DeadAirWatch:
    """Nobody is responding: ask once, then cut the call.

    Nothing else ends a call that goes quiet. 4 Nov: a mailbox greeting passed as
    a person, the AI asked a question and held the line for 3 min 18 s until it
    was cut by hand. Covers a phone put down as well as a mailbox. Any customer
    speech starts it over. It only reads call state, so it cannot delay a reply."""

    def __init__(self, reprompt, hang_up, stopped, reprompt_s: float, hang_up_s: float) -> None:  # noqa: ANN001
        self._reprompt, self._hang_up, self._stopped = reprompt, hang_up, stopped
        self._reprompt_s, self._hang_up_s = reprompt_s, hang_up_s
        self._asked = False
        self._task: asyncio.Task | None = None
        self._hanging_up: asyncio.Task | None = None
        self._hold_s: float | None = None

    def hold(self, seconds: float) -> None:
        """The customer asked us to wait: the next check-in comes this much later."""
        self._hold_s = seconds

    def arm(self) -> None:
        self.cancel()
        if not self._stopped():
            self._task = asyncio.create_task(self._wait())

    def cancel(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    def customer_spoke(self) -> None:
        self._asked = False
        self.cancel()

    async def _wait(self) -> None:
        wait = self._hang_up_s if self._asked else (self._hold_s or self._reprompt_s)
        await asyncio.sleep(wait)
        self._hold_s = None
        if self._stopped():
            return
        if self._asked:
            # Its own task: the goodbye makes the agent "speaking", which cancels
            # this one (5 Nov: the goodbye played and the line never dropped).
            self._hanging_up = asyncio.create_task(self._hang_up())
        else:
            self._asked = True
            self._reprompt()


def _gate_digit(text: str) -> str | None:
    """The digit a connect gate asks for, or None. A long sentence or a menu
    ("press one for sales") is not the gate."""
    m = _GATE_DIGIT.search(text)
    if not m or len(text.split()) > GATE_PROMPT_MAX_WORDS:
        return None
    return _GATE_WORDS.get(m.group(1).lower(), m.group(1))


def _amd_revises_human(text: str, seconds_live: float | None) -> bool:
    """True when later words prove an earlier HUMAN verdict was a mailbox. Only
    early in the call: "can I leave a message?" a minute in is a real person."""
    return seconds_live is not None and seconds_live <= AMD_REVISE_WINDOW_S and bool(_MACHINE_ONLY_PATTERNS.search(text))


def _classify_amd(text: str) -> str:
    """First-transcript → AMD class. Order matters: a voicemail greeting can
    contain menu-ish words ("press 1 to leave a message"), so voicemail is
    tested first."""
    if _VOICEMAIL_PATTERNS.search(text):
        return "VOICEMAIL"
    if _IVR_PATTERNS.search(text):
        return "IVR"
    # Anything else that a person actually said. A short greeting ("hello",
    # "yeah", "Sarah speaking", "who's this") is the canonical case; a longer
    # first utterance that matched neither machine pattern is still far more
    # likely a talkative human than an undetected machine, and HUMAN is the
    # safe default here because nothing downstream acts on this value — a wrong
    # HUMAN costs a mislabelled report row, a wrong VOICEMAIL would teach the
    # CLI-health model that a good number is producing machines.
    return "HUMAN"


# ── Verbatim script lines ──────────────────────────────────────────────────
#
# The brief's `scriptLines` maps tags ("S2", "Q1") to the client's exact
# wording, and the prompt tells the model to answer with the tag alone. The
# worker swaps each tag for its line before TTS, so the customer hears the
# script word for word, the transcript and chat history hold the real words,
# and the model only has to emit ~3 tokens: no paraphrase, and no line cut off
# mid-sentence by a stalled stream (7 Oct, "One more - do"). Text that is not
# a known tag passes through unchanged, so a model that ignores the format
# still speaks.
_TAG_RE = re.compile(r"\[([A-Z]\d{1,2}Q?)\]")
# Any other short bracketed span is a stage direction the model invented
# ("[Awaiting response]", "[End of conversation]", seen 25 Oct) and is never
# spoken. Past _BRACKET_MAX characters an open "[" is ordinary text.
_BRACKET_RE = re.compile(r"\[[^\[\]\n]{0,48}\]")
_BRACKET_MAX = 50


def expand_script_tags(text: str, lines: dict[str, str]) -> str:
    """Whole-string version of the stream expander (tests, logging)."""
    out = _BRACKET_RE.sub(lambda m: f" {lines[m.group(0)[1:-1]]} " if m.group(0)[1:-1] in lines else " ", text)
    return re.sub(r"\s+", " ", out).strip()


async def _expand_tag_stream(
    chunks,
    lines: dict[str, str],
    blocked: frozenset[str] = frozenset(),
    asked: frozenset[str] = frozenset(),
    advance: dict[str, str] | None = None,
    own_words=None,  # noqa: ANN001 — words matching no script line -> what to say instead
):  # noqa: ANN001, ANN201 — llm_node chunk stream
    """Stream form for `llm_node`: text passes straight through except a
    possible partial tag, which is held until it completes (or cannot).

    The reply ENDS at the first script step (any non-Q tag), at any tagged
    line that asks a question, or at the first "?" in the model's own words:
    the customer has to answer it first. Whatever
    the model writes after that is dropped, unspoken. 25 Oct eval, gpt-oss:
    "[S1][S2]" (two questions at once), "[S2]We have both electricity and
    gas.[S3]Around $250 a month." (the model answering for the customer), and
    "[Q6] ... (We'll use schedule_callback)" all ended up in the TTS before
    this. Tool calls still pass through. `blocked` tags are never spoken (the
    callback question once a callback is booked). `asked` holds the steps
    already said in full; a repeat-question tag ([S2Q]) for a step not yet
    asked is spoken as the full step: the model reached for the short form on
    the first ask (28 Oct eval), dropping "No problem. Just to get a rough
    idea..." from step 3."""
    buf = ""
    last = ""  # last character yielded; "" = nothing spoken yet
    done = False
    spoken: set[str] = set()

    def _line(tag: str) -> str:
        nonlocal done
        tag = (advance or {}).get(tag, tag)
        if tag in spoken:
            # 6 Nov: "[Q1] [Q1] [S1Q]" said "I'm calling from Australian Deal" twice.
            return " "
        spoken.add(tag)
        if tag.endswith("Q") and tag[:-1] in lines and tag[:-1] not in asked and tag[0] == "S":
            tag = tag[:-1]
        elif tag[0] == "S" and not tag.endswith("Q") and tag in asked and f"{tag}Q" in lines:
            # Asked before: only the question again, never the whole step
            # (2 Nov eval: the offer answer, then all of step 2 a second time).
            tag = f"{tag}Q"
        if tag not in lines or tag in blocked:
            return " "
        line = lines[tag]
        if tag[0] != "Q" or line.rstrip().endswith("?"):
            done = True
        return f" {line} "

    flat_of = {tag: re.sub(r"\s+", " ", line).strip() for tag, line in lines.items() if tag not in blocked}
    # A written-out repeat of a step not yet asked is completed to the full step.
    full_for = {
        flat_of[t]: flat_of[t[:-1]]
        for t in flat_of
        if t.endswith("Q") and t[0] == "S" and t[:-1] in flat_of and t[:-1] not in asked
    }
    # ...and a written-out step already asked comes out as its short question.
    full_for.update({
        flat_of[t]: flat_of[f"{t}Q"]
        for t in flat_of
        if t[0] == "S" and not t.endswith("Q") and t in asked and f"{t}Q" in flat_of
    })
    flats = list(flat_of.values())
    pend = ""  # the model's own words, held until "?" or the end of the reply

    def _complete(text: str) -> str:
        """The model often writes a script line out instead of its tag, and
        trims it: 25 Oct S3 lost "Like 200 to 300 dollars, or more than
        that?", 28 Oct S4 came out as only "Which energy company are you
        currently with?". If the words are part of a script line, the whole
        line is spoken instead. A short acknowledgement in front ("Got it.")
        is dropped: every script line opens with its own."""
        # A sentence naming one of our tools is the model talking to itself
        # ("We need to call end_call."), never something to say aloud.
        text = re.sub(r"[^.!?]*\b(end_call|request_transfer|schedule_callback|opt_out)\b[^.!?]*[.!?]?", "", text).strip()
        words = text.split()
        for i in range(len(words)):
            tail = " ".join(words[i:])
            if len(tail) < 20:
                break
            # Shortest line holding the words: a repeated question alone
            # ([S2Q]) must not grow back into the whole step.
            hits = [flat for flat in flats if tail.lower() in flat.lower()]
            if hits:
                flat = min(hits, key=len)
                flat = full_for.get(flat, flat)
                head = " ".join(words[:i])
                return f"{head} {flat}".strip() if i > 4 and not _BAD_REACTION.search(head) else flat
        return own_words(text) if own_words is not None and text else text

    def _reaction(head: str, tag: str) -> str:
        """The model's own words in front of a script line: a short warm
        reaction ("I'm doing well, thanks for asking!", "Oh, I hear you.") is
        spoken; anything longer than 12 words is dropped, and so is any
        reaction before a line that opens with its own acknowledgement
        ("No problem.", "Okay, thanks for that.", "I understand."), which
        would double up."""
        if not head.strip():
            return head
        if len(head.split()) > 12 or _BAD_REACTION.search(head):
            return " "
        bare = re.sub(r"\s+", " ", head).strip().lower().rstrip(".!,? ")
        if len(bare) >= 15 and any(bare in flat.lower() for flat in flat_of.values()):
            # 10 Nov: "[Q1] I'm calling from Australian Deal, an energy broker. [S1Q]"
            # said the playbook answer twice. Script words belong to their tag.
            return " "
        if tag.endswith("Q") and tag[:-1] in lines and tag[:-1] not in asked and tag[0] == "S":
            tag = tag[:-1]
        line = lines.get(tag, "").strip().lower()
        if re.match(r"(no problem|no worries|okay|ok\b|perfect|sure|great|i understand|thanks|thank you|sorry|i'm sorry)", line):
            return " "
        return head

    def _drain(final: bool) -> str:
        nonlocal buf, last, done, pend
        out = ""
        while buf and not done:
            i = buf.find("[")
            text = buf if i < 0 else buf[:i]
            b = text.find("{")
            if b >= 0:
                # JSON in the reply is the model writing a tool call as text
                # (28 Oct eval: '...Goodbye.{"when": ...}Now end call.'),
                # never speech: the reply ends where it starts.
                text = text[:b]
                out += _complete(pend + text) if (pend + text).strip() else ""
                pend = ""
                done = True
                break
            q = text.find("?")
            if q >= 0:  # the model's own words end at their first question too
                out += _complete(pend + text[: q + 1])
                pend = ""
                done = True
                break
            if i < 0:
                pend, buf = pend + buf, ""
                break
            # A tag follows: the words before it are the model's own reaction.
            m_next = _BRACKET_RE.match(buf[i:])
            rest = buf[i:]
            if not m_next and not final and len(rest) < _BRACKET_MAX and "]" not in rest and "\n" not in rest:
                # 17 Nov (Trevor, Emilia): "[S" arrived before "1Q]", the words in
                # front went out unchecked and Q1 was said twice. Hold them until
                # the tag is whole, so they get the same check as any reaction.
                pend, buf = pend + text, rest
                break
            head = _reaction(pend + text, m_next.group(0)[1:-1]) if m_next else pend + text
            out, pend, buf = out + head, "", buf[i:]
            m = _BRACKET_RE.match(buf)
            if m:
                out += _line(m.group(0)[1:-1])
                buf = buf[m.end():]
            elif not final and len(buf) < _BRACKET_MAX and "]" not in buf and "\n" not in buf:
                break  # may still become a tag; wait for the next chunk
            else:
                pend, buf = buf[0], buf[1:]
        if final and not done:
            out += _complete((pend + buf).strip()) if (pend + buf).strip() else ""
            pend = buf = ""
        if done:
            buf = ""  # the rest of this reply is never spoken
        # Tag padding never doubles a space or leads the reply.
        out = re.sub(r" {2,}", " ", out)
        if (last == "" or last == " ") and out.startswith(" "):
            out = out[1:]
        if final:
            out = out.rstrip()
        if out:
            last = out[-1]
        return out

    async for chunk in chunks:
        if done and not (isinstance(chunk, ChatChunk) and chunk.delta is not None and chunk.delta.tool_calls):
            if isinstance(chunk, ChatChunk) and chunk.usage is not None:
                yield ChatChunk(id=chunk.id, usage=chunk.usage)
            continue
        if isinstance(chunk, str):
            buf += chunk
        elif isinstance(chunk, ChatChunk) and chunk.delta is not None and chunk.delta.content:
            buf += chunk.delta.content
            if chunk.delta.tool_calls or chunk.usage is not None:
                yield ChatChunk(id=chunk.id, delta=ChoiceDelta(role=chunk.delta.role, tool_calls=chunk.delta.tool_calls), usage=chunk.usage)
        else:
            yield chunk
            continue
        text = _drain(final=False)
        if text:
            yield text
    text = _drain(final=True)
    if text:
        yield text


# Words that mean the customer named a time. schedule_callback refuses
# without one: on 25 Oct the model booked "13:30" for a customer who had only
# said "I'm at work and can't talk".
_TIME_WORDS = re.compile(
    r"\d|\b(am|pm|a\.m|p\.m|o'?clock|noon|midday|morning|afternoon|evening|tonight|night|"
    r"today|tomorrow|week|weekend|monday|tuesday|wednesday|thursday|friday|saturday|sunday|"
    r"one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|half|quarter|lunch|"
    r"after work|hour|minutes?)\b",
    re.I,
)


# A phone's call-screening assistant asking who is calling (Google Call
# Screen, Apple Live Voicemail, carrier screening). A person asking "who's
# calling?" is not matched: the model answers that from the playbook.
_SCREENING_PATTERNS = re.compile(
    r"record your name"
    r"|(state|say) your name"
    r"|reason for (your )?call"
    r"|see if (this person|they|he|she)('s| is)? available"
    r"|screening (this|your) call"
    r"|call screen"
    r"|(google|virtual|digital|ai|automated) assistant"
    # 6 Nov, iPhone/Android screening: "I'm an AI assistant recording this call
    # for the person you're trying to reach. Please say who you are and why you're calling."
    r"|recording this call for"
    r"|say who you are"
    r"|why you('re| are) calling"
    # 17 Nov (Sonia), Google Call Assist: "Before I try to connect you, can I ask
    # what you're calling about?" / "...a quick description of why you're calling?"
    r"|call assist"
    r"|before I try to connect you"
    r"|what you('re| are) calling about"
    r"|(more|description) (about|of) why",
    re.I,
)
# What a screening assistant says after we answered it, while it fetches the
# person or falls through to voicemail. Never a turn for the model: 6 Nov the AI
# answered "Please hold while I connect you" with the offer line.
_SCREENING_FOLLOW_UP = re.compile(
    r"^\W*(thank you|thanks)\W*$|please hold|connect(ing)? you|one moment|let (them|him|her) know|is busy|busy (right )?now"
    r"|can'?t (come to|answer) the phone|start talking|hang up when"
    r"|get (the person|them|him|her) on the line|the person you('re| are) trying to reach",
    re.I,
)


# Someone else looks after the bills. 18-19 Nov: "Yes. Oh, it's my husband",
# "My daughter... pays all the bills for me", "Not me": each got the bill question
# again or the goodbye, and the call was lost. Now they are asked for that person.
_SOMEONE_ELSE = re.compile(
    r"\b(my|our|the)\s+(husband|hubby|wife|partner|son|daughter|mum|mom|mother|dad|father|brother|sister"
    r"|boyfriend|girlfriend|son-in-law|daughter-in-law|flatmate|housemate|carer)\b"
    r"|\bnot me\b|\bsomeone else\b|\b(he|she) (does|looks after|pays|handles|takes care)\b",
    re.I,
)
# "My husband and I", "we both do": they are one of the bill payers.
_BOTH_OF_US = re.compile(r"\b(and|&) (i|me)\b|\bboth\b|\bwe (both|do|share)\b|\b(me|i) and (my|our)\b|\bwith my\b", re.I)
_HIM = re.compile(r"\b(husband|hubby|son|dad|father|brother|boyfriend|son-in-law|he)\b", re.I)
_HER = re.compile(r"\b(wife|daughter|mum|mom|mother|sister|girlfriend|daughter-in-law|she)\b", re.I)
SOMEONE_ELSE_PROBE = "around for a quick chat"


def someone_else_line(said: str) -> str:
    """"Is he around...?" with the pronoun for the person they named."""
    he, she = _HIM.search(said), _HER.search(said)
    if he and not she:
        return "No worries. Is he around for a quick chat, or is there a better time to call him?"
    if she and not he:
        return "No worries. Is she around for a quick chat, or is there a better time to call her?"
    return "No worries. Are they around for a quick chat, or is there a better time to call them?"


# Plainly "it's me" to the bill question. 18 Nov (Frankston): "I just said I pay
# them" got the question again.
_BILL_PAYER_YES = re.compile(
    r"\bI (do|pay|look after|handle|take care of)\b(?!n'?t)|\b(that'?s|it'?s) me\b|\bI'?m the (account holder|one)\b", re.I
)
_NOT_AROUND = re.compile(
    r"\b(not (here|home|around|in|available)|at work|(is|he'?s|she'?s|they'?re) (out|away|busy|asleep|working)|no\b|nah\b|nope\b)",
    re.I,
)


# A screener handing the call to the person when its first question ("say your
# name and reason for calling") was spoken over our greeting and never reached a
# turn. 19 Nov (4:48pm, 5:09pm): "Thanks, Emma. Please stay on the line." was taken
# as the customer, and the bill question went to the screener.
_SCREENER_HANDOFF = re.compile(
    r"\bstay on the line\b|\bplease hold\b|\bwhile I (try to )?connect you\b|\bI'?ll (see if|try to) (get|reach|connect)\b"
    r"|\blet (them|him|her) know you'?re (calling|here|on the line)\b",
    re.I,
)


def out_of_area_pattern(retailers: list[str]) -> re.Pattern[str] | None:
    """Regex for a campaign's out-of-area retailers, on the distinctive word of
    each name ("Ergon Energy" -> "ergon"): customers say "I'm with Ergon"."""
    generic = {"energy", "power", "electricity", "gas", "the"}
    words = []
    for name in retailers:
        core = [w for w in re.findall(r"[a-z0-9]+", name.lower()) if w not in generic]
        if core:
            words.append(re.escape(" ".join(core)))
    # "1st Energy" (a retailer the client does serve) comes out of the STT as
    # "First Synergy" / "for Synergy" (27 Oct, specialist call recordings).
    # Synergy right after first/1st/for/fast/forced is that, never out of area.
    if not words:
        return None
    return re.compile(r"(?<!first )(?<!1st )(?<!for )(?<!fast )(?<!forced )(?<!force )\b(" + "|".join(words) + r")\b", re.I)


_NUMBER_WORDS = {
    "a": 1, "an": 1, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
    "nine": 9, "ten": 10, "fifteen": 15, "twenty": 20, "thirty": 30, "forty": 40, "forty-five": 45, "couple of": 2, "few": 3,
}
_RELATIVE_TIME = re.compile(
    r"\bin (?:about |around |like )?(half an hour|\d+|a couple of|a few|a|an|one|two|three|four|five|six|seven|eight|nine|ten|fifteen|twenty|thirty|forty-five|forty)"
    r"(?: (minutes?|mins?|hours?|hrs?))?\b",
    re.I,
)


def _relative_callback_time(said: str, model_when: str) -> str | None:
    """'Call me back in ten minutes' -> now + 10 min, in the offset the model
    used. The model does this sum itself and got it wrong (2 Nov eval: 'in ten
    minutes' at 11:30 booked for 12:00). None when the customer gave no
    relative time, so the model's absolute time stands."""
    from datetime import datetime, timedelta, timezone

    m = _RELATIVE_TIME.search(said or "")
    if not m:
        return None
    amount_s, unit = m.group(1).lower(), (m.group(2) or "").lower()
    if amount_s == "half an hour":
        delta = timedelta(minutes=30)
    else:
        if not unit:
            return None
        n = int(amount_s) if amount_s.isdigit() else _NUMBER_WORDS.get(amount_s.removeprefix("a ").strip(), _NUMBER_WORDS.get(amount_s))
        if not n:
            return None
        delta = timedelta(hours=n) if unit.startswith(("hour", "hr")) else timedelta(minutes=n)
    try:
        tz = datetime.fromisoformat(model_when).tzinfo or timezone.utc
    except ValueError:
        tz = timezone.utc
    return (datetime.now(timezone.utc) + delta).astimezone(tz).replace(microsecond=0).isoformat()


# Customer asking for a person: transferred at once, mid-script if need be.
# "Are you a real person?" is a question, not a request, and is not matched.
_WHO = r"(real |actual |energy )?(person|human|someone|somebody|manager|supervisor|agent|representative|specialist|expert|consultant)"
_HUMAN_REQUEST = re.compile(
    rf"\b((speak|talk) (to|with) (a |an |some |the |your )?{_WHO}"
    rf"|(put|transfer|connect|pass) (me |us )?(through |straight )?(to|with) (a |an |some |the |your )?{_WHO}"
    rf"|(i want|i'd like|i need|give me|get me) (a |an |some |the |your )?{_WHO}\b"
    # 10 Nov: "Ask your supervisor."
    rf"|(ask|get|fetch|call|bring) (a |an |some |the |your )?(manager|supervisor|boss)\b)",
    re.I,
)


class Qualifier(Agent):
    def __init__(self, instructions: str, call_id: str | None, job_ctx: agents.JobContext) -> None:
        super().__init__(instructions=instructions)
        self._call_id = call_id
        self._ctx = job_ctx
        # Set once session.start() returns; lets the score-triggered auto-transfer
        # (not an LLM tool call) actually speak its handoff line.
        self.session_ref: AgentSession | None = None
        self._transfer_triggered = False
        # True from the moment a server-side opt-out rail fires. Latched, never
        # cleared: it blocks transfers, further engine round-trips and any
        # second closing line for the rest of the call.
        self._closing = False
        # Wall-clock (monotonic) instant the customer's audio actually started
        # flowing — the zero point for AMD latency.
        self.audio_live_at: float | None = None
        self._amd_reported = False
        self._amd_class: str | None = None
        # Decoded hold music, if `HOLD_MUSIC_URL` was fetchable. Prefetched at
        # startup so the transfer hand-off never pays for the download. Decoded
        # AT `output_sample_rate` — the two must stay in step or the music plays
        # back at the wrong pitch.
        self.hold_music_pcm: bytes | None = None
        self.output_sample_rate: int = DEFAULT_OUTPUT_SAMPLE_RATE
        # Background tasks we only hold to keep them from being garbage
        # collected mid-flight (asyncio keeps only weak references).
        self._bg_tasks: set[asyncio.Task] = set()
        # The flow's hand-off line (TRANSFER node `announceText`, via the brief);
        # None keeps the default line below.
        self.transfer_line: str | None = None
        # Tag -> exact script wording, from the brief; empty = no expansion.
        self.script_lines: dict[str, str] = {}
        # Set once the VAD has heard the customer speak at all. A SILENCE AMD
        # result only hangs up when this is still False: on 29 Sep a real
        # "Yeah" was never transcribed and SILENCE fired on a live person.
        self.heard_speech = False
        # Connect gate: digit pressed, the handset has not spoken yet.
        self.awaiting_connect = False
        self._handset_live = False
        self.gate_presses = 0
        self._gate_last_press = (None, 0.0)
        # A person has said something other than the gate: stop looking for it.
        self.customer_spoke = False
        self.opening_line: str | None = None
        self._gate_timeout: asyncio.Task | None = None
        # The customer's latest finished turn (see on_user_turn_completed).
        self.last_user_text = ""
        # The text of the AI reply being generated now (see llm_node).
        self.reply_text = ""
        # Tags the model may no longer speak (the callback question, once booked).
        self.blocked_tags: set[str] = set()
        # Undoes the short first-answer end-of-turn cap; called once, on the
        # first completed customer turn.
        self.restore_endpointing = None
        # Campaign rule: retailers the client cannot serve, and the line that
        # closes the call (brief `outOfArea`). None = no such rule.
        self.out_of_area_re: re.Pattern[str] | None = None
        self.out_of_area_line = ""
        # Said once to a call-screening assistant (brief `screeningLine`).
        self.screening_line = ""
        self.client_name = ""
        self._blocked_lines = 0
        self._screening_answered = False
        # How far "I'm fine with my bills" has gone: 1 rebuttal, 2 callback offer.
        self._objection_stage = 0
        self._objection_pending = False
        self._first_turn_done = False
        # Their "Hello?" before the greeting is answered by the greeting itself.
        # By end of speech, not by when the turn completes: endpointing can
        # finish that turn just after the greeting has started.
        self.greeting_started = False
        self.gate_heard = False
        self._opening_repeated = False
        self._filler_wait: asyncio.Task | None = None
        # Set when a turn is deliberately left without a reply (a screener still
        # talking, a thinking noise): the stall guard must not fill the gap.
        self.quiet_on_purpose = False
        self._screening_said = 0
        self._out_of_area_asked = False
        self._screener_handed_over = False
        # The transfer was not picked up: asking when to call back (no second transfer).
        self._callback_after_transfer = False
        # Called when a reply's first audio comes from a saved line (no TTS metrics then).
        self.on_cached_audio = None
        # The "is he around?" question was asked; a new person may come to the phone.
        self._someone_else_asked = False
        self._new_person = False
        self.greeting_started_at: float | None = None
        # The opening has played to its end: whatever they say now is an answer.
        self.greeting_done = False
        self.last_speech_end: float | None = None
        self.dead_air: "_DeadAirWatch | None" = None

    def _fixed_lines(self) -> list[str]:
        """The lines served from saved audio on this call, as the voice reads them."""
        lines = [*self.script_lines.values(), *_fixed_constants()]
        if self.opening_line:
            lines.append(self.opening_line)
        if self.client_name:
            lines.append(AI_ANSWER_LINE.format(client=self.client_name))
        out = {_calm_text(l).strip() for l in lines if l and len(l.strip()) >= 12}
        return sorted(out, key=len, reverse=True)

    async def tts_node(self, text, model_settings):  # noqa: ANN001, ANN201 — framework signature
        if not LINE_CACHE:
            shaper = _VoiceShaper()
            async for frame in Agent.default.tts_node(self, _calm_stream(text), model_settings):
                if isinstance(frame, rtc.AudioFrame):
                    frame = shaper.shape(frame)
                yield frame
            return

        lines = self._fixed_lines()
        pieces: asyncio.Queue = asyncio.Queue()
        END = object()

        async def _read() -> None:
            try:
                async for chunk in _calm_stream(text):
                    for fixed, piece in _split_fixed(chunk, lines):
                        await pieces.put((fixed, piece))
            finally:
                await pieces.put(END)

        reader = asyncio.create_task(_read())
        held = None  # a piece taken off the queue by the live stream that ends it
        first = True
        try:
            while True:
                item = held if held is not None else await pieces.get()
                held = None
                if item is END:
                    break
                fixed, piece = item
                if fixed:
                    frames = await self._saved_line(piece)
                    if frames:
                        if first and self.on_cached_audio is not None:
                            self.on_cached_audio()
                        for f in frames:
                            yield f
                    else:
                        # Not saved yet: spoken live, and kept if it was said in full.
                        shaper, said = _VoiceShaper(), []

                        async def _one(t=piece):  # noqa: ANN202
                            yield t

                        async for frame in Agent.default.tts_node(self, _one(), model_settings):
                            if isinstance(frame, rtc.AudioFrame):
                                frame = shaper.shape(frame)
                                said.append(frame)
                            yield frame
                        if said:
                            self.spawn(self._keep_line(piece, said))
                    first = False
                    continue

                # The model's own words: one live stream until the next fixed line.
                async def _live(start=piece):  # noqa: ANN202
                    nonlocal held
                    yield start
                    while True:
                        nxt = await pieces.get()
                        if nxt is END or nxt[0]:
                            held = nxt
                            return
                        yield nxt[1]

                shaper = _VoiceShaper()
                async for frame in Agent.default.tts_node(self, _live(), model_settings):
                    if isinstance(frame, rtc.AudioFrame):
                        frame = shaper.shape(frame)
                    yield frame
                first = False
        finally:
            reader.cancel()

    async def _saved_line(self, line: str) -> list | None:
        key = (line, f"{TTS_PROVIDER}:{TTS_VOICE}")
        if key in _PRERENDER_CACHE:
            return _PRERENDER_CACHE[key]
        frames = await asyncio.to_thread(_load_opening, _opening_cache_path(line))
        if frames:
            _PRERENDER_CACHE[key] = frames
        return frames

    async def _keep_line(self, line: str, frames: list) -> None:
        """Save a fixed line spoken in full, unless a backup voice spoke it."""
        status = getattr(getattr(self.session_ref, "tts", None), "_status", None)
        if status and not getattr(status[0], "available", True):
            return
        _PRERENDER_CACHE[(line, f"{TTS_PROVIDER}:{TTS_VOICE}")] = frames
        await asyncio.to_thread(_save_opening, _opening_cache_path(line), frames)

    async def llm_node(self, chat_ctx, tools, model_settings):  # noqa: ANN001, ANN201 — framework signature
        if self._closing:
            # The call is ending (closing line said, opt-out, out of area):
            # nothing more is spoken, whatever the model wants to add after a
            # tool result (28 Oct eval: "...great day!We need to call end_call.").
            return
        # What this reply says, for tools called in the same reply (end_call
        # checks for a goodbye before the reply reaches the chat history).
        self.reply_text = ""
        # gpt-oss now and then returns a reply with no words and no tool call
        # (its reasoning, then nothing; 28 Oct eval, ~1 in 7 runs). Silence
        # would wait 2.5 s for the stall guard and its "sorry, I didn't catch
        # that", so an empty reply is asked for again, once, at once.
        for attempt in (1, 2):
            stream = Agent.default.llm_node(self, chat_ctx, tools, model_settings)
            # Only the first try has the first-word deadline; the retry waits
            # on the normal fallback chain.
            stream = _first_word_deadline(stream, LLM_FIRST_WORD_DEADLINE_S if attempt == 1 else 0)
            if self.script_lines:
                lines, advance = self._lines_for_reply()
                stream = _expand_tag_stream(stream, lines, frozenset(self.blocked_tags), self._steps_asked(), advance, self._guard_own_words)
            produced = False
            try:
                async for chunk in stream:
                    if isinstance(chunk, str):
                        self.reply_text += chunk
                        produced = produced or bool(chunk.strip())
                    elif isinstance(chunk, ChatChunk) and chunk.delta is not None:
                        if chunk.delta.content:
                            self.reply_text += chunk.delta.content
                            produced = produced or bool(chunk.delta.content.strip())
                        if chunk.delta.tool_calls:
                            produced = True
                    yield chunk
            except _FirstWordTimeout:
                logger.warning(
                    "LLM no first word in %.1fs (call=%s) — asking again", LLM_FIRST_WORD_DEADLINE_S, self._call_id
                )
                continue
            if produced or self._closing or attempt == 2:
                break
            logger.warning("empty LLM reply (call=%s) — asking again", self._call_id)

    async def transcription_node(self, text, model_settings):  # noqa: ANN001, ANN201 — framework signature
        """The words of a reply that is really being spoken. The hang-up after a
        goodbye starts here and not in `llm_node`, which also runs for drafts
        (preemptive generation) that may be thrown away. 3 Dec, own-number test:
        the first word was heard as "No.", the draft answer was the goodbye, the
        opening was played instead, and the discarded draft cut the call."""
        said = ""
        async for delta in text:
            said += str(delta)
            yield delta
        if not self._closing and self._ends_call(said):
            self.spawn(self._end_after_reply())

    def _ends_call(self, text: str) -> bool:
        """A reply that closes the call: a script closing line (E tags, e.g.
        "No worries. Thank you for your time. Have a great day!"), or a goodbye
        once a callback is booked. 28 Oct eval: after the goodbye the model
        wrote end_call as text instead of calling it, leaving the line open."""
        flat = re.sub(r"\s+", " ", text).strip().lower()
        if not flat:
            return False
        for tag, line in self.script_lines.items():
            if tag.startswith("E") and re.sub(r"\s+", " ", line).strip().lower()[-30:] in flat:
                return True
        return "Q6" in self.blocked_tags and bool(re.search(r"\b(bye|goodbye|take care|talk (to you )?(soon|then|tomorrow))\b", flat))

    async def _end_after_reply(self) -> None:
        """Hang up once the closing line has played (same as end_call)."""
        if self._closing:
            return
        self._closing = True
        self._transfer_triggered = True
        logger.info("closing line said (call=%s) — hanging up after it plays", self._call_id)
        await asyncio.sleep(0.3)  # let the reply start before waiting for quiet
        await _wait_until_quiet(self.session_ref, grace=20.0, quiet_for=0.5)
        await asyncio.sleep(0.5)
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason="closing line said")

    @property
    def closing(self) -> bool:
        """True once an opt-out rail has fired — no more turns, no transfers."""
        return self._closing

    def spawn(self, coro) -> asyncio.Task:  # noqa: ANN001 — any coroutine
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    # ── Transfer ───────────────────────────────────────────────────────────

    @function_tool
    async def request_transfer(self, reason: str) -> str:
        """Bring a human specialist onto the call once the lead is qualified.

        Args:
            reason: one short line on why they qualify (for the agent's card).
        """
        missing = self._last_step_missing()
        if missing:
            # 28 Oct eval: the model transferred on "Yes I do." with three
            # questions still to ask. The specialist needs all the answers.
            logger.info("request_transfer(call=%s) refused: step %s not asked yet", self._call_id, missing)
            return f"Not yet: the script is not finished. Output the tag of the next step you have not asked yet (the last one is [{missing}])."
        if self._consent_pending() and _CONSENT_NO.search(self.last_user_text or ""):
            logger.info("request_transfer(call=%s) refused: they said no to being put through", self._call_id)
            return "Not transferred: they said no to being put through. Output [Q6] to book a callback."
        text = await self._do_transfer(reason)
        if text is None:
            # The worker has already spoken (or is speaking) every line this
            # path needs. Without StopResponse the model writes its own reply
            # to the tool result — on 28 Sep 19:10 that was "Noted. One
            # more..." after a declined transfer, cut off by the hang-up.
            raise StopResponse()
        return text

    def _goodbye_said(self) -> bool:
        """True if the current reply, or else the latest AI line, says goodbye
        (the script's own closing lines and a booked-callback sign-off do)."""
        texts = [self.reply_text] + [
            getattr(i, "text_content", "") or "" for i in reversed(self.chat_ctx.items) if getattr(i, "role", None) == "assistant"
        ][:1]
        for text in texts:
            text = text.lower()
            if text.strip():
                return bool(re.search(r"\b(bye|goodbye|good day|great day|take care|talk (to you )?(soon|then|tomorrow)|speak (to you )?(soon|then|tomorrow))\b", text))
        return False

    def _steps_asked(self) -> frozenset[str]:
        """Script steps (S tags) already said in full on this call, recognised
        by the opening of the line, which the repeat question does not share."""
        said = " ".join(
            re.sub(r"\s+", " ", getattr(i, "text_content", "") or "").lower()
            for i in self.chat_ctx.items
            if getattr(i, "role", None) == "assistant"
        )
        out = set()
        for tag, line in self.script_lines.items():
            if tag.startswith("S") and not tag.endswith("Q"):
                if re.sub(r"\s+", " ", line).strip().lower()[:40] in said:
                    out.add(tag)
        return frozenset(out)

    def _last_step_missing(self) -> str | None:
        """The last script step's tag (highest S) if it has not been said yet
        on this call, else None. No script lines = no check."""
        steps = sorted((t for t in self.script_lines if t.startswith("S") and t[1:].isdigit()), key=lambda t: int(t[1:]))
        if not steps:
            return None
        last = steps[-1]
        # The step's own ending, or its repeat question: 6 Nov, step 4 was cut off
        # by "Per month", asked again as [S4Q], and the transfer was refused four times.
        probes = [re.sub(r"\s+", " ", self.script_lines[t]).strip().lower()[-40:] for t in (last, f"{last}Q") if t in self.script_lines]
        for item in self.chat_ctx.items:
            if getattr(item, "role", None) == "assistant":
                said = re.sub(r"\s+", " ", getattr(item, "text_content", "") or "").lower()
                if any(p in said for p in probes):
                    return None
        return last

    def _last_ai_text(self) -> str:
        return next(
            (getattr(i, "text_content", "") or "" for i in reversed(self.chat_ctx.items) if getattr(i, "role", None) == "assistant"),
            "",
        )

    def _said_count(self, line: str) -> int:
        """How many of our turns so far ended with (or contained) this line."""
        probe = re.sub(r"\s+", " ", line).strip().lower()[-40:]
        return sum(
            probe in re.sub(r"\s+", " ", getattr(i, "text_content", "") or "").lower()
            for i in self.chat_ctx.items
            if getattr(i, "role", None) == "assistant"
        )

    @staticmethod
    def _reworded(line: str) -> str:
        line = line.strip()
        if _YES_NO_QUESTION.match(line):
            return YES_NO_REASK
        return REASK_PREFIX + line[:1].lower() + line[1:]

    def _asks_of(self, q: str) -> int:
        """Times this step question was asked: in its own words, or as the bare
        yes/no that stands in for its third ask (counted only while no other
        step has been asked since)."""
        probe = re.sub(r"\s+", " ", q).strip().lower()[-40:]
        yes_no = YES_NO_REASK.lower()[-30:]
        others = [
            re.sub(r"\s+", " ", l).strip().lower()[:40]
            for t, l in self.script_lines.items()
            if re.fullmatch(r"S\d+", t) and re.sub(r"\s+", " ", l).strip().lower()[-40:] != probe
        ]
        n, current = 0, False
        for i in self.chat_ctx.items:
            if getattr(i, "role", None) != "assistant":
                continue
            said = re.sub(r"\s+", " ", getattr(i, "text_content", "") or "").lower()
            if probe in said:
                n, current = n + 1, True
            elif current and any(o in said for o in others):
                current = False
            elif current and yes_no in said:
                n += 1
        return n

    def _consent_pending(self) -> bool | None:
        """For a script whose last step asks before transferring: True while
        their answer to it is not a yes, None when the script has no such step."""
        steps = sorted((t for t in self.script_lines if re.fullmatch(r"S\d+", t)), key=lambda t: int(t[1:]))
        if not steps or not _CONSENT_QUESTION.search(self.script_lines[steps[-1]]):
            return None
        said = self.last_user_text or ""
        return not (_CONSENT_YES.search(said) and not _CONSENT_NO.search(said))

    def _starts_of(self, tag: str) -> int:
        """Times we began this line, finished or cut off: 18 Nov (6:07pm), "No
        problem. What would be a" was cut off six times and never counted as said."""
        if tag not in self.script_lines:
            return 0
        probe = self._line_probe(tag)
        return sum(
            probe in re.sub(r"\s+", " ", getattr(i, "text_content", "") or "").lower()
            for i in self.chat_ctx.items
            if getattr(i, "role", None) == "assistant"
        )

    def _instead_of_asking_again(self) -> str | None:
        """What to say instead of a step question asked MAX_SAME_QUESTION times."""
        q6 = self.script_lines.get("Q6")
        if q6 and "Q6" not in self.blocked_tags and not self._said_count(q6) and self._starts_of("Q6") < MAX_LINE_STARTS:
            return q6
        return self.script_lines.get("E1")

    def _reask_line(self) -> str:
        """The current step question, with the lead-in once it was asked twice,
        and the callback question or goodbye instead once it was asked enough."""
        q = self._step_question()
        if not q:
            return q
        n = self._asks_of(q)
        if n >= MAX_SAME_QUESTION:
            return self._instead_of_asking_again() or self._reworded(q)
        return self._reworded(q) if n >= 2 else q

    def _on_bill_question(self) -> bool:
        """The last thing we said was the bill question (S1), in any of its forms."""
        if self._steps_asked() - {"S1"}:
            return False
        last = re.sub(r"\s+", " ", self._last_ai_text()).strip().lower()
        probes = [re.sub(r"\s+", " ", self.script_lines.get(t, "")).strip().lower()[-30:] for t in ("S1", "S1Q")]
        return any(p and p in last for p in probes) or YES_NO_REASK.lower()[-30:] in last

    def _say_logged(self, line: str, why: str) -> None:
        logger.info("%s (call=%s): %r -> %r", why, self._call_id, self.last_user_text[:80], line[:60])
        if self._call_id:
            self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
        self.session_ref.say(line, add_to_chat_ctx=True)

    def _someone_else_turn(self, turn_ctx) -> bool:  # noqa: ANN001
        """Someone else looks after the bills: ask for them, wait while they are
        fetched, greet them, and ask them the bill question. True if the turn was
        answered here (the caller then stops the model's reply)."""
        said = self.last_user_text
        last = self._last_ai_text().lower()
        if self._new_person:
            # The person who was fetched has heard the greeting and answered it.
            self._new_person = False
            note = "A different person, the one who looks after the bills, has just come to the phone and heard the greeting. Say the [S1] line again, word for word."
            if not _ASKED_HOW_WE_ARE.search(said):
                note += " They did not ask how you are, so do not say how you are."
            turn_ctx.add_message(role="system", content=note)
            return False
        if self._someone_else_asked and (SOMEONE_ELSE_PROBE in last or last.strip() == HOLD_LINE.lower()):
            # "Hello?", "Hi, this is John": not "He's coming" from the person who went to get him.
            if _GREETING_ONLY.match(said) or (last.strip() == HOLD_LINE.lower() and re.match(r"^\W*(hello|hi|hey|g'?day)\b", said, re.I)):
                # The person they went to get.
                self._new_person = True
                self._say_logged(self.opening_line or self.script_lines.get("S1", ""), "new person on the phone")
                return True
            if SOMEONE_ELSE_PROBE not in last:
                return False
            if _TIME_WORDS.search(said):
                return False  # a time: booked by the callback check
            words = len(said.split())
            if words <= 6 and _CONSENT_YES.search(said) and not _NOT_AROUND.search(said):
                if self.dead_air is not None:
                    self.dead_air.hold(HOLD_WAIT_S)
                self._say_logged(HOLD_LINE, "fetching the bill payer")
                return True
            if _NOT_AROUND.search(said):
                q6 = self.script_lines.get("Q6")
                if q6 and "Q6" not in self.blocked_tags and not self._said_count(q6):
                    self._say_logged(q6, "bill payer not around")
                    return True
            return False
        if not self._on_bill_question():
            return False
        if not self._someone_else_asked and _SOMEONE_ELSE.search(said) and not _BOTH_OF_US.search(said):
            self._someone_else_asked = True
            self._say_logged(someone_else_line(said), "someone else looks after the bills")
            return True
        if _BILL_PAYER_YES.search(said) and not _SOMEONE_ELSE.search(said):
            turn_ctx.add_message(
                role="system",
                content="They said yes: they look after the bills. Do not ask the bill question again; go on to the next scripted line.",
            )
        return False

    async def _reask_after_filler(self) -> None:
        """Nothing came after their "Oh," / "Um": ask the question again."""
        await asyncio.sleep(FILLER_WAIT_S)
        deadline = time.monotonic() + 6
        while getattr(self.session_ref, "user_state", None) == "speaking" and time.monotonic() < deadline:
            await asyncio.sleep(0.2)  # their turn, when it completes, cancels this
        if self._closing or self._transfer_triggered or self.session_ref is None:
            return
        line = self._reask_line()
        if line:
            logger.info("no answer after a thinking noise, asking again (call=%s)", self._call_id)
            self.session_ref.say(line, add_to_chat_ctx=True)

    def _step_question(self) -> str:
        """The question the customer should be answering now: the latest step
        said, repeated short, or the first one."""
        asked = sorted((t for t in self._steps_asked() if t[1:].isdigit()), key=lambda t: int(t[1:]))
        tag = asked[-1] if asked else "S1"
        return self.script_lines.get(f"{tag}Q") or self.script_lines.get(tag) or ""

    def _guard_own_words(self, text: str) -> str:
        """The model's words matched no script line. They are never spoken: the
        script is the client's, and this is how a made-up line reaches a customer.
        The one exception is confirming a booked callback, which has no script line."""
        if "Q6" in self.blocked_tags:
            return text
        self._blocked_lines += 1
        logger.warning("made-up line blocked (call=%s, %d): %r", self._call_id, self._blocked_lines, text[:160])
        if self._call_id:
            self.spawn(_post_event(self._call_id, "blocked_line", None, text[:300]))
        if self._blocked_lines >= MAX_BLOCKED_LINES and self.script_lines.get("E1"):
            return self.script_lines["E1"]
        q7 = self.script_lines.get("Q7", "")
        answer = q7 if q7 and "?" in self.last_user_text and "Q7" not in self._answers_given() else ""
        return f"{answer} {self._step_question()}".strip() or text

    async def _opt_out_now(self, said: str) -> None:
        """They asked not to be called: suppressed by the server, approved closing
        line, hang up. The model gets no turn."""
        logger.warning("opt-out request (call=%s): %r", self._call_id, said[:120])
        body = None
        if self._call_id:
            body = await _post_transcript(self._call_id, "customer", said)
            if not (body and body.get("optOut")):
                body = await _post_opt_out(self._call_id, said)
        await self.close_for_opt_out((body or {}).get("closingLine"))

    def _ai_answer(self) -> str:
        line = AI_ANSWER_LINE.format(client=self.client_name) if self.client_name else AI_ANSWER_LINE_NO_CLIENT
        return f"{line} {self._step_question()}".strip()

    def _only_opening_said(self) -> bool:
        """True while the opening line is the only thing we have said."""
        said = [
            re.sub(r"\s+", " ", getattr(i, "text_content", "") or "").strip()
            for i in self.chat_ctx.items
            if getattr(i, "role", None) == "assistant" and (getattr(i, "text_content", "") or "").strip()
        ]
        return bool(said) and all(s == re.sub(r"\s+", " ", self.opening_line or "").strip() for s in said)

    def _answers_given(self) -> set[str]:
        """Playbook answers (Q tags) already said on this call."""
        said = " ".join(
            re.sub(r"\s+", " ", getattr(i, "text_content", "") or "").lower()
            for i in self.chat_ctx.items
            if getattr(i, "role", None) == "assistant"
        )
        return {
            t for t, line in self.script_lines.items()
            if t.startswith("Q") and t[1:].isdigit() and self._line_probe(t) in said
        }

    def _line_probe(self, tag: str) -> str:
        """The shortest opening of a script line (12 to 40 characters) that no
        other line starts with. 10 Nov: "Good question. Our specialist can" was
        cut off 15 times by the customer, never counted as said, so it was
        never swapped for the callback offer and the goodbye."""
        flat = {t: re.sub(r"\s+", " ", l).strip().lower() for t, l in self.script_lines.items()}
        line = flat[tag]
        for n in range(12, 41):
            head = line[:n]
            if not any(o.startswith(head) for t, o in flat.items() if t != tag and not t.startswith(tag) and not tag.startswith(t)):
                return head
        return line[:40]

    def _lines_for_reply(self) -> tuple[dict[str, str], dict[str, str]]:
        """Script lines and tag swaps for the next reply: step limits, and a
        playbook answer already given swapped for an offer of a person."""
        advance = self._steps_past_limit()
        given = self._answers_given()
        lines = dict(self.script_lines)
        for tag, q in self.script_lines.items():
            if not re.fullmatch(r"S\d+Q", tag):
                continue
            n = self._asks_of(q)
            if n >= MAX_SAME_QUESTION and (instead := self._instead_of_asking_again()):
                lines[tag] = instead
            elif n >= 2:
                lines[tag] = self._reworded(q)
        if not given:
            return lines, advance
        q6 = self.script_lines.get("Q6")
        if q6 and "Q6" not in given and "Q6" not in self.blocked_tags:
            lines[REPEAT_TAG] = f"{OFFER_PERSON_PREFIX} {q6}"
            swap = REPEAT_TAG
        else:
            swap = "E1" if "E1" in lines else REPEAT_TAG
            lines.setdefault(REPEAT_TAG, "No worries. Thank you for your time. Have a great day!")
        for tag in given:
            # Q4 and Q6 have their own order (rebuttal, callback, goodbye) in code;
            # who and where we are (Q1, Q2) can fairly be asked again.
            if tag not in ("Q1", "Q2", "Q4", "Q6"):
                advance.setdefault(tag, swap)
        # Begun twice and cut off both times: move on instead of starting it again.
        if "E1" in lines and "Q6" not in self.blocked_tags and self._starts_of("Q6") >= MAX_LINE_STARTS:
            advance["Q6"] = "E1"
        if "Q4" in lines and self._starts_of("Q4") >= MAX_LINE_STARTS:
            advance["Q4"] = "Q6" if "Q6" in lines and self._starts_of("Q6") < MAX_LINE_STARTS and "Q6" not in self.blocked_tags else ("E1" if "E1" in lines else "Q4")
        return lines, advance

    def _steps_past_limit(self) -> dict[str, str]:
        """Repeat tags to swap for the next step once a step was asked MAX_ASKS times."""
        out: dict[str, str] = {}
        said = [
            re.sub(r"\s+", " ", getattr(i, "text_content", "") or "").lower()
            for i in self.chat_ctx.items
            if getattr(i, "role", None) == "assistant"
        ]
        for step, limit in MAX_ASKS.items():
            q, nxt = self.script_lines.get(f"{step}Q"), f"S{int(step[1:]) + 1}"
            if not q or nxt not in self.script_lines:
                continue
            probe = re.sub(r"\s+", " ", q).strip().lower()[-40:]
            if sum(probe in s for s in said) >= limit:
                out[f"{step}Q"] = nxt
                out[step] = nxt
        return out

    @function_tool
    async def end_call(self, context: RunContext) -> str | None:
        """End the call. Use only after you have said your goodbye line, when
        the script says the call ends (e.g. they are not the account holder, or
        a callback is booked)."""
        if self._closing:
            raise StopResponse()
        closing_line = any(
            t.startswith("E") and re.sub(r"\s+", " ", l).strip().lower()[-30:] in re.sub(r"\s+", " ", self.reply_text).lower()
            for t, l in self.script_lines.items()
        )
        if self.script_lines and self._last_step_missing() is None and "Q6" not in self.blocked_tags and not closing_line:
            # 28 Oct eval: "AGL." after the last question -> a goodbye and
            # end_call instead of the transfer the script calls for.
            logger.info("end_call(call=%s) refused: last step answered, transfer due", self._call_id)
            return "Not ended: they have answered the last question. Call request_transfer now and say nothing yourself."
        if self.script_lines and not self._goodbye_said():
            # 25 and 28 Oct evals: the model hung up on "Where are you calling
            # from?". The script only ends a call after a goodbye line.
            logger.info("end_call(call=%s) refused: no goodbye said", self._call_id)
            return "Not ended: you have not said goodbye. Answer the customer from the playbook and carry on with the script."
        self._closing = True
        self._transfer_triggered = True
        logger.info("end_call(call=%s): model ended the call", self._call_id)
        try:
            # Let the goodbye finish before the line drops.
            await asyncio.wait_for(context.wait_for_playout(), timeout=10.0)
        except Exception as e:  # noqa: BLE001 — the hang-up must still happen
            logger.debug("end_call playout wait: %s", e)
        await asyncio.sleep(0.5)
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason="model ended the call")  # sync — not awaitable
        raise StopResponse()

    @function_tool
    async def opt_out(self, reason: str = "") -> None:
        """The customer does not want to be called: they asked not to be
        called again, said they are on the Do Not Call Register, or threatened
        a complaint. Suppresses their number and ends the call with the
        approved closing line. Say nothing yourself.

        Args:
            reason: what they said, in a few words.
        """
        if self._closing:
            raise StopResponse()
        logger.warning("opt_out(call=%s): model-initiated opt-out: %s", self._call_id, reason[:120])
        body = await _post_opt_out(self._call_id, reason) if self._call_id else None
        # Background: the close interrupts the current speech, which is this
        # tool's own turn, and then waits for its line to play out.
        self.spawn(self.close_for_opt_out((body or {}).get("closingLine")))
        raise StopResponse()

    @function_tool
    async def schedule_callback(self, when: str, note: str = "") -> str:
        """Book a callback at the time the customer chose.

        Args:
            when: the agreed time as ISO 8601 with the customer's UTC offset, e.g. 2026-10-13T17:00:00+05:30.
            note: optional short note, e.g. "busy at work, prefers evening".
        """
        if "Q6" in self.blocked_tags:
            # Already booked on this call: one callback, not one per retry.
            return "Already booked. Confirm the time back to them in words, say goodbye, then call end_call."
        if not _TIME_WORDS.search(self.last_user_text):
            logger.info("schedule_callback(call=%s) refused: no time in %r", self._call_id, self.last_user_text[:80])
            tag = "[Q6]" if "Q6" in self.script_lines else "the callback question"
            return f"Not booked: they have not said a day or time yet. Output {tag} to ask them."
        if not self._call_id:
            self.blocked_tags.add("Q6")
            when = _relative_callback_time(self.last_user_text, when) or when
            return f"Callback booked for {when}. Confirm the time back to them in words, say goodbye, then call end_call."
        when = _relative_callback_time(self.last_user_text, when) or when
        ok, detail = await _post_callback(self._call_id, when, note)
        if ok:
            self.blocked_tags.add("Q6")
            logger.info("schedule_callback(call=%s): %s", self._call_id, when)
            return f"Callback booked for {when}. Confirm the time back to them in words, say goodbye, then call end_call."
        logger.warning("schedule_callback(call=%s) failed: %s", self._call_id, detail)
        return f"Could not book that time ({detail}). Ask them for another day and time."

    async def press_gate(self, digit: str) -> None:
        """Press what the gate asked for, then stay silent until the handset
        speaks: the greeting already went to the gate. What answers next gets a
        fresh person-or-machine decision."""
        if self._closing or self._transfer_triggered or self.customer_spoke or self.gate_presses >= GATE_MAX_PRESSES:
            return
        last_digit, last_at = self._gate_last_press
        if digit == last_digit and time.monotonic() - last_at < GATE_REPRESS_S:
            return
        self._gate_last_press = (digit, time.monotonic())
        self.gate_presses += 1
        self.awaiting_connect = True
        self.heard_speech = False
        self._amd_reported = False
        self._amd_class = None
        self.audio_live_at = time.monotonic()
        self._handset_live = False
        logger.info("connect gate: pressing %s, try %d (call=%s)", digit, self.gate_presses, self._call_id)
        if self.session_ref is not None:
            try:
                self.session_ref.interrupt(force=True)
            except Exception as e:  # noqa: BLE001 — the digit must still go out
                logger.debug("interrupt before gate press failed: %s", e)
        try:
            await self._ctx.room.local_participant.publish_dtmf(code=int(digit), digit=digit)
        except Exception as e:  # noqa: BLE001 — the timeout below still ends the call
            logger.warning("connect gate press failed (call=%s): %s", self._call_id, e)
        if self._call_id:
            self.spawn(_post_event(self._call_id, "connect_gate", 0, f"pressed {digit}, try {self.gate_presses}"))
        if self._gate_timeout is not None:
            self._gate_timeout.cancel()
        self._gate_timeout = asyncio.create_task(self._gate_no_answer())

    async def _gate_no_answer(self) -> None:
        await asyncio.sleep(GATE_ANSWER_TIMEOUT_S)
        if not self.awaiting_connect or self._closing or self._transfer_triggered:
            return
        self._closing = True
        self._transfer_triggered = True
        logger.warning("connect gate: nobody spoke after the digit -> hanging up (call=%s)", self._call_id)
        if self._call_id:
            await _post_amd(self._call_id, "IVR", None)
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason="no answer after connect gate")

    async def _customer_carried_on(self, text: str) -> bool:
        """After a greeting-only first turn, hold the reply a moment. True if they
        started talking again, so this turn gets no reply and the next one does."""
        if not _just_answering_the_phone(text) or self.session_ref is None:
            return False
        deadline = time.monotonic() + FIRST_GREETING_WAIT_S
        while time.monotonic() < deadline:
            if getattr(self.session_ref, "user_state", None) == "speaking":
                logger.info("customer carried on after a greeting (call=%s)", self._call_id)
                return True
            await asyncio.sleep(0.05)
        return False

    def next_objection_tag(self, text: str) -> str | None:
        """The scripted reply to a bill objection, or None to leave the turn to
        the model. After a line, a plain "no" counts as refusing it; agreeing or
        giving a time goes to the model, which carries on or books the callback."""
        if not self.script_lines.get("Q4") or self._closing or self._transfer_triggered:
            return None
        pending, self._objection_pending = self._objection_pending, False
        if _OPT_OUT_WORDS.search(text):
            return None
        if not (_BILL_OBJECTION.search(text) or (pending and _OBJECTION_DECLINE.search(text))):
            return None
        if self._objection_stage >= 1 and _TIME_WORDS.search(text):
            return None
        self._objection_stage += 1
        tag = {1: "Q4", 2: "Q6"}.get(self._objection_stage, "E1")
        if tag == "Q6" and (not self.script_lines.get("Q6") or "Q6" in self.blocked_tags):
            tag = "E1"
        if tag == "E1" and not self.script_lines.get("E1"):
            return None
        self._objection_pending = tag != "E1"
        return tag

    async def _apologise_and_end(self, said: str, line: str = APOLOGY_LINE, why: str = "customer was hostile") -> None:
        logger.info("%s (call=%s): %r -> closing line and hang-up", why, self._call_id, said[:80])
        self._closing = True
        self._transfer_triggered = True
        if self._call_id:
            await _post_transcript(self._call_id, "customer", said)
        if self.session_ref is not None:
            try:
                await asyncio.wait_for(self.session_ref.say(line, allow_interruptions=False), timeout=10.0)
            except Exception as e:  # noqa: BLE001 — the hang-up must still happen
                logger.warning("apology failed: %s", e)
        await asyncio.sleep(0.5)
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason=why)

    async def _say_objection_line(self, tag: str, said: str) -> None:
        line = self.script_lines[tag]
        logger.info("bill objection (call=%s): %r -> %s", self._call_id, said[:80], tag)
        if self._call_id:
            # The line itself reaches the transcript from the chat context, like any reply.
            await _post_transcript(self._call_id, "customer", said)
        if tag != "E1":
            if self.session_ref is not None:
                self.session_ref.say(line, add_to_chat_ctx=True)
            return
        self._closing = True
        self._transfer_triggered = True
        if self.session_ref is not None:
            try:
                await asyncio.wait_for(self.session_ref.say(line, allow_interruptions=False), timeout=10.0)
            except Exception as e:  # noqa: BLE001 — the hang-up must still happen
                logger.warning("objection goodbye failed: %s", e)
        await asyncio.sleep(0.5)
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason="refused after rebuttal and callback offer")

    async def on_user_turn_completed(self, turn_ctx, new_message) -> None:  # noqa: ANN001
        self.last_user_text = (getattr(new_message, "text_content", None) or "").strip()
        if self._filler_wait is not None:
            self._filler_wait.cancel()  # they carried on: their words get the reply
            self._filler_wait = None
        self.quiet_on_purpose = False
        if _GATE_PROMPT.search(self.last_user_text) or _gate_digit(self.last_user_text) is not None:
            raise StopResponse()  # the gate, not a person: never a turn for the model
        if self.awaiting_connect and self.gate_presses and _GATE_CONNECTING.search(self.last_user_text):
            # Still the carrier: the person has not picked up, so keep the greeting for them.
            logger.info("connect gate still connecting (call=%s): %r", self._call_id, self.last_user_text[:80])
            if self._gate_timeout is not None:
                self._gate_timeout.cancel()
            self._gate_timeout = asyncio.create_task(self._gate_no_answer())
            self.quiet_on_purpose = True
            raise StopResponse()
        self.customer_spoke = True
        if not self._closing and _OPT_OUT_REQUEST.search(self.last_user_text):
            self.spawn(self._opt_out_now(self.last_user_text))
            raise StopResponse()
        if self.awaiting_connect:
            # The first words from the handset. They never heard our greeting.
            self.awaiting_connect = False
            self.greeting_done = True  # said just below: what they say next is an answer
            if self._gate_timeout is not None:
                self._gate_timeout.cancel()
            if self.opening_line and self.session_ref is not None and not self._closing:
                # Not interruptible: 6 Nov (Sarah) a second "Hello?" cut it off and
                # the greeting never reached the transcript.
                self.session_ref.say(self.opening_line, allow_interruptions=False)
                raise StopResponse()
        if self.opening_line and (
            not self.greeting_started
            or (
                # 3 Dec: "Alright. What do you want?" after the opening got silence.
                # The VAD missed it, so `last_speech_end` was still their "Hello?"
                # from before. Once the opening has played, words are never that.
                not self.greeting_done
                and self.greeting_started_at is not None
                and self.last_speech_end is not None
                and self.last_speech_end <= self.greeting_started_at
            )
        ):
            raise StopResponse()  # their "Hello?": the greeting is the reply
        if (
            not self._screening_answered
            and not self._closing
            and not self._transfer_triggered
            and not self._steps_asked()
            and _SCREENER_HANDOFF.search(self.last_user_text)
        ):
            # The screener has our name and is fetching the person. Wait for them;
            # their "Hello?" then gets the greeting again (the hello-after-the-
            # opening check below), since they never heard who is calling.
            self._screening_answered = True
            self._screener_handed_over = True
            logger.info("screener handing over (call=%s): %r", self._call_id, self.last_user_text[:80])
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
            if self.dead_air is not None:
                self.dead_air.hold(HOLD_WAIT_S)
            self.quiet_on_purpose = True
            self._first_turn_done = False  # the person's first words are still the first answer
            raise StopResponse()
        if self.restore_endpointing is not None:
            restore, self.restore_endpointing = self.restore_endpointing, None
            restore()
        # The customer asks for a person: hand over now, mid-script if need
        # be. 2 Nov eval: the model said nothing, or the catch-all line and
        # step 4, and the last-step transfer guard would refuse it anyway.
        if not self._closing and not self._transfer_triggered and not self._callback_after_transfer and (_HUMAN_REQUEST.search(self.last_user_text) or _NOT_AN_AI.search(self.last_user_text)):
            said = self.last_user_text
            logger.info("customer asked for a person (call=%s): %r", self._call_id, said[:80])
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", said))
            self.spawn(self._do_transfer("customer asked to speak to a person", PERSON_LINE))
            raise StopResponse()
        if not self._closing and not self._transfer_triggered and _HOSTILE.search(self.last_user_text):
            self.spawn(self._apologise_and_end(self.last_user_text))
            raise StopResponse()
        if not self._closing and not self._transfer_triggered and _UNWELL.search(self.last_user_text):
            self.spawn(self._apologise_and_end(self.last_user_text, UNWELL_LINE, "customer unwell or in hospital"))
            raise StopResponse()
        if not self._closing and not self._transfer_triggered and self.session_ref is not None and _AI_QUESTION.search(self.last_user_text):
            line = self._ai_answer()
            logger.info("asked if AI (call=%s): %r", self._call_id, self.last_user_text[:80])
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
                self.spawn(_post_compliance(self._call_id, "AI_IDENTIFICATION", line))
            self.session_ref.say(line, add_to_chat_ctx=True)
            raise StopResponse()
        if not self._closing and not self._transfer_triggered and self.script_lines.get("E1") and _CUSTOMER_GOODBYE.match(self.last_user_text):
            self.spawn(self._say_objection_line("E1", self.last_user_text))
            raise StopResponse()
        if (
            self._callback_after_transfer
            and not self._closing
            and self.session_ref is not None
            and CALLBACK_AFTER_TRANSFER_PROBE in self._last_ai_text().lower()
            and not _TIME_WORDS.search(self.last_user_text)
        ):
            # No day or time in it ("whenever", "no"): the booked callback stands.
            logger.info("no callback time given (call=%s): %r", self._call_id, self.last_user_text[:80])
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
            self._closing = True
            self.spawn(_no_agent_close(self._ctx, self._call_id, self.session_ref, CALLBACK_SOON_LINE))
            raise StopResponse()
        objection_tag = self.next_objection_tag(self.last_user_text)
        if objection_tag:
            self.spawn(self._say_objection_line(objection_tag, self.last_user_text))
            raise StopResponse()
        if (
            self.dead_air is not None
            and self.session_ref is not None
            and _HOLD_REQUEST.search(self.last_user_text)
            and len(self.last_user_text.split()) <= 12
            and not _TIME_WORDS.search(self.last_user_text)
            and not _HOLD_HAS_ANSWER.search(self.last_user_text)
        ):
            logger.info("customer asked us to hold (call=%s): %r", self._call_id, self.last_user_text[:80])
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
            self.dead_air.hold(HOLD_WAIT_S)
            self.session_ref.say(HOLD_LINE, add_to_chat_ctx=True)
            raise StopResponse()
        if not self._closing and not self._transfer_triggered and self.session_ref is not None:
            handled = self._someone_else_turn(turn_ctx)
            if handled:
                raise StopResponse()
        # A bare "Hello?" right after the opening question means they did not hear
        # it (6 Nov, Philip: his second hello was taken as the answer and step 1
        # ran over his "Yes, it is"). Ask it once more instead.
        if (
            self.opening_line
            and not self._opening_repeated
            and self.session_ref is not None
            and _GREETING_ONLY.match(self.last_user_text)
            # After a gate the person may have picked up during step 1 and heard
            # nothing of who is calling, so they get the introduction too.
            and (
                self._only_opening_said()
                or (self.gate_presses and not (self._steps_asked() - {"S1"}))
                or (self._screener_handed_over and not self._steps_asked())
            )
        ):
            self._opening_repeated = True
            logger.info("hello after the opening (call=%s): asking it again", self._call_id)
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
            self.session_ref.say(self.opening_line, add_to_chat_ctx=True)
            raise StopResponse()
        if (
            not self._closing
            and not self._transfer_triggered
            and self.session_ref is not None
            and _FILLER_ONLY.match(self.last_user_text)
            and self._last_ai_text().rstrip().endswith("?")
        ):
            logger.info("thinking noise, waiting for the answer (call=%s): %r", self._call_id, self.last_user_text[:40])
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
            self.quiet_on_purpose = True
            self._filler_wait = asyncio.create_task(self._reask_after_filler())
            raise StopResponse()
        if not self._first_turn_done:
            self._first_turn_done = True
            if await self._customer_carried_on(self.last_user_text):
                self._first_turn_done = False  # their next words are still the first answer
                raise StopResponse()
            if not _ASKED_HOW_WE_ARE.search(self.last_user_text):
                # 5 Nov: "Good, thank you" got "I'm doing well, thanks for asking!"
                turn_ctx.add_message(
                    role="system",
                    content="They did not ask how you are, so do not say how you are. Go straight to the next scripted line.",
                )
        # A time given right after the callback question: book it now. 28 Oct
        # eval: the model said "We've scheduled a callback" without calling
        # the tool, so a customer who hung up then had no callback.
        q6 = self.script_lines.get("Q6", "")
        if q6 and "Q6" not in self.blocked_tags and _TIME_WORDS.search(self.last_user_text):
            last_ai = next((getattr(i, "text_content", "") or "" for i in reversed(self.chat_ctx.items) if getattr(i, "role", None) == "assistant"), "")
            if q6[-40:].lower() in last_ai.lower() or SOMEONE_ELSE_PROBE in last_ai.lower() or CALLBACK_AFTER_TRANSFER_PROBE in last_ai.lower():
                turn_ctx.add_message(
                    role="system",
                    content="The customer just gave their callback time. Call schedule_callback with it now, before saying anything; then confirm the time in words and say goodbye.",
                )
        # A call-screening assistant: tell it who is calling, once, and let
        # the person pick up. Never handed to the model, which would answer
        # the bot with step 1 of the script.
        if self._screening_answered and not self._closing and (
            _SCREENING_FOLLOW_UP.search(self.last_user_text) or _SCREENING_PATTERNS.search(self.last_user_text)
        ):
            logger.info("call screening still talking (call=%s): %r", self._call_id, self.last_user_text[:80])
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
            if (
                self.screening_line
                and self.session_ref is not None
                and self._screening_said < 2
                and _SCREENING_PATTERNS.search(self.last_user_text)
                and ("?" in self.last_user_text or re.search(r"\b(can I ask|could you|can you|please (say|tell|give))\b", self.last_user_text, re.I))
            ):
                # It asked again: our line was cut off by its next prompt (17 Nov, Sonia).
                self._screening_said += 1
                self.session_ref.say(self.screening_line, add_to_chat_ctx=True, allow_interruptions=False)
                raise StopResponse()
            self.quiet_on_purpose = True
            raise StopResponse()  # wait for the person, or the mailbox that hangs up the call
        if self.screening_line and not self._screening_answered and not self._closing and _SCREENING_PATTERNS.search(self.last_user_text):
            self._screening_answered = True
            said = self.last_user_text
            logger.info("call screening detected (call=%s): %r", self._call_id, said[:80])
            if self._call_id:
                # The line itself reaches the transcript from the chat context.
                self.spawn(_post_transcript(self._call_id, "customer", said))
            if self.dead_air is not None:
                self.dead_air.hold(HOLD_WAIT_S)  # the screen goes off to find the person
            if self.session_ref is not None:
                self._screening_said += 1
                self.session_ref.say(self.screening_line, add_to_chat_ctx=True, allow_interruptions=False)
            raise StopResponse()
        # Out of area: decided here, in code, before the model or the
        # qualification score can transfer the call (the score reaches the
        # transfer threshold on the same answer that names the retailer).
        m = self.out_of_area_re.search(self.last_user_text) if self.out_of_area_re and not self._closing else None
        # 18 Nov (6:54pm): a Victorian on "only power, about two hundred" said a
        # retailer the STT heard as "Meter Ergon?" and was closed as out of area.
        # The first out-of-area name gets the company question once more.
        if m and not self._out_of_area_asked and self.script_lines.get("S4Q") and self.session_ref is not None:
            self._out_of_area_asked = True
            logger.info("out-of-area retailer %r (call=%s): asking the company again", m.group(0), self._call_id)
            if self._call_id:
                self.spawn(_post_transcript(self._call_id, "customer", self.last_user_text))
            self.session_ref.say(self.script_lines["S4Q"], add_to_chat_ctx=True)
            raise StopResponse()
        if m:
            self._closing = True
            self._transfer_triggered = True
            said = self.last_user_text
            logger.warning("out-of-area retailer %r (call=%s) — closing", m.group(0), self._call_id)
            if self._call_id:
                async def _record() -> None:
                    await _post_transcript(self._call_id, "customer", said)
                    await _post_event(self._call_id, "out_of_area", None, m.group(0))

                self.spawn(_record())
            self.spawn(_no_agent_close(self._ctx, self._call_id, self.session_ref, self.out_of_area_line, "out of area"))
            raise StopResponse()
        # Once a transfer is under way or the call is closing, the model gets
        # no more turns: the worker owns every line from here (hand-off,
        # apology, goodbye).
        if self._transfer_triggered or self._closing:
            # StopResponse drops the turn before `conversation_item_added`
            # fires, so post the customer's words here: the transcript stays
            # complete and an opt-out said while waiting for an agent still
            # reaches the server's opt-out rail.
            text = (getattr(new_message, "text_content", None) or "").strip()
            if text and self._call_id and not self._closing:
                async def _post_blocked_turn() -> None:
                    body = await _post_transcript(self._call_id, "customer", text)
                    await self.handle_engine_response(body)

                self.spawn(_post_blocked_turn())
            raise StopResponse()

    async def maybe_auto_transfer(self, reason: str) -> None:
        """Called when the engine's real campaign-weighted score crosses the
        transfer threshold — see engine.controller.ts `scoreAction(...) ===
        'TRANSFER'`. The AI must not decide "this lead qualifies" purely on
        its own judgment; this is the authoritative, score-gated path (same
        rule the simulation path enforces), independent of whether the LLM
        itself ever decides to call request_transfer.
        """
        if self._transfer_triggered or self._closing:
            return
        missing = self._last_step_missing()
        if missing:
            # The score can already be at the threshold from an earlier call
            # (2 Nov: a re-called lead transferred on its first "Hello.").
            # The customer is asked the script on this call first.
            logger.info("auto-transfer (call=%s) held: step %s not asked on this call yet", self._call_id, missing)
            return
        if self._consent_pending():
            # The score says qualified; the customer has not said yes to being put through.
            logger.info("auto-transfer (call=%s) held: no yes to being put through yet", self._call_id)
            return
        logger.info("auto-transfer triggered (call=%s): %s", self._call_id, reason)
        # The score arrives while the model is already answering the same turn.
        # Without this the customer hears one more question and then, with no
        # chance to answer it, the hand-off line (29 Sep 16:51: "who's your
        # internet provider?" followed by "let me get a specialist").
        if self.session_ref is not None:
            try:
                await asyncio.wait_for(self.session_ref.interrupt(), timeout=1.0)
            except Exception as e:  # noqa: BLE001 — never block the hand-off on this
                logger.debug("interrupt before auto-transfer failed: %s", e)
        text = await self._do_transfer(reason)
        if text and self.session_ref is not None:
            await self.session_ref.say(text)

    async def _do_transfer(self, reason: str, line: str | None = None) -> str | None:
        """Run the hand-off. Returns None when the worker has spoken the lines
        itself (every real-call path), or a line for the caller to speak (the
        no-phone playground only)."""
        # The opt-out latch wins over everything. A customer who has asked to be
        # removed is never handed to a human specialist, no matter what the LLM
        # decided in the same breath or what the score says — and the server has
        # already suppressed them by the time we get here.
        if self._closing:
            return None
        if self._transfer_triggered or self._callback_after_transfer:
            return None
        self._transfer_triggered = True
        logger.info("request_transfer(call=%s): %s", self._call_id, reason)
        if not self._call_id:
            return "Give me just a moment."

        # The cascade can take a while (accept window × hops). Say so, then
        # keep the line audibly alive with hold music for the whole wait —
        # dead air here is where customers decide the call dropped.
        stop = asyncio.Event()
        handle = None
        session = self.session_ref
        if session is not None:
            try:
                # Queue the line and the hold music behind it, but do NOT wait
                # for the line to finish before asking the server for an agent:
                # the cascade (accept window × hops) is the long pole, and on
                # the first real call this await sat behind the AI's previous
                # utterance, timed out at 15 s, skipped the comfort audio and
                # delayed the transfer request by the same 15 s.
                session.say(line or self.transfer_line or DEFAULT_TRANSFER_LINE, allow_interruptions=False)
                handle = session.say(
                    "",
                    audio=_comfort_audio(stop, self.output_sample_rate, self.hold_music_pcm),
                    allow_interruptions=False,
                    add_to_chat_ctx=False,
                )
            except Exception as e:  # noqa: BLE001 — silence is bad, a crashed worker is worse
                logger.warning("could not start pre-transfer comfort audio: %s", e)

        t_req = time.monotonic()
        result = await _post_transfer(self._call_id, reason)
        logger.info("transfer result %s (call=%s)", result, self._call_id)
        self.spawn(_post_event(self._call_id, "transfer", (time.monotonic() - t_req) * 1000, result))
        if result == "BRIDGED":
            # The human's browser is about to join this same room and take
            # over the mic; the AI leg ends so there's only one voice. The
            # comfort audio keeps playing until their audio track appears.
            self.spawn(
                _handoff(
                    self._ctx, self.session_ref, self.hold_music_pcm, self.output_sample_rate,
                    running=(stop, handle),
                )
            )
            return None
        # NO_AGENT, DECLINED or FAILED: nobody is taking the call. The server
        # has already booked the callback. Close with the approved line spoken
        # by the worker, wait for it to finish, then hang up — never let the
        # model continue the script (28 Sep 19:10 bug).
        stop.set()
        if result == "NO_AGENT" and self.session_ref is not None:
            # Nobody picked up in time: ask when to call back, and keep listening.
            self._callback_after_transfer = True
            self._transfer_triggered = False
            try:
                self.session_ref.interrupt(force=True)  # the hold music
            except Exception as e:  # noqa: BLE001
                logger.debug("interrupt before the callback question failed: %s", e)
            logger.info("transfer not picked up: asking for a callback time (call=%s)", self._call_id)
            self.session_ref.say(CALLBACK_AFTER_TRANSFER_LINE, add_to_chat_ctx=True)
            return None
        self._closing = True
        self.spawn(_no_agent_close(self._ctx, self._call_id, self.session_ref, NO_AGENT_LINE))
        return None

    # ── Opt-out rail ───────────────────────────────────────────────────────

    async def hang_up_on_silence(self) -> None:
        """Say goodbye and cut the call: nobody answered the AI or its re-check."""
        if self._closing or self._transfer_triggered:
            return
        self._closing = True
        self._transfer_triggered = True
        logger.warning("no response after re-check -> hanging up (call=%s)", self._call_id)
        if self.session_ref is not None:
            try:
                await asyncio.wait_for(self.session_ref.say(DEAD_AIR_GOODBYE_LINE, allow_interruptions=False), timeout=8.0)
            except Exception as e:  # noqa: BLE001 — the hang-up must still happen
                logger.warning("silence goodbye failed: %s", e)
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason="no response")

    async def close_for_opt_out(self, closing_line: str | None) -> None:
        """Honour a server-side opt-out.

        `POST /engine/calls/:id/transcript` and `POST /engine/calls/:id/dtmf`
        both return `{optOut, closingLine}`, and both have ALREADY written the
        suppression, stamped the compliance event and set `outcome = OPT_OUT`
        before responding. Nothing here can undo that — this method's only job
        is the part the customer experiences: say the line the server chose,
        verbatim, and stop.

        Until this existed, the live path's entire do-not-call handling was one
        sentence in the LLM's prompt asking it politely to end the call. That is
        not a compliance control; a model deciding to qualify one more lead is
        exactly the failure mode the ACMA cares about. The rail is now: server
        detects → server suppresses → worker speaks and hangs up, with the model
        never consulted.
        """
        if self._closing:
            return
        self._closing = True
        # Belt and braces: also latch the transfer flag so an in-flight tool
        # call that lands a millisecond later finds the door shut.
        self._transfer_triggered = True
        line = (closing_line or "").strip() or (
            "Understood — I have removed you from our list. "
            "Sorry to have bothered you. Goodbye."
        )
        logger.warning("opt-out rail fired (call=%s) — closing the call", self._call_id)

        session = self.session_ref
        if session is not None:
            try:
                # Cut whatever the LLM was part-way through saying. Without this
                # the closing line queues behind a half-finished sales question,
                # which is the worst possible sound on an opt-out. `force=True`
                # because the thing in the way may be the transfer hand-off's
                # deliberately uninterruptible comfort audio — an opt-out that
                # arrives mid-transfer still has to win.
                session.interrupt(force=True)
            except Exception as e:  # noqa: BLE001 — nothing here may block the close
                logger.debug("interrupt before opt-out close failed: %s", e)
            try:
                # Verbatim, and uninterruptible — this is the wording the server
                # chose and the transcript will show it was actually spoken.
                # Bounded: the hangup below must happen even if the speech
                # scheduler never gets to us. A customer who is told nothing and
                # then hung up on is bad; a customer who is never hung up on
                # after asking to be removed is worse.
                await asyncio.wait_for(
                    session.say(line, allow_interruptions=False), timeout=15.0
                )
            except Exception as e:  # noqa: BLE001
                logger.warning("failed to speak the opt-out closing line: %s", e)

        # End the customer's leg, not just ours. Dropping only the AI leaves the
        # customer holding a silent line until LiveKit's 10-minute empty-room
        # timeout, immediately after being told goodbye.
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason="customer opted out")  # sync — not awaitable

    async def handle_engine_response(self, body: dict | None) -> None:
        """Single place that interprets the `{shouldTransfer, optOut, closingLine}`
        envelope both engine rails return, so the transcript path and the DTMF
        path cannot drift into treating an opt-out differently."""
        if not body or self._closing:
            return
        if body.get("optOut"):
            await self.close_for_opt_out(body.get("closingLine"))
            return
        if body.get("shouldTransfer"):
            await self.maybe_auto_transfer(
                "qualification score crossed the campaign's transfer threshold"
            )

    # ── AMD ────────────────────────────────────────────────────────────────

    def report_amd(self, text: str | None) -> None:
        """Classify and report, fire-and-forget. Once per call, except that a
        SILENCE guess is revised the first time the customer is transcribed
        (29 Sep 04:48: the first "Yeah" was never transcribed, SILENCE fired 6 s
        after the greeting, and a full conversation was booked as NO_ANSWER),
        and a HUMAN guess is revised by words only a machine says. A real person
        therefore never waits for this; a mailbox is caught a moment later."""
        if not self._call_id:
            return
        if self.awaiting_connect:
            # After the digit the line is still connecting and ringing, so quiet
            # is normal: `_gate_no_answer` ends it if nobody comes. Decisions run
            # from the first word of whatever answered, not from the press.
            if not text:
                return
            if not self._handset_live:
                self._handset_live = True
                self.audio_live_at = time.monotonic()
        if self._amd_reported:
            live_s = time.monotonic() - self.audio_live_at if self.audio_live_at else None
            # After a call screen, mailbox words count whenever they come: the
            # screen can take longer than the usual window to fall through.
            revise_human = self._amd_class == "HUMAN" and bool(text) and (
                _amd_revises_human(text, live_s) or (getattr(self, "_screening_answered", False) and bool(_MACHINE_ONLY_PATTERNS.search(text)))
            )
            if not (revise_human or (self._amd_class == "SILENCE" and text)):
                return
        was_human = self._amd_class == "HUMAN"
        self._amd_reported = True
        amd_class = "VOICEMAIL" if was_human else (_classify_amd(text) if text else "SILENCE")
        self._amd_class = amd_class
        started = self.audio_live_at
        latency_ms = int(max(0.0, (time.monotonic() - started)) * 1000) if started else None
        # The API caps latencyMs at 60s; a longer measurement means our zero
        # point was wrong, so send the class alone rather than a 422.
        if latency_ms is not None and latency_ms > 60_000:
            latency_ms = None
        logger.info(
            "AMD %s in %sms (call=%s) first-transcript=%r",
            amd_class, latency_ms if latency_ms is not None else "?", self._call_id, (text or "")[:80],
        )
        self.spawn(self._amd_and_maybe_hang_up(amd_class, latency_ms))

    async def _amd_and_maybe_hang_up(self, amd_class: str, latency_ms: int | None) -> None:
        """Report AMD, and hang up when the API says so (campaign voicemail
        policy). Until 25 Oct the reply was thrown away and the AI read the
        whole script to answering machines."""
        body = await _post_amd(self._call_id, amd_class, latency_ms)
        if not (body and body.get("hangup")) or self._closing or self._transfer_triggered:
            return
        if amd_class == "SILENCE" and self.heard_speech:
            logger.info("AMD SILENCE but the VAD heard speech — not hanging up (call=%s)", self._call_id)
            return
        self._closing = True
        self._transfer_triggered = True
        logger.warning("AMD %s -> hanging up per voicemail policy (call=%s)", amd_class, self._call_id)
        if self.session_ref is not None:
            try:
                self.session_ref.interrupt(force=True)
            except Exception as e:  # noqa: BLE001 — the hang-up must still happen
                logger.debug("interrupt before AMD hang-up failed: %s", e)
        await _drop_customer_leg(self._ctx, self._call_id)
        self._ctx.shutdown(reason=f"AMD {amd_class}")

    async def amd_silence_watchdog(self) -> None:
        """No transcript at all within `AMD_SILENCE_TIMEOUT_S` of live audio."""
        try:
            await asyncio.sleep(AMD_SILENCE_TIMEOUT_S)
        except asyncio.CancelledError:
            return
        self.report_amd(None)


# ── Engine HTTP ────────────────────────────────────────────────────────────
#
# Every one of these follows the same contract: bounded timeout, `r.ok` (not
# `r.status == 200` — Nest answers POSTs with 201), warn-and-return-None on any
# failure. A worker that raises here would take a live call down with it.


async def _fetch_brief(call_id: str) -> dict | None:
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return None
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/brief"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.get(url, headers=headers, timeout=10) as r:
            if r.status == 200:
                return await r.json()
            logger.warning("brief fetch %s -> HTTP %s", call_id, r.status)
    except Exception as e:  # noqa: BLE001 — never let a brief failure kill the call
        logger.warning("brief fetch failed: %s", e)
    return None


async def _post_transcript(call_id: str, speaker: str, text: str) -> dict | None:
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN and text.strip()):
        return None
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/transcript"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json={"speaker": speaker, "text": text}, timeout=10) as r:
            # Nest's default success code for POST is 201, not 200 — checking
            # only for 200 silently discarded every successful response
            # (including a true shouldTransfer=true, and now a true optOut=true)
            # as if it had failed.
            if r.ok:
                return await r.json()
            logger.warning("transcript post %s -> HTTP %s", call_id, r.status)
    except Exception as e:  # noqa: BLE001 — the live summary is a nice-to-have, never worth killing the call
        logger.warning("transcript post failed: %s", e)
    return None


async def _post_dtmf(call_id: str, digit: str) -> dict | None:
    """Forward one keypad symbol. Response shape is `{ok, optOut, closingLine}`
    — identical handling to the spoken rail."""
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return None
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/dtmf"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json={"digit": digit}, timeout=10) as r:
            if r.ok:
                return await r.json()
            logger.warning("dtmf post %s (%r) -> HTTP %s", call_id, digit, r.status)
    except Exception as e:  # noqa: BLE001
        logger.warning("dtmf post failed: %s", e)
    return None


async def _post_amd(call_id: str, amd_class: str, latency_ms: int | None) -> dict | None:
    """Returns `{hangup, ...}`: whether the campaign wants this answer hung up on."""
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return None
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/amd"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    payload: dict = {"amdClass": amd_class}
    if latency_ms is not None:
        payload["latencyMs"] = latency_ms
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json=payload, timeout=10) as r:
            if r.ok:
                return await r.json()
            logger.warning("amd post %s -> HTTP %s", call_id, r.status)
    except Exception as e:  # noqa: BLE001 — reporting is telemetry; a live call outranks it
        logger.warning("amd post failed: %s", e)
    return None


async def _post_opt_out(call_id: str, reason: str) -> dict | None:
    """Model-initiated opt-out; the server suppresses before it answers."""
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return None
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/opt-out"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json={"reason": reason[:300]}, timeout=10) as r:
            if r.ok:
                return await r.json()
            logger.error("opt-out post %s -> HTTP %s — number may NOT be suppressed", call_id, r.status)
    except Exception as e:  # noqa: BLE001
        logger.error("opt-out post failed (%s) — number may NOT be suppressed", e)
    return None


async def _post_metrics(call_id: str, payload: dict) -> None:
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/metrics"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json=payload, timeout=10) as r:
            if not r.ok:
                logger.debug("metrics post %s -> HTTP %s", call_id, r.status)
    except Exception as e:  # noqa: BLE001
        logger.debug("metrics post failed: %s", e)


_SHIP_DEBUG_KEYS = ("preemptive", "user turn committed", "received user transcript", "received user preflight transcript", "Deepgram", "deepgram")
_SHIP_EXTRA_KEYS = ("preemptive_lead_time", "transcript_delay", "user_transcript", "delay_completed", "source", "last_speaking_time", "last_final_transcript_time")


def _ship_call_log(ctx: agents.JobContext, call_id: str | None) -> None:
    """Copy this process's INFO+ log lines (ours and the framework's) onto the
    call record as `timings.workerLog`, so a failed test call can be read from
    the ops data without ssh to the VM. One job per process, so every record
    is this call's. Posted in the background, a line at a time, flushed on
    shutdown; failures are dropped, the console log stays the source of truth."""
    if not (call_id and ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return
    pending: deque[str] = deque(maxlen=1000)

    class _Shipper(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            # Only our lines and the framework's: anything an HTTP library logs
            # about the posts themselves would otherwise feed back in. The
            # framework's turn-timing lines are DEBUG; those few are kept so a
            # call shows when the draft reply started relative to the turn end.
            if not (record.name == "cocally-agent" or record.name.startswith("livekit")):
                return
            if record.levelno < logging.INFO and not any(k in record.msg for k in _SHIP_DEBUG_KEYS):
                return
            try:
                # The worker's own clock, to the millisecond: the lines are
                # posted one by one, so the server's receipt time is useless
                # for timing. Framework lines carry their numbers in `extra`.
                extra = {k: v for k, v in record.__dict__.items() if k in _SHIP_EXTRA_KEYS}
                msg = record.getMessage() + (f" {json.dumps(extra, default=str)}" if extra else "")
                stamp = time.strftime("%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}"
                pending.append(f"{stamp} {record.levelname[0]} {record.name.removeprefix('livekit.')}: {msg}"[:200])
            except Exception:  # noqa: BLE001 — a log handler must never raise
                pass

    handler = _Shipper(level=logging.DEBUG)
    logging.getLogger().addHandler(handler)
    # These loggers are at INFO by default; the shipper filters their DEBUG to the keys above.
    for name in ("livekit.agents.voice", "livekit.agents", "livekit.plugins.deepgram"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/events"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}

    async def _flush() -> None:
        if not pending:
            return
        try:
            async with aiohttp.ClientSession() as s:
                while pending:
                    # One POST per batch, not per line: at ~20 lines a second
                    # on a busy turn the per-line posts were queuing on the
                    # call's event loop.
                    batch = [pending.popleft() for _ in range(min(len(pending), 200))]
                    async with s.post(url, headers=headers, json={"kind": "worker_log", "lines": batch}, timeout=10):
                        pass
        except Exception:  # noqa: BLE001
            pass

    async def _pump() -> None:
        try:
            while True:
                await asyncio.sleep(1.0)
                await _flush()
        except asyncio.CancelledError:
            pass

    task = asyncio.create_task(_pump())

    async def _stop() -> None:
        logging.getLogger().removeHandler(handler)
        task.cancel()
        await _flush()

    ctx.add_shutdown_callback(_stop)


async def _post_event(
    call_id: str | None, kind: str, ms: float | None = None, detail: str | None = None, **extra: float | str | None
) -> None:
    """Call timeline event for the ops console latency view (answered, greeting,
    stall_guard, transfer). Telemetry only: failures are logged and dropped."""
    if not (call_id and ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/events"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    payload: dict = {"kind": kind}
    if ms is not None:
        payload["ms"] = max(0, round(ms))
    if detail:
        payload["detail"] = detail[:200]
    for k, v in extra.items():
        if v is not None:
            payload[k] = round(v, 2) if isinstance(v, float) else v
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json=payload, timeout=10) as r:
            if not r.ok:
                logger.debug("event post %s -> HTTP %s", call_id, r.status)
    except Exception as e:  # noqa: BLE001
        logger.debug("event post failed: %s", e)


# ── Network probes ─────────────────────────────────────────────────────────
#
# Two legs we can see from the worker. (The phone ↔ carrier ↔ LiveKit SIP leg
# is not visible here; that needs the carrier's own call-quality data.)
#   provider  worker → STT / LLM / TTS host: TCP connect time ≈ one network
#             round trip. Tells how much of each stage's latency is distance.
#   media     worker ↔ LiveKit media server: WebRTC round-trip time, plus
#             jitter and packet loss on the customer's inbound audio.


def _provider_probes() -> list[tuple[str, str, str, dict[str, str]]]:
    """(stage, host, url, headers) for a cheap authenticated GET on each provider."""
    dg = os.environ.get("DEEPGRAM_API_KEY", "")
    # /v1/projects only exists on the US host (404 elsewhere); the round trip is what is timed.
    dg_probe = ("https://" + DEEPGRAM_HOST + "/v1/projects", {"Authorization": f"Token {dg}"})
    out = [("stt", DEEPGRAM_HOST, *dg_probe)]
    if IS_BEDROCK:
        host = f"bedrock-mantle.{BEDROCK_REGION}.api.aws"
        out.append(("llm", host, f"{BEDROCK_BASE_URL}/models", {"Authorization": f"Bearer {os.environ.get('AWS_BEARER_TOKEN_BEDROCK', '')}"}))
    elif LLM_PROVIDER == "vertex":
        host = f"{VERTEX_LOCATION}-aiplatform.googleapis.com"
        out.append(("llm", host, f"https://{host}/v1/publishers/google/models", {}))
    elif LLM_PROVIDER == "gemini":
        out.append(("llm", "generativelanguage.googleapis.com", "https://generativelanguage.googleapis.com/v1beta/models", {"x-goog-api-key": os.environ.get("GOOGLE_API_KEY", "")}))
    elif LLM_PROVIDER == "groq":
        out.append(("llm", "api.groq.com", "https://api.groq.com/openai/v1/models", {"Authorization": f"Bearer {os.environ.get('GROQ_API_KEY', '')}"}))
    else:
        out.append(("llm", "api.cerebras.ai", "https://api.cerebras.ai/v1/models", {"Authorization": f"Bearer {os.environ.get('CEREBRAS_API_KEY', '')}"}))
    if TTS_PROVIDER == "elevenlabs":
        out.append(("tts", "api.elevenlabs.io", "https://api.elevenlabs.io/v1/models", {"xi-api-key": os.environ.get("ELEVENLABS_API_KEY", "")}))
    elif TTS_PROVIDER == "google":
        out.append(("tts", "texttospeech.googleapis.com", "https://texttospeech.googleapis.com/", {}))
    elif TTS_PROVIDER == "cartesia":
        out.append(("tts", "api.cartesia.ai", "https://api.cartesia.ai/voices?limit=1", {"X-API-Key": os.environ.get("CARTESIA_API_KEY", ""), "Cartesia-Version": "2025-04-16"}))
    else:
        out.append(("tts", DEEPGRAM_HOST, *dg_probe))
    return out


async def _origin_rtt_ms(url: str, headers: dict[str, str], tries: int = 3) -> float | None:
    """Round trip of a small request on an already-open connection, best of `tries`.

    A TCP handshake only reaches the provider's nearest network edge (2 ms to
    Cerebras from Sydney, 29 Sep) and hides the distance to where the service
    actually runs. A real request goes all the way: 0.25 s to Cerebras and
    0.36 s to ElevenLabs from India, against 0.03 s of model time. This is the
    number that says how much of a stage is geography.
    """
    best: float | None = None
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
            for i in range(tries + 1):
                t0 = time.perf_counter()
                async with s.get(url, headers=headers) as r:
                    await r.read()
                dt = (time.perf_counter() - t0) * 1000
                if i > 0:  # the first request pays for DNS + TLS; skip it
                    best = dt if best is None else min(best, dt)
    except Exception as e:  # noqa: BLE001
        logger.debug("origin probe %s failed: %s", url, e)
    return best


async def _probe_providers(call_id: str | None) -> None:
    for stage, host, url, headers in _provider_probes():
        rtt = await _origin_rtt_ms(url, headers)
        logger.info("net provider %s %s round trip=%s ms (call=%s)", stage, host, f"{rtt:.0f}" if rtt is not None else "?", call_id)
        if rtt is not None:
            await _post_event(call_id, "net_provider", rtt, f"{stage} {host} request round trip", host=host, stage=stage)


def _media_sample(stats) -> dict | None:  # noqa: ANN001 — rtc.RtcStats
    """Round trip to the media server and inbound audio jitter/loss from WebRTC stats."""
    rtt = None
    jitter = None
    lost = received = 0
    for group in (stats.subscriber_stats, stats.publisher_stats):
        for st in group:
            which = st.WhichOneof("stats")
            if which == "candidate_pair":
                cp = st.candidate_pair.candidate_pair
                if cp.current_round_trip_time > 0:
                    v = cp.current_round_trip_time * 1000
                    # Prefer the nominated (in-use) pair; otherwise the best one seen.
                    if cp.nominated or rtt is None:
                        rtt = v if (cp.nominated or rtt is None) else min(rtt, v)
            elif which == "inbound_rtp":
                rec = st.inbound_rtp.received
                received += rec.packets_received
                lost += max(0, rec.packets_lost)
                if rec.jitter > 0:
                    jitter = max(jitter or 0.0, rec.jitter * 1000)
    if rtt is None and jitter is None:
        return None
    loss = (lost / (lost + received) * 100) if (lost + received) else None
    return {"rtt": rtt, "jitter": jitter, "loss": loss}


async def _media_monitor(ctx: agents.JobContext, call_id: str | None, every_s: float = 20.0) -> None:
    await asyncio.sleep(5.0)
    while ctx.room.isconnected():
        try:
            sample = _media_sample(await ctx.room.get_rtc_stats())
            if sample:
                logger.info("net media rtt=%s jitter=%s loss=%s (call=%s)", sample["rtt"], sample["jitter"], sample["loss"], call_id)
                await _post_event(
                    call_id, "net_media", sample["rtt"], "worker ↔ LiveKit media",
                    jitterMs=sample["jitter"], lossPct=sample["loss"],
                )
        except Exception as e:  # noqa: BLE001 — monitoring must never affect the call
            logger.debug("media stats failed: %s", e)
        await asyncio.sleep(every_s)


async def _post_compliance(call_id: str, kind: str, detail: str) -> None:
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/compliance"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json={"kind": kind, "detail": detail}, timeout=10) as r:
            if not r.ok:
                logger.warning("compliance post %s -> HTTP %s", call_id, r.status)
    except Exception as e:  # noqa: BLE001
        logger.warning("compliance post failed: %s", e)


# The server-side cascade offers the transfer to up to 10 agents for the
# campaign's accept window each (13 s default, up to 120 s), so the request can
# legitimately take minutes. A 30 s timeout used to report FAILED while the
# server went on to bridge an agent into a room the AI had already left.
TRANSFER_TIMEOUT_S = 10 * 120 + 15
# Hand-off line when the flow's TRANSFER node has no `announceText`.
DEFAULT_TRANSFER_LINE = "Great — let me get a specialist on the line for you, one moment."


async def _post_callback(call_id: str, when: str, note: str) -> tuple[bool, str]:
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return False, "engine not configured"
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/callback"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json={"when": when, "note": note}, timeout=10) as r:
            if r.ok:
                return True, ""
            body = await r.text()
            return False, f"HTTP {r.status} {body[:120]}"
    except Exception as e:  # noqa: BLE001
        return False, str(e)


async def _post_transfer(call_id: str, reason: str) -> str:
    if not (ENGINE_BASE_URL and ENGINE_SERVICE_TOKEN):
        return "FAILED"
    url = f"{ENGINE_BASE_URL}/engine/calls/{call_id}/transfer"
    headers = {"Authorization": f"Bearer {ENGINE_SERVICE_TOKEN}"}
    try:
        async with aiohttp.ClientSession() as s, s.post(url, headers=headers, json={"reason": reason}, timeout=TRANSFER_TIMEOUT_S) as r:
            # Same 200-vs-201 mistake as _post_transcript — this was silently
            # turning every real BRIDGED result into a reported "FAILED".
            if r.ok:
                body = await r.json()
                return body.get("result", "FAILED")
            logger.warning("transfer post %s -> HTTP %s", call_id, r.status)
    except Exception as e:  # noqa: BLE001
        logger.warning("transfer post failed: %s", e)
    return "FAILED"


# ── Comfort audio ──────────────────────────────────────────────────────────
#
# Frames are pushed through `session.say(text="", audio=...)`, which bypasses
# TTS entirely and reuses the agent's already-published output track. Doing it
# that way rather than publishing a second track means the SIP mixer sees one
# audio source from us, and `session.interrupt()` / session shutdown still stop
# it the way they stop speech.
#
# `_ParticipantAudioOutput.capture_frame` has no backpressure — it pushes onto
# an unbounded channel — so an unpaced generator would enqueue minutes of audio
# in a burst and the "stop" would arrive minutes late. Hence `_Pacer`.

_FRAME_MS = 20
# Keep this much audio queued ahead of real time: enough to ride out scheduler
# jitter, short enough that stopping is perceptually instant.
_PACER_LEAD_S = 0.4

_COMFORT_TONE_HZ = 425.0  # the AU/EU call-progress tone frequency — familiar, unalarming
_COMFORT_TONE_ON_S = 0.35
_COMFORT_TONE_OFF_S = 2.65
_COMFORT_TONE_AMPLITUDE = 0.10  # deliberately quiet; this is reassurance, not content
_COMFORT_TONE_FADE_S = 0.02  # without a fade the burst edges click on a narrowband codec

_HOLD_MUSIC_MAX_BYTES = 8 * 1024 * 1024


class _Pacer:
    """Releases audio at wall-clock speed, keeping a small lead."""

    def __init__(self) -> None:
        self._t0 = time.monotonic()
        self._queued = 0.0

    async def wait(self, frame_duration: float) -> None:
        self._queued += frame_duration
        ahead = self._queued - (time.monotonic() - self._t0)
        if ahead > _PACER_LEAD_S:
            await asyncio.sleep(ahead - _PACER_LEAD_S)


def _tone_period_pcm(sample_rate: int) -> bytes:
    """One on/off cycle of the comfort tone as 16-bit mono PCM."""
    frame_samples = max(1, sample_rate * _FRAME_MS // 1000)
    on = int(sample_rate * _COMFORT_TONE_ON_S)
    total = int(sample_rate * (_COMFORT_TONE_ON_S + _COMFORT_TONE_OFF_S))
    # Round up to whole frames so the loop can be sliced cleanly and never
    # produces a short trailing frame (which would drift the tone's period).
    total = ((total + frame_samples - 1) // frame_samples) * frame_samples
    fade = max(1, int(sample_rate * _COMFORT_TONE_FADE_S))

    buf = array.array("h", bytes(2 * total))
    for i in range(on):
        envelope = min(1.0, i / fade, (on - i) / fade)
        buf[i] = int(
            32767 * _COMFORT_TONE_AMPLITUDE * envelope
            * math.sin(2 * math.pi * _COMFORT_TONE_HZ * i / sample_rate)
        )
    return buf.tobytes()


async def _fetch_hold_music_pcm(sample_rate: int) -> bytes | None:
    """Download + decode `HOLD_MUSIC_URL` to raw mono PCM at `sample_rate`.

    Done once, at worker start, into memory: a hold-music file is small, and
    decoding it lazily at hand-off time would put a download on the critical
    path of the exact moment we are trying to make gapless. Returns None on any
    problem — the caller falls back to the synthesised tone, which needs no
    network at all.
    """
    if not HOLD_MUSIC_URL:
        return None
    try:
        from livekit.agents.utils.codecs import AudioStreamDecoder

        timeout = aiohttp.ClientTimeout(total=30)
        async with aiohttp.ClientSession(timeout=timeout) as s, s.get(HOLD_MUSIC_URL) as r:
            if not r.ok:
                logger.warning("hold music %s -> HTTP %s; using comfort tone", HOLD_MUSIC_URL, r.status)
                return None
            mime = (r.headers.get("Content-Type") or "").split(";")[0].strip().lower() or None
            body = await r.content.read(_HOLD_MUSIC_MAX_BYTES)

        decoder = AudioStreamDecoder(sample_rate=sample_rate, num_channels=1, format=mime)
        decoder.push(body)
        decoder.end_input()
        chunks: list[bytes] = []
        try:
            async for frame in decoder:
                chunks.append(bytes(frame.data))
        finally:
            await decoder.aclose()

        pcm = b"".join(chunks)
        # Anything under a second loops audibly and sounds broken — worse than
        # the tone it was meant to improve on.
        if len(pcm) < sample_rate * 2:
            logger.warning("hold music decoded to %d bytes — too short to loop; using comfort tone", len(pcm))
            return None
        logger.info("hold music ready: %.1fs of audio at %dHz", len(pcm) / 2 / sample_rate, sample_rate)
        return pcm
    except Exception as e:  # noqa: BLE001 — hold music is a comfort, not a requirement
        logger.warning("hold music prefetch failed (%s); using comfort tone", e)
        return None


async def _comfort_audio(stop: asyncio.Event, sample_rate: int, pcm: bytes | None) -> AsyncIterator[rtc.AudioFrame]:
    """Loop `pcm` (hold music) or a synthesised tone until `stop` is set."""
    loop_pcm = pcm or _tone_period_pcm(sample_rate)
    frame_samples = max(1, sample_rate * _FRAME_MS // 1000)
    frame_bytes = frame_samples * 2
    frame_duration = frame_samples / sample_rate
    pacer = _Pacer()
    offset = 0
    total = len(loop_pcm)
    while not stop.is_set():
        end = offset + frame_bytes
        if end <= total:
            chunk = loop_pcm[offset:end]
            offset = end % total
        else:
            # Wrap, stitching the tail of the buffer to its head so the loop
            # point never emits a short frame (which the room output would
            # happily forward, shifting everything after it by a few samples).
            head = end - total
            chunk = loop_pcm[offset:] + loop_pcm[:head]
            offset = head
        yield rtc.AudioFrame(
            data=chunk,
            sample_rate=sample_rate,
            num_channels=1,
            samples_per_channel=frame_samples,
        )
        await pacer.wait(frame_duration)


# ── Room / participant helpers ─────────────────────────────────────────────


def _is_human_agent(participant: rtc.Participant, me: str) -> bool:
    """True for a CoCally human agent's WebRTC leg.

    Identity conventions come from `telephony/livekit.service.ts`:
      • `lead-<callId>` — the customer's SIP leg (also `PARTICIPANT_KIND_SIP`)
      • `sup-<supervisorId>` — a supervisor. A whispering or barging supervisor
        DOES publish audio, but they are coaching, not taking the call over;
        treating them as the arriving agent would cut the AI off mid-transfer
        and leave the customer with whoever happened to be listening.
      • anything else — the agent (their raw user id).
    """
    if participant.identity == me:
        return False
    if getattr(participant, "kind", None) == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
        return False
    return not participant.identity.startswith(("lead-", "sup-"))


async def _wait_for_live_audio(ctx: agents.JobContext, timeout: float = 45.0) -> None:
    """Block until the lead has an actual audio track flowing, not just a
    participant object in the room.

    A browser "lead" tab only appears in the room once it has already
    connected and published its mic, so this returns almost instantly there.
    A SIP dial-out is different: `createSipParticipant` can add the SIP
    participant to the room while the phone is still ringing, well before
    anyone picks up. Speaking immediately (the previous behaviour) meant the
    greeting was generated and sent into a call nobody had answered yet —
    lost by the time they actually picked up, which read as dead air followed
    by a mid-conversation greeting or nothing at all.
    """
    participant = await ctx.wait_for_participant()

    if getattr(participant, "kind", None) == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
        # A phone leg publishes its audio track while the phone is still
        # ringing (ringback and carrier early media flow on it), so the track
        # alone says nothing about pickup. LiveKit stamps the participant with
        # `sip.callStatus`; only "active" means somebody answered. Waiting on
        # the track instead had the greeting start 12–16 s before pickup on
        # every real call.
        if participant.attributes.get("sip.callStatus") == "active":
            return
        answered = asyncio.Event()

        def _on_attrs(changed: dict, p: rtc.Participant) -> None:
            if p.identity == participant.identity and changed.get("sip.callStatus") == "active":
                answered.set()

        ctx.room.on("participant_attributes_changed", _on_attrs)
        try:
            await asyncio.wait_for(answered.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("%s never reported sip.callStatus=active in %.0fs — speaking anyway", participant.identity, timeout)
        finally:
            ctx.room.off("participant_attributes_changed", _on_attrs)
        return

    for pub in participant.track_publications.values():
        if pub.kind == rtc.TrackKind.KIND_AUDIO and pub.track is not None:
            return

    audio_ready = asyncio.Event()

    def _on_subscribed(track: rtc.Track, *_args: object) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO:
            audio_ready.set()

    ctx.room.on("track_subscribed", _on_subscribed)
    try:
        await asyncio.wait_for(audio_ready.wait(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("no live audio track from %s after %.0fs — speaking anyway", participant.identity, timeout)
    finally:
        ctx.room.off("track_subscribed", _on_subscribed)


async def _wait_for_agent_audio(ctx: agents.JobContext, timeout: float = AGENT_AUDIO_TIMEOUT_S) -> bool:
    """The symmetric twin of `_wait_for_live_audio`, at the other end of the call.

    On dial-out we wait for the *customer's* audio before speaking. On hand-off
    we wait for the *agent's* audio before leaving — same failure mode (a
    participant object exists long before media does), same fix. Returns True if
    the agent's audio actually arrived.
    """
    me = ctx.room.local_participant.identity
    for participant in ctx.room.remote_participants.values():
        if not _is_human_agent(participant, me):
            continue
        for pub in participant.track_publications.values():
            if pub.kind == rtc.TrackKind.KIND_AUDIO and pub.track is not None:
                return True

    agent_ready = asyncio.Event()

    def _on_subscribed(track: rtc.Track, _pub: object, participant: rtc.RemoteParticipant) -> None:
        if track.kind == rtc.TrackKind.KIND_AUDIO and _is_human_agent(participant, me):
            logger.info("human agent audio is live: %s", participant.identity)
            agent_ready.set()

    ctx.room.on("track_subscribed", _on_subscribed)
    try:
        await asyncio.wait_for(agent_ready.wait(), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        logger.warning("no human-agent audio after %.0fs — leaving anyway", timeout)
        return False
    finally:
        ctx.room.off("track_subscribed", _on_subscribed)


async def _wait_until_quiet(session: AgentSession | None, grace: float = 4.0, quiet_for: float = 0.3) -> None:
    """Let whatever the agent is currently saying finish.

    `_handoff` is spawned from inside the `request_transfer` tool call, i.e.
    BEFORE the LLM has produced (let alone spoken) its "give me one moment"
    line. Starting uninterruptible comfort audio at that instant would take the
    speech scheduler and swallow the hand-off line entirely.

    "thinking" counts as busy, not quiet: immediately after a tool returns the
    session sits in `thinking` with no `current_speech` for as long as the LLM
    takes, and treating that as silence is precisely the window in which we
    would talk over ourselves.
    """
    if session is None:
        return
    deadline = time.monotonic() + grace
    quiet_since: float | None = None
    while time.monotonic() < deadline:
        busy = session.agent_state in ("thinking", "speaking") or session.current_speech is not None
        if busy:
            quiet_since = None
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= quiet_for:
            return
        await asyncio.sleep(0.05)


async def _drop_customer_leg(ctx: agents.JobContext, call_id: str | None) -> None:
    """Hang the customer's SIP leg up.

    Best-effort and fully wrapped. Room/identity are derived from the callId the
    same way `LivekitService` derives them (`call-<id>` / `lead-<id>`), so no
    lookup is needed. Removing the SIP participant is also what makes the API's
    `CallProgressService` finalise the call — outcome, retry matrix, CLI health
    — instead of waiting out LiveKit's empty-room timeout.
    """
    if not call_id:
        return
    try:
        from livekit import api

        await ctx.api.room.remove_participant(
            api.RoomParticipantIdentity(room=f"call-{call_id}", identity=f"lead-{call_id}")
        )
        logger.info("customer SIP leg removed (call=%s)", call_id)
    except Exception as e:  # noqa: BLE001 — the API's webhook path is the backstop
        logger.warning("could not remove the customer SIP leg (call=%s): %s", call_id, e)


# ── Session endings ────────────────────────────────────────────────────────


async def _handoff(
    ctx: agents.JobContext,
    session: AgentSession | None,
    hold_music_pcm: bytes | None,
    sample_rate: int,
    running: tuple[asyncio.Event, object | None] | None = None,
) -> None:
    """Cover the transfer hand-off with audio instead of silence.

    THE BUG THIS REPLACES: this used to be `await asyncio.sleep(6)`. Six seconds
    of nothing — through the accept window, the transfer cascade, the agent's
    token fetch, their WebRTC handshake and (first time on the page) a browser
    mic-permission prompt. The customer had just been told "give me one moment"
    and then heard dead air; a good share of them concluded the call had dropped
    and hung up before the agent's first word. It was also a blind guess: too
    short and the agent's mic wasn't up yet, too long and the AI sat mute in a
    room the human had already joined.

    The fix has two halves, and both matter:
      1. Never go silent — publish hold music (or a soft periodic tone) for the
         whole gap, so the line audibly stays alive.
      2. Never guess — wait for the agent's audio track to actually appear,
         with a timeout only as a backstop.
    """
    stop = asyncio.Event()
    handle = None
    if running is not None:
        # Comfort audio is already playing from the transfer request; keep it.
        stop, handle = running[0], running[1]
    else:
        # Don't step on the "give me just one moment" line we just returned.
        await _wait_until_quiet(session)

    if session is not None and handle is None:
        try:
            handle = session.say(
                "",
                audio=_comfort_audio(stop, sample_rate, hold_music_pcm),
                allow_interruptions=False,
                add_to_chat_ctx=False,
            )
            logger.info("comfort audio started (%s)", "hold music" if hold_music_pcm else "tone")
        except Exception as e:  # noqa: BLE001 — silence is bad, a crashed worker is worse
            logger.warning("could not start comfort audio: %s", e)

    arrived = await _wait_for_agent_audio(ctx)

    stop.set()
    if handle is not None:
        try:
            await asyncio.wait_for(handle.wait_for_playout(), timeout=3.0)
        except Exception as e:  # noqa: BLE001
            logger.debug("comfort audio did not drain cleanly: %s", e)

    ctx.shutdown(  # sync — not awaitable
        reason="handed off to human agent" if arrived else "handed off (agent audio never appeared)"
    )


async def _no_agent_close(
    ctx: agents.JobContext,
    call_id: str | None = None,
    session: AgentSession | None = None,
    line: str = NO_AGENT_LINE,
    reason: str = "no agent available",
) -> None:
    """Speak the approved apology, let it finish, then hang up.

    The old version waited for the line to go quiet and hung up — but the
    apology was the model's to say, and the model instead carried on the script
    ("Noted. One more...") and was cut off mid-sentence by this hang-up.
    """
    if session is not None:
        try:
            # Cut anything still queued: the tail of the model's last reply and
            # the hold music. force=True because both are uninterruptible.
            session.interrupt(force=True)
        except Exception as e:  # noqa: BLE001 — nothing here may block the close
            logger.debug("interrupt before no-agent close failed: %s", e)
        try:
            await asyncio.wait_for(session.say(line, allow_interruptions=False), timeout=15.0)
        except Exception as e:  # noqa: BLE001
            logger.warning("failed to speak the no-agent line: %s", e)
    await asyncio.sleep(0.8)
    await _drop_customer_leg(ctx, call_id)
    ctx.shutdown(reason=reason)  # sync — not awaitable


def _with_tts_fallback(primary):  # noqa: ANN001, ANN202
    """ElevenLabs then Deepgram back up Cartesia for the whole call, so a customer
    never hears silence. Deepgram is already the STT vendor, so the outage that
    takes it away ends the call anyway."""
    if isinstance(primary, deepgram.TTS):
        return primary
    chain = [primary]
    if TTS_PROVIDER == "google" and os.environ.get("CARTESIA_API_KEY"):
        # Same voice gender as the primary: the persona is Emma.
        try:
            from livekit.plugins import cartesia

            chain.append(cartesia.TTS(model="sonic-3.6", voice=os.getenv("TTS_BACKUP_VOICE", "391f4c0a-f1a8-4c21-9aa2-7a07f0a4b0dc")))
        except Exception as e:  # noqa: BLE001
            logger.warning("cartesia backup unavailable (%s)", e)
    if TTS_PROVIDER == "cartesia":
        # 18 Nov: Bronte (Cartesia) as Emma, Leda (Google) behind her, so a
        # Cartesia outage does not turn Emma into a man's voice.
        try:
            from google.cloud import texttospeech
            from livekit.plugins import google

            chain.append(
                google.TTS(
                    language="en-AU",
                    voice_name=os.getenv("TTS_BACKUP_VOICE", "en-AU-Chirp3-HD-Leda"),
                    sample_rate=24000,
                    use_streaming=True,
                    audio_encoding=texttospeech.AudioEncoding.LINEAR16,
                )
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("google backup unavailable (%s)", e)
    if primary.provider != "ElevenLabs" and os.environ.get("ELEVENLABS_API_KEY"):
        try:
            from livekit.plugins import elevenlabs

            chain.append(
                elevenlabs.TTS(
                    model="eleven_flash_v2_5",
                    voice_id=TTS_FALLBACK_ELEVENLABS_VOICE,
                    api_key=os.environ["ELEVENLABS_API_KEY"],
                )
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("elevenlabs backup unavailable (%s)", e)
    chain.append(deepgram.TTS(model=TTS_FALLBACK_VOICE, base_url=f"https://{DEEPGRAM_HOST}/v1/speak"))
    return _tts.FallbackAdapter(chain)


def _build_tts():  # noqa: ANN202 — plugin TTS types differ
    """Pick the TTS by env. Time-to-first-byte is the single biggest lever on
    how "instant" the agent feels, so the fastest streaming voices are first-class:
      deepgram   aura-2  (~200 ms TTFB, default; same vendor as STT)
      elevenlabs eleven_flash_v2_5 (~75 ms TTFB)
      cartesia   sonic-3.6 (first audio 78 ms from the Sydney VM, 30 Sep; ElevenLabs 275 ms)
    A missing plugin/key falls back to Deepgram with a log line, never a crash."""
    if TTS_PROVIDER == "elevenlabs" and os.environ.get("ELEVENLABS_API_KEY"):
        try:
            from livekit.plugins import elevenlabs

            # The plugin's own env lookup is ELEVEN_API_KEY, not ELEVENLABS_API_KEY —
            # pass the key explicitly or it raises and we silently fall back.
            return elevenlabs.TTS(
                model="eleven_flash_v2_5",
                voice_id=TTS_VOICE or "EXAVITQu4vr4xnSDxMaL",
                api_key=os.environ["ELEVENLABS_API_KEY"],
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("elevenlabs TTS unavailable (%s) — using Deepgram", e)
    if TTS_PROVIDER == "google":
        # Google Chirp 3 HD, en-AU (6 Nov: Nithin chose Leda, as "Emma"; Cartesia
        # voices all sounded robotic to him). Credentials are the VM's, as for Vertex.
        try:
            from google.cloud import texttospeech
            from livekit.plugins import google

            return google.TTS(
                language="en-AU",
                voice_name=TTS_VOICE or "en-AU-Chirp3-HD-Leda",
                sample_rate=24000,
                use_streaming=True,
                # Chirp 3 HD refuses PCM outside streaming (the pre-rendered opening):
                # "only supports LINEAR16, MP3, OGG_OPUS, MULAW, ALAW". 6 Nov the opening
                # fell to the backup voice. Streaming still gets PCM: the plugin swaps it.
                audio_encoding=texttospeech.AudioEncoding.LINEAR16,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("google TTS unavailable (%s) — using Deepgram", e)
    if TTS_PROVIDER == "cartesia" and os.environ.get("CARTESIA_API_KEY"):
        try:
            from livekit.plugins import cartesia

            class _CartesiaTTS(cartesia.TTS):
                """api.cartesia.ai is a CloudFront distribution and some websockets
                get proxied to a far back-end: measured from the Sydney VM on 30 Sep,
                3 of 8 fresh connections took 770-1014 ms to open and then answered
                every sentence in ~320 ms; the rest opened in 18-60 ms and answered
                in ~70 ms. The plugin keeps one socket for the whole call, so a slow
                one costs ~0.25 s on every turn. The open time tells them apart, so
                reopen when it is slow."""

                async def _connect_ws(self, timeout: float):  # noqa: ANN202
                    # Open several at once and keep the first to complete: a
                    # near back-end answers in ~30 ms, a far one in ~800, so the
                    # winner is a fast socket whenever one exists, and the wait
                    # is never longer than a single slow open. Opening them one
                    # after another cost 3.2 s on a quickly answered call (6 Oct
                    # 17:09: three far sockets in a row, greeting late, caller
                    # said "Hello?" and hung up).
                    t0 = time.perf_counter()
                    parent = super()._connect_ws
                    tasks = [asyncio.create_task(parent(timeout)) for _ in range(CARTESIA_CONNECT_TRIES)]
                    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    winner = next(iter(done))
                    took_ms = (time.perf_counter() - t0) * 1000

                    async def _discard() -> None:
                        for t in pending:
                            try:
                                ws = await t
                                await ws.close()
                            except Exception:  # noqa: BLE001 — losers are best-effort
                                pass

                    asyncio.create_task(_discard())
                    ws = winner.result()
                    slow = took_ms >= CARTESIA_SLOW_CONNECT_MS
                    logger.info("cartesia websocket open %.0f ms (fastest of %d)%s", took_ms, len(tasks), ": all far back-end" if slow else "")
                    if slow:
                        self._hunt_task = asyncio.create_task(self._hunt_fast_socket(ws))
                    return ws

                async def _hunt_fast_socket(self, slow_ws) -> None:  # noqa: ANN001
                    """A slow start is often not a far back-end: at the start of a job the
                    event loop is busy, so every socket looks slow and the race above picks
                    one blindly (4 Nov: all 3 real calls, against 2 in 50 in a quiet test).
                    Keep trying while the phone rings, once the loop is quiet, and swap a
                    fast socket in. The call never waits on this."""
                    parent = super()._connect_ws

                    async def timed() -> tuple:
                        t0 = time.perf_counter()
                        ws = await parent(5.0)
                        return ws, (time.perf_counter() - t0) * 1000

                    try:
                        for attempt in range(1, CARTESIA_HUNT_ROUNDS + 1):
                            await asyncio.sleep(0.5)
                            fast, losers = None, []
                            tasks = [asyncio.create_task(timed()) for _ in range(CARTESIA_CONNECT_TRIES)]
                            for r in await asyncio.gather(*tasks, return_exceptions=True):
                                if isinstance(r, BaseException):
                                    continue
                                if fast is None and r[1] < CARTESIA_SLOW_CONNECT_MS:
                                    fast = r
                                else:
                                    losers.append(r[0])
                            for loser in losers:
                                await loser.close()
                            if fast is None:
                                continue
                            self._swap_socket(slow_ws, fast[0])
                            logger.info("cartesia swapped to a fast socket: %.0f ms open, hunt round %d", fast[1], attempt)
                            return
                        logger.warning("cartesia: no fast socket after %d rounds", CARTESIA_HUNT_ROUNDS)
                    except Exception as e:  # noqa: BLE001 — the slow socket still works
                        logger.warning("cartesia socket hunt failed: %s", e)

                def _swap_socket(self, slow_ws, fast_ws) -> None:  # noqa: ANN001
                    pool = self._pool
                    pool._connections[fast_ws] = time.time()
                    pool._available.add(fast_ws)
                    if slow_ws in pool._available:
                        pool.remove(slow_ws)
                    elif slow_ws in pool._connections:
                        pool._retired.add(slow_ws)  # in use: closed by put() when the sentence ends

            return _CartesiaTTS(
                model="sonic-3.6",
                **({"voice": TTS_VOICE} if TTS_VOICE else {}),
                **({"emotion": TTS_EMOTION} if TTS_EMOTION else {}),
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("cartesia TTS unavailable (%s) — using Deepgram", e)
    if TTS_PROVIDER == "deepgram-flux":
        # Flux TTS (Aug 2026): streaming, 96 ms first audio on the Sydney host
        # measured 30 Sep (US host 299). Voices flux-alexis-en, flux-haley-en.
        # Needs livekit-plugins-deepgram >= 1.8.3.
        return deepgram.TTSv2(model=TTS_VOICE or "flux-haley-en", base_url=f"https://{DEEPGRAM_HOST}/v2/speak")
    # Aura-1 (asteria) was tuned for lowest-latency demo speed and reads as
    # fast/clipped on a real call. Aura-2 luna is calmer; hera/orpheus are
    # alternatives. Deepgram has no speech-rate knob — pick the voice instead.
    return deepgram.TTS(model=TTS_VOICE or "aura-2-luna-en", base_url=f"https://{DEEPGRAM_HOST}/v1/speak")


def _log_pipeline_setup(session: AgentSession, audio_input: AudioInputOptions, call_id: str | None) -> None:
    """One line with everything that shapes the audio path, so a bad call can
    be read without guessing what the worker was configured with."""
    try:
        import importlib.metadata as md

        vers = {p: md.version(p) for p in ("livekit-agents", "livekit", "livekit-plugins-deepgram", "livekit-plugins-cartesia", "livekit-plugins-noise-cancellation") if _dist_ok(md, p)}
        o = session.options
        logger.info(
            "pipeline: versions=%s nc=%s agc=%s input_sr=%s frame_ms=%s vad(min_silence=%.2f) turn=%s endpointing=%s interruption=%s preemptive=%s aec_warmup=%s (call=%s)",
            vers, bool(audio_input.noise_cancellation), audio_input.auto_gain_control, audio_input.sample_rate, audio_input.frame_size_ms,
            VAD_MIN_SILENCE_S, o.turn_handling.get("turn_detection"), o.turn_handling.get("endpointing"), o.turn_handling.get("interruption"),
            o.preemptive_generation, getattr(o, "aec_warmup_duration", None), call_id,
        )
    except Exception as e:  # noqa: BLE001 — diagnostics only
        logger.debug("pipeline setup log failed: %s", e)


def _dist_ok(md, name: str) -> bool:  # noqa: ANN001
    try:
        md.version(name)
        return True
    except Exception:  # noqa: BLE001
        return False


def _tap_room_audio(session: AgentSession, call_id: str | None) -> None:
    """Count what the room delivers to the session (before VAD/STT): frames,
    seconds, sample rate, peak level. Logged every 3 s while it changes. With
    the Flux tally this brackets the whole input path: room -> session -> STT."""
    from livekit.agents.voice import io as voice_io

    src = session.input.audio
    if src is None:
        logger.warning("room audio tap: no audio input on the session (call=%s)", call_id)
        return
    tally = {"frames": 0, "audio_s": 0.0, "peak": 0, "sr": None, "ch": None}

    class _Tap(voice_io.AudioInput):
        async def __anext__(self) -> rtc.AudioFrame:
            frame = await super().__anext__()
            tally["frames"] += 1
            tally["audio_s"] += frame.duration
            tally["sr"], tally["ch"] = frame.sample_rate, frame.num_channels
            if tally["frames"] % 10 == 0:
                try:
                    tally["peak"] = max(tally["peak"], max(abs(v) for v in array.array("h", bytes(frame.data))[:480]))
                except Exception:  # noqa: BLE001
                    pass
            return frame

    session.input.audio = _Tap(label="tap", source=src)

    async def _report() -> None:
        last = None
        try:
            while True:
                await asyncio.sleep(3.0)
                snap = (tally["frames"], tally["peak"])
                if snap != last:
                    logger.info("room audio: frames=%d audio=%.1fs sr=%s ch=%s peak=%d (call=%s)", tally["frames"], tally["audio_s"], tally["sr"], tally["ch"], tally["peak"], call_id)
                    tally["peak"] = 0
                    last = snap
        except asyncio.CancelledError:
            pass

    asyncio.get_running_loop().create_task(_report())


class _FluxSTT(deepgram.STTv2):
    """Flux with a running tally of what the stream is fed and what it returns,
    logged every few seconds: on the first two 1.8.5 calls (6 Oct) the VAD
    heard the customer and Flux returned nothing, with no error anywhere. The
    tally shows whether audio reaches the plugin (frames, seconds, loudness)
    and whether Flux answers (events by type)."""

    def stream(self, **kwargs):  # noqa: ANN003, ANN201 — plugin signature
        st = super().stream(**kwargs)
        tally = {"frames": 0, "audio_s": 0.0, "peak": 0, "events": {}}
        orig_push, orig_send = st.push_frame, st._event_ch.send_nowait

        def push_frame(frame: rtc.AudioFrame) -> None:
            tally["frames"] += 1
            tally["audio_s"] += frame.duration
            if tally["frames"] % 10 == 0:  # every ~0.5 s: cheap peak sample
                try:
                    tally["peak"] = max(tally["peak"], max(abs(v) for v in array.array("h", bytes(frame.data))[:480]))
                except Exception:  # noqa: BLE001
                    pass
            orig_push(frame)

        def send_nowait(ev) -> None:  # noqa: ANN001
            k = getattr(getattr(ev, "type", None), "value", "?")
            tally["events"][k] = tally["events"].get(k, 0) + 1
            orig_send(ev)

        st.push_frame, st._event_ch.send_nowait = push_frame, send_nowait

        async def _report() -> None:
            last = None
            while not st._event_ch.closed:
                await asyncio.sleep(3.0)
                snap = (tally["frames"], tally["peak"], tuple(sorted(tally["events"].items())))
                if snap != last:
                    logger.info("flux stream: frames=%d audio=%.1fs peak=%d events=%s", tally["frames"], tally["audio_s"], tally["peak"], tally["events"])
                    tally["peak"] = 0
                    last = snap

        asyncio.get_running_loop().create_task(_report())
        return st


def _stt_language(lead_phone: str | None) -> str:
    if STT_LANGUAGE:
        return STT_LANGUAGE
    return "en-AU" if (lead_phone or "").startswith("+61") else "en"


def _build_stt(keyterms: list[str] | None = None, language: str = "en"):  # noqa: ANN202 — plugin STT types differ
    """STT by env. Returns (stt, turn_handling) because the two are one decision:

    flux  Deepgram Flux (`STTv2`). End-of-turn comes from the model itself, so
          turn detection is "stt" and the local end-of-turn model is not used.
          `eager_eot_threshold` makes Flux flag a *probable* end of turn early;
          the framework starts LLM + TTS on it (preemptive generation) and
          throws the draft away if the person carries on. `eot_timeout_ms` is
          the cap on a mid-sentence pause (Flux default 3 s — too long on a
          call; 1.5 s matches the previous max_delay budget).
    nova  (default) Deepgram streaming STT_NOVA_MODEL (nova-3) + the local
          EnglishModel end-of-turn detector, VAD-driven. Slower to commit a
          turn than Flux but it does not drop the caller's first words.
    """
    # Env terms plus the campaign's own (brief `sttKeywords`), deduplicated.
    terms = list(dict.fromkeys([*STT_KEYTERMS, *(keyterms or [])]))
    keyterm_kw = {"keyterm": terms} if terms else {}
    if STT_MODEL == "flux":
        try:
            stt_engine = _FluxSTT(
                base_url=f"wss://{DEEPGRAM_HOST}/v2/listen",
                model="flux-general-en",
                # Deepgram's low-latency profile is eager 0.4 / eot 0.7 (eot_timeout
                # 6 s there; 2 s here caps a mid-sentence pause on a scripted call).
                eager_eot_threshold=0.4,
                eot_threshold=0.7,
                eot_timeout_ms=2000,
                **keyterm_kw,
            )
            if STT_TURN == "stt":
                endpointing = {
                    # Flux has already decided the turn is over when its EndOfTurn
                    # arrives; the framework's min_delay is applied *after* that
                    # ("in addition to the STT provider's endpointing delay", LiveKit
                    # turn-handling reference), so anything above zero is pure wait.
                    "mode": "fixed",
                    "min_delay": 0.0,
                    "max_delay": 1.5,
                }
            else:
                endpointing = {
                    # VAD end-of-speech + a short fixed wait (ENDPOINT_MIN_DELAY);
                    # the framework still waits for Flux's final transcript
                    # (~260 ms after speech ends) and the stall guard caps that.
                    "mode": "fixed",
                    "min_delay": ENDPOINT_MIN_DELAY,
                    "max_delay": 1.5,
                }
            turn_handling = {
                "turn_detection": STT_TURN,
                "endpointing": endpointing,
                "interruption": INTERRUPTION,
                "preemptive_generation": {"enabled": True, "preemptive_tts": True},
            }
            return stt_engine, turn_handling
        except Exception as e:  # noqa: BLE001 — never let a plugin gap take the floor down
            logger.warning("Deepgram Flux unavailable (%s) — using nova-2-phonecall", e)
    # nova-2-phonecall (not nova-2/nova-3 general) is Deepgram's model tuned for
    # narrowband/noisy telephone audio — the generic model was observed stalling
    # >20s waiting for a clean silence gap that a real phone line's background
    # noise never gave it. utterance_end_ms turns on Deepgram's word-timing-based
    # UtteranceEnd signal as a second, noise-robust path to finalize a turn.
    # Keyterm prompting is nova-3 only; nova-2 models take `keywords` instead.
    nova_kw = keyterm_kw if STT_NOVA_MODEL.startswith("nova-3") else {}
    stt_engine = deepgram.STT(
        base_url=f"https://{DEEPGRAM_HOST}/v1/listen",
        model=STT_NOVA_MODEL, language=language, utterance_end_ms=1000, endpointing_ms=25, **nova_kw
    )
    turn_handling = {
        # Word-level end-of-turn model: "they have finished" comes from the
        # sentence, not from a silence timer.
        "turn_detection": EnglishModel(),
        "endpointing": {
            "mode": "dynamic",  # adapts to this caller's pace instead of one fixed wait
            "min_delay": 0.3,  # framework default 0.5s — snappier turn-taking
            "max_delay": 1.5,  # was 2.0: the wait when the model thinks they are mid-thought
        },
        "interruption": INTERRUPTION,
        "preemptive_generation": {
            "enabled": True,  # start the LLM before the turn is even confirmed
            "preemptive_tts": True,  # also start speaking before confirmation — biggest first-audio win
        },
    }
    return stt_engine, turn_handling


# OpenAI-compatible providers. Cerebras and Groq serve the same two open models
# under different names; each provider rate-limits per model, so every entry
# below is a separate bucket.
_PROVIDERS = {
    "cerebras": {
        "base_url": "https://api.cerebras.ai/v1",
        "key_env": "CEREBRAS_API_KEY",
        "models": {"qwen": "qwen-3.8-27b", "gpt-oss": "gpt-oss-120b"},
    },
    "groq": {
        "base_url": "https://api.groq.com/openai/v1",
        "key_env": "GROQ_API_KEY",
        "models": {"qwen": "qwen/qwen3.8-27b", "gpt-oss": "openai/gpt-oss-120b"},
    },
}
# Primary provider; the other becomes the fallback. LLM_MODEL picks the family
# ("qwen" = fastest first token, "gpt-oss" = higher quality); full provider
# model ids are accepted too and mapped by family.
# Seconds the LLM chain waits on one provider before trying the next (see
# _make_llm). Back to 2.5 s: in 1.8.5 this is the attempt's HTTP *read*
# timeout, so it also cuts a reply that pauses mid-stream. At 1.0 s on 7 Oct
# three replies stopped after their first words ("Thanks!", "One more - do");
# reproduced locally. A first-token-only deadline needs its own wrapper.
LLM_FIRST_TOKEN_TIMEOUT_S = float(os.getenv("LLM_FIRST_TOKEN_TIMEOUT_S", "2.5"))
LLM_PROVIDER = (os.getenv("LLM_PROVIDER") or ("cerebras" if os.getenv("CEREBRAS_API_KEY") else "groq")).lower()


# Google Gemini, for an LLM in the same region as the worker. Cerebras and Groq
# answer in ~0.03 s but sit in the US: from Sydney every request pays an ocean
# crossing (30 Sep: 0.25 s round trip for a trivial request).
#   LLM_PROVIDER=vertex  Vertex AI regional endpoint; auth is the VM's service
#                        account (no key). Needs the Vertex AI API enabled and
#                        roles/aiplatform.user on that account.
#   LLM_PROVIDER=gemini  Gemini API with GOOGLE_API_KEY (no region choice).
GEMINI_MODEL = os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite"
VERTEX_LOCATION = os.getenv("GOOGLE_CLOUD_LOCATION") or "australia-southeast1"
IS_GEMINI = LLM_PROVIDER in ("vertex", "gemini")
#   LLM_PROVIDER=bedrock Amazon Bedrock's OpenAI-compatible endpoint
#                        (bedrock-mantle) in AWS_REGION (Sydney:
#                        ap-southeast-2), with a Bedrock API key in
#                        AWS_BEARER_TOKEN_BEDROCK. Serves open models
#                        (GPT OSS, Qwen3, Mistral, ...), not Amazon Nova. The
#                        key is refused by the bedrock-runtime Converse API
#                        ("Operation not allowed", 30 Sep), so that is not used.
BEDROCK_MODEL = os.getenv("BEDROCK_MODEL") or "openai.gpt-oss-20b"
BEDROCK_REGION = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION") or "ap-southeast-2"
BEDROCK_BASE_URL = f"https://bedrock-mantle.{BEDROCK_REGION}.api.aws/v1"
IS_BEDROCK = LLM_PROVIDER == "bedrock"
# What the call record shows as the configured LLM.
LLM_LABEL = GEMINI_MODEL if IS_GEMINI else BEDROCK_MODEL if IS_BEDROCK else LLM_MODEL


def _gemini_thinking() -> dict | None:
    """Thinking off (or as low as the model allows): it only adds first-token time."""
    mode = (os.getenv("GEMINI_THINKING") or "auto").lower()
    if mode == "default":
        return None
    if "2.5" in GEMINI_MODEL:
        return {"thinking_budget": 0}
    if GEMINI_MODEL.startswith("gemini-3"):
        return {"thinking_level": "minimal"}
    return None


def _gemini_llm():
    from livekit.plugins import google

    kw: dict = {"model": GEMINI_MODEL, "max_output_tokens": LLM_MAX_TOKENS}
    thinking = _gemini_thinking()
    if thinking:
        kw["thinking_config"] = thinking
    if LLM_PROVIDER == "vertex":
        kw.update(vertexai=True, location=VERTEX_LOCATION)
        project = os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCP_PROJECT_ID")
        if project:
            kw["project"] = project
    else:
        kw["api_key"] = os.environ["GOOGLE_API_KEY"]
    return google.LLM(**kw)


def _bedrock_llm():
    return openai.LLM(
        model=BEDROCK_MODEL,
        base_url=BEDROCK_BASE_URL,
        api_key=os.environ["AWS_BEARER_TOKEN_BEDROCK"],
        max_completion_tokens=LLM_MAX_TOKENS,
        **({"reasoning_effort": _reasoning_effort(BEDROCK_MODEL)} if _reasoning_effort(BEDROCK_MODEL) else {}),
        timeout=20.0,
    )


def _family(model: str) -> str:
    return "gpt-oss" if "gpt-oss" in model.lower() else "qwen"


def _openai_compat_llm(provider: str, family: str):
    spec = _PROVIDERS[provider]
    model = spec["models"][family]
    return openai.LLM(
        model=model,
        base_url=spec["base_url"],
        api_key=os.environ[spec["key_env"]],
        max_completion_tokens=LLM_MAX_TOKENS,
        **({"reasoning_effort": _reasoning_effort(model)} if _reasoning_effort(model) else {}),
        timeout=20.0,
    )


def _llm_chain() -> list[tuple[str, str]]:
    """[(provider, family), ...] in fallback order: the chosen family on each
    provider (primary first), then the other family (only providers with a key)."""
    primary = _family(LLM_MODEL)
    other = "gpt-oss" if primary == "qwen" else "qwen"
    first = LLM_PROVIDER if LLM_PROVIDER in _PROVIDERS else ("cerebras" if os.environ.get("CEREBRAS_API_KEY") else "groq")
    order = [first] + [p for p in _PROVIDERS if p != first]
    # Same model on the other provider before the other model anywhere: on
    # 2 Nov Cerebras answered gpt-oss with 429 "high traffic" and timeouts,
    # and the next entry (Cerebras qwen) failed the script ("is his name
    # Michael?"). gpt-oss on Groq keeps the behaviour the script was tested on.
    return [(p, f) for f in (primary, other) for p in order if os.environ.get(_PROVIDERS[p]["key_env"])]


def _make_llm():
    """Chained LLM: any 429/5xx/timeout on one entry fails over to the next.

    First live call (2026-09-25): Groq on_demand is 8 000 input tokens/min per
    model -> HTTP 429 after ~3 turns -> dead air. Cerebras is 150 000 (qwen) /
    500 000 (gpt-oss) tokens/min at ~370 ms first token, so it is the default
    primary whenever CEREBRAS_API_KEY is set; Groq stays as the seatbelt."""
    from livekit.agents import llm as _llm

    chain = _llm_chain()
    instances = []
    names = []
    if IS_GEMINI:
        try:
            instances.append(_gemini_llm())
            names.append(f"{LLM_PROVIDER}:{GEMINI_MODEL}" + (f"@{VERTEX_LOCATION}" if LLM_PROVIDER == "vertex" else ""))
        except Exception as e:  # noqa: BLE001 — a missing plugin/key must not take the floor down
            logger.error("Gemini LLM unavailable (%s) — using the %s chain", e, "Cerebras/Groq")
    if IS_BEDROCK:
        try:
            instances.append(_bedrock_llm())
            names.append(f"bedrock:{BEDROCK_MODEL}@{BEDROCK_REGION}")
        except Exception as e:  # noqa: BLE001 — a missing plugin/key must not take the floor down
            logger.error("Bedrock LLM unavailable (%s) — using the %s chain", e, "Cerebras/Groq")
    if not chain and not instances:
        raise RuntimeError("no LLM provider available (CEREBRAS_API_KEY, GROQ_API_KEY, or LLM_PROVIDER=vertex|bedrock)")
    names += [f"{p}:{_PROVIDERS[p]['models'][f]}" for p, f in chain]
    logger.info("LLM chain: %s", " -> ".join(names))
    instances += [_openai_compat_llm(p, f) for p, f in chain]
    if len(instances) == 1:
        return instances[0]
    # attempt_timeout is the attempt's HTTP read timeout in 1.8.5: it bounds
    # the wait for the first token AND every gap between chunks after it, and
    # a reply that already spoke is not retried (retry_on_chunk_sent=False),
    # so a value below the provider's longest mid-reply pause truncates
    # replies. See LLM_FIRST_TOKEN_TIMEOUT_S.
    return _llm.FallbackAdapter(instances, attempt_timeout=LLM_FIRST_TOKEN_TIMEOUT_S, retry_interval=0.2)


def _calls_load(server) -> float:  # noqa: ANN001
    return len(server.active_jobs) / max(WORKER_MAX_CALLS, 1)


def prewarm(proc: agents.JobProcess) -> None:
    """Load the VAD and end-of-turn models once per worker process, not once
    per call: ~1 s of model loading used to sit between "customer answered" and
    the first word on every single dial."""
    # Otherwise each call imports these on its own event loop, up to 5.8 s, all at
    # once when calls go out together.
    from livekit.plugins import cartesia, elevenlabs, google  # noqa: F401

    proc.userdata["vad"] = silero.VAD.load(
        # Phone audio: a slightly higher threshold ignores line hiss without
        # missing a quiet speaker; short min-silence lets endpointing be fast.
        activation_threshold=0.55,
        min_speech_duration=0.05,
        # 250 ms: the VAD's end-of-speech is the zero point every end-of-turn
        # delay is measured from, and it also gates barge-in. Flux/the EOU
        # model decide whether the person is actually done, so this only needs
        # to bridge the gap between two words, not two sentences.
        min_silence_duration=VAD_MIN_SILENCE_S,
    )
    # NOTE: the turn-detector model is NOT built here. In livekit-agents 1.6 its
    # constructor needs the job's inference executor (get_job_context()), so
    # creating it in prewarm fails every process with "no job context found".
    # Its weights are already on disk from `download-files`, so building it in
    # the entrypoint is cheap.


async def entrypoint(ctx: agents.JobContext) -> None:
    job_t0 = time.monotonic()
    await ctx.connect()

    # Real calls carry the CoCally call id in room metadata; demo calls don't.
    call_id = None
    try:
        meta = json.loads(ctx.room.metadata or "{}")
        call_id = meta.get("callId")
    except (ValueError, TypeError):
        pass

    # A `call-<id>` room with no metadata is not a call: the API creates every
    # real call room with `{callId}` before dialling. This shape appears when a
    # browser (a supervisor's Monitor tab) joins a room LiveKit already tore
    # down after the hang-up — LiveKit re-creates it empty, dispatches us, and
    # the AI would sit waiting for a customer who left minutes ago.
    if call_id is None and ctx.room.name.startswith("call-"):
        logger.info("room %s has no callId metadata — stale call room, leaving", ctx.room.name)
        ctx.shutdown(reason="stale call room")
        return

    brief = await _fetch_brief(call_id) if call_id else None
    # A manual (human) dial or a predictive bridge has no AI leg. The worker is
    # dispatched into every room LiveKit creates, so it has to leave on its own
    # — otherwise it speaks its disclosure over the human agent's call.
    if brief and brief.get("manual"):
        logger.info("human-fronted call %s — AI leg not needed, leaving the room", call_id)
        ctx.shutdown(reason="human-fronted call")
        return
    if call_id and brief is None:
        # The engine is the source of the script AND of the opt-out/transfer
        # rails. Without it this would be an unscripted, uncontrolled call.
        logger.error("no brief for call %s (engine unreachable?) — leaving the room rather than ad-libbing", call_id)
        ctx.shutdown(reason="engine brief unavailable")
        return
    instructions = brief["instructions"] if brief else DEFAULT_INSTRUCTIONS
    first_turn = (
        brief["firstTurnHint"]
        if brief
        else "Greet the person, give the AI + recording disclosure in one sentence, and ask if now is a good moment."
    )
    logger.info("starting agent (call=%s, brief=%s, stt=%s/%s, interruption=%s, llm=%s:%s, tts=%s)", call_id, bool(brief), STT_MODEL, STT_TURN, INTERRUPTION["mode"], LLM_PROVIDER, LLM_LABEL, TTS_PROVIDER)
    _ship_call_log(ctx, call_id)

    tts_engine = _with_tts_fallback(_build_tts())
    disclosure = (brief or {}).get("disclosureLine")

    stt_language = _stt_language((brief or {}).get("leadPhone"))
    stt_engine, turn_handling = _build_stt((brief or {}).get("sttKeywords") or [], stt_language)
    logger.info("stt %s language=%s campaign keyterms=%s", STT_MODEL, stt_language if STT_MODEL != "flux" else "en (flux)", (brief or {}).get("sttKeywords"))
    session = AgentSession(
        # Cerebras/Groq (OpenAI-compatible endpoints) for the LLM — see
        # _make_llm. Reasoning is switched off/low explicitly: hidden thinking
        # tokens are dead air on a call. STT + turn-taking come from _build_stt
        # (Deepgram Flux by default); TTS from _build_tts.
        stt=stt_engine,
        llm=_make_llm(),
        tts=tts_engine,
        vad=ctx.proc.userdata["vad"],
        # The framework already implements the full VAD-barge-in /
        # cancellable-generation / adaptive-backchannel pattern internally;
        # these knobs tune it, not reimplement it.
        turn_handling=turn_handling,
    )

    # Per-turn latency budget: log a warning the moment any stage blows past
    # target so a slow call is visible in the worker log immediately, not
    # discovered later by re-reading a transcript's timestamps by hand.
    LATENCY_BUDGET_S = {"eou": 1.0, "llm_ttft": 1.0, "tts_ttfb": 0.5, "interruption_detect": 0.3}
    # One customer turn = EOU → LLM first token → TTS first byte. The three
    # metrics arrive in that order; they are stitched into one voice-to-voice
    # figure and posted to the engine so latency is a number on the dashboard,
    # not something dug out of worker logs after the fact.
    turn: dict[str, float | str] = {}

    def _cached_turn() -> None:
        # A reply that starts from a saved line has no TTS request: its voice time is 0.
        turn["tts"] = 0.0
        turn["tts_served"] = "saved line"
        qualifier.spawn(_flush_turn())


    async def _flush_turn() -> None:
        if not call_id or "eou" not in turn or "tts" not in turn:
            turn.clear()
            return
        payload = {
            "eouDelayMs": round(turn.get("eou", 0) * 1000),
            "transcriptionDelayMs": round(turn.get("transcription", 0) * 1000),
            "llmTtftMs": round(turn.get("llm", 0) * 1000),
            "ttsTtfbMs": round(turn.get("tts", 0) * 1000),
            "totalMs": round((turn.get("eou", 0) + turn.get("llm", 0) + turn.get("tts", 0)) * 1000),
            "llmModel": LLM_LABEL,
            "ttsProvider": TTS_PROVIDER,
            "sttModel": STT_MODEL,
            **({"llmServed": str(turn["llm_served"])[:80]} if turn.get("llm_served") else {}),
            **({"ttsServed": str(turn["tts_served"])[:80]} if turn.get("tts_served") else {}),
            **({"heardMs": round(float(turn["heard"]) * 1000)} if turn.get("heard") else {}),
            **({"promptTokens": int(turn["prompt_tokens"])} if turn.get("prompt_tokens") else {}),
        }
        turn.clear()
        await _post_metrics(call_id, payload)

    # State transitions are the cheapest way to see a false interruption in the
    # log: agent speaking -> listening with no user transcript after it.
    #
    # Turn stall guard. Both Deepgram stacks have been seen holding a final
    # transcript for 10-17 s on a noisy phone line (nova 28 Sep 17:59, Flux
    # 28 Sep 19:08: "Gas, then." never finalised, the customer said "Hello?"
    # after 16 s). The framework waits for the final transcript with no cap.
    # So: when the VAD says the customer stopped and STALL_GUARD_S later the
    # agent still has not started a reply and the customer has not resumed,
    # commit the turn with whatever transcript exists (interim if the final
    # never came). Worst case a stall now costs ~3 s, not a "Hello?".
    stall_task: asyncio.Task | None = None
    greeted = False
    # True from the moment the customer stops speaking until the AI starts
    # speaking again. The guard is keyed on this, not on one state change:
    # 29 Sep 04:48 a short "Both." started a preemptive draft (agent ->
    # thinking, which cancelled the guard), the draft was dropped because Flux
    # never finalised the word, and nothing re-armed the guard: 15 s of silence.
    awaiting_reply = False
    last_interim = ""
    # When the voice detector reported end of speech (monotonic). The detector
    # reports after VAD_MIN_SILENCE_S of silence, so the customer actually
    # stopped that much earlier. Used for the heard gap: customer stops ->
    # AI's first audio, measured directly instead of summing the stages.
    speech_ended_at: float | None = None

    def _cancel_stall() -> None:
        nonlocal stall_task
        if stall_task is not None:
            stall_task.cancel()
            stall_task = None

    def _arm_stall() -> None:
        nonlocal stall_task
        _cancel_stall()
        stall_task = asyncio.create_task(_stall_guard())

    def _quiet() -> bool:
        return session.user_state == "listening" and session.agent_state == "listening"

    async def _stall_guard() -> None:
        await asyncio.sleep(STALL_GUARD_S)
        if qualifier.awaiting_connect:
            return  # after a gate digit, silence is the phone ringing
        if qualifier.quiet_on_purpose:
            return  # 17 Nov: a screener still talking, or a thinking noise being waited out
        if qualifier._transfer_triggered or qualifier._closing or not awaiting_reply or not _quiet():
            return
        logger.warning(
            "turn stall guard: no reply %.1fs after end of speech — committing user turn (call=%s, interim=%r)",
            STALL_GUARD_S, call_id, last_interim[:60],
        )
        qualifier.spawn(_post_event(call_id, "stall_guard", STALL_GUARD_S * 1000, f"turn forced; heard so far: {last_interim[:80] or 'nothing'}"))
        try:
            session.commit_user_turn(transcript_timeout=1.0, stt_flush_duration=1.0)
        except Exception as e:  # noqa: BLE001 — the guard must never take the call down
            logger.warning("stall guard commit failed: %s", e)
        # Speech-to-text may have nothing at all for a one-word answer, and an
        # empty commit produces no reply. Rather than leave the line silent,
        # ask for a repeat with a fixed line (no LLM round trip).
        await asyncio.sleep(2.0)
        if qualifier._transfer_triggered or qualifier._closing or qualifier.quiet_on_purpose or not awaiting_reply or not _quiet():
            return
        logger.warning("turn stall guard: still no reply — asking the customer to repeat (call=%s)", call_id)
        qualifier.spawn(_post_event(call_id, "stall_guard", (STALL_GUARD_S + 2.0) * 1000, "nothing transcribed; asked to repeat"))
        try:
            session.say(STALL_LINE)
        except Exception as e:  # noqa: BLE001
            logger.warning("stall guard repeat line failed: %s", e)

    @session.on("user_input_transcribed")
    def _on_interim(event) -> None:  # noqa: ANN001 — livekit-agents event type
        nonlocal last_interim
        text = (getattr(event, "transcript", "") or "").strip()
        if text:
            last_interim = text
        if text and getattr(event, "is_final", False):
            logger.info("final transcript %r (call=%s)", text[:120], call_id)

    dead_air = _DeadAirWatch(
        reprompt=lambda: session.say(DEAD_AIR_REPROMPT_LINE),
        hang_up=lambda: qualifier.hang_up_on_silence(),  # qualifier is created further down
        stopped=lambda: qualifier.closing or qualifier._transfer_triggered or qualifier.awaiting_connect,
        reprompt_s=DEAD_AIR_REPROMPT_S,
        hang_up_s=DEAD_AIR_HANG_UP_S,
    )

    @session.on("agent_state_changed")
    def _on_agent_state(event) -> None:  # noqa: ANN001 — livekit-agents event type
        nonlocal greeted, awaiting_reply
        old, new = getattr(event, "old_state", ""), getattr(event, "new_state", "")
        logger.info("agent %s -> %s (call=%s)", old, new, call_id)
        if new == "speaking":
            dead_air.cancel()
        elif new == "listening" and old == "speaking":
            dead_air.arm()
        if not greeted and new == "speaking" and qualifier.audio_live_at is not None:
            greeted = True
            qualifier.spawn(_post_event(call_id, "greeting", (time.monotonic() - qualifier.audio_live_at) * 1000, "answer to first AI audio"))
        if new == "speaking":
            if awaiting_reply and speech_ended_at is not None:
                turn["heard"] = time.monotonic() - speech_ended_at + VAD_MIN_SILENCE_S
            awaiting_reply = False
            _cancel_stall()
        elif new == "thinking":
            _cancel_stall()
        elif new == "listening" and old == "thinking" and awaiting_reply and session.user_state == "listening":
            # A draft was abandoned without speaking: the customer is still owed a reply.
            _arm_stall()

    @session.on("user_state_changed")
    def _on_user_state(event) -> None:  # noqa: ANN001 — livekit-agents event type
        nonlocal awaiting_reply, last_interim, speech_ended_at
        old, new = getattr(event, "old_state", ""), getattr(event, "new_state", "")
        logger.info("user %s -> %s (call=%s)", old, new, call_id)
        if new == "listening":
            # Why the STT might be getting silence instead of the caller: the
            # framework substitutes it while an uninterruptible speech is
            # current, or during AEC warm-up. Private fields, diagnostics only.
            try:
                act = getattr(session, "_activity", None)
                sp = getattr(act, "_current_speech", None) if act else None
                logger.info(
                    "stt gate: speech=%s done=%s interruptible=%s aec_remaining=%.1f aec_timer=%s (call=%s)",
                    sp.id[:8] if sp else None, sp.done() if sp else None, sp.allow_interruptions if sp else None,
                    getattr(session, "_aec_warmup_remaining", 0.0) or 0.0, getattr(session, "_aec_warmup_timer", None) is not None, call_id,
                )
            except Exception as e:  # noqa: BLE001 — never let diagnostics break a call
                logger.debug("stt gate probe failed: %s", e)
        if new == "speaking":
            dead_air.customer_spoke()
            qualifier.heard_speech = True
            _cancel_stall()
            if not awaiting_reply:
                last_interim = ""
        elif old == "speaking" and new == "listening":
            speech_ended_at = time.monotonic()
            qualifier.last_speech_end = speech_ended_at
            awaiting_reply = True
            _arm_stall()
            dead_air.arm()

    @session.on("metrics_collected")
    def _on_metrics(event) -> None:  # noqa: ANN001 — livekit-agents event type
        m = event.metrics
        kind = getattr(m, "type", "")
        if kind == "eou_metrics":
            over = m.end_of_utterance_delay > LATENCY_BUDGET_S["eou"]
            (logger.warning if over else logger.info)(
                "eou_delay=%.2fs transcription_delay=%.2fs (call=%s)",
                m.end_of_utterance_delay, m.transcription_delay, call_id,
            )
            heard = turn.get("heard")
            turn.clear()
            if heard is not None:
                turn["heard"] = heard
            turn["eou"] = m.end_of_utterance_delay
            turn["transcription"] = m.transcription_delay
        elif kind == "llm_metrics":
            over = m.ttft > LATENCY_BUDGET_S["llm_ttft"]
            (logger.warning if over else logger.info)("llm_ttft=%.2fs cancelled=%s (call=%s)", m.ttft, m.cancelled, call_id)
            if not m.cancelled:
                turn["llm"] = m.ttft
                md = getattr(m, "metadata", None)
                served = "/".join(x for x in (getattr(md, "model_provider", None), getattr(md, "model_name", None)) if x)
                if served:
                    turn["llm_served"] = served
                turn["prompt_tokens"] = m.prompt_tokens
        elif kind == "tts_metrics":
            over = m.ttfb > LATENCY_BUDGET_S["tts_ttfb"]
            # Always at INFO: the 30 Sep 05:26 call showed tts_ttfb 314-359 ms
            # while Cartesia answers a sentence over a warm websocket in ~87 ms,
            # so whether the plugin's pooled connection is reused matters.
            (logger.warning if over else logger.info)(
                "tts_ttfb=%.2fs acquire=%.3fs reused=%s cancelled=%s (call=%s)",
                m.ttfb, getattr(m, "acquire_time", 0.0) or 0.0, getattr(m, "connection_reused", None), m.cancelled, call_id,
            )
            if not m.cancelled:
                turn["tts"] = m.ttfb
                md = getattr(m, "metadata", None)
                served = "/".join(x for x in (getattr(md, "model_provider", None), getattr(md, "model_name", None)) if x)
                if served:
                    turn["tts_served"] = served
                qualifier.spawn(_flush_turn())
        elif kind == "interruption_metrics":
            over = m.detection_delay > LATENCY_BUDGET_S["interruption_detect"]
            (logger.warning if over else logger.info)(
                "interruption_detect=%.2fs backchannels=%d interruptions=%d (call=%s)",
                m.detection_delay, m.num_backchannels, m.num_interruptions, call_id,
            )

    qualifier = Qualifier(instructions=instructions, call_id=call_id, job_ctx=ctx)
    qualifier.on_cached_audio = _cached_turn
    qualifier.transfer_line = ((brief or {}).get("transferLine") or "").strip() or None
    qualifier.script_lines = {str(k): str(v) for k, v in ((brief or {}).get("scriptLines") or {}).items() if v}
    out_of_area = (brief or {}).get("outOfArea") or {}
    qualifier.out_of_area_re = out_of_area_pattern(list(out_of_area.get("retailers") or []))
    qualifier.out_of_area_line = str(out_of_area.get("line") or "Thank you, we cannot cater to your area. Bye, take care.")
    if qualifier.out_of_area_re is not None:
        logger.info("out-of-area retailers: %s", qualifier.out_of_area_re.pattern)
    qualifier.screening_line = str((brief or {}).get("screeningLine") or "")
    qualifier.client_name = str((brief or {}).get("clientName") or "")
    logger.info("script lines: %s", ", ".join(sorted(qualifier.script_lines)) or "none (model speaks freely)")
    qualifier.session_ref = session
    qualifier.dead_air = dead_air

    # Prefetch hold music now, in the background, so the transfer hand-off never
    # waits on a download at the one moment latency is most audible. The room
    # output isn't attached until session.start(), so this uses the framework's
    # documented RoomOutputOptions default (24 kHz mono) — we never override it,
    # and `_handoff` reuses this same number so the music can't drift in pitch.
    qualifier.output_sample_rate = DEFAULT_OUTPUT_SAMPLE_RATE

    async def _prefetch_hold_music() -> None:
        qualifier.hold_music_pcm = await _fetch_hold_music_pcm(qualifier.output_sample_rate)

    qualifier.spawn(_prefetch_hold_music())

    async def _post_and_react(speaker: str, text: str) -> None:
        # While closing, our own last line still belongs on the transcript (it
        # was dropped until 3 Dec). The customer's words are posted by the rail
        # that is closing the call, and nothing more is acted on.
        if qualifier.closing:
            if speaker == "ai":
                await _post_transcript(call_id, speaker, text)
            return
        body = await _post_transcript(call_id, speaker, text)
        await qualifier.handle_engine_response(body)

    if call_id:

        @session.on("conversation_item_added")
        def _on_item(event) -> None:  # noqa: ANN001 — livekit-agents event type
            item = event.item
            role = getattr(item, "role", None)
            if role not in ("user", "assistant"):
                return
            text = item.text_content if hasattr(item, "text_content") else None
            if not text or text == CALL_CONNECTED_MARKER:
                return
            speaker = "ai" if role == "assistant" else "customer"
            qualifier.spawn(_post_and_react(speaker, text))

        # AMD from the FIRST transcript we see — interim partials included,
        # which is the whole point (waiting for `conversation_item_added`, i.e.
        # a *finalised* turn, would give up most of the latency advantage over a
        # carrier classifier). `report_amd` latches, so later partials and the
        # final turn are no-ops unless they prove the first guess wrong.
        @session.on("user_input_transcribed")
        def _on_transcript(event) -> None:  # noqa: ANN001 — livekit-agents event type
            text = (getattr(event, "transcript", "") or "").strip()
            if not text:
                return
            # Gate prompts and mailbox greetings never become turns, so they miss
            # the transcript. The end-of-call classification needs them.
            if getattr(event, "is_final", False) and not qualifier.closing:
                qualifier.spawn(_post_event(call_id, "heard", None, text))
            digit = None if qualifier.customer_spoke else _gate_digit(text)
            if digit is not None:
                # Not a person and not a mailbox: says nothing about who answers next.
                _cancel_stall()
                dead_air.cancel()
                qualifier.spawn(qualifier.press_gate(digit))
                return
            if _GATE_PROMPT.search(text):
                qualifier.gate_heard = True
                return
            if qualifier.awaiting_connect and _GATE_CONNECTING.search(text):
                return  # the carrier connecting: says nothing about who answers next
            qualifier.report_amd(text)

        # ── DTMF ───────────────────────────────────────────────────────────
        # `sip_dtmf_received` is the rtc SDK's SIP keypad event (livekit 1.0.23,
        # `livekit/rtc/room.py`: emitted with a single `SipDTMF(code, digit,
        # participant)`). Every digit is forwarded: the API decides what a digit
        # means (opt-out vs IVR navigation), the worker only reports.
        _DTMF_CODE_TO_DIGIT = {**{i: str(i) for i in range(10)}, 10: "*", 11: "#"}

        async def _forward_dtmf(digit: str) -> None:
            body = await _post_dtmf(call_id, digit)
            # `{ok, optOut, closingLine}` — the same envelope the spoken rail
            # returns, handled by exactly the same code path.
            await qualifier.handle_engine_response(body)

        @ctx.room.on("sip_dtmf_received")
        def _on_dtmf(sip_dtmf) -> None:  # noqa: ANN001 — rtc.SipDTMF
            if qualifier.closing:
                return
            digit = (getattr(sip_dtmf, "digit", "") or "").strip()
            if not digit:
                # Some carriers report only the numeric event code.
                digit = _DTMF_CODE_TO_DIGIT.get(getattr(sip_dtmf, "code", -1), "")
            # The API validates `^[0-9*#]$`; sending anything else is a 400 we
            # can cheaply avoid.
            if len(digit) != 1 or digit not in "0123456789*#":
                logger.warning("ignoring unrecognised DTMF event: %r", sip_dtmf)
                return
            logger.info("DTMF %r (call=%s)", digit, call_id)
            qualifier.spawn(_forward_dtmf(digit))

    audio_input = AudioInputOptions(auto_gain_control=AUTO_GAIN_CONTROL)
    # 18 Nov A/B: Geoffrey's "I am" and "AGL" were misheard live, and heard
    # right by the same STT on the unfiltered recording. With NOISE_CANCELLATION_AB
    # every other call (by call id) runs without the filter, to measure it.
    noise_filter = NOISE_CANCELLATION
    if NOISE_CANCELLATION and NOISE_CANCELLATION_AB and call_id:
        noise_filter = sum(map(ord, call_id)) % 2 == 0
    logger.info("noise filter %s (call=%s%s)", "on" if noise_filter else "off", call_id, ", A/B" if NOISE_CANCELLATION_AB else "")
    if noise_filter and _nc is not None:
        try:
            # BVCTelephony is tuned for narrowband PSTN audio: cleaner STT input
            # means fewer mis-hears and fewer "sorry, could you repeat that" turns.
            audio_input = AudioInputOptions(noise_cancellation=_nc.BVCTelephony(), auto_gain_control=AUTO_GAIN_CONTROL)
        except Exception as e:  # noqa: BLE001
            logger.warning("noise cancellation unavailable (%s)", e)
    # DTX off on the agent's track: with DTX the receiver's jitter buffer never
    # converges across the AI's silences (a LiveKit community measurement in
    # Feb 2026 saw 435 -> 245 ms cross-region once it was disabled). The cost
    # is a trickle of comfort-noise packets while the AI listens.
    audio_output = AudioOutputOptions(
        track_publish_options=rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE, dtx=False),
    )

    await session.start(
        agent=qualifier,
        room=ctx.room,
        room_options=RoomOptions(audio_input=audio_input, audio_output=audio_output),
    )
    _log_pipeline_setup(session, audio_input, call_id)

    if BACKGROUND_AUDIO == "office":
        try:
            from livekit.agents import AudioConfig, BackgroundAudioPlayer, BuiltinAudioClip

            office, typing = BuiltinAudioClip.OFFICE_AMBIENCE, BuiltinAudioClip.KEYBOARD_TYPING
            phone_office, phone_typing = os.path.join(_ASSETS, "office-phone.wav"), os.path.join(_ASSETS, "typing-phone.wav")
            if BG_CLIPS == "phone" and os.path.exists(phone_office) and os.path.exists(phone_typing):
                office, typing = phone_office, phone_typing
            background = BackgroundAudioPlayer(
                ambient_sound=AudioConfig(office, volume=BG_AMBIENT_VOLUME),
                thinking_sound=AudioConfig(typing, volume=BG_THINKING_VOLUME),
            )
            await background.start(room=ctx.room, agent_session=session)
            ctx.add_shutdown_callback(background.aclose)
            logger.info("background audio (%s clips): office %.2f, typing %.2f while thinking", "phone" if isinstance(office, str) else "builtin", BG_AMBIENT_VOLUME, BG_THINKING_VOLUME)
        except Exception as e:  # noqa: BLE001 — ambience is decoration; the call goes on without it
            logger.warning("background audio unavailable: %s", e)

    normal_max_delay = float(turn_handling.get("endpointing", {}).get("max_delay", 1.5))
    if 0 < FIRST_TURN_MAX_DELAY < normal_max_delay:
        try:
            session.update_options(endpointing_opts={"max_delay": FIRST_TURN_MAX_DELAY})
            logger.info("first answer: end-of-turn cap %.2fs (then %.2fs)", FIRST_TURN_MAX_DELAY, normal_max_delay)

            def _restore() -> None:
                try:
                    session.update_options(endpointing_opts={"max_delay": normal_max_delay})
                    logger.info("end-of-turn cap back to %.2fs", normal_max_delay)
                except Exception as e:  # noqa: BLE001 — a wrong cap must never end the call
                    logger.warning("could not restore the end-of-turn cap: %s", e)

            qualifier.restore_endpointing = _restore
        except Exception as e:  # noqa: BLE001
            logger.warning("could not set the first-answer end-of-turn cap: %s", e)
    _tap_room_audio(session, call_id)

    # Don't speak until someone can actually hear it — see
    # _wait_for_live_audio's docstring for why this matters most for a real
    # phone dial-out, where the SIP participant can appear before pickup.
    try:
        await _wait_for_live_audio(ctx)
    except RuntimeError as e:
        # "room disconnected while waiting for participant": the only party
        # left before anyone could hear us. Nothing to say to an empty room.
        logger.info("room %s closed before the call connected (%s) — leaving", ctx.room.name, e)
        ctx.shutdown(reason="room closed before connect")
        return
    # AMD's zero point: the instant the customer's audio is actually flowing.
    qualifier.audio_live_at = time.monotonic()
    qualifier.opening_line = disclosure
    qualifier.spawn(_post_event(call_id, "answered", (qualifier.audio_live_at - job_t0) * 1000, "worker joined to SIP answer"))
    if call_id:
        qualifier.spawn(_probe_providers(call_id))
        qualifier.spawn(_media_monitor(ctx, call_id))

    # The disclosure is law, not style: speak it verbatim, uninterruptible,
    # and record a compliance event — instead of trusting the LLM's first turn.
    spoken = False
    # Render the opening while we wait for their hello: it is the same line on
    # every call, and live synthesis put about 0.25 s more silence after their
    # "Hello?" (6 Nov: Jennifer, Philip and Sarah all said it twice).
    prerender = qualifier.spawn(_prerender(session.tts, disclosure)) if disclosure and session.tts is not None else None
    waited = await _wait_for_their_hello(session, qualifier) if disclosure else "silent"
    logger.info("greeting after their hello: %s in %.2fs (call=%s)", waited, time.monotonic() - qualifier.audio_live_at, call_id)
    if waited == "skip":
        disclosure = None  # a gate: the greeting goes out when the handset speaks
    qualifier.greeting_started = True
    qualifier.greeting_started_at = time.monotonic()
    if disclosure:
        handle = None
        try:
            t0 = time.monotonic()
            frames = prerender.result() if prerender is not None and prerender.done() and not prerender.exception() else None
            if frames:
                # Pre-rendered. Before 6 Nov this hung: the handle never resolved
                # and the 20 s wait pushed the silence watchdog out. So the wait
                # is the line's own length plus a little, never 20 s.
                seconds = sum(f.duration for f in frames)

                async def _frames():  # noqa: ANN202
                    for f in frames:
                        yield f

                handle = session.say(disclosure, audio=_frames(), allow_interruptions=False)
                logger.info("opening from the pre-render (%.1fs of audio)", seconds)
                await asyncio.wait_for(handle, timeout=seconds + 1.5)
            else:
                handle = session.say(disclosure, allow_interruptions=False)
                await asyncio.wait_for(handle, timeout=20.0)
            spoken = True
            logger.info("disclosure spoken (live, %.2fs)", time.monotonic() - t0)
        except asyncio.TimeoutError:
            # The audio was queued and has been playing for 20s; only the
            # bookkeeping await hung. Re-greeting here is what produced two
            # different hellos in a row on a real call — treat it as spoken.
            spoken = True
            logger.warning("disclosure playout wait timed out; assuming it played, not re-greeting")
        except Exception as e:  # noqa: BLE001 — fall back to the prompted disclosure
            spoken = handle is not None and handle.done() and not handle.interrupted
            logger.warning("scripted disclosure failed (%s); %s", e, "already played" if spoken else "relying on the prompt")
        qualifier.greeting_done = True
        if spoken and call_id:
            qualifier.spawn(_post_compliance(call_id, "RECORDING_DISCLOSURE", disclosure))

    if call_id:
        # Fires only if no transcript at all arrives — `report_amd` latches, so
        # a customer who speaks first turns this into a no-op. Started only now,
        # after our own opening line: a person who politely waits for the
        # ~8s disclosure to finish is not "silence".
        qualifier.spawn(qualifier.amd_silence_watchdog())

    if spoken:
        # The scripted line already ends with "is now a good moment?" — so
        # the next thing that happens is the customer answering. No LLM
        # round trip at the most latency-sensitive moment of the call.
        return

    # No scripted disclosure (inbound / demo rooms) or it could not be played:
    # let the LLM open. `instructions=` alone goes into the context as a system
    # message, and Cerebras rejects a request with no user message at all
    # ("No user query found in messages") — every such opening was failing over
    # to Groq after a ~17s retry storm. A one-line user turn keeps it valid.
    await session.generate_reply(user_input=CALL_CONNECTED_MARKER, instructions=first_turn)


if __name__ == "__main__":
    # Fail fast at boot: a worker with no LLM/STT key joins the room and then
    # crashes on the first turn, which the customer experiences as silence.
    # Only for the serving commands: `download-files` (run at image build) and
    # the other maintenance subcommands need no credentials.
    import sys as _sys
    _serving = len(_sys.argv) > 1 and _sys.argv[1] in ("start", "dev")
    _missing = [k for k in ("DEEPGRAM_API_KEY", "LIVEKIT_URL", "LIVEKIT_API_KEY", "LIVEKIT_API_SECRET") if not os.environ.get(k)]
    if not (os.environ.get("CEREBRAS_API_KEY") or os.environ.get("GROQ_API_KEY")):
        _missing.append("CEREBRAS_API_KEY|GROQ_API_KEY")
    if _missing and _serving:
        if (os.getenv("TELEPHONY_DRIVER") or "SIMULATION").upper() != "SIP":
            # The stack is still in simulation: nothing will ever dispatch a room to
            # this worker, so idle quietly instead of crash-looping under Compose.
            logger.warning("telephony is simulated and %s unset; worker idle until configured", ", ".join(_missing))
            while True:
                time.sleep(3600)
        logger.error("refusing to start: missing environment %s", ", ".join(_missing))
        raise SystemExit(2)
    # Health/HTTP port. Cloud Run injects PORT and requires the container to
    # listen on it; locally the library default (8081 in `start`, random in `dev`) applies.
    _port = int(os.environ["PORT"]) if os.environ.get("PORT") else None
    agents.cli.run_app(
        agents.WorkerOptions(
            entrypoint_fnc=entrypoint,
            prewarm_fnc=prewarm,
            # Warm processes with models already loaded, so a burst of answered
            # calls does not queue behind model loading.
            num_idle_processes=WORKER_IDLE_PROCESSES,
            load_fnc=_calls_load,
            load_threshold=1.0,
            # Warm-up imports the provider plugins; on 2 vCPUs a burst of them is slow.
            initialize_process_timeout=45.0,
            **({"port": _port} if _port else {}),
        )
    )
