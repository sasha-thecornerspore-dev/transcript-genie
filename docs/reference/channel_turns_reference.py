"""Reference implementation: speaker turns from multichannel courtroom audio.

Not wired into Transcript Genie. It shows the method that corrected a
60-minute, four-microphone hearing: keep the channels, turn each short
frame into a "which microphones are loud" signature, cluster the
signatures, vote per word, smooth, then flag what a person must check.

Inputs
  audio.wav        multichannel WAV (all channels kept, any sample rate)
  pass_a.jsonl     one ASR pass: {"start","end","text","words":[[s,e,w],...]} per line
  pass_b.jsonl     optional second ASR pass (different model or settings)

Usage
  python channel_turns_reference.py audio.wav pass_a.jsonl [pass_b.jsonl]

Requires numpy and soundfile.
"""
from __future__ import annotations

import difflib
import json
import re
import sys

import numpy as np
import soundfile as sf

FRAME_S = 0.10          # frame length for channel energy
LOUD_DB = -44.0         # a frame counts as speech if its loudest channel is above this
SWITCH_PENALTY = 2.2    # log-domain cost of changing speaker between adjacent words
SWITCH_PENALTY_AFTER_PAUSE = 0.6
PAUSE_S = 0.6
EMISSION_FLOOR = 0.10
SILENT_SPEECH_MIN_S = 3.0   # loud audio this long with no words is reported


def frame_db(path: str) -> np.ndarray:
    """(frames, channels) RMS level in dBFS per FRAME_S window."""
    x, sr = sf.read(path, dtype="float32", always_2d=True)
    win = int(sr * FRAME_S)
    n = x.shape[0] // win
    rms = np.sqrt((x[: n * win].reshape(n, win, x.shape[1]) ** 2).mean(axis=1)) + 1e-9
    return 20 * np.log10(rms)


