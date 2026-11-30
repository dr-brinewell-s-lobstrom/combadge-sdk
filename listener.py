#!/usr/bin/env python3

"""
Minimal Combadge Listener / Tap and Audio Handler (TOS SDK).

Launched by transceiver.py as the logged-in user (in the `input` group) with
a populated session environment.  This script owns the full tap-to-response
cycle:

  1. Play startup sounds through the badge (confirms audio routing works).
  2. Open a persistent "downlink" connection to computer.py (b'h' + MAC) and
     hold it open for the life of the session.  The server keepalives it
     (b'k' every ~5 s) and can push unsolicited voice audio (b'v' frames —
     hail delivery) down it at any time.  If it drops (server restart), the
     relay reconnects every 5 s and replays maincomputeronline.wav on
     success, so a server restart is audible on the badge.
  3. Watch the badge's HID input device (/dev/input/eventX) for a single tap.
  4. On tap: establish the SCO audio link, play a listening chirp, stream mic
     audio over TCP to computer.py, and play back the response through the badge.
  5. Tear down the SCO link cleanly, then go back to waiting for the next tap.

Background — the HFP/SCO audio link:
  The badge sends and receives voice audio over Bluetooth HFP (Hands-Free
  Profile) using a synchronous SCO (Synchronous Connection Oriented) channel.
  This is a separate, dedicated audio path at 16 kHz mono — distinct from the
  HID tap channel and from A2DP stereo streaming.

  The SCO link must be explicitly opened (by starting capture from the badge
  microphone) and torn down (by setting the card profile to "off").

One listener per badge (PI.md phase 1).  Several of these run side by side on
a multi-adapter host, one per badge, each badge on its own Bluetooth adapter.
Nothing here may reach a device that is not this badge's, so every detector
and every audio path is pinned to it -- see "Staying on this badge" below.

Required environment (set by transceiver.py — do not run this script directly):
    BADGE_MAC                — e.g. 2C:F2:DF:45:EC:28
    BADGE_ADAPTER            — address of the adapter holding this badge's link,
                               e.g. CC:BA:BD:CA:FD:2B (scopes the tap node)
    BADGE_HCI                — that adapter's index name, e.g. hci0 (scopes btmon)
    SDK_SERVER_HOST          — hostname/IP of the machine running computer.py
    SDK_SERVER_PORT          — TCP port for computer.py (default 1701)
    XDG_RUNTIME_DIR, DBUS_SESSION_BUS_ADDRESS, HOME, USER  — for pw-play/pactl

Stripped down from relay-linux/relay.py: no per-scenario priming.  Single-tap
loop plus the persistent downlink (sdk/INTERCOM.md Phase 2); while SCO is up,
btmon watches for the tap that ends a recording or closes a channel (Phase 10).
"""
import atexit
import fcntl
import os
import pty
import re
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
import wave

import evdev   # pip install evdev  (Linux only — reads badge HID key events)


# ---------------------------------------------------------------------------
# Configuration — read from environment set by transceiver.py
# ---------------------------------------------------------------------------

BADGE_MAC = os.environ.get("BADGE_MAC")
if not BADGE_MAC:
    sys.exit("BADGE_MAC env var not set.  Launch via transceiver.py.")
if len(BADGE_MAC) != 17:
    # The protocol handshake sends the MAC as exactly 17 ASCII bytes
    # (AA:BB:CC:DD:EE:FF).  A malformed MAC would corrupt the audio stream
    # framing on the server side, so refuse to start.
    sys.exit(f"BADGE_MAC {BADGE_MAC!r} is not a 17-char colon-separated MAC.")

SERVER_HOST = os.environ.get("SDK_SERVER_HOST", "127.0.0.1")
SERVER_PORT = int(os.environ.get("SDK_SERVER_PORT", "1701"))

# The adapter this badge's link is on.  Empty only if the listener is started
# by hand without them, in which case it behaves as it did single-badge: first
# combadge input node, unfiltered btmon.  Safe with one badge, wrong with two.
BADGE_ADAPTER = os.environ.get("BADGE_ADAPTER", "").strip().lower()
BADGE_HCI     = os.environ.get("BADGE_HCI", "").strip()


# ---------------------------------------------------------------------------
# Staying on this badge
#
# With one badge per host, "the combadge" and "the default audio device" were
# never wrong.  With several, each of these would quietly reach the OTHER one:
#
#   tap node   every badge's input node has the same name, and `uniq` (where
#              the badge MAC would go) is empty.  `phys` is the ADAPTER
#              address, which is the one thing that differs.  find_badge_input()
#   btmon      bare btmon sees every adapter; one badge's hang-up tap would end
#              the other's recording.  `btmon -i <hci>`.  _start_btmon()
#   playback   a stream whose sink goes away is re-linked by PipeWire to the
#   capture    DEFAULT sink (or source).  On a host with no sound device of its
#              own -- PAN, a Pi -- PipeWire makes the BADGES the defaults, so
#              one badge's answer plays out of the other, and one badge's
#              recording hears the other's mic.  transceiver.py therefore points
#              the defaults at a null sink whenever a badge holds them
#              (ensure_no_badge_default()), so a fallback lands nowhere.
#
# ~~node.dont-fallback~~ REMOVED 2026-09-26, the same day it went in -- do not
# re-add.  It forbade the fallback outright, which looked like the direct fix,
# and it truncated the startup greeting of whichever badge started first, both
# times, on the first two-badge runs.  The HFP sink node is briefly re-created
# as SCO comes up; without the flag PipeWire re-links the stream to the new
# node and nobody notices, with it the stream dies ("stream node unconnected").
# Measured on PAN (multiuser/xtalk_probe.py): a 4 s tone played in full 1 time
# in 6 with the flag, 6 in 6 without, and 24 in 24 without it across every
# cross-badge disturbance once the defaults were a null sink.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# PipeWire/BlueZ audio device names — derived from the badge MAC address.
#
# IMPORTANT ASYMMETRY: PipeWire (inheriting BlueZ naming) uses colons in the
# MAC for audio sources (microphone) but underscores for sinks (speaker) and
# cards.  This is not a typo and trips up almost everyone the first time.
#
#   SOURCE  bluez_input.AA:BB:CC:DD:EE:FF      ← colons, no suffix
#   SINK    bluez_output.AA_BB_CC_DD_EE_FF.1   ← underscores, ".1" suffix
#   CARD    bluez_card.AA_BB_CC_DD_EE_FF        ← underscores, no suffix
#
# The CARD name is used with `pactl set-card-profile` to switch the HFP link
# on (headset-head-unit) and off.
# The SOURCE is passed to ffmpeg to capture microphone audio.
# The SINK is passed to pw-play to route audio to the badge speaker.
# ---------------------------------------------------------------------------

SOURCE = f"bluez_input.{BADGE_MAC}"
SINK   = f"bluez_output.{BADGE_MAC.replace(':', '_')}.1"
CARD   = f"bluez_card.{BADGE_MAC.replace(':', '_')}"


# ---------------------------------------------------------------------------
# Asset file paths — WAV/MP3 files played through the badge speaker.
# Copy these from the TOS audio/ directory or substitute your own files.
# ---------------------------------------------------------------------------

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ASSET_DIR  = os.path.join(SCRIPT_DIR, "assets")

LISTENING_WAV           = os.path.join(ASSET_DIR, "listening.wav")
# ~~READY_WAV~~ REMOVED 2026-09-13 -- there is NO end-of-cycle cue on a held
# link, by the Captain's ruling, and two attempts at one are why:
#   listening.wav  said "Listening." when nothing was listening (this asset is
#                  SPEECH; TOS's file of the same name is a 309 ms tone --
#                  1050 vs 10275 zero crossings/s, 150 Hz vs 4 kHz). He spoke
#                  to a badge that was merely reusable.
#   ready.wav      accurate, and still unwanted: "I think the answer is, we
#                  don't need to play ready.wav at all -- if I tap within 5s
#                  and it reuses the link, great."
# The answer the cycle just played IS the signal that the cycle is over. What
# the NEXT tap needs to hear is "Listening.", which that cycle plays for
# itself; and if the linger expires instead, the badge's own teardown chirp
# closes the sequence, which he confirms reads correctly.
ACK_WAV                 = os.path.join(ASSET_DIR, "commandexecuted.wav")
# Spoken channel cues (INTERCOM.md Phase 9), generated with tts.sh like the
# rest.  "Listening" and "Command executed" are wrong at those two moments:
# an answering tap takes no command, and a closing channel executed none.
CHANNEL_OPEN_WAV        = os.path.join(ASSET_DIR, "channelopen.wav")
CHANNEL_CLOSED_WAV      = os.path.join(ASSET_DIR, "channelclosed.wav")
# Uplink sent as SILENCE for this long after "Channel open." finishes.  The
# badge unmutes its own mic 10-25 ms after its speaker stops, into a room
# still ringing with the clip for up to ~250 ms (measured in TOS, 2026-09-10),
# and that ring is exactly what used to open gates and start bounce loops.
ANNOUNCE_TAIL_S         = 0.35
# Hail pending (Phase 9): the downlink sets `until` on b'H' -- the server has
# delivered a hail to this badge and is holding its answer window -- and b'E',
# any tap, or a downlink reconnect clears it.  The cap is a backstop only, in
# case b'E' never arrives; the server's own window is SDK_HAIL_ANSWER_S (30).
HAIL_PENDING_MAX_S      = 60   # > 20 s hail + 30 s window (Phase 13)
hail_pending            = {"until": 0.0}
NACK_WAV                = os.path.join(ASSET_DIR, "commandfailure.wav")
# Spoken "Cancelled." -- a tap ended the recording and nothing came of it.
CANCELLED_WAV           = os.path.join(ASSET_DIR, "cancelled.wav")
BADGE_ONLINE_WAV        = os.path.join(ASSET_DIR, "badge-to-transceiver-online.wav")
MAINCOMPUTER_ONLINE_WAV = os.path.join(ASSET_DIR, "maincomputeronline.wav")
# The other edge.  Added 2026-09-06: the server going away was logged and
# otherwise silent, so a badge that had stopped working sounded exactly like a
# badge nobody had tapped.  A bundled asset rather than TTS for a structural
# reason — synthesis needs the server, which is by definition what just went.
MAINCOMPUTER_OFFLINE_WAV = os.path.join(ASSET_DIR, "maincomputeroffline.wav")


# ---------------------------------------------------------------------------
# Logging — every line timestamped, MAC-tagged, and teed to a file
# ---------------------------------------------------------------------------
# The module-level `print` is deliberately shadowed: every existing log call
# gains a timestamp + badge MAC and is appended (line-flushed) to
# sdk/log/listener_<MAC>.log alongside the console.  On PAN the sdk/ tree is
# the shared sshfs mount, so the file is live-readable from CUBE for remote
# diagnosis; on BOX (severed) it stays local.

LOG_DIR  = os.path.join(SCRIPT_DIR, "log")
# Onboarding setting, shared with transceiver.py (which checks it
# before claiming a new badge). Present = onboarding disabled. See the
# b'D'/b'Y' downlink handler.
ONBOARDING_OFF_FILE = os.path.join(SCRIPT_DIR, "onboarding_disabled.flag")
# Health sentence written by transceiver.py (PI.md Ruling 6); see health_watch().
HEALTH_FILE   = os.path.join(SCRIPT_DIR, "health.txt")
HEALTH_POLL_S = 3
LOG_FILE = os.path.join(LOG_DIR, f"listener_{BADGE_MAC.replace(':', '_')}.log")
try:
    os.makedirs(LOG_DIR, exist_ok=True)
except OSError:
    pass

_print    = print
_log_lock = threading.Lock()


def print(*args, **kwargs):   # noqa: A001 — deliberate shadow, see above
    line    = " ".join(str(a) for a in args)
    stamped = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] [{BADGE_MAC}] {line}"
    _print(stamped, **kwargs)
    with _log_lock:
        try:
            with open(LOG_FILE, "a") as f:
                f.write(stamped + "\n")
        except OSError:
            pass


# ---------------------------------------------------------------------------
# Timing constants
# ---------------------------------------------------------------------------

# Ignore taps that arrive within this many seconds of the previous tap.
# The badge can emit spurious key events when the SCO link tears down; 2 s
# covers that window without imposing a noticeable delay between real taps.
TAP_DEBOUNCE = 2.0  # seconds

# Milliseconds of silence played before ack/nack chirps (SCO link already warm).
# 200 ms prevents PipeWire from briefly releasing the audio path between two
# successive sounds, which would cause the next sound's first ~200 ms to be cut.
PRIME_MS = 200

