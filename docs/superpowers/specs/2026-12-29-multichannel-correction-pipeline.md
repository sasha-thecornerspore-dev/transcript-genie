# Multichannel correction pipeline for Transcript Genie

Proposal, December 29, 2026. Written from one manual correction of a CourtSmart
hearing: 60 minutes, six ten-minute OGG parts, four microphone channels at
12 kHz. No case details are included, so this file can go in the repository.

Code read for this note: `README.md`, `media.py`, `asr.py`, `align.py`.
Not read: `parallel.py`, `diarize.py`, `csx.py`, `court_docx.py`, `server.py`.
Points that depend on the unread files are marked "not confirmed."

## 1. What was wrong in the draft, and where it comes from

| Symptom in the draft | Measured | Cause in the code | Fix |
|---|---|---|---|
| Speaker labels sparse and wrong | 13 role labels for about 118 real turns. 5 named the wrong speaker. The other 8 named the right speaker but landed mid-turn, some mid-sentence. | `align.build_transcript` gives every segment the most recent clerk tag (`bisect_right`). Clerk tags are sparse and trail the speech by several seconds. | Take turns from the microphone channels (section 2). Use clerk tags only to name the channel clusters. |
| Speech missing | Draft 5,302 words; corrected 5,722. About 8% missing, including whole answers. | `asr.py` calls `transcribe(..., vad_filter=True)` with default VAD settings on a mono mix. A quiet talker far from a microphone is cut. | Looser VAD, a "loud audio with no words" detector, and re-decoding those stretches on the active channel with VAD off. |
| Channel information discarded | All four channels were in the source files. | `media._concat_to_wav` passes `-ac 1`. | Keep a multichannel WAV beside the mono one. |
| Repeated and garbled lines | One sentence repeated inside the next speaker's turn; one citation line doubled with noise words. | Not confirmed. Likely previous-text conditioning (the faster-whisper default) or chunk seams in `parallel.py`. | `condition_on_previous_text=False`; overlap chunks and drop duplicate words by timestamp. |
| Terms of art and names wrong | Latin terms, case names, citations, counsel names. | Default model `small`; glossary only if the user passes one. | Second pass with `medium.en`; per-case names list applied after ASR, with a log. |

## 2. The process, step by step

Parameters are the ones that worked on this hearing. Treat them as starting
values.

**Step 0. Keep the audio as recorded.** Concatenate the parts with all
channels at the native rate. From that file make (a) a 16 kHz mono mix with
light level normalization for full ASR passes, and (b) one 16 kHz file per
channel, high-passed at 80 Hz and normalized, for re-decodes.

**Step 1. Channel signatures.** Cut the multichannel audio into 100 ms
frames. Take RMS level in dB per channel. Subtract the frame's mean across
channels. What is left says where in the room the sound is strongest, whoever
is talking and however loudly. A frame counts as speech when its loudest
channel is above -44 dBFS. The loudest channel alone is not reliable: the
channels here were 0.90 to 0.98 correlated because every microphone hears the
whole room.

**Step 2. Cluster the signatures.** K-means on the loud frames, with k equal
to the number of channels. Here k = 4 gave one cluster for the self-represented
party's table, one for the counsel table, and two for the bench. Merge
clusters that are the same place.

**Step 3. Name the clusters.** I named them by hand from who was plainly
speaking in long stretches. The app can do it from the clerk log: for each
speaker tag at time t, vote for the cluster that dominates from t - 12 s to
t + 3 s, because the tag is typed after the person starts. Section and event
tags stay as they are.

**Step 4. Two full ASR passes on the mono mix.** `small.en`, then `medium.en`.
Settings: beam 5, word timestamps, `condition_on_previous_text=False`, VAD
threshold 0.3, minimum silence 300 ms, speech pad 500 ms, glossary as the
initial prompt. On two CPU threads with int8, the passes ran at 0.11 and 0.29
of real time.

**Step 5. Give each word a speaker.** For each word, count the loud frames
under it (one frame of margin each side) by cluster. Smooth with Viterbi over
the word sequence: switching speaker costs 2.2 in log terms between adjacent
words and 0.6 after a gap of 0.6 s or more; emission floor 0.1. A turn is a
run of words with one speaker. This gave 87 to 92 turns before review and 118
after short interjections were restored.

