#!/usr/bin/env python3
"""Offline wake-word listener for phone-agent-kit.

Records 16 kHz, 16-bit, mono audio with `parec` (PulseAudio), spots a phrase
such as "hey claude" with a small sherpa-onnx keyword-spotting model running on
the phone's CPU, and runs a command when it hears it. Nothing leaves the phone.

  python3 listen.py --model-dir DIR --phrase "hey claude" --on-detect "phone-wake open"

  python3 listen.py --model-dir DIR --phrase "light up" --test-wav test.wav
  python3 listen.py --model-dir DIR --phrase "hey claude" --print-tokens
"""
from __future__ import annotations

import argparse
import array
import contextlib
import re
import shlex
import signal
import struct
import subprocess
import sys
import tempfile
import time
import wave
from pathlib import Path

RATE = 16000
CHUNK = RATE // 10  # 0.1 s of samples
UNK_PENALTY = 10.0


# ---------- phrase -> model tokens (SentencePiece unigram, no extra libraries) ----------

def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = value = 0
    while True:
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if b < 0x80:
            return value, i
        shift += 7


def _fields(buf: bytes):
    """Yield (field, wire_type, value) from a protobuf message."""
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        field, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 1:
            value, i = buf[i:i + 8], i + 8
        elif wire == 2:
            size, i = _varint(buf, i)
            value, i = buf[i:i + size], i + size
        elif wire == 5:
            value, i = buf[i:i + 4], i + 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield field, wire, value


def load_pieces(bpe_model: Path) -> dict[str, float]:
    """Read normal pieces and scores from a SentencePiece .model file."""
    pieces = {}
    for field, wire, msg in _fields(bpe_model.read_bytes()):
        if field != 1 or wire != 2:
            continue
        piece, score, kind = "", 0.0, 1
        for f, _, v in _fields(msg):
            if f == 1:
                piece = v.decode("utf-8")
            elif f == 2:
                score = struct.unpack("<f", v)[0]
            elif f == 3:
                kind = v
        if kind == 1:
            pieces[piece] = score
    return pieces


def encode(text: str, pieces: dict[str, float]) -> list[str]:
    """Best-scoring split of text into pieces (Viterbi), like SentencePiece unigram."""
    s = "".join("▁" + w for w in re.sub(r"[^A-Z' ]", " ", text.upper()).split())
    if not s:
        raise ValueError("the phrase has no letters")
    floor = min(pieces.values()) - UNK_PENALTY
    longest = max(map(len, pieces))
    best = [(0.0, 0)] + [(float("-inf"), 0)] * len(s)
    for end in range(1, len(s) + 1):
        for start in range(max(0, end - longest), end):
            piece = s[start:end]
            score = pieces.get(piece, floor if end - start == 1 else None)
            if score is not None and best[start][0] + score > best[end][0]:
                best[end] = (best[start][0] + score, start)
    out, end = [], len(s)
    while end:
        start = best[end][1]
        out.append(s[start:end])
        end = start
    return out[::-1]


# ---------- spotting ----------

def build_spotter(model_dir: Path, phrase: str, args) -> tuple[object, list[str]]:
    import sherpa_onnx  # imported late so --print-tokens works without it

    def pick(prefix: str) -> str:
        files = sorted(model_dir.glob(f"{prefix}-*.int8.onnx")) or sorted(model_dir.glob(f"{prefix}-*.onnx"))
        if not files:
            sys.exit(f"No {prefix} model in {model_dir}")
        return str(files[0])

    tokens = encode(phrase, load_pieces(model_dir / "bpe.model"))
    vocab = {line.split()[0] for line in (model_dir / "tokens.txt").read_text().splitlines() if line.strip()}
    missing = [t for t in tokens if t not in vocab]
    if missing:
        sys.exit(f"The model can't spell {missing}; try another phrase.")
    tag = re.sub(r"\W+", "_", phrase.strip().upper())
    with tempfile.TemporaryDirectory() as tmp:
        keywords = Path(tmp, "keywords.txt")
        keywords.write_text(f"{' '.join(tokens)} :{args.boost} #{args.threshold} @{tag}\n")
        spotter = sherpa_onnx.KeywordSpotter(
            tokens=str(model_dir / "tokens.txt"),
            encoder=pick("encoder"), decoder=pick("decoder"), joiner=pick("joiner"),
            keywords_file=str(keywords), num_threads=args.threads, provider="cpu",
        )
    return spotter, tokens