# Milliseconds of silence played before the listening chirp.
#
# 160 since 2026-09-05, MEASURED AND THEN CONFIRMED BY EAR.  It was 0, on the
# reasoning that ensure_hfp_profile() has already confirmed the HFP sink is live
# before the chirp plays — so the prime was redundant.  Hardware disagreed.
#
# WHY 160 AND NOT 250, which is what the sibling project uses.  What protects the
# chirp is the total SILENCE AT THE HEAD OF THE STREAM, and that is the prime
# PLUS whatever silence the chirp file itself begins with.  The two projects play
# DIFFERENT chirps, and this is the whole of the difference:
#
#     TOS  audio/listening.wav          309 ms,  4 ms of built-in lead-in
#     SDK  sdk/assets/listening.wav     671 ms, 77 ms of built-in lead-in
#
# (Both files were tail-trimmed 2026-09-06 -- 324->309, 1189->671 -- which
# removed dead air AFTER the sound and so cost nothing. Heads untouched, so
# this constant is still correct at 160.  The lead-ins above are measured at
# 0.5% of peak; the "90 ms" mentioned below is the same ramp at 10%, since
# this chirp fades in rather than starting flat.)
#
# TOS reaches full level inside its first 10 ms frame and needs the entire 250 ms
# from the prime.  This chirp opens with 90 ms of silence and then ramps, so
# 160 + 90 gives the same 250 ms of protection.  Copying TOS's 250 would have
# added 90 ms of dead air to every tap for nothing.
#
# CONFIRMED, not merely reasoned: a blind A/B on PAN, badge 1B:B8:82:88:2F:60,
# reproducing this exact call sequence on a cold link (controlpanel/sdk_prime_probe.py
# in the TOS tree).  Twelve trials over two runs, order hidden from the listener:
#
#     0 ms    4/4 heard as CLIPPED
#     160 ms  4/4 heard as CLEAN
#     250 ms  4/4 heard as CLEAN
#
# The first run happened to place both 0 ms trials last, so "the last two were
# clipped" fit the report equally well; the second run put them first and fourth
# and the clipping followed them.  Position was ruled out, not assumed away.
#
# If you hear the chirp routing to laptop speakers, raise it.  If your chirp asset
# is not this one, RE-DERIVE THE NUMBER — measure your file's own lead-in first.
PRIME_MS_LISTENING = 160

# Milliseconds of silence played after SCO is confirmed live on a cold link
# (startup sounds only).  Cold links need more priming (~1000 ms) because the
# output-side SCO negotiation lags behind the input-side confirmation.
PRIME_MS_COLD = 1000

# Maximum seconds to stream microphone audio per tap before giving up.
# computer.py enforces its own timeout too; this is the relay-side backstop.
# Kept ABOVE the server's 10 s so the server's verdict always lands: its
# clock starts after tap->chirp->connect (~1-2 s later than ours), so an
# equal value made the relay give up just before b'f' arrived — logged as
# the confusing "no/unknown signal byte: None" with no failure chirp.
RECORD_MAX_S = 13

# A second tap ends a recording (sdk/INTERCOM.md Phase 10).  Seconds to wait
# for the server's verdict after that tap: a verdict plays as usual (a
# tapped-off dictation is still kept and confirmed), while b'f' or nothing
# plays cancelled.wav.  Short on purpose -- the point of the tap is to get
# back to "waiting for tap".  Matches TOS.conf [relay] tap_finalize_wait_s.
TAP_FINALIZE_WAIT_S = 1.5

# Milliseconds to keep the SCO link up after a tap cycle ends, instead of
# tearing it down at once (sdk/INTERCOM.md Phase 11, ported from TOS
# relay-linux 2026-09-13, where it is TOS.conf [relay] sco_hold_ms).
#
# Tap -> listening chirp is ~1.2 s on Linux, and most of it is the audio path
# being rebuilt after the previous cycle's teardown.  This keeps the cycle's
# capture (which IS the link) running for this long; a tap inside the window
# arrives on btmon as AT+CHUP -- there is no key event while the link is up --
# and reuses the live capture, skipping the rebuild.  Expiry tears down as
# before, so the badge's own chirp sounds at the END of the linger; the
# listening chirp replays at the end of the cycle as the "tap when you like"
# cue instead.  If the capture ends on its own the hold is gone and the next
# tap takes the full path.  Battery: the link is up for the whole linger.
# 0 = the pre-Phase-11 behaviour.  No btmon (no HCI privileges) = no hold,
# because a held link would then be deaf.
SCO_HOLD_MS = 5000
# An AT+CHUP inside this many seconds of the hold beginning is a bounce of
# the tap that ended the cycle, not a new tap.
HOLD_TAP_GUARD_S = 0.5
# An AT+CHUP inside this many seconds of btmon starting for a cycle is the tap
# that STARTED the cycle, reported once more, rather than a tap meaning "stop".
# btmon starts as soon as the capture is live, which is also the moment a tap
# stops being a key event and becomes AT+CHUP -- so without this guard the
# starting tap could end its own cycle, and with btmon started later (as it
# was before 2026-09-13) a tap in between was seen by nobody at all.
TAP_CANCEL_GUARD_S = 0.3
# How long a REUSED cycle waits before playing "Listening.", so the badge's
# own chirp is out of the way first.
#
# THE BADGE CHIRPS ~0.57 s AFTER A TAP ON A LIVE LINK and holds its speaker
# for a while afterwards. A warm-tap clip played into that window is simply
# not emitted: pw-play reported a clean ~1.0 s run every time and the Captain
# heard nothing, three sessions running.
#
# THE VALUE IS SWEPT, NOT GUESSED (controlpanel/warm_wait_sweep.py,
# 2026-09-13, ten taps on a held link, scored by microphone AND by ear):
#
#   W = 0.0   not heard          (the control -- today's behaviour)
#   W = 0.8   clipped to "ning"  0/2
#   W = 1.0   heard in full      2/2
#   W = 1.2   heard in full      2/2
#   W = 1.4   heard in full      2/2
#
# 1.2 RATHER THAN THE VERIFIED-GOOD 1.0, because the boundary is close and a
# missed cue is the whole defect. The chirp's own acoustic end does NOT
# explain the cutoff: at W=0.8 the clip starts ~0.30 s after the last chirp
# energy and still dies, while at W=1.0 it starts ~0.50 s after and lives --
# so the badge holds the speaker roughly 0.3 s past going quiet, and what
# must clear the chirp is the 160 ms PRIME, not the clip. Measured chirp end
# ranged 0.62-0.98 s over 7 detections; 1.0 leaves ~0.5 s against a spread
# that wide, 1.2 leaves ~0.7 s. The 200 ms buys margin on the one thing the
# Captain ruled paramount.
#
# COLD TAPS DO NOT WAIT, and must not: the link is down when the tap lands,
# and the badge chirps only on link-DOWN, never on link-UP (0/10 on up,
# 10/10 on down, two probe runs). There is no hardware chirp to collide
# with, and the cold path is already the slower one.
WARM_CHIRP_WAIT_S = 1.2
# How long after the HOLD's teardown a key event is read as the badge's own
# re-fire rather than as a tap.  Its own short clock: the re-fire it guards
# against lands within milliseconds of the link dropping, while the badge's
# chirp -- the cue to tap again -- sounds ~0.3 s in, during the profile
# switch.  Borrowing TAP_DEBOUNCE's 2.0 s here ate deliberate taps 1 time in 3
# on TOS hardware, and seven teardowns there produced no re-fire at all.
TEARDOWN_TAP_GUARD_S = 0.5

# Game Mode, mirrored from the server over the downlink (b'M' on, b'N' off).
# M/N rather than G/N because the full TOS relay protocol already spends b'G' on
# the authorized-greeting marker, and the two dialects are kept in parity.
#
# The listener has to know this BEFORE it chirps, and that is the whole reason
# the state is pushed rather than inferred. The listening chirp plays at step 4,
# before the socket to the server even exists — by the time a tap-cycle reply
# could tell us anything, the sound has already been made. So the server
# announces the mode when it changes and again on every downlink (re)connect,
# and a tap consults a local flag.
#
# An Event, not a bool: the downlink runs on its own thread and the tap cycle
# reads this from the main one.
game_mode = threading.Event()

# Downlink (persistent server connection) tuning.
DOWNLINK_RETRY_S = 5    # seconds between reconnect attempts while down
DOWNLINK_TIMEOUT = 15   # recv timeout: 3 missed 5 s keepalives = server presumed dead
GREETING_MARK_WAIT_S = 1.0  # after the handshake, how long to wait for b'G' (named
                            # badge: the server greets it by name) before playing
                            # maincomputeronline.wav. The server sends it at once.
PREWARM_MAX_S    = 25   # max seconds to hold a prewarmed SCO awaiting the b'v'
                        # (covers the server's 20 s hail-capture hard cap)

# Playback volume for PUSHED voice (hails).  Chirps and tap-cycle TTS keep
# the original 0.5 clipping guard, but the live channel plays at 1.0
# (paplay, no volume flag) — pushed hails must match the channel's level or
# the opening hail sounds half as loud as the conversation that follows.
PUSH_VOLUME = float(os.environ.get("SDK_PUSH_VOLUME", "1.0"))

# Milliseconds to wait, with the HFP profile back ON, before a pushed voice
# plays -- but only when the link was torn down within this many ms
# (2026-11-29).  Not a prime: it plays nothing.  0 disables.
#
# A push queued behind another sound -- the health line "Warning. One badge
# has no adapter of its own..." right behind the greeting -- used to switch the
# profile back on the instant the greeting's teardown switched it off, and play
# into a link that could not carry audio yet: "Warning. One badge has" was never
# heard.  The sink reappears at once, so ensure_hfp_profile() returns long
# before the link carries sound, and PRIME_MS_COLD (1000 ms of silence, already
# played here) did not save it; time with the profile on does.  2500 was
# verified on a badge (TOS relay-linux, PAN): enough, not proven minimal.
PUSH_SETTLE_MS = int(os.environ.get("SDK_PUSH_SETTLE_MS", "2500"))
_profile_off_at = 0.0   # monotonic; stamped by force_sco_teardown()

# ONE BADGE SPEAKS AT A TIME (Captain, 2026-09-27). After a restart every
# badge on the host announced itself at once -- "Badge to transceiver,
# online.", "Captain, online.", "Chief engineer, online." all over each other,
# confusing with two badges in one room. Every announcement (the startup
# phrase and every server-pushed voice: greeting, "Main computer online.",
# onboarding prompt, health, a hail) now plays under a lock shared by all the
# listeners on this host, so they take turns with no added delay: the next
# starts as the previous one's teardown finishes. Order does not matter.
#
# fcntl.flock on a file, because the listeners are separate processes; the
# kernel drops the lock if one dies. Taken INSIDE audio_lock, around the
# playback only, so a long tap cycle on one badge (a captain's log) does not
# hold another badge's announcement. Waits at most ANNOUNCE_WAIT_S: a listener
# stuck mid-playback must not silence the rest. Not used for a prewarmed hail
# (hot path, already live).
ANNOUNCE_LOCK_FILE = os.environ.get("SDK_ANNOUNCE_LOCK", "/tmp/sdk_announce.lock")
ANNOUNCE_WAIT_S = 20.0


class host_announce_turn:
    """Context manager: wait for this host's announcement turn."""
    def __enter__(self):
        self.fd = None
        try:
            self.fd = os.open(ANNOUNCE_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o666)
        except OSError as e:
            print(f"[listener] announcement lock unavailable ({e}) -- playing anyway")
            return self
        deadline = time.time() + ANNOUNCE_WAIT_S
        while True:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return self
            except BlockingIOError:
                if time.time() > deadline:
                    print(f"[listener] another badge held the announcement turn "
                          f"over {ANNOUNCE_WAIT_S:.0f} s -- playing anyway")
                    return self
                time.sleep(0.05)

    def __exit__(self, *exc):
        if self.fd is not None:
            try:
                fcntl.flock(self.fd, fcntl.LOCK_UN)
            finally:
                os.close(self.fd)
        return False


# ---------------------------------------------------------------------------
# Persistent downlink — server-initiated audio (hail delivery)
# ---------------------------------------------------------------------------
#
# The tap cycle is relay-initiated: nothing reaches the badge unless its
# user taps first.  Badge-to-badge hails invert that — the server must be
# able to deliver audio to a badge whose user did nothing.  The downlink
# is that path: a TCP connection opened at startup (b'h' + MAC handshake)
# and held open forever.  Outbound-only by design — the relay never
# listens on a port (works behind NAT; matches the future mobile relay's
# constraints).
#
# audio_lock serializes ALL badge audio between the tap cycle and pushed
# playback: a hail arriving mid-command waits for the command to finish
# rather than playing over the top of it (and vice versa).

audio_lock  = threading.Lock()    # whoever holds this owns the badge's audio
# The live downlink socket, published for health_watch(), which is the only
# thing that ever SENDS on the downlink (b'R'). None while it is down.
_downlink = {"sock": None}
downlink_up = threading.Event()   # set while the downlink is established


# ---------------------------------------------------------------------------
# Audio playback helpers
# ---------------------------------------------------------------------------

def play_silence(ms):
    """Play `ms` milliseconds of 16 kHz mono silence through the badge speaker.

    Why this matters:
      When the SCO link is already active and we play two sounds back-to-back
      as separate pw-play calls, PipeWire may briefly release the audio path
      in the gap between them.  Re-acquiring it eats the first ~200 ms of the
      second sound.  Playing silence first (and keeping the link "warm") before
      the real audio prevents this gap from forming.

    Implementation:
      The silence WAV is constructed in memory using Python's wave module and
      written to a temp file because pw-play requires a file path, not stdin.
      The temp file is deleted immediately after playback.
    """
    if ms <= 0:
        return
    samples = int(16000 * ms / 1000)
    fd, path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    try:
        with wave.open(path, "w") as wf:
            wf.setnchannels(1)       # mono  (HFP SCO is always mono)
            wf.setsampwidth(2)       # 16-bit signed PCM samples
            wf.setframerate(16000)   # 16 kHz sample rate (HFP standard)
            wf.writeframes(b"\x00\x00" * samples)
        subprocess.run(["pw-play", "--target", SINK,
                        "--media-role=communication", path],
                       check=False, capture_output=True, timeout=5)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def play_wav(path, prime=True, volume=0.5):
    """Play a WAV or MP3 file through the badge speaker via pw-play.

    `prime=True`  — play PRIME_MS of silence first to keep PipeWire from
                    releasing the audio path between successive sounds.
                    Use this when playing ack/nack chirps after a response.

    `prime=False` — skip the silence prime.  Use this when the SCO link is
                    already actively in use (ffmpeg is still streaming) so
                    there is no gap and no release-and-reacquire problem.

    --media-role=communication hints to PipeWire to route audio to the HFP
    sink rather than mixing with music/media streams.
    --volume 0.5 avoids clipping on the badge's small speaker.
    """
    if not os.path.isfile(path):
        print(f"[listener] missing wav: {path}", file=sys.stderr)
        return
    if prime:
        play_silence(PRIME_MS)
    t0 = time.monotonic()
    r = subprocess.run(["pw-play", "--target", SINK,
                        "--media-role=communication",
                        "--volume", str(volume), path],
                       check=False, capture_output=True, timeout=15)
    check_playback(path, time.monotonic() - t0, r)