**Step 6. Find what needs a second look.** Do not rely on word probabilities.
Flag:

1. ranges where the two passes disagree (word-level diff on normalized text);
2. loud audio of 3 s or more with no words in the transcript;
3. turns whose speaker vote is below 0.75;
4. stretches where two clusters are loud in the same second (overlap).

**Step 7. Re-decode the flagged ranges.** Windows of 15 to 120 s, `medium.en`,
beam 8, VAD off, `no_speech_threshold` 0.75 to 0.8, on the mix and on each
single channel that was active. This is where the dropped sentences and the
one-word interjections came back. The speaker's own channel was usually the
best reading.

Guard against invented text: one single-channel decode of a quiet stretch
returned a stock video sign-off sentence. Discard clip text from a channel
whose frames in that window are not loud, and keep a blocklist of such
phrases.

**Step 8. Merge.** Take the reading most passes agree on. On a tie, prefer the
speaker's own channel. Keep words that rest on one pass only, and flag them.
Write "[unclear]" where no reading holds. Never fill in words from context.

**Step 9. Normalize names and terms.** Apply a per-case list after ASR:
party and counsel names from the caption and roster, terms of art, and case
names and citations the user supplies. Fuzzy-match on sound, replace, and log
every replacement so a reviewer can undo it. In this run the case names came
from a filed paper that listed them.

**Step 10. Assemble.** Join fragments into sentences and paragraphs. Put a
label at the start of every turn. Show an interruption as its own turn, with
dashes where the first speaker resumes. Mark a silence of ten seconds or more
as "(Pause.)".

**Step 11. Check the result against every pass.** Run a word-level diff of the
final text against each ASR pass and read every difference. Then write a
"passages to check" list with clock time and part-file offset. This hearing
produced 17.

**Step 12. Label honestly.** Square brackets for editorial words. A neutral
label (SPEAKER, COUNSEL) where the speaker could not be told. Keep the draft
certification page.

## 3. One mistake to design against

Before the audio was available, a line with no speaker label was attributed
from context. The channel evidence later showed a different speaker, and the
line read very differently in that person's mouth. Where channel evidence
exists, the app should never assign a speaker from the words alone, and it
should show "speaker not determined" in preference to a guess.

## 4. Proposed changes, highest payoff first

1. **`media.py`**: add `build_multichannel_wav()`; keep the mono file for ASR.
2. **New `channels.py`**: signatures, clustering, word votes, Viterbi.
   `docs/reference/channel_turns_reference.py` is a working version.
3. **`align.py`**: for CourtSmart input, replace the `bisect_right` speaker
   assignment with channel turns. Clerk speaker tags name clusters through the
   look-back window in Step 3.
4. **`asr.py`**: expose VAD settings, beam size and previous-text conditioning;
   add `transcribe_clip(channel, start, end, vad=False)`.
5. **New `verify.py`**: second pass, disagreement finder, loud-audio-no-words
   detector, clip re-decodes, merge, and a `flags` list in `transcript.json`.
6. **`diarize.py`** (ECAPA): run it only inside a cluster that holds more than
   one person, with the count taken from the roster. Two lawyers at one table
   cannot be separated by channel.
7. **Review desk**: a "passages to check" panel; for each flag, the reading
   from every pass; a button to play one channel alone; speaker-confidence
   color on the label.
8. **`court_docx.py`**: label every turn; "(Pause.)"; optional appendix listing
   the passages to check with times.

## 5. Tests to add

- **Synthetic four-channel fixture**: three talkers mixed into the channels at
  different levels, with bleed. Expect turn boundaries within 0.5 s and the
  right role on every turn.
- **Quiet-talker fixture**: one talker 20 dB down. Expect the
  loud-audio-no-words detector to fire and the clip re-decode to recover text.
- **Seam fixture**: a sentence that straddles a chunk boundary. Expect no
  duplicated words.
- **Tag-lag fixture**: speaker tags placed 5 to 10 s after each speaker
  starts. Expect correct cluster names.
- **Silence fixture**: a silent channel. Expect no text from it.

## 6. Limits

- Nobody listened to the audio in this run. Several recognition passes can
  agree and still be wrong.
- The parameters come from one hearing in one courtroom.
- Two people sharing a microphone were told apart by context only.
- The output is still a draft, not a certified transcript.