def signatures(db: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Per-frame level of each channel relative to the frame mean, and a loudness mask.

    Subtracting the frame mean removes how loud the talker is and keeps
    where in the room the sound is strongest. Channels bleed into each
    other heavily, so the loudest channel alone is not reliable.
    """
    return db - db.mean(axis=1, keepdims=True), db.max(axis=1) > LOUD_DB


def kmeans(points: np.ndarray, k: int, tries: int = 8, seed: int = 0):
    rng = np.random.default_rng(seed)
    best = None
    for _ in range(tries):
        c = points[rng.choice(len(points), k, replace=False)]
        for _ in range(60):
            d = ((points[:, None, :] - c[None]) ** 2).sum(-1)
            lab = d.argmin(1)
            c2 = np.array([points[lab == j].mean(0) if (lab == j).any() else c[j] for j in range(k)])
            if np.allclose(c, c2, atol=1e-4):
                break
            c = c2
        inertia = d.min(1).sum()
        if best is None or inertia < best[0]:
            best = (inertia, c)
    return best[1]


def load_words(path: str) -> list[tuple[float, float, str]]:
    words = []
    for line in open(path, encoding="utf8"):
        for s, e, w in json.loads(line)["words"]:
            words.append((float(s), float(e), w.strip()))
    return words


def word_votes(words, frame_cluster, loud, k):
    """Share of loud frames under each word that belong to each cluster."""
    votes = np.zeros((len(words), k))
    for i, (s, e, _) in enumerate(words):
        a = max(0, int(s / FRAME_S) - 1)
        b = min(len(frame_cluster), int(np.ceil(e / FRAME_S)) + 1)
        for f in range(a, b):
            if loud[f]:
                votes[i, frame_cluster[f]] += 1
        if votes[i].sum() == 0:
            votes[i] = 1          # no evidence: let the neighbours decide
        votes[i] /= votes[i].sum()
    return votes


def smooth(words, votes):
    """Viterbi over words. Switching speaker is cheap after a pause, costly mid-phrase."""
    k = votes.shape[1]
    log_e = np.log(votes * (1 - EMISSION_FLOOR) + EMISSION_FLOOR / k)
    n = len(words)
    score = np.zeros((n, k))
    back = np.zeros((n, k), int)
    score[0] = log_e[0]
    for i in range(1, n):
        gap = words[i][0] - words[i - 1][1]
        pen = SWITCH_PENALTY_AFTER_PAUSE if gap >= PAUSE_S else SWITCH_PENALTY
        for r in range(k):
            cand = score[i - 1] - np.where(np.arange(k) == r, 0.0, pen)
            back[i, r] = int(cand.argmax())
            score[i, r] = cand.max() + log_e[i, r]
    path = [int(score[-1].argmax())]
    for i in range(n - 1, 0, -1):
        path.append(back[i, path[-1]])
    return path[::-1]


def turns(words, path, votes):
    out = []
    for (s, e, w), c, v in zip(words, path, votes):
        if not out or out[-1]["cluster"] != c:
            out.append({"cluster": c, "start": s, "end": e, "text": w, "conf": [v[c]]})
        else:
            out[-1]["end"] = e
            out[-1]["text"] += " " + w
            out[-1]["conf"].append(v[c])
    for t in out:
        t["conf"] = float(np.mean(t["conf"]))
    return out


def speech_without_text(words, loud):
    """Stretches where the room is loud and the pass has no words: likely dropped speech."""
    covered = np.zeros(len(loud), bool)
    for s, e, _ in words:
        covered[max(0, int(s / FRAME_S) - 5): int(e / FRAME_S) + 5] = True
    gaps, start = [], None
    for f, is_gap in enumerate(loud & ~covered):
        if is_gap and start is None:
            start = f
        elif not is_gap and start is not None:
            if (f - start) * FRAME_S >= SILENT_SPEECH_MIN_S:
                gaps.append((start * FRAME_S, f * FRAME_S))
            start = None
    return gaps


def _norm(w: str) -> str:
    return re.sub(r"[^a-z0-9$']", "", w.lower())


def disagreements(words_a, words_b):
    """Time ranges where two passes differ. These, not word probabilities, drive review."""
    a = [_norm(w) for _, _, w in words_a]
    b = [_norm(w) for _, _, w in words_b]
    out = []
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        t0 = words_a[min(i1, len(words_a) - 1)][0]
        t1 = words_a[min(max(i2 - 1, i1), len(words_a) - 1)][1]
        out.append((t0, t1, " ".join(w for _, _, w in words_a[i1:i2]), " ".join(w for _, _, w in words_b[j1:j2])))
    return out


def clock(t: float) -> str:
    return f"{int(t // 60):02d}:{int(t % 60):02d}"


def main(argv):
    audio, pass_a = argv[1], argv[2]
    pass_b = argv[3] if len(argv) > 3 else None
    db = frame_db(audio)
    sig, loud = signatures(db)
    k = db.shape[1]                       # start with one cluster per microphone
    centroids = kmeans(sig[loud], k)
    frame_cluster = ((sig[:, None, :] - centroids[None]) ** 2).sum(-1).argmin(1)
    words = load_words(pass_a)
    votes = word_votes(words, frame_cluster, loud, k)
    path = smooth(words, votes)
    for t in turns(words, path, votes):
        flag = "" if t["conf"] >= 0.75 else "  <-- check speaker"
        print(f"[{clock(t['start'])}] cluster {t['cluster']} ({t['conf']:.2f}) {t['text'][:110]}{flag}")
    print("\nLoud audio with no words (re-decode without VAD on the active channel):")
    for s, e in speech_without_text(words, loud):
        print(f"  {clock(s)} to {clock(e)}")
    if pass_b:
        print("\nPasses disagree (re-decode these ranges, then show them to the reviewer):")
        for t0, t1, a, b in disagreements(words, load_words(pass_b)):
            print(f"  {clock(t0)}  A: [{a}]  B: [{b}]")


if __name__ == "__main__":
    main(sys.argv)