def wav_duration_s(path):
    """Play length of a WAV in seconds, or 0.0 if it cannot be read.

    Returns 0.0 rather than raising — MP3s and unreadable files simply opt
    out of the check below.  A diagnostic must never break what it measures.
    """
    try:
        with wave.open(path, "rb") as w:
            rate = w.getframerate()
            return w.getnframes() / float(rate) if rate else 0.0
    except Exception:
        return 0.0


def check_playback(path, elapsed, result=None):
    """Warn if pw-play returned far sooner than the audio's real length.

    WHY this exists:
      pw-play exiting 0 says only that nothing raised.  It does NOT say the
      badge got the audio.  play_wav_cold()'s own docstring describes the
      failure mode above -- on a cold SCO link, pw-play "fails silently" and
      PipeWire routes to the default output device instead.  Nothing detected
      that; the sound simply did not arrive and the log said it played.

      Comparing how long pw-play RAN against how long the file IS separates
      three failures that are otherwise identical in a log:
        - the audio was never generated
        - it was generated and cut short (the sink went away mid-stream)
        - it played fine and you did not hear it (wrong device, volume, ...)

      It does NOT prove the badge emitted sound.  Only a second microphone
      does that.  It is the cheap check that tells you whether the expensive
      one is worth setting up.

      Threshold is 75% rather than exact: pw-play's own startup is real time
      and short files are dominated by it, so a small overrun is normal and a
      large SHORTFALL is the signal.
    """
    expected = wav_duration_s(path)
    if expected and elapsed < expected * 0.75:
        # pw-play's own words, when it said any. "stream node unconnected"
        # (the stream lost its sink) reads very differently from a clean exit
        # that simply came early. Added 2026-09-26, when a two-badge startup
        # truncated one badge's greeting and the log could not say why.
        said = ""
        if result is not None:
            err = (result.stderr or b"").decode("utf-8", "replace").strip()
            said = (f" rc={result.returncode}"
                    + (f", pw-play: {err.splitlines()[-1]}" if err else ""))
        print(f"[listener] PLAYBACK TRUNCATED — {os.path.basename(path)}: "
              f"expected {expected:.2f}s, pw-play ran {elapsed:.2f}s.{said} "
              f"The sink stopped early or never started; the badge did not "
              f"get the whole sound.", file=sys.stderr)


def play_wav_cold(path, volume=0.5):
    """Play a WAV file through the badge on a cold (not yet active) SCO link.

    WHY this function exists:
      On a cold HFP link, calling pw-play targeting the badge sink often
      fails silently — PipeWire falls back to the default output device
      (laptop speakers) because the SCO channel hasn't finished negotiating.

      HFP SCO has two halves negotiated independently:
        INPUT side  (microphone):  triggered by opening bluez_input.<MAC>
        OUTPUT side (speaker):     triggered by audio arriving at the sink

      Opening the input side via ffmpeg is the more reliable trigger.  Once
      the input side is up, the SCO channel is active and the output side
      follows.  We exploit this by opening ffmpeg against the microphone
      source before attempting to play anything.

    HOW it works:
      1. Open ffmpeg against the badge microphone source (SOURCE).
      2. ffmpeg writes a standard 44-byte WAV header the moment it
         successfully opens the source — this is our "SCO link is live"
         signal.  We wait for those 44 bytes with a 10 s timeout.
      3. Play PRIME_MS_COLD ms of silence to warm the output side.
      4. Play the actual audio file.
      5. Terminate ffmpeg — we only needed it to establish the link.

    Note: this function is only used for the two startup sounds.  During
    normal tap cycles the link is managed by stream_and_handle_response()
    which keeps ffmpeg running for the full recording session.
    """
    if not os.path.isfile(path):
        print(f"[listener] missing asset: {os.path.basename(path)}", file=sys.stderr)
        return

    ffmpeg = start_sco_capture()   # drops any lingering hold first
    if not ffmpeg:
        print(f"[listener] SCO link failed — skipping {os.path.basename(path)}",
              file=sys.stderr)
        return
    try:
        # SCO confirmed live — prime the output side, then play.
        play_silence(PRIME_MS_COLD)
        play_wav(path, prime=False, volume=volume)
    finally:
        # We only needed ffmpeg to trigger and hold the SCO link.
        terminate_ffmpeg(ffmpeg)


