"""Generate the bundled default alert sound (default_alert.wav).

A short two-tone rising chime (G5 -> C6) with soft attack/decay envelopes —
attention-grabbing but not harsh. Pure synthesized sine waves, so the sound is
original (no licensing concerns) and can be regenerated or tweaked anytime:

    python app/assets/generate_default_sound.py

Writes default_alert.wav next to this script (44.1 kHz, 16-bit, mono).
"""
import array
import math
import os
import wave

SAMPLE_RATE = 44100
PEAK = 0.55          # ~ -5 dBFS: clearly audible, not startling

# (frequency Hz, duration seconds) — rising two-tone "ding-dong" alert
TONES = [
    (783.99, 0.16),    # G5
    (1046.50, 0.42),   # C6
]
GAP = 0.03             # short silence between tones
TAIL = 0.10            # silence at the end


def _envelope(i: int, n: int) -> float:
    """Soft attack (10% of tone) + exponential decay to avoid clicks."""
    attack = max(1, int(0.10 * n))
    if i < attack:
        return i / attack
    t = (i - attack) / max(1, n - attack)
    return math.exp(-4.0 * t)          # decays to ~2% by tone end


def generate() -> bytes:
    samples = array.array("h")
    for freq, dur in TONES:
        n = int(SAMPLE_RATE * dur)
        for i in range(n):
            v = math.sin(2 * math.pi * freq * i / SAMPLE_RATE)
            v *= _envelope(i, n)
            samples.append(int(v * PEAK * 32767))
        gap = int(SAMPLE_RATE * GAP)
        samples.extend([0] * gap)
    samples.extend([0] * int(SAMPLE_RATE * TAIL))
    return samples.tobytes()


def main() -> None:
    out = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                       "default_alert.wav")
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SAMPLE_RATE)
        w.writeframes(generate())
    print(f"wrote {out} ({os.path.getsize(out)} bytes)")


if __name__ == "__main__":
    main()