def to_floats(raw: bytes) -> list[float]:
    samples = array.array("h")
    samples.frombytes(raw[: len(raw) // 2 * 2])
    if sys.byteorder == "big":
        samples.byteswap()
    return [x / 32768.0 for x in samples]


def spot(spotter, chunks, on_hit) -> int:
    stream, hits = spotter.create_stream(), 0
    for raw in chunks:
        stream.accept_waveform(RATE, to_floats(raw))
        while spotter.is_ready(stream):
            spotter.decode_stream(stream)
            if spotter.get_result(stream):
                hits += 1
                spotter.reset_stream(stream)
                on_hit()
    return hits


def read_chunks(stream):
    while raw := stream.read(CHUNK * 2):
        yield raw


def _pactl_suspend(on: bool) -> None:
    """Have PulseAudio let go of (or take back) Android's recorder, not only stop our own stream."""
    with contextlib.suppress(OSError):
        subprocess.run(["pactl", "suspend-source", "@DEFAULT_SOURCE@", str(int(on))],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)


def mic_chunks(rec_cmd: str, guard=None):
    """Audio from the recorder; restarts it if it stops, gives up after 5 quick failures.

    With a guard, it stops recording while another app or a call needs the microphone, and goes on after.
    """
    failures = 0
    while failures < 5:
        if guard and guard.reason:
            print(f"{time.strftime('%H:%M:%S')} paused: {guard.reason}", file=sys.stderr, flush=True)
            _pactl_suspend(True)
            guard.wait_free()
            _pactl_suspend(False)
            print(f"{time.strftime('%H:%M:%S')} listening again", file=sys.stderr, flush=True)
        started = time.monotonic()
        rec = subprocess.Popen(shlex.split(rec_cmd), stdout=subprocess.PIPE)
        try:
            for raw in read_chunks(rec.stdout):
                yield raw
                if guard and guard.reason:
                    break
        finally:
            rec.terminate()
            rec.wait()
            rec.stdout.close()
        if guard and guard.reason:
            continue  # we let go on purpose
        failures = failures + 1 if time.monotonic() - started < 30 else 0
        print(f"Recorder stopped (exit {rec.returncode}); restarting.", file=sys.stderr, flush=True)
        time.sleep(2 * failures)
    sys.exit("The microphone keeps failing. Check: phone-wake status")


def wav_chunks(path: Path):
    with wave.open(str(path)) as w:
        if (w.getframerate(), w.getsampwidth(), w.getnchannels()) != (RATE, 2, 1):
            sys.exit("Test WAV must be 16 kHz, 16-bit, mono.")
        while raw := w.readframes(CHUNK):
            yield raw
    yield bytes(RATE)  # half a second of silence to flush the last word


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--model-dir", type=Path, required=True)
    p.add_argument("--phrase", default="hey claude")
    p.add_argument("--threshold", type=float, default=0.2, help="higher = fewer false wakes (0-1)")
    p.add_argument("--boost", type=float, default=2.0, help="higher = easier to trigger")
    p.add_argument("--threads", type=int, default=1)
    p.add_argument("--cooldown", type=float, default=5.0, help="seconds to ignore after a wake")
    p.add_argument("--on-detect", help="shell command to run when the phrase is heard")
    p.add_argument("--rec-cmd", default="parec --raw --rate=16000 --channels=1 --format=s16le --latency-msec=100",
                   help="command that writes raw 16 kHz s16le mono audio to stdout")
    p.add_argument("--mic-share", action="store_true",
                   help="let go of the microphone while another app records or a call is on (needs adb)")
    p.add_argument("--mic-ignore", default="", help="packages that may record without pausing, comma-separated")
    p.add_argument("--stdin", action="store_true", help="read raw audio from stdin instead of recording")
    p.add_argument("--test-wav", type=Path, help="spot in a WAV file instead of the microphone")
    p.add_argument("--print-tokens", action="store_true", help="show how the phrase is spelled and exit")
    args = p.parse_args()

    if args.print_tokens:
        print(" ".join(encode(args.phrase, load_pieces(args.model_dir / "bpe.model"))))
        return

    spotter, tokens = build_spotter(args.model_dir, args.phrase, args)
    last = 0.0

    def on_hit() -> None:
        nonlocal last
        now = time.monotonic()
        if now - last < args.cooldown:
            return
        last = now
        print(f"{time.strftime('%H:%M:%S')} heard: {args.phrase}", flush=True)
        if args.on_detect:
            subprocess.Popen(args.on_detect, shell=True)  # the owner's own command, from their config

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))  # so the recorder is stopped too
    if args.test_wav:
        source = wav_chunks(args.test_wav)
    elif args.stdin:
        source = read_chunks(sys.stdin.buffer)
    else:
        guard = None
        if args.mic_share:
            from android import MicGuard  # next to this file
            guard = MicGuard(frozenset(filter(None, args.mic_ignore.split(","))),
                             log=lambda m: print(m, file=sys.stderr, flush=True))
        source = mic_chunks(args.rec_cmd, guard)
    print(f"Listening for '{args.phrase}' ({' '.join(tokens)})", file=sys.stderr, flush=True)
    hits = spot(spotter, source, on_hit)
    if args.test_wav:
        print(f"hits: {hits}")
        sys.exit(0 if hits else 1)


if __name__ == "__main__":
    main()