def start_sco_capture(timeout_s=10):
    """Open ffmpeg against the badge mic and wait for SCO to come up.

    Opening bluez_input triggers HFP SCO negotiation from the capture side —
    the only reliable trigger (see play_wav_cold's original rationale).
    ffmpeg emits its 44-byte WAV header the moment the source opens; that
    header's arrival IS the "SCO link live" confirmation.  Returns the
    running ffmpeg Popen (caller must terminate_ffmpeg() it) or None on
    timeout/failure.  Shared by play_wav_cold() and the downlink prewarm.
    """
    # Never two captures on one SCO link: a lingering hold yields to any real
    # capture.  The profile stays on, so the new one only pays the SCO
    # renegotiation.
    _sco_hold.drop("new capture requested", teardown=False)
    ffmpeg = subprocess.Popen(
        ["ffmpeg", "-f", "pulse", "-i", SOURCE,
         "-ar", "16000", "-ac", "1", "-f", "wav",
         "-loglevel", "quiet", "pipe:1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    header = b""
    while len(header) < 44:
        r, _, _ = select.select([ffmpeg.stdout], [], [], timeout_s)
        if not r:
            terminate_ffmpeg(ffmpeg)
            return None
        chunk = ffmpeg.stdout.read(44 - len(header))
        if not chunk:
            terminate_ffmpeg(ffmpeg)
            return None
        header += chunk
    # Kept on the process: a prewarmed hail hands this capture to the SCO hold,
    # and the next cycle sends the header ahead of its PCM as if it had just
    # opened the source (the server discards the first 44 bytes either way).
    ffmpeg.sdk_header = header
    return ffmpeg


def terminate_ffmpeg(proc):
    """SIGTERM an ffmpeg, escalating to SIGKILL after 0.5 s."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


# ---------------------------------------------------------------------------
# SCO hold (Phase 11) -- the cycle's capture, kept alive between cycles
# ---------------------------------------------------------------------------

# Wall time of the last accepted tap, from EITHER detector: evdev while the
# link is down, btmon while it is held.  The main loop's debounce reads it,
# and the hold bumps it whenever it tears the link down, so the spurious key
# events a teardown can emit are swallowed as they are after a normal cycle.
_tap_clock = {"last": 0.0, "teardown": 0.0}


def tap_blocked_reason(now=None):
    """Why a key event arriving now would be refused, or None to accept it.

    Two clocks, and keeping them separate is the point: the teardown guard is
    about a link-drop re-fire arriving in milliseconds, the debounce about a
    second press inside a ten-second voice cycle.
    """
    now = now or time.time()
    if now - _tap_clock["teardown"] < TEARDOWN_TAP_GUARD_S:
        return (f"within {TEARDOWN_TAP_GUARD_S}s of the hold's teardown, read as a "
                f"link-drop re-fire")
    if now - _tap_clock["last"] < TAP_DEBOUNCE:
        return (f"debounce ({now - _tap_clock['last']:.1f}s since the last tap, "
                f"limit {TAP_DEBOUNCE}s)")
    return None


class _ScoHold:
    """The capture from the last cycle, lingering so the next tap can reuse
    the live SCO link.  A verbatim port of TOS relay-linux/relay.py's
    _ScoHold (2026-09-13), with one SDK difference: the cycle's btmon comes
    along, because the listener is single-threaded and main() selects on the
    hold's btmon fd beside the evdev fd while idle.

    ON LINUX THE CAPTURE IS THE LINK.  Between cycles it is drained and
    discarded -- an unread pipe fills and blocks ffmpeg, and a blocked ffmpeg
    stops servicing the device.  claim() hands it to the next cycle, which
    streams from it as if it had just opened it (the server discards the
    header either way).  If it ends on its own, the hold is gone, the profile
    is switched off to resync, and the next tap arrives on evdev and takes
    the full path.
    """

    def __init__(self):
        self.lock = threading.RLock()
        self.proc = None
        self.header = b""
        self.btmon = (None, None)
        self.btmon_buf = ""
        self.idle = threading.Event()   # set = lingering and claimable
        self.began = 0.0
        self.up_at = None
        self.timer = None
        self._stop = None
        self._drain = None

    def alive(self):
        return self.proc is not None and self.proc.poll() is None

    def watch_fd(self):
        """The btmon fd main() should select on, or None."""
        with self.lock:
            return self.btmon[1] if self.idle.is_set() else None

    def poll_taps(self):
        """Drain the held btmon: (tapped, alive)."""
        with self.lock:
            fd = self.btmon[1]
            if fd is None:
                return False, False
            tapped, self.btmon_buf, alive = _btmon_taps(fd, self.btmon_buf)
            return tapped, alive

    def _cancel_timer(self):
        if self.timer is not None:
            self.timer.cancel()
            self.timer = None

    def _stop_drain(self):
        if self._stop is not None:
            self._stop.set()
        if self._drain is not None and self._drain is not threading.current_thread():
            self._drain.join(timeout=1)
        self._stop = None
        self._drain = None

    def _pump(self, proc, stop):
        while not stop.is_set():
            try:
                if not proc.stdout.read(4096):
                    break
            except Exception:
                break
        if not stop.is_set():
            self._died(proc)

    def _died(self, proc):
        with self.lock:
            if self.proc is not proc:
                return
            self.idle.clear()
            self._cancel_timer()
            self.proc = None
            self._stop = None
            self._drain = None
            held = (time.monotonic() - self.up_at) * 1000 if self.up_at else 0
            self.up_at = None
            _stop_btmon(*self.btmon)
            self.btmon = (None, None)
            print(f"[listener] SCO hold: capture ended on its own after {held:.0f}ms "
                  f"(badge dropped the link?) -- resyncing with a teardown")
            _tap_clock["teardown"] = time.time()
            force_sco_teardown()

    def begin(self, proc, header, btmon, btmon_buf):
        """Take the cycle's live capture and btmon; linger SCO_HOLD_MS."""
        with self.lock:
            self._cancel_timer()
            self._stop_drain()
            if self.proc is not None and self.proc is not proc:
                terminate_ffmpeg(self.proc)
            self.proc, self.header = proc, header
            self.btmon, self.btmon_buf = btmon, btmon_buf
            self.began = time.time()
            self.up_at = time.monotonic()
            self._stop = threading.Event()
            self._drain = threading.Thread(target=self._pump, args=(proc, self._stop),
                                           daemon=True)
            self._drain.start()
            self.timer = threading.Timer(SCO_HOLD_MS / 1000.0, self._expire)
            self.timer.daemon = True
            self.timer.start()
            self.idle.set()
            print(f"[listener] SCO hold: lingering {SCO_HOLD_MS}ms; a tap now reuses the link")

    def claim(self):
        """Hand everything to a new cycle: (proc, header, btmon, btmon_buf),
        or None if there is nothing live to hand over."""
        with self.lock:
            if not self.idle.is_set() or not self.alive():
                self.idle.clear()
                return None
            self.idle.clear()
            self._cancel_timer()
            self._stop_drain()
            proc, self.proc = self.proc, None
            btmon, self.btmon = self.btmon, (None, None)
            held = (time.monotonic() - self.up_at) * 1000 if self.up_at else 0
            self.up_at = None
            print(f"[listener] SCO hold: reused after {held:.0f}ms -- no bring-up cost")
            return proc, self.header, btmon, self.btmon_buf

    def _expire(self):
        with self.lock:
            self.timer = None
            if self.idle.is_set() and self.proc is not None:
                print("[listener] SCO hold: linger expired; tearing down")
                self.drop("linger expired")

    def drop(self, reason="", teardown=True):
        """End the hold now.  With teardown the profile goes off too (the
        badge chirps); without, it stays on for a capture about to open.
        Silent no-op when nothing is held."""
        with self.lock:
            self.idle.clear()
            self._cancel_timer()
            if self.proc is None:
                return
            self._stop_drain()
            terminate_ffmpeg(self.proc)
            self.proc = None
            _stop_btmon(*self.btmon)
            self.btmon = (None, None)
            held = (time.monotonic() - self.up_at) * 1000 if self.up_at else 0
            self.up_at = None
            print(f"[listener] SCO hold: released after {held:.0f}ms ({reason})")
            if teardown:
                _tap_clock["teardown"] = time.time()
                force_sco_teardown()


_sco_hold = _ScoHold()
atexit.register(_sco_hold.drop, "shutdown")

# A tap DURING a prewarmed hail answers it (INTERCOM.md Phase 13).  The
# downlink thread is the one playing the hail, so it is the one that sees the
# tap (on btmon -- SCO is up, so a tap is AT+CHUP, not a key event); but taps
# are acted on by main().  One byte down this pipe wakes main()'s select, and
# main() runs the cycle on the live link the downlink left in the hold.
_answer_r, _answer_w = os.pipe()
os.set_blocking(_answer_r, False)


def _discard_backlog(proc):
    """Throw away whatever an unread capture has queued.  A prewarmed capture
    is not read while the hail plays, and handed to an answering cycle as-is
    its backlog -- the room during the hail -- would open the channel."""
    fd = proc.stdout.fileno()
    try:
        while select.select([fd], [], [], 0)[0]:
            if not os.read(fd, 65536):
                break
    except OSError:
        pass


# ---------------------------------------------------------------------------
# HFP profile management (SCO link lifecycle)
# ---------------------------------------------------------------------------

def force_sco_teardown():
    """Collapse the SCO audio link by setting the card profile to "off".

    When to call this:
      Immediately after the last pw-play subprocess returns.
      subprocess.run(["pw-play", ...]) is synchronous — its return IS the
      "last audio frame left the pipeline" event.  Calling teardown right
      then is instantaneous and provably non-premature; no timer is needed.

    Why tear down at all?
      Left alone, the SCO link lingers for ~5–10 s after the last audio,
      holding the badge microphone open.  On the next tap, ensure_hfp_profile()
      re-establishes it cleanly.  This explicit teardown + re-establishment
      cycle gives a predictable, consistent starting state for every tap.

    Phase 11: a held capture must not outlive the profile it runs on, so any
    hold is reaped first.
    """
    global _profile_off_at
    _sco_hold.drop("teardown", teardown=False)
    subprocess.run(["pactl", "set-card-profile", CARD, "off"],
                   capture_output=True, timeout=5)
    _profile_off_at = time.monotonic()   # for settle_after_teardown()


def settle_after_teardown():
    """Call right AFTER ensure_hfp_profile(), before a cold pushed playback.
    If the profile went off within the last PUSH_SETTLE_MS, wait that long
    with it back on, so the link can carry audio before anything plays.  A
    push onto an idle badge (no recent teardown) does not wait.  See
    PUSH_SETTLE_MS."""
    if PUSH_SETTLE_MS <= 0 or not _profile_off_at:
        return
    since_ms = (time.monotonic() - _profile_off_at) * 1000
    if since_ms < PUSH_SETTLE_MS:
        print(f"[listener] settling {PUSH_SETTLE_MS}ms before playback: the link "
              f"was torn down {since_ms:.0f}ms ago")
        time.sleep(PUSH_SETTLE_MS / 1000.0)


def ensure_hfp_profile():
    """Switch the card to headset-head-unit and wait for the audio sink.

    Called at the start of every tap cycle.

    First tap: transceiver.py already set the profile, so the sink is
    likely already present.  The pactl command is a fast no-op and the
    polling loop exits on the first check.

    Subsequent taps: force_sco_teardown() set the profile to "off" after
    the previous tap.  This function restores it and polls until the HFP
    sink reappears in PipeWire (typically 0.5–1 s).

    Why poll instead of sleep a fixed time?
      The profile switch is asynchronous — BlueZ notifies PipeWire/WirePlumber
      via D-Bus and the sink appears shortly after.  Polling for the sink
      every 0.5 s returns as soon as it's ready rather than wasting time on
      a fixed sleep that may be too short or unnecessarily long.
    """
    subprocess.run(["pactl", "set-card-profile", CARD, "headset-head-unit"],
                   capture_output=True, timeout=5)
    for _ in range(15):   # up to 7.5 s total wait
        r = subprocess.run(["pactl", "list", "sinks", "short"],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and SINK in r.stdout:
            return True
        time.sleep(0.5)
    print("[listener] WARNING: HFP sink did not reappear after profile switch",
          file=sys.stderr)
    return False


# ---------------------------------------------------------------------------
# Badge HID input device discovery
# ---------------------------------------------------------------------------

# Bluetooth device names that mark a combadge (case-insensitive substrings).
# Keep identical to transceiver.py BADGE_NAMES: "TNG COMBADGE" is the TNG badge,
# "SECTION31" the touch-capacitive Section 31 badge (added 2026-11-29).
BADGE_NAMES = ("TNG COMBADGE", "SECTION31")


def find_badge_input():
    """Scan /dev/input/eventX devices and return the path for the badge, or None.

    The combadge registers as a Bluetooth HID device.  We identify it by:
      1. Device name containing any of BADGE_NAMES (matched case-insensitively).
      2. Fallback: the device reports KEY_PAUSECD (keycode 201) or keycode 200
         in its EV_KEY capability set — the badge single-tap fires one of these
         depending on firmware version.
    and, when BADGE_ADAPTER is set, ONLY among nodes whose `phys` is that
    adapter's address.  Every badge's node has the same name and an empty
    `uniq`, so on a two-badge host both tests above match both badges; the
    adapter is the only thing that tells them apart (see "Staying on this
    badge").  One badge per adapter is what makes that sufficient.

    The /dev/input/eventX path can change across Bluetooth reconnections, so
    this is called in a loop rather than cached at startup.

    Note: this function requires the process to be in the `input` group
    (arranged by transceiver.py via `sg input`) to open HID devices.
    """
    for path in evdev.list_devices():
        try:
            dev = evdev.InputDevice(path)
        except OSError:
            continue   # device vanished or we lack permission; skip it
        if BADGE_ADAPTER and (dev.phys or "").strip().lower() != BADGE_ADAPTER:
            continue   # another adapter's device -- possibly the other badge
        if any(n in dev.name.upper() for n in BADGE_NAMES):
            return path
        # Fallback: identify by the key codes the badge emits on single-tap.
        caps = dev.capabilities(verbose=False)
        keys = caps.get(evdev.ecodes.EV_KEY, [])
        if evdev.ecodes.KEY_PAUSECD in keys or 200 in keys:
            return path
    return None


# ---------------------------------------------------------------------------
# Voice response reception
# ---------------------------------------------------------------------------

def read_voice_payload(sock):
    """Read one framed voice payload from a socket into a temp WAV file.

    Wire format (follows a b'v' signal byte the caller already consumed):
        4 bytes  — WAV payload size, big-endian unsigned int
        N bytes  — the complete WAV file (exactly `size` bytes)

    Returns the temp file path (caller is responsible for deleting it), or
    None if the connection closed before the size header completed.  A
    payload cut short by a premature close still returns the partial file —
    play whatever arrived.  Shared by the tap-cycle voice response and the
    downlink's pushed-audio path, which play through different sequences.
    """
    size_hdr = b""
    while len(size_hdr) < 4:
        chunk = sock.recv(4 - len(size_hdr))
        if not chunk:
            return None   # connection closed before we got the full header
        size_hdr += chunk
    remaining = int.from_bytes(size_hdr, "big")

    # Buffer the WAV payload to a temp file (pw-play requires a file path).
    fd, path = tempfile.mkstemp(suffix=".wav")
    os.close(fd)
    with open(path, "wb") as f:
        while remaining > 0:
            chunk = sock.recv(min(4096, remaining))
            if not chunk:
                break   # premature server close; keep whatever arrived
            f.write(chunk)
            remaining -= len(chunk)
    return path


def _discard_btmon(watch):
    """Throw away what btmon has queued: reports of a tap already acted on.
    One bounded pass -- during SCO btmon never goes fully quiet."""
    fd = watch.get("fd")
    if fd is None or watch.get("dead"):
        return
    r, _, _ = select.select([fd], [], [], 0)
    if r:
        _, _, alive = _btmon_taps(fd, watch["buf"])
        watch["buf"] = ""
        if not alive:
            watch["dead"] = True


def _play_cuttable(path, watch, volume=0.5, max_s=15):
    """Play a spoken answer that a tap can cut off.  Returns the time.time()
    of the cutting tap, or 0.0 if the answer played to the end.

    Also plays a prewarmed HAIL (volume=PUSH_VOLUME, a longer cap -- a hail
    can run to the server's 20 s capture limit), where a tap means "answer".

    A tap during the answer means "I no longer care about this response"
    (Captain, 2026-09-13): the answer stops and the cycle ends as a cancel.
    It does not recall the command, which has already run.  The listener is
    single-threaded, so the playback itself watches the cycle's btmon:
    `watch` is {"fd": ..., "buf": ...}, updated in place ("dead" is set if
    btmon ends).  With no btmon the answer simply plays.  Mirrors TOS
    relay-linux receive_and_play_voice (2026-09-13).
    """
    fd = watch.get("fd") if watch else None

    def tapped(timeout):
        if fd is None or watch.get("dead"):
            return False
        r, _, _ = select.select([fd], [], [], timeout)
        if not r:
            return False
        hit, watch["buf"], alive = _btmon_taps(fd, watch["buf"])
        if not alive:
            watch["dead"] = True
        return hit

    if tapped(0):
        print("[listener] tap — answer cut off before it began")
        return time.time()
    t0 = time.monotonic()
    proc = subprocess.Popen(["pw-play", "--target", SINK,
                             "--media-role=communication",
                             "--volume", str(volume), path],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    while proc.poll() is None:
        if fd is None or watch.get("dead"):
            try:
                proc.wait(timeout=max_s)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            break
        if tapped(0.05):
            cut_at = time.time()
            terminate_ffmpeg(proc)   # SIGTERM, escalated to SIGKILL -- any process
            print(f"[listener] tap — answer cut off after {time.monotonic() - t0:.2f}s")
            return cut_at
        if time.monotonic() - t0 > max_s:
            proc.kill()
            proc.wait()
            break
    check_playback(path, time.monotonic() - t0)
    return 0.0


def receive_voice_response(sock, watch=None):
    """Read a framed voice response WAV from the server and play it.
    Returns the time of a tap that cut it off (_play_cuttable), else 0.0.

    Called after the leading b'v' signal byte has already been consumed
    by the caller (stream_and_handle_response).

    Why prime=False:
      ffmpeg is still running at this point (it is terminated in the
      caller's finally block).  The SCO link is actively in use, so there
      is no audio-path release gap to bridge.  Inserting a silence prime
      here would CREATE a gap between two pw-play calls, during which
      PipeWire briefly releases the path — and re-acquiring it eats the
      first ~200 ms of the voice response.  A single pw-play with no prime
      eliminates that gap entirely.
    """
    path = read_voice_payload(sock)
    if not path:
        return 0.0
    try:
        return _play_cuttable(path, watch)
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


def play_pushed_voice(path, volume=None):
    """Play a server-pushed voice WAV through the badge from the idle state.

    `volume` defaults to PUSH_VOLUME (1.0 — hails must match channel
    loudness); pass an explicit value for non-hail audio on this path
    (e.g. the downlink's "main computer online" announce at the standard
    0.5 chirp level).

    Unlike a tap-cycle voice response (SCO already hot, ffmpeg running), a
    pushed frame usually arrives while the badge is idle: the previous
    cycle's force_sco_teardown() left the card profile OFF, so there is no
    HFP sink or source at all.  Full cold sequence: restore the profile,
    cold-start SCO from the capture side (play_wav_cold), then tear down
    again so the idle state is exactly as we found it.

    audio_lock serializes this against an active tap cycle — a hail
    arriving mid-command waits for the command to finish rather than
    playing over it.
    """
    if volume is None:
        volume = PUSH_VOLUME
    with audio_lock, host_announce_turn():
        ensure_hfp_profile()
        settle_after_teardown()
        play_wav_cold(path, volume=volume)
        force_sco_teardown()


def health_watch():
    """Report this host's transceiver health to the server (PI.md Ruling 6).

    transceiver.py keeps one sentence in HEALTH_FILE -- empty when all is
    well. Whenever it changes to something non-empty, or a new downlink comes
    up while it is non-empty, it goes up the downlink as b'R' + 2-byte
    big-endian length + UTF-8 text, and the server speaks it on this badge.
    Every listener on the host does the same, so every working badge hears
    it. The FIRST bytes a relay ever sends upstream on the downlink; older
    servers already ignore them as strays."""
    reported, last_sock = None, None
    while True:
        time.sleep(HEALTH_POLL_S)
        sock = _downlink["sock"]
        if sock is None:
            continue
        if sock is not last_sock:
            reported, last_sock = None, sock      # a new downlink hears it again
        try:
            with open(HEALTH_FILE, encoding="utf-8") as f:
                text = f.read().strip()
        except OSError:
            text = ""
        if text == reported:
            continue
        reported = text
        if not text:
            continue                              # healthy: nothing to say
        data = text.encode("utf-8")[:65535]
        try:
            sock.sendall(b"R" + len(data).to_bytes(2, "big") + data)
            print(f"[listener] transceiver health reported: {text}")
        except OSError as e:
            print(f"[listener] health report not sent: {e}")


def downlink_loop():
    """Maintain the persistent downlink to the server forever (thread body).

    Cycle: connect → handshake b'h'+MAC → announce (maincomputeronline.wav)
    → service loop → on any failure, mark the downlink down and retry every
    DOWNLINK_RETRY_S seconds.

    Service loop handles:
      b'k'  — keepalive.  Receiving any byte resets the recv timeout;
              DOWNLINK_TIMEOUT (15 s) of total silence means the server is
              gone even if the TCP stack hasn't noticed — reconnect.
      b'v'  — pushed voice (hail delivery).  The whole frame is read off
              the socket FIRST (so waiting for the audio lock can't stall
              the socket), then played via the cold-SCO sequence.

    The reconnect announcement doubles as restart detection: a server
    restart is audible on the badge with no tap — the same behavior the
    mobile relay gets from its liveness poll.
    """
    while True:
        # --- connect + handshake ---
        sock = None
        try:
            sock = socket.create_connection((SERVER_HOST, SERVER_PORT), timeout=5)
            sock.sendall(b"h" + BADGE_MAC.encode("ascii"))
            sock.settimeout(DOWNLINK_TIMEOUT)
        except OSError as e:
            if sock:
                sock.close()
            print(f"[listener] downlink unavailable ({e}); retry in {DOWNLINK_RETRY_S} s")
            time.sleep(DOWNLINK_RETRY_S)
            continue

        print(f"[listener] downlink established to {SERVER_HOST}:{SERVER_PORT}")
        downlink_up.set()
        _downlink["sock"] = sock
        hail_pending["until"] = 0.0     # a (re)connected server holds no hail for us
        # Announce on every (re)connect — audible "the server is (back) up."
        # Standard chirp level, NOT hail level — matches the badge-online
        # announce that precedes it.
        #
        # EXCEPT for a named badge (Captain, 2026-09-27; TOS parity): the
        # server sends b'G' as its very first byte and follows it with a
        # b'v' "<name>, online.", which says the same thing more briefly.
        # So wait a moment for that first byte before choosing. A server
        # sends b'G' the instant the handshake lands; GREETING_MARK_WAIT_S
        # only ever delays the chirp for an unnamed badge.
        first = None
        terse_greeting = False
        try:
            sock.settimeout(GREETING_MARK_WAIT_S)
            first = sock.recv(1)
        except OSError:
            first = None     # timeout, or a dead socket: the service loop's
                             # own recv below meets it and reconnects as usual
        finally:
            try:
                sock.settimeout(DOWNLINK_TIMEOUT)
            except OSError:
                pass
        if first == b"G":
            first = None
            terse_greeting = True
            print("[listener] named badge — the server greets it by name")
        else:
            play_pushed_voice(MAINCOMPUTER_ONLINE_WAV, volume=0.5)

        # Prewarm state: on b'W' the server says "audio is coming for this
        # badge in a few seconds" (a hail is being captured).  We bring SCO
        # up NOW — profile + ffmpeg capture-side trigger — and hold
        # audio_lock so nothing tears the link down before the b'v'
        # arrives.  When it does, playback starts near-instantly (hot path,
        # no cold start, no 1 s prime).  If no b'v' arrives in
        # PREWARM_MAX_S the warm state is released (badge freed, lock
        # dropped) and a later b'v' just takes the normal cold path —
        # prewarm is a soft optimization, never a correctness dependency.
        warm = None   # running ffmpeg while prewarmed (audio_lock held)
        warm_expires = 0.0

        def release_warm():
            nonlocal warm
            if warm:
                terminate_ffmpeg(warm)
                force_sco_teardown()
                audio_lock.release()
                warm = None

        # --- service loop ---
        try:
            while True:
                if warm and time.time() > warm_expires:
                    print("[listener] prewarm expired — releasing badge")
                    release_warm()
                if first:
                    sig, first = first, None    # read while waiting for b'G'
                else:
                    sig = sock.recv(1)
                if not sig:
                    print("[listener] downlink closed by server — reconnecting")
                    break
                if sig == b"k":
                    continue          # keepalive — the recv above reset the timeout
                if sig == b"W":
                    if warm:
                        warm_expires = time.time() + PREWARM_MAX_S
                        continue      # already warm — just extend the window
                    print("[listener] prewarm — bringing SCO up")
                    audio_lock.acquire()
                    ensure_hfp_profile()
                    warm = start_sco_capture()
                    if warm:
                        warm_expires = time.time() + PREWARM_MAX_S
                    else:
                        print("[listener] prewarm failed — will fall back to cold path")
                        force_sco_teardown()
                        audio_lock.release()
                    continue
                if sig in (b"D", b"Y"):
                    # Onboarding off / on (multiuser/PI.md phase 2): the server
                    # heard "computer, disable/enable on boarding" from this
                    # badge. The transceiver on this host decides whether to
                    # claim new badges by the presence of this file, so it
                    # outlives a power cut (Ruling 1). Written here because this
                    # is the process with the server's socket; the transceiver
                    # (root) only reads it. Payload-free, non-terminal.
                    try:
                        if sig == b"D":
                            with open(ONBOARDING_OFF_FILE, "w", encoding="utf-8", newline="\n") as f:
                                f.write(f"onboarding disabled {time.strftime('%Y-%m-%d %H:%M:%S')} "
                                        f"by {BADGE_MAC}\n")
                            print("[listener] onboarding DISABLED -- the transceiver will claim "
                                  "no new badges")
                        else:
                            if os.path.exists(ONBOARDING_OFF_FILE):
                                os.remove(ONBOARDING_OFF_FILE)
                            print("[listener] onboarding ENABLED -- new badges will be claimed")
                    except OSError as e:
                        print(f"[listener] onboarding setting could not be changed: {e}")
                    continue
                if sig in (b"H", b"E"):
                    # Hail pending / ended (INTERCOM.md Phase 9). b'H' arrives
                    # just before the hail itself: the server is about to hold
                    # an answer window, so the next tap ANSWERS -- and must not
                    # chirp "listening" for a command that is not coming.
                    # b'E': the window closed unanswered.  Older servers never
                    # send either; older listeners log them as unknown bytes
                    # and keep chirping.
                    if sig == b"H":
                        hail_pending["until"] = time.time() + HAIL_PENDING_MAX_S
                        print("[listener] hail pending -- next tap answers it")
                    else:
                        hail_pending["until"] = 0.0
                        print("[listener] hail window closed")
                    continue
                if sig in (b"M", b"N"):
                    # Game Mode state from the server. Non-terminal, no payload.
                    # Older servers never send it; older listeners log it as an
                    # unknown byte and carry on — degrades to the chirping
                    # behaviour, never to silence.
                    if sig == b"M":
                        game_mode.set()
                        print("[listener] game mode ON — taps are clicks, no chirps")
                    else:
                        game_mode.clear()
                        print("[listener] game mode OFF")
                    continue
                if sig == b"v":
                    path = read_voice_payload(sock)
                    if path:
                        try:
                            if warm:
                                # Hot path: SCO already live from prewarm.
                                # INTERCOM.md Phase 13: a tap DURING the hail
                                # answers it, cutting the rest off; and the
                                # live link is not torn down afterwards but
                                # left in the SCO hold, so a tap just after
                                # the hail reuses it -- no bring-up, and no
                                # teardown chirp to wait through first.
                                print("[listener] pushed voice received — playing "
                                      "(prewarmed); a tap now answers it")
                                bpid, bfd = _start_btmon()
                                watch = {"fd": bfd, "buf": ""}
                                cut_at = _play_cuttable(path, watch,
                                                        volume=PUSH_VOLUME, max_s=30)
                                if watch.get("dead"):
                                    _stop_btmon(bpid, bfd)
                                    bpid = bfd = None
                                proc, warm = warm, None
                                if proc.poll() is None:
                                    _discard_backlog(proc)
                                    _sco_hold.begin(proc, getattr(proc, "sdk_header", b""),
                                                    (bpid, bfd), watch["buf"])
                                else:
                                    _stop_btmon(bpid, bfd)
                                    force_sco_teardown()
                                audio_lock.release()
                                if cut_at:
                                    print("[listener] tap during the hail — answering")
                                    _tap_clock["last"] = cut_at
                                    os.write(_answer_w, b"a")
                            elif terse_greeting:
                                terse_greeting = False
                                print("[listener] greeting received — playing")
                                play_pushed_voice(path, volume=0.5)
                            else:
                                print("[listener] pushed voice received — playing")
                                play_pushed_voice(path)
                        finally:
                            try:
                                os.unlink(path)
                            except OSError:
                                pass
                    continue
                print(f"[listener] unknown downlink byte: {sig!r}")
        except socket.timeout:
            print("[listener] downlink keepalive timeout — reconnecting")
        except OSError as e:
            print(f"[listener] downlink error: {e} — reconnecting")
        finally:
            release_warm()
            # THE UP->DOWN EDGE, and the mirror of the maincomputeronline.wav
            # announce above.  downlink_up is set only once the connection was
            # actually established, so this cannot fire on the startup retries
            # before the first successful connect — and because it is on the
            # edge rather than in the retry loop, it says it ONCE rather than
            # every DOWNLINK_RETRY_S seconds for as long as the server is down.
            was_up = downlink_up.is_set()
            downlink_up.clear()
            try:
                sock.close()
            except OSError:
                pass
            if was_up:
                print("[listener] server OFF-LINE — announcing")
                try:
                    play_pushed_voice(MAINCOMPUTER_OFFLINE_WAV, volume=0.5)
                except Exception as e:                        # noqa: BLE001
                    print(f"[listener] offline announce failed: {e}")
        time.sleep(1)   # brief pause, then the reconnect loop takes over


# ---------------------------------------------------------------------------
# Intercom channel (sdk/INTERCOM.md Phase 4)
# ---------------------------------------------------------------------------

CHANNEL_TAP_GRACE_S = 1.0   # ignore badge taps in the first second of a channel

# Taps while SCO is up.  Neither gesture is an evdev event then; both arrive
# on the HFP control channel, so btmon (under a pty) watches for them -- the
# pattern relay-linux/relay.py uses in production:
#   single tap  AT+CHUP    the badge button is call control, so a tap is a
#                          HANG-UP.  Captured on PAN 2026-09-12:
#                          21 ef 11 41 54 2b 43 48 55 50 0d 80  !..AT+CHUP..
#   double tap  AT+BVRA=1  voice-recognition activation
# Either one ends a recording or closes a channel.
BTMON_TRIGGER = "AT+BVRA=1"
BTMON_HANGUP  = "AT+CHUP"
_ANSI_RE      = re.compile(r"\x1b\[[0-9;]*m")


def _start_btmon():
    """Spawn btmon under a pty (line-buffered via stdbuf).  Returns
    (pid, master_fd) or (None, None) if unavailable.  The master fd is
    select()able, so run_channel folds it into its main loop."""
    try:
        pid, fd = pty.fork()
    except OSError:
        return None, None
    if pid == 0:   # child
        # -i: this badge's adapter only.  Bare btmon sees every adapter, and a
        # hang-up tap on the other badge would end this badge's recording.
        scope = ["-i", BADGE_HCI] if BADGE_HCI else []
        try:
            os.execvp("stdbuf", ["stdbuf", "-oL", "btmon", *scope])
        except Exception:
            os._exit(127)
    return pid, fd


def _stop_btmon(pid, fd):
    if fd is not None:
        try:
            os.close(fd)
        except OSError:
            pass
    if pid:
        try:
            os.kill(pid, 15)
            os.waitpid(pid, os.WNOHANG)
        except (OSError, ChildProcessError):
            pass


def _btmon_taps(fd, buf):
    """Drain btmon's pty and say whether a tap (single or double) arrived.

    Returns (tapped, buf, alive).  DRAINS rather than reading once: during an
    active SCO link btmon emits a torrent of HCI traffic, and a single 1 KB
    read per loop pass falls behind until the tap line drowns in backlog
    (observed: PAN double-tap "did nothing").  Capped per pass.
    """
    chunk = ""
    try:
        for _ in range(64):                    # <=64 KB per pass
            chunk += os.read(fd, 1024).decode("utf-8", errors="ignore")
            r, _, _ = select.select([fd], [], [], 0)
            if not r:
                break
    except OSError:
        pass
    if not chunk:
        return False, buf, False
    buf += chunk
    lines = buf.split("\n")
    buf = lines.pop()
    tapped = any(BTMON_HANGUP in ln or BTMON_TRIGGER in ln
                 for ln in (_ANSI_RE.sub("", raw) for raw in lines))
    return tapped, buf, True


def run_channel(sock, ffmpeg, btmon=(None, None), tap_at=0.0):
    """Live intercom: this tap socket is now a full-duplex audio channel.

    Entered when the server sends b'O' (this badge is one end of an
    answered hail).  The SCO link and mic capture (ffmpeg) from the tap
    cycle are still live and simply keep going:

      uplink    ffmpeg mic PCM -> sock, raw (unchanged from command mode)
      downlink  framed by the server: b'A' + 2-byte BE len + PCM (peer
                audio, piped into a long-running pw-cat playing from
                stdin); b'X' = channel closed by the other side.  Framing
                exists so control bytes stay distinguishable inside a raw
                audio stream.
      close     a badge tap -> half-close the uplink (SHUT_WR); the server
                tears the bridge down and b'X's both sides.  During SCO a
                single tap arrives as AT+CHUP and a double tap as AT+BVRA=1,
                both on btmon (Phase 10); evdev and ffmpeg EOF are kept as
                secondary paths.

    `btmon` is the tap cycle's (pid, fd), handed over so the channel watches
    the same monitor; the cycle stops it.  If none is given, the channel
    starts and stops its own.

    Returns when the channel ends; the caller's normal teardown runs.
    """
    # Player stderr goes to a log file (not DEVNULL) and its stdin pipe is
    # switched to NON-BLOCKING: a blocking write into a full pipe (pw-cat
    # dead or stalled) would freeze this whole loop — no uplink, no tap
    # detection, no close.  Under backpressure we DROP frames instead;
    # dropping is the correct policy for realtime audio.
    # Player candidates, tried in order when one dies.  BOTH output streams
    # go to log/pwcat.log — some tools print usage errors to stdout (which
    # is exactly how the first on-badge failure stayed invisible).
    #   paplay  — PRIMARY: pulse layer (pipewire-pulse exposes the same
    #             sink name).  On-badge validated 2026-07-05.
    #   pw-cat  — fallback only: the Debian pipewire build's pw-cat does
    #             NOT accept raw stdin ('-') — it hands it to sndfile,
    #             which fails with "Format not recognised" (rc=1, seen in
    #             pwcat.log).  Kept in case a future pipewire fixes that.
    #
    # EXPLICIT VOLUME, both players.  WirePlumber remembers a volume per
    # APPLICATION NAME and restores it onto every later stream of that name
    # that does not set its own -- and every badge's channel player is named
    # "paplay", so one stored value governs them all.  On 2026-09-26 a test
    # run of `paplay --volume 1000` stored 0.000004 (-108 dB) for "paplay",
    # and every intercom channel after it carried audio perfectly -- bytes
    # up, bytes down, gate open -- to a badge playing it inaudibly.  An
    # explicit volume beats the stored one (measured: 1040/65536 restored
    # without, 65536 with).
    player_cmds = [
        ["paplay", "--raw", "--rate=16000", "--channels=1",
         "--format=s16le", "--volume=65536", f"--device={SINK}"],
        ["pw-cat", "-p", "--target", SINK,
         "--media-role=communication", "--volume", "1.0",
         "--rate", "16000", "--channels", "1", "--format", "s16", "-"],
    ]
    # Per badge: with two listeners the lines would otherwise interleave in one
    # file with nothing saying which badge's player wrote them.
    pwcat_log_path = os.path.join(
        LOG_DIR, f"pwcat_{BADGE_MAC.replace(':', '_')}.log")

    def _pump_player_output(pipe):
        # Drain player output to pwcat.log via transient opens — handing the
        # child a file handle would keep the log locked (unreadable to other
        # processes when the dir is served over sshfs) for the child's whole
        # lifetime. Thread exits on player EOF.
        try:
            for line in iter(pipe.readline, b''):
                try:
                    with open(pwcat_log_path, "ab") as f:
                        f.write(line)
                except OSError:
                    pass
        finally:
            try:
                pipe.close()
            except OSError:
                pass

    def _spawn_player(cmd):
        print(f"[listener] channel player: {cmd[0]}")
        p = subprocess.Popen(cmd, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        os.set_blocking(p.stdin.fileno(), False)
        threading.Thread(target=_pump_player_output, args=(p.stdout,),
                         daemon=True).start()
        return p

    player   = _spawn_player(player_cmds[0])
    next_cmd = 1

    # btmon — the PRIMARY close gesture: a single tap (AT+CHUP) or a double
    # tap (AT+BVRA=1).  Neither surfaces on evdev during SCO.
    btmon_pid, btmon_fd = btmon
    own_btmon = btmon_fd is None
    if own_btmon:
        btmon_pid, btmon_fd = _start_btmon()
    btmon_buf = ""
    if btmon_fd is None:
        print("[listener] channel: btmon unavailable — tap close disabled")

    dev = None
    try:
        path = find_badge_input()
        if path:
            dev = evdev.InputDevice(path)   # fresh fd — no stale queued taps
    except OSError:
        dev = None
    if not dev:
        print("[listener] channel: no badge input — tap-to-close unavailable")

    print("[listener] CHANNEL OPEN — single tap to close")

    # Spoken "Channel open." on BOTH badges (Phase 9) -- in a THREAD, because
    # the loop below must start pumping at once: were it to wait, peer audio
    # would queue in the socket while the clip plays and the channel would run
    # late by the clip's length for its whole life.  The uplink goes out as
    # SILENCE until ANNOUNCE_TAIL_S after the clip ends, so the badge's own
    # ring of it cannot reach the server's gate.  play_wav() takes no lock,
    # and PipeWire mixes it with the channel player.
    announce_mute_until = [float("inf")]

    # tap_at: the answering tap, when it landed on a LIVE link (during the
    # hail, or on the link held after it). The badge chirps ~0.5 s after such
    # a tap, and played at once "Channel open." was masked on the answering
    # badge and heard only on the caller's -- found in TOS relay-linux on the
    # badge, 2026-09-26, whose answering path is this one. So it waits the
    # chirp out as every tap-ended sound does; the uplink stays silent
    # meanwhile. 0.0 = nothing to wait for (the caller; a cold tap, since the
    # badge does not chirp on link-up).
    def _announce():
        if tap_at:
            _play_after_tap_chirp(CHANNEL_OPEN_WAV, tap_at, "Channel open.")
        else:
            play_wav(CHANNEL_OPEN_WAV, prime=False)
        announce_mute_until[0] = time.time() + ANNOUNCE_TAIL_S

    threading.Thread(target=_announce, daemon=True).start()
    opened  = time.time()
    closing = False
    close_tap_at = 0.0   # set when a TAP here closes the channel
    buf     = b""
    up_b = down_b = dropped_b = 0
    player_dead = False
    last_beat   = time.time()
    # Uplink LEVEL, in the same unit the server's gate compares against
    # SDK_CHANNEL_GATE (mean |sample| of 16-bit PCM).
    #
    # WHY: computer.py already prints "gate: open N/M chunks, hd-muted N,
    # floor-muted N" — the gate's EFFECT.  But those counts are a function of
    # the level AND the threshold together, so on their own they cannot tell
    # "this mic is hot" from "this threshold is wrong".  Reading the level at
    # the source settles it with two numbers side by side.
    #
    # This matters because the failure it diagnoses is silent: if a badge's
    # mic sits above the gate on room noise, its gate never closes, it holds
    # the channel, and half-duplex then mutes the PEER continuously — which
    # sounds exactly like "the other badge is broken" and is not.
    lvl_sum = 0.0
    lvl_n = 0
    lvl_peak = 0
    lvl_nth = 0
    try:
        while True:
            # Heartbeat: proves the loop is alive and shows audio movement.
            if time.time() - last_beat >= 5:
                _avg = lvl_sum / lvl_n if lvl_n else 0.0
                print(f"[listener] channel: up {up_b//1024}KB "
                      f"down {down_b//1024}KB dropped {dropped_b//1024}KB "
                      f"| mic avg {_avg:.0f} peak {lvl_peak}")
                lvl_sum = 0.0
                lvl_n = 0
                lvl_peak = 0
                last_beat = time.time()
            if not player_dead and player.poll() is not None:
                print(f"[listener] channel: player exited rc={player.returncode} "
                      f"(see log/pwcat.log)")
                if next_cmd < len(player_cmds):
                    player   = _spawn_player(player_cmds[next_cmd])
                    next_cmd += 1
                else:
                    player_dead = True
                    print("[listener] channel: all players failed — peer audio muted")

            fds = [sock]
            if not closing:
                fds.append(ffmpeg.stdout)
            if dev:
                fds.append(dev.fd)
            if btmon_fd is not None:
                fds.append(btmon_fd)
            r, _, _ = select.select(fds, [], [], 0.5)

            # --- close gesture: a tap, single or double (btmon) ---
            if btmon_fd is not None and btmon_fd in r:
                tapped, btmon_buf, alive = _btmon_taps(btmon_fd, btmon_buf)
                if not alive:
                    # Only stop a monitor we own: the cycle's fd is closed
                    # by the cycle, and closing it twice could hit a reused
                    # descriptor number.
                    if own_btmon:
                        _stop_btmon(btmon_pid, btmon_fd)
                    btmon_pid = btmon_fd = None
                    print("[listener] channel: btmon ended — tap close disabled")
                elif (tapped and not closing
                        and time.time() - opened > CHANNEL_TAP_GRACE_S):
                    print("[listener] channel close requested (tap)")
                    closing = True
                    close_tap_at = time.time()
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            # --- close gesture: single tap (kept as secondary; usually
            #     silent during SCO on Linux badges) ---
            if dev and dev.fd in r:
                try:
                    events = list(dev.read())
                except (BlockingIOError, OSError):
                    events = []
                for ev in events:
                    if (ev.type == evdev.ecodes.EV_KEY
                            and ev.code in (200, 201) and ev.value == 1
                            and time.time() - opened > CHANNEL_TAP_GRACE_S
                            and not closing):
                        print("[listener] channel close requested (tap)")
                        closing = True
                        close_tap_at = time.time()
                        try:
                            sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass

            # --- uplink: badge mic -> server ---
            if not closing and ffmpeg.stdout in r:
                data = ffmpeg.stdout.read(4096)
                if data:
                    up_b += len(data)
                    # Level meter: every 8th chunk, every 8th sample within
                    # it.  A fair estimate, not every sample, kept off the
                    # hot path.  (audioop was removed in Python 3.13, so this
                    # is done by hand rather than with audioop.rms.)
                    lvl_nth += 1
                    if lvl_nth % 8 == 0 and len(data) >= 32:
                        view = memoryview(data)[:len(data) & ~1].cast("h")
                        total = count = 0
                        for i in range(0, len(view), 8):
                            v = view[i]
                            v = -v if v < 0 else v
                            total += v
                            count += 1
                            if v > lvl_peak:
                                lvl_peak = v
                        if count:
                            lvl_sum += total / count
                            lvl_n += 1
                    try:
                        # Silence, same length, while "Channel open." plays
                        # and rings -- keeps the stream's timing intact.
                        sock.sendall(data if time.time() >= announce_mute_until[0]
                                     else bytes(len(data)))
                    except OSError:
                        break
                else:
                    # ffmpeg EOF = the SCO capture ended under us.  During
                    # an active SCO link the badge button belongs to HFP
                    # call control (see the mobile Phase 3 finding), so a
                    # tap may never surface as an evdev event — instead the
                    # badge hangs the SCO link up.  Treat that as the close
                    # gesture, mobile-style.
                    print("[listener] channel: uplink ended (badge dropped "
                          "SCO — tap hang-up?) — closing channel")
                    closing = True
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

            # --- downlink: framed peer audio / close signal ---
            if sock in r:
                data = sock.recv(4096)
                if not data:
                    break                    # server closed — channel over
                buf += data
                done = False
                while buf:
                    kind = buf[:1]
                    if kind == b"X":
                        done = True          # closed by the other side
                        break
                    if kind == b"k":
                        buf = buf[1:]
                        continue
                    if kind == b"A":
                        if len(buf) < 3:
                            break            # need the length header
                        size = int.from_bytes(buf[1:3], "big")
                        if len(buf) < 3 + size:
                            break            # incomplete frame
                        payload, buf = buf[3:3 + size], buf[3 + size:]
                        down_b += len(payload)
                        if not player_dead:
                            # Non-blocking raw write; drop under backpressure
                            # (a full pipe must NEVER stall this loop).
                            try:
                                n = os.write(player.stdin.fileno(), payload)
                                if n < len(payload):
                                    dropped_b += len(payload) - n
                            except BlockingIOError:
                                dropped_b += len(payload)
                            except OSError:
                                pass         # player died; poll() logs it
                        continue
                    print(f"[listener] channel: unexpected byte {kind!r}")
                    done = True
                    break
                if done:
                    break
    finally:
        if dev:
            try:
                dev.close()
            except Exception:
                pass
        if own_btmon:
            _stop_btmon(btmon_pid, btmon_fd)
        try:
            player.stdin.close()
        except OSError:
            pass
        terminate_ffmpeg(player)
    print(f"[listener] CHANNEL CLOSED (up {up_b//1024}KB down {down_b//1024}KB "
          f"dropped {dropped_b//1024}KB)")
    # "Channel closed." (Phase 9); SCO still hot.  On the badge whose TAP
    # closed the channel, the badge's own hang-up chirp sounds ~0.5 s after the
    # tap and holds the speaker past it -- played at once, the cue was masked
    # there and heard only on the OTHER badge (Captain, PAN, 2026-09-26).  So
    # the tapped side waits the chirp out exactly as a tap-ended command
    # cycle does (_play_after_tap_chirp).  The far side, closed by b'X', has
    # no chirp in the way and plays at once, as before.
    if close_tap_at:
        _play_after_tap_chirp(CHANNEL_CLOSED_WAV, close_tap_at, "Channel closed.")
    else:
        play_wav(CHANNEL_CLOSED_WAV, prime=False)


# ---------------------------------------------------------------------------
# Core tap cycle: establish audio, stream to server, play response
# ---------------------------------------------------------------------------

def _drain_capture(ffmpeg):
    """Keep reading a capture that no longer feeds anything, so the link it
    holds stays live.  The thread ends when ffmpeg does.

    On Linux the capture IS the link (see _ScoHold), and an unread pipe fills
    in ~2 s and blocks ffmpeg.  A tap-ended cycle still has one sound to play
    after the tap -- see _play_after_tap_chirp -- and must not let the link
    go idle during the wait in front of it.
    """
    def pump():
        try:
            while ffmpeg.stdout.read(4096):
                pass
        except Exception:
            pass
    threading.Thread(target=pump, daemon=True).start()


def _play_after_tap_chirp(path, tap_at, label, watch=None):
    """Play a sound in a tap-ended cycle, once the badge's own tap chirp is
    out of the way.

    A tap that ends a recording always lands on a LIVE link, so the badge
    chirps ~0.5 s later and keeps its speaker for a while after -- the same
    collision WARM_CHIRP_WAIT_S settled for reused taps.  Played at once,
    "Cancelled." was never heard and the answer to a command spoken just
    before the tap was clipped to a fragment (Captain, on the badge,
    2026-09-13).  So the swept arrangement is reused unchanged: tap +
    WARM_CHIRP_WAIT_S, the listening prime, then the sound.  Dated from the
    TAP, so a verdict that was slow to arrive waits less, or not at all.

    With `watch` (a spoken answer) a further tap cuts it off: returns that
    tap's time, else 0.0.  btmon's backlog is discarded first -- it holds
    only the tap that ended the recording, which must not cut its own
    answer.  A second tap made during the wait is lost with it, as on TOS.
    """
    wait = tap_at + WARM_CHIRP_WAIT_S - time.time()
    if wait > 0:
        time.sleep(wait)
    print(f"[listener] after the tap chirp: {label} at "
          f"+{(time.time() - tap_at) * 1000:.0f}ms")
    play_silence(PRIME_MS_LISTENING)
    if watch is None:
        play_wav(path, prime=False)
        return 0.0
    _discard_btmon(watch)
    return _play_cuttable(path, watch)


def _finish_tapped_recording(sock, tap_at, watch=None):
    """A tap ended the recording: half-close, and wait up to
    TAP_FINALIZE_WAIT_S for the server's verdict.  Returns (the terminal
    signal byte or None, cut_at): cut_at is the time of a further tap that
    cut the answer off, else 0.0.

    The half-close is the end of utterance the server always sees, so it
    finalizes on the audio it has: a command it recognises still runs, by
    design -- a tap abandons a recording, it does not recall a command.
    A b'v' answer is played here, after the badge's tap chirp.  The caller
    keeps the capture drained until the cycle's last sound has played.
    """
    print("[listener] tap — ending the recording, awaiting the verdict")
    try:
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    deadline = time.time() + TAP_FINALIZE_WAIT_S
    while True:
        remaining = deadline - time.time()
        if remaining <= 0:
            print(f"[listener] no verdict within {TAP_FINALIZE_WAIT_S}s")
            return None, 0.0
        r, _, _ = select.select([sock], [], [], remaining)
        if not r:
            continue
        try:
            sig = sock.recv(1)
        except OSError:
            return None, 0.0
        if not sig:
            return None, 0.0
        if sig == b"k":
            continue
        cut_at = 0.0
        if sig == b"v":
            path = read_voice_payload(sock)
            if path:
                try:
                    cut_at = _play_after_tap_chirp(path, tap_at, "answer", watch)
                finally:
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
        return sig, cut_at


def stream_and_handle_response(reuse=None):
    """Serialized entry point for the tap cycle.

    Holds audio_lock for the whole cycle so a pushed hail (downlink thread)
    can never play over the top of an active recording or response — it
    waits its turn, and vice versa.

    `reuse` is what _sco_hold.claim() returned: the previous cycle's capture
    and btmon, still running, whose SCO link is therefore already up.
    """
    with audio_lock:
        _stream_and_handle_response(reuse)


def _stream_and_handle_response(reuse=None):
    """Full single-tap cycle: SCO setup → chirp → stream → response → teardown.

    Ordered sequence:
      1. ensure_hfp_profile()       re-establish HFP after previous teardown
      2. Start ffmpeg capture        opening SOURCE triggers SCO negotiation
      3. Wait for 44-byte WAV header SCO link confirmed live
      4. Play chirp                  badge speaker signals "I'm listening"
      5. TCP connect to server       send tap byte + WAV header, then PCM
      6. select() loop               forward audio; watch for response signal
      7. Handle signal byte          play ack/nack/voice response
      8. force_sco_teardown()        clean up immediately after last audio --
                                     or, with SCO_HOLD_MS, hand the capture to
                                     _sco_hold and replay the listening chirp
                                     as the ready cue (Phase 11)

    A cycle started from a held link (`reuse`) skips steps 1-3: the capture
    is already running and its link already up.
    """
    reused = reuse is not None
    if reused:
        ffmpeg, wav_header, (btmon_pid, btmon_fd), btmon_buf = reuse
        print("[listener] reusing the held capture; SCO already live")
    else:
        # --- Step 1: re-establish HFP profile ---
        # Fast no-op on first tap (profile already active from transceiver.py).
        # On subsequent taps, restores the profile that force_sco_teardown() disabled.
        ensure_hfp_profile()

        # --- Step 2: start ffmpeg BEFORE playing the chirp ---
        # Opening bluez_input (the badge microphone) triggers SCO negotiation from
        # the capture side, which is more reliable than the output-side path.
        # If we played the chirp first, it would likely route to laptop speakers
        # because the SCO output path hasn't finished negotiating yet.
        _sco_hold.drop("evdev tap", teardown=False)   # an evdev tap means the link was down
        ffmpeg = subprocess.Popen(
            ["ffmpeg", "-f", "pulse", "-i", SOURCE,
             "-ar", "16000", "-ac", "1", "-f", "wav",
             "-loglevel", "quiet", "pipe:1"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )

        # --- Step 3: wait for the 44-byte WAV header ---
        # ffmpeg writes this header the moment it successfully opens bluez_input.
        # Its arrival means the SCO input path is live and pw-play will route to
        # the badge.  If ffmpeg exits early (badge disconnected), read() returns b""
        # and we fall through with an empty wav_header; the pipeline still runs
        # but the chirp may not route to the badge.
        wav_header = b""
        while len(wav_header) < 44:
            chunk = ffmpeg.stdout.read(44 - len(wav_header))
            if not chunk:
                break
            wav_header += chunk

    # --- Step 3b: start watching for taps, BEFORE the chirp ---
    # The link is live from here, and a tap on a live link is AT+CHUP on
    # btmon, never a key event.  btmon used to start after the chirp (step 5b
    # until 2026-09-13), so a tap in between -- measured on TOS hardware at
    # +749 and +744 ms, well inside this stretch -- was seen by nobody.
    # TAP_CANCEL_GUARD_S keeps the tap that started this cycle from ending it.
    # A reused cycle already has the hold's btmon, still running.
    if not reused:
        btmon_pid, btmon_fd = (None, None) if game_mode.is_set() else _start_btmon()
        btmon_buf = ""
    btmon_started = time.time()
    tap_ended = False
    tap_at = 0.0
    answer_cut = False   # a tap cut the spoken answer off; the cycle ends as a cancel

    # --- Step 4: play the listening chirp ---
    # SCO is confirmed live on the INPUT side; the output side may still be
    # negotiating, which is what PRIME_MS_LISTENING covers.  Note that the
    # chirp's own leading silence counts toward that protection -- see the
    # constant's definition before changing it or the asset.
    #
    # SKIPPED IN GAME MODE, and this is the larger of the two chirp savings.
    # "Listening" is a promise the mode does not keep: nothing is listened to,
    # the tap IS the click. play_wav() blocks on pw-play until the sound has
    # finished, so the chirp is not just wrong, it is dead time sitting between
    # the tap and the click.
    #
    # SKIPPED WHEN THIS TAP ANSWERS A HAIL (Phase 9).  The server will reply
    # b'O' and the channel announces itself with "Channel open."; a
    # "listening" first would promise a command that is not coming.  The tap
    # consumes the pending mark either way.
    answering = time.time() < hail_pending["until"]
    hail_pending["until"] = 0.0
    if answering:
        print("[listener] answering hail -- no listening chirp")
    elif not game_mode.is_set():
        # TIMED, AND PRINTED EITHER WAY (2026-09-13). On a REUSED cycle the
        # Captain reported hearing the badge's own tap chirp and no
        # "Listening." at all, and nothing in the log could say whether the
        # clip had been played -- pw-play's own result is discarded here. A
        # figure near zero means it bailed; ~830 ms (160 ms prime + a 671 ms
        # clip) means it ran and the question is acoustic, not logical.
        _t_chirp = time.time()
        if reused:
            # Wait out the badge's own tap chirp -- see WARM_CHIRP_WAIT_S. The
            # recording is already live throughout, so this delays the CUE and
            # nothing else; a word spoken during the wait is still captured.
            time.sleep(WARM_CHIRP_WAIT_S)
        play_silence(PRIME_MS_LISTENING)
        play_wav(LISTENING_WAV, prime=False)
        print(f"[listener] listening chirp: {(time.time() - _t_chirp) * 1000:.0f}ms "
              f"({'reused link, after a ' + str(WARM_CHIRP_WAIT_S) + 's wait' if reused else 'cold link'})")

    # --- Step 5: connect to server ---
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(RECORD_MAX_S + 5)
    try:
        sock.connect((SERVER_HOST, SERVER_PORT))
        # 18-byte handshake: tap-type byte + our badge MAC (17 ASCII chars,
        # colon-separated).  The MAC keys the session on the server so
        # multiple badges on multiple transceivers can be told apart — same
        # dialect as the full maincomputer protocol.  See sdk/INTERCOM.md.
        sock.sendall(b"1" + BADGE_MAC.encode("ascii"))
        if wav_header:
            sock.sendall(wav_header)    # forward buffered WAV header (server discards it)
        print("[listener] transmitting — speak now")
    except OSError as e:
        print(f"[listener] cannot reach server {SERVER_HOST}:{SERVER_PORT} — "
              f"is computer.py running there? ({e})")
        sock.close()
        # REAP IT, don't just signal it. A bare terminate() returns immediately
        # and ffmpeg can still hold bluez_input for tens of milliseconds after
        # SIGTERM. This path RETURNS without tearing SCO down, so a lingering
        # capture is still open when the next tap starts its own ffmpeg on the
        # same source -- two consumers on one SCO link, which is a documented
        # way to produce corrupted-packet floods. The finally block below
        # already reaps properly; this early exit did not.
        terminate_ffmpeg(ffmpeg)
        if reused:
            _stop_btmon(btmon_pid, btmon_fd)   # the hold's btmon came with the capture
        return

    # --- Step 6: select() loop — stream audio and watch for server response ---
    #
    # select() lets us watch two file descriptors simultaneously without
    # blocking on either:
    #   ffmpeg.stdout — new PCM audio chunks to forward to the server
    #   sock          — the server's signal byte (arrives when it has a result)
    #
    # CRITICAL ORDER: always check `sock` before reading from `ffmpeg.stdout`.
    # The server closes the connection immediately after sending the signal byte.
    # If we try to send another audio chunk first, we get BrokenPipeError and
    # miss the signal.  select() tells us which fd is readable — check sock first.
    signal_byte = None
    deadline = time.time() + RECORD_MAX_S
    try:
        while time.time() < deadline:
            fds = [ffmpeg.stdout, sock]
            if btmon_fd is not None:
                fds.append(btmon_fd)
            r, _, _ = select.select(fds, [], [], 0.5)

            if sock in r:
                sig = sock.recv(1)
                if not sig:
                    break   # server closed without sending a signal byte
                if sig == b"k":
                    # Keepalive: the server is holding this session open
                    # past the normal window (hail capture, or the pending-
                    # answer hold while the hailed badge decides).  Slide
                    # the recording deadline and keep streaming — the next
                    # non-keepalive byte is still the terminal signal.
                    deadline = time.time() + RECORD_MAX_S
                    continue
                if sig == b"V":
                    # NON-TERMINAL voice (voice onboarding, 2026-09-26): say
                    # this, then keep listening -- the wearer answers without
                    # a new tap.  The mic stays open (the capture IS the
                    # link), but what it hears while the prompt plays, and
                    # for ANNOUNCE_TAIL_S after while the room rings, is the
                    # badge's own question: it is read and thrown away, never
                    # sent, so it cannot be heard as the answer.  Same framing
                    # as b'v'.
                    path = read_voice_payload(sock)
                    if path:
                        stop_discard = threading.Event()

                        def _discard_mic():
                            while not stop_discard.is_set():
                                try:
                                    if not ffmpeg.stdout.read(4096):
                                        break
                                except Exception:
                                    break

                        discarder = threading.Thread(target=_discard_mic, daemon=True)
                        discarder.start()
                        try:
                            print("[listener] prompt — playing, then listening")
                            play_wav(path, prime=False)
                            time.sleep(ANNOUNCE_TAIL_S)
                        finally:
                            stop_discard.set()
                            discarder.join(timeout=1)
                            try:
                                os.unlink(path)
                            except OSError:
                                pass
                    deadline = time.time() + RECORD_MAX_S
                    continue
                if sig == b"O":
                    # Answered hail — this socket becomes the live intercom.
                    # No SHUT_WR: the uplink keeps flowing inside the channel.
                    signal_byte = sig
                    # An answering tap on a live link chirps; its time is the
                    # tap clock (the cut, or the held-link tap).
                    run_channel(sock, ffmpeg, (btmon_pid, btmon_fd),
                                tap_at=(_tap_clock["last"]
                                        if answering and reused else 0.0))
                    break
                signal_byte = sig
                # Half-close our send side right away: the signal byte means
                # the server is done listening, and we will send no more
                # audio.  This delivers a FIN so the server's drain-before-
                # close loop (see computer.py drain_connection) hits EOF
                # immediately instead of waiting out a timeout.  Receiving
                # (the voice WAV below) still works on a half-closed socket.
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
                if sig == b"v":
                    # Read and play the voice WAV; a tap during it cuts it off.
                    watch = {"fd": btmon_fd, "buf": btmon_buf}
                    cut_at = receive_voice_response(sock, watch)
                    btmon_buf = watch["buf"]
                    if watch.get("dead"):
                        _stop_btmon(btmon_pid, btmon_fd)
                        btmon_pid = btmon_fd = None
                    if cut_at:
                        answer_cut = tap_ended = True
                        tap_at = cut_at
                        _drain_capture(ffmpeg)   # the link outlives the cut by one sound
                break   # done regardless of signal type

            # Checked AFTER the socket, so a verdict already waiting wins.
            if btmon_fd is not None and btmon_fd in r:
                tapped, btmon_buf, alive = _btmon_taps(btmon_fd, btmon_buf)
                if not alive:
                    _stop_btmon(btmon_pid, btmon_fd)
                    btmon_pid = btmon_fd = None
                    print("[listener] btmon ended — tap-to-end unavailable this cycle")
                elif tapped:
                    if time.time() - btmon_started < TAP_CANCEL_GUARD_S:
                        print("[listener] tap IGNORED — within "
                              f"{TAP_CANCEL_GUARD_S}s of the cycle starting, read "
                              f"as the tap that started it")
                        continue
                    tap_ended = True
                    tap_at = time.time()
                    _drain_capture(ffmpeg)   # the link outlives the tap by one sound
                    watch = {"fd": btmon_fd, "buf": btmon_buf}
                    signal_byte, cut_at = _finish_tapped_recording(sock, tap_at, watch)
                    btmon_buf = watch["buf"]
                    if watch.get("dead"):
                        _stop_btmon(btmon_pid, btmon_fd)
                        btmon_pid = btmon_fd = None
                    if cut_at:
                        answer_cut = True
                        tap_at = cut_at
                    break

            if ffmpeg.stdout in r:
                data = ffmpeg.stdout.read(4096)
                if not data:
                    break   # ffmpeg ended (badge disconnected or capture device lost)
                try:
                    sock.sendall(data)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    # Server may have sent the signal byte and closed just as we
                    # were sending another chunk.  Make one final recv attempt.
                    try:
                        sock.settimeout(2)
                        sig = sock.recv(1)
                        if sig:
                            signal_byte = sig
                            if sig == b"v":
                                watch = {"fd": btmon_fd, "buf": btmon_buf}
                                cut_at = receive_voice_response(sock, watch)
                                btmon_buf = watch["buf"]
                                if watch.get("dead"):
                                    _stop_btmon(btmon_pid, btmon_fd)
                                    btmon_pid = btmon_fd = None
                                if cut_at:
                                    answer_cut = tap_ended = True
                                    tap_at = cut_at
                                    _drain_capture(ffmpeg)
                    except OSError:
                        pass
                    break

    except BaseException:
        if tap_ended:
            terminate_ffmpeg(ffmpeg)   # the drained capture must not outlive a failed cycle
        raise
    finally:
        # HOLD OR REAP, decided once, here, before the confirmation plays.
        #
        # Hold: the capture and btmon go to _sco_hold NOW, so the pipe is
        # drained while the chirps below play (an unread pipe fills in ~2 s
        # and a blocked ffmpeg drops the link); step 8 then plays the ready
        # cue instead of tearing down.  Only with a verdict (a server that
        # never answered gets the teardown, as before), only outside Game
        # Mode (its cue IS the teardown chirp), and only with a live btmon --
        # a held link emits no key events, so without btmon the badge would
        # be deaf for the whole linger.  A tap-ended cycle never holds -- a
        # cancel usually means the user is going elsewhere (TOS ruling,
        # 2026-09-13) -- but its capture is kept, drained, until step 7's
        # sound has played, and reaped just after it.
        #
        # Reap otherwise: ffmpeg.terminate() sends SIGTERM, escalated to
        # SIGKILL if it doesn't exit within 0.5 s.
        holding = (SCO_HOLD_MS > 0 and signal_byte is not None
                   and not game_mode.is_set() and btmon_fd is not None
                   and not tap_ended and ffmpeg.poll() is None)
        if holding:
            _sco_hold.begin(ffmpeg, wav_header, (btmon_pid, btmon_fd), btmon_buf)
        else:
            if not tap_ended:
                terminate_ffmpeg(ffmpeg)
            _stop_btmon(btmon_pid, btmon_fd)
        sock.close()

    # --- Step 7: play ack/nack, or nothing if voice response was already played ---
    if tap_ended:
        # After the badge's tap chirp, then reap the capture that was kept
        # drained for it -- reaped even if playing fails, since a stranded
        # capture on bluez_input is a second consumer on the next cycle's link.
        try:
            if answer_cut or signal_byte in (None, b"f", b"C"):
                # a tap ended it and nothing came of it, or cut its answer
                # off — "Cancelled."
                _play_after_tap_chirp(CANCELLED_WAV, tap_at, "cancelled.wav")
            elif signal_byte == b"c":
                _play_after_tap_chirp(ACK_WAV, tap_at, "ack")
        finally:
            terminate_ffmpeg(ffmpeg)
    elif signal_byte == b"c":
        play_wav(ACK_WAV)       # command matched and executed — success chirp
    elif signal_byte == b"g":
        # Game Mode click. Deliberately SILENT: fall straight through to the
        # teardown below, which is the fastest exit this cycle has.
        #
        # The chirp is not merely skipped to save a sound — play_wav() blocks
        # on pw-play, so the ack chirp holds SCO up for its whole duration and
        # delays the teardown behind it. Dropping it moves the teardown to the
        # instant the click is confirmed, and the badge's OWN hardware chirp as
        # the SCO link drops becomes the feedback (Captain, 2026-08-23:
        # "latency is everything").
        pass
    elif signal_byte == b"f":
        play_wav(NACK_WAV)      # no phrase matched — failure chirp
    elif signal_byte == b"C":
        # The server cancelled this tap (2026-10-04, TOS parity): it was meant
        # to answer a hail to a shared location that another badge answered
        # first. "Cancelled.", as for any cancel -- after the badge's own chirp
        # if the tap landed on a live link (it chirps ~0.5 s later).
        print("[listener] cancelled by the server (hail answered elsewhere)")
        if reused:
            _play_after_tap_chirp(CANCELLED_WAV, _tap_clock["last"], "cancelled.wav")
        else:
            play_wav(CANCELLED_WAV)
    elif signal_byte == b"v":
        pass                    # voice response already played in receive_voice_response()
    elif signal_byte == b"O":
        pass                    # channel ran to completion; "Channel closed." already played
    else:
        print(f"[listener] no/unknown signal byte: {signal_byte!r}")

    # --- Step 8: event-driven SCO teardown, or the ready cue on a held link ---
    # play_wav() uses subprocess.run(), which blocks until pw-play exits.
    # That exit IS the "last audio frame left the pipeline" event — no timer
    # needed.  Tearing down here is instantaneous and cannot be premature.
    #
    # Held (Phase 11): nothing is torn down, and nothing is played -- see the
    # READY_WAV gravestone above for the two cues that were tried here and
    # why neither survived contact with the badge.
    if not holding:
        force_sco_teardown()
    # The instant another tap can be acted on.  "waiting for tap..." is the
    # main loop reopening the input device, which with a held link is neither
    # when readiness begins nor the path the next tap takes.
    print(f"[listener] READY for the next tap "
          f"({'held link' if holding else 'link down'})")


# ---------------------------------------------------------------------------
# Main loop
# ---------------------------------------------------------------------------

def main():
    print(f"[listener] badge={BADGE_MAC}  server={SERVER_HOST}:{SERVER_PORT}")
    print(f"[listener] source={SOURCE}")
    print(f"[listener] sink={SINK}")
    if BADGE_ADAPTER:
        print(f"[listener] adapter={BADGE_ADAPTER} ({BADGE_HCI or 'hci unknown'})")
    else:
        print("[listener] WARNING: no BADGE_ADAPTER -- tap node and btmon are "
              "unscoped. Fine with one badge on this host, wrong with two.")

    # Play the badge-online sound (cold SCO start via play_wav_cold).
    # This confirms audio is routing to the badge before we wait for the server.
    with audio_lock, host_announce_turn():
        play_wav_cold(BADGE_ONLINE_WAV)

    # Establish the persistent downlink (background thread).  It plays
    # maincomputeronline.wav on every successful (re)connect and services
    # server-pushed audio for the life of the session.  The badge should
    # not appear ready before there is a server, so wait for the first
    # connect here before accepting taps.
    threading.Thread(target=downlink_loop, daemon=True).start()
    threading.Thread(target=health_watch, daemon=True).start()
    print(f"[listener] waiting for downlink to {SERVER_HOST}:{SERVER_PORT} — "
          f"start computer.py on that host if it isn't running...")
    downlink_up.wait()
    print(f"[listener] tap badge once → chirp → speak a command")

    last_path = None

    while True:
        # Re-discover the badge input device each iteration.  The /dev/input/
        # path can change on Bluetooth reconnection, so we look it up fresh.
        path = find_badge_input()
        if not path:
            if last_path:
                print("[listener] badge input lost, searching...")
                last_path = None
            time.sleep(0.5)
            continue
        if path != last_path:
            print(f"[listener] badge input at {path}, waiting for tap...")
            last_path = path

        try:
            dev = evdev.InputDevice(path)
        except OSError:
            time.sleep(0.5)
            continue

        print("[listener] waiting for tap...")
        try:
            while True:
                # select() on dev.fd avoids busy-polling and allows a clean
                # exit path if the badge disconnects (OSError on read).
                # 0.5 s timeout keeps the outer loop responsive to reconnects.
                #
                # While the link is HELD (Phase 11) a tap is AT+CHUP on the
                # hold's btmon and no key event at all, so that fd is watched
                # here too, on this same thread.
                hold_fd = _sco_hold.watch_fd()
                fds = [dev.fd, _answer_r] + ([hold_fd] if hold_fd is not None else [])
                r, _, _ = select.select(fds, [], [], 0.5)
                if not r:
                    continue   # no events in 0.5 s — loop back to select

                if _answer_r in r:
                    # The downlink saw a tap during a prewarmed hail (Phase
                    # 13) and left the live link in the hold.  Answer on it.
                    try:
                        while os.read(_answer_r, 64):
                            pass
                    except BlockingIOError:
                        pass
                    reuse = _sco_hold.claim()
                    print("[listener] answering the hail"
                          + (" on the live link" if reuse else " (link gone, full path)"))
                    stream_and_handle_response(reuse)
                    break      # close and reopen the device, as after any cycle

                if hold_fd is not None and hold_fd in r:
                    tapped, alive = _sco_hold.poll_taps()
                    if not alive:
                        # btmon died under the hold: without it a held link
                        # is deaf, so give the link up and go back to evdev.
                        _sco_hold.drop("btmon ended")
                        continue
                    if not tapped:
                        continue
                    if time.time() - _sco_hold.began < HOLD_TAP_GUARD_S:
                        print(f"[listener] tap IGNORED — within {HOLD_TAP_GUARD_S}s of "
                              f"the hold starting, read as a bounce of the tap that "
                              f"ended the cycle")
                        continue
                    reuse = _sco_hold.claim()
                    if reuse is None:
                        print("[listener] tap on a hold that has gone — taking the "
                              "full path on the next key event")
                        continue
                    _tap_clock["last"] = time.time()
                    print("[listener] tap (held link)")
                    stream_and_handle_response(reuse)
                    break      # close and reopen the device, as after any cycle

                try:
                    events = list(dev.read())
                except BlockingIOError:
                    events = []

                for ev in events:
                    # EV_KEY with value 1 = key-down event (key pressed).
                    # The badge single-tap fires keycode 200 or 201 (KEY_PAUSECD)
                    # depending on firmware.  We accept both.
                    if (ev.type == evdev.ecodes.EV_KEY
                            and ev.code in (200, 201)
                            and ev.value == 1):
                        # Say so rather than dropping it silently: a tap that
                        # produces nothing is indistinguishable from a dead
                        # badge, which is the whole complaint behind the tap
                        # windows this guards.
                        blocked = tap_blocked_reason()
                        if blocked:
                            print(f"[listener] tap IGNORED — {blocked}")
                            continue
                        _tap_clock["last"] = time.time()
                        print("[listener] tap")
                        stream_and_handle_response()
                        # NOTE: we do NOT reset last_tap back to 0 here.
                        # The device is closed and reopened after each tap
                        # cycle (see dev.close() in the finally block below).
                        # Closing and reopening flushes the kernel event queue,
                        # discarding any spurious re-fire events that SCO
                        # teardown can trigger.  Resetting the clock here would
                        # add a needless 2 s blackout after audio playback ends.
                        break

                else:
                    # Python for-else: the `else` clause runs only when the
                    # for loop exhausted its iterator without hitting `break`.
                    # Here that means: no tap event in this batch of events.
                    # Continue the outer while loop to wait for more events.
                    continue

                # A tap was found and handled — break out of the inner while
                # loop so we close and reopen the device (flush the queue).
                break

        except OSError as e:
            print(f"[listener] input device error: {e}; reopening")
        finally:
            # Close the device on every exit from the inner loop: normal tap,
            # error, or device disconnect.  This flushes the kernel event
            # queue so stale events don't trigger a false tap next cycle.
            try:
                dev.close()
            except Exception:
                pass


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[listener] shutting down")
