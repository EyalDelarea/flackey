# No-pick replay — 2026-09-21 (Task 7, issue #73)

Track, artist, album and record label names are replaced with neutral labels, the same label for the
same name in both research documents.

Ran `flackey replay-picks` against a **copy** of the live database (`DATA_DIR` pointed at a scratch
folder; `sqlite3 .backup` of `~/Library/Application Support/flackey/flackey.sqlite`). No network, no
Soulseek, nothing written back. Reproduce with:

```bash
mkdir -p "$TMPDIR/flackey-replay"
sqlite3 "$HOME/Library/Application Support/flackey/flackey.sqlite" ".backup '$TMPDIR/flackey-replay/flackey.sqlite'"
DATA_DIR="$TMPDIR/flackey-replay" uv run flackey replay-picks --out docs/research/2026-09-21-no-pick-replay.md
```

## Decision: **keep `version` first in `IDENTITY_RANKERS`.** Do not move `duration` ahead of it.

Task 13 applies nothing here.

**The decision does not depend on how clause 2 is read.** The proposed intervention — putting `duration`
ahead of `version` — was measured directly against all 47 far attempts:

- **43 of 47: it changes nothing.** The nearer file is not a survivor, so no ranker can reach it. The top
  pick is already the nearest survivor.
- **4 of 47: it makes things worse.** It promotes `Artist 28 - Track 122 (Artist 30 Remix).flac`
  — a *different recording* — and is still 122 s from the asked length instead of 125 s.

A change that is a no-op in 91 % of cases and harmful in the other 9 % should not ship, whichever way the
spec's clause 2 is construed. The clause-by-clause reading below reaches the same answer.

## The numbers Step 6 asks for

| question | answer |
|---|---|
| attempts replayed | 216 |
| candidate files summed across them | 9,046 |
| attempts that now have a survivor | **116** of 216 |
| top pick within 10 s of the asked length | **67** of 116 |
| top pick more than 60 s off | **47** of 116 |
| attempts with no survivor at all | 100 (17 saw zero files; 83 rejected entirely on `extension`, i.e. every file offered was lossy) |

These reproduce Task 6's smoke run exactly (216 / 9,046 / 116 / 47; Task 6 also reported 67 within 10 s,
17 zero-file and 83 extension-only). Nothing changed between the two runs.

### The percentage that drives the decision

- **40.5 %** — 47 of the **116 attempts that actually have a top pick**. This is the reading used, because
  an attempt with no survivor has no top pick and cannot be "more than 60 s off".
- 21.8 % — 47 of all **216** attempts, for completeness. Under the 25 % line on this denominator.

So clause 1 ("more than 25 % of top picks are more than 60 s off") **passes** on the reading that makes
sense, and is reported both ways so the owner can check it.

### Clause 2 — "and a nearer file existed in the list"

This clause can be read two ways, and the reading matters for the letter of the rule but not for the
outcome. A ranker can only reorder files that **survive the hard rules**, so that is the reading used
here; on the literal reading ("anywhere in the list the peers returned") clause 2 would pass at 45/47.
The measured effect of the change, above, is what settles it either way.

| where we look for a nearer file | far attempts where one exists |
|---|---|
| among the **survivors** (what a ranker can actually reach) | **4 of 47  (8.5 %)** |
| among every file the peers offered, including the lossy ones the `extension` rule drops | 45 of 47 |

The 45 counts files no ranker can reach. In almost every far attempt the genuinely near file is an **.mp3** —
e.g. `Track 122 (lossy copy).mp3` at 626 s against a 627 s request, one second off — and the
`extension` hard rule removes it before any ranker sees it. Re-ordering `duration` ahead of `version`
cannot reach a file that was never a survivor.

And in the 4 attempts where a nearer *survivor* does exist, it is nearer by **3 seconds** (122 s off
instead of 125 s) and it is a different recording: `Artist 28 - Track 122 (Artist 30 Remix).flac`.
Putting `duration` first would trade the original for a remix and still be 122 s from the asked length.
That is the exact failure `version`-first exists to prevent.

### The 47 far attempts are 5 requests, not 47 tracks

| request | asked | text | far attempts (retries) |
|---|---|---|---|
| 132 | 627 s | Track 122 | 15 |
| 101 | 627 s | Track 122 | 15 |
| 51 | 627 s | Track 122 | 14 |
| 205 | 353 s | Track 143 | 2 |
| 47 | 510 s | Track 080 Original Mix | 1 |

44 of the 47 are retries of the same track (Artist 30 – *Track 122*, queued three times). The 116
attempts with a survivor are only **14 distinct requests**; the 67 within 10 s are **7**. The 40.5 % is
therefore one hard track counted forty-four times, not a broad ranking failure — a second reason not to
retune the ranker on it.

### Per-request detail for the far cases

| request | asked | top pick | nearest **survivor** | nearest file of any kind | could a ranker fix it? |
|---|---|---|---|---|---|
| 51 / 132 | 627 s | `Artist 30 - Track 122.flac` (502 s, −125 s) | `Artist 28 - Track 122 (Artist 30 Remix).flac` (505 s, −122 s) | `Track 122 (lossy copy).mp3` (626 s, −1 s) | only to a remix 122 s off — no |
| 101 | 627 s | `Artist 30 - Track 122 (2010).flac` (540 s, −87 s) | same file | `Track 122 (lossy copy).mp3` (626 s, −1 s) | no nearer survivor |
| 205 | 353 s | `different-title file.flac` (249 s, −104 s) | same file | same file | no — one file was offered in total |
| 47 | 510 s | `Artist 15 & Artist 16 - Track 080 (2014 Mix).flac` (441 s, −69 s) | same file | `…Track 080 - Original Mix.mp3` (509 s, −1 s) | no nearer survivor |

Request 47 is the clearest case for keeping `version` first: the survivor is a *2014 Mix* of a request
that asked for the *Original Mix*, and the only near file is lossy. `rank_version` is what demotes it.

### What this measurement actually says is wrong

Not the ranker order — **lossless availability**. 83 of the 100 no-survivor attempts, and the near miss in
four of the five far requests, are the same fact: the right recording was on the network as an mp3 and the
`extension` rule dropped it. That is #53 / the lossy fallback, explicitly out of scope for this epic, and
it is recorded here only so the number is not misread as a ranking defect.

---


- attempts with a survivor now: 116
- top pick within 10 s of the asked length: 67
- top pick more than 60 s off: 47

| attempt | request | asked s | seen | survivors | #1 file | #1 s | delta | #2 | #3 | #4 |
|---|---|---|---|---|---|---|---|---|---|---|
| 334 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 333 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 332 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 331 | Track 122 | 627 | 245 | 53 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Track 122 file (540s) |
| 330 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 329 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 328 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 327 | Track 122 | 627 | 241 | 53 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Track 122 file (540s) |
| 326 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 325 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 324 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 323 | Track 122 | 627 | 242 | 55 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Track 122 file (540s) |
| 322 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 321 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 320 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 319 | Track 122 | 627 | 228 | 49 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Track 122 file (540s) |
| 318 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 317 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 316 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 315 | Track 122 | 627 | 235 | 48 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Track 122 file (540s) |
| 314 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 313 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 312 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 311 | Track 122 | 627 | 235 | 47 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Track 122 file (540s) |
| 310 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 309 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 308 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 307 | Track 122 | 627 | 105 | 25 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Artist 27 - same-title track (502s) |
| 306 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 305 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 304 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 303 | Track 122 | 627 | 106 | 25 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Artist 27 - same-title track (502s) |
| 302 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 301 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 300 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 299 | Track 122 | 627 | 111 | 27 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Artist 27 - same-title track (502s) |
| 298 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 297 | Track 094 (Remastered 2024) | 453 | 0 | 0 | - | ? | ? | - | - | - |
| 296 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 295 | Track 122 | 627 | 92 | 18 | Track 122 file.flac | 540 | 87 | Track 122 file.flac (503s) | Track 122 file.flac (505s) | another track by Artist 30 (503s) |
| 294 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 293 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 292 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 291 | Track 122 | 627 | 93 | 18 | Track 122 file.flac | 540 | 87 | Track 122 file.flac (503s) | Track 122 file.flac (505s) | another track by Artist 30 (503s) |
| 290 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 289 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 288 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 287 | Track 122 | 627 | 91 | 18 | Track 122 file.flac | 540 | 87 | Track 122 file.flac (503s) | Track 122 file.flac (505s) | another track by Artist 30 (503s) |
| 286 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 285 | Track 094 (Remastered 2024) | 453 | 0 | 0 | - | ? | ? | - | - | - |
| 284 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 283 | Track 122 | 627 | 93 | 18 | Track 122 file.flac | 540 | 87 | another track by Artist 30 (503s) | Track 122 file (502s) | Track 122 file.flac (503s) |
| 282 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 281 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 280 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 279 | Track 122 | 627 | 98 | 20 | Track 122 file.flac | 540 | 87 | another track by Artist 30 (503s) | Track 122 file (502s) | Track 122 file.flac (503s) |
| 278 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 277 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 276 | Track 128 | 165 | 4 | 0 | - | ? | ? | - | - | - |
| 275 | Track 129 | 453 | 4 | 0 | - | ? | ? | - | - | - |
| 274 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 273 | Track 122 | 627 | 90 | 18 | Track 122 file.flac | 540 | 87 | another track by Artist 30 (503s) | Track 122 file (502s) | Track 122 file.flac (503s) |
| 272 | Track 130 | 492 | 442 | 119 | unrelated-title file.flac | 455 | 37 | classical orchestra recording (307s) | unrelated file (302s) | unrelated file (282s) |
| 271 | Track 131 | 491 | 4 | 0 | - | ? | ? | - | - | - |
| 270 | Track 132 | 550 | 5 | 0 | - | ? | ? | - | - | - |
| 269 | Track 133 | 539 | 13 | 0 | - | ? | ? | - | - | - |
| 268 | Track 134 | 558 | 3 | 0 | - | ? | ? | - | - | - |
| 267 | Track 135 | 614 | 5 | 0 | - | ? | ? | - | - | - |
| 266 | Track 136 | 377 | 5 | 0 | - | ? | ? | - | - | - |
| 265 | Track 137 | 497 | 5 | 0 | - | ? | ? | - | - | - |
| 264 | Track 138 | 454 | 4 | 0 | - | ? | ? | - | - | - |
| 263 | Track 139 | 450 | 4 | 0 | - | ? | ? | - | - | - |
| 262 | Track 140 | 582 | 3 | 0 | - | ? | ? | - | - | - |
| 261 | Track 141 | 673 | 5 | 0 | - | ? | ? | - | - | - |
| 260 | Track 142 | 411 | 6 | 0 | - | ? | ? | - | - | - |
| 259 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 258 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 257 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 256 | Track 122 | 627 | 95 | 18 | Track 122 file.flac | 540 | 87 | Track 122 file.flac (503s) | Track 122 file.flac (505s) | another track by Artist 30 (503s) |
| 255 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 254 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 1 | 0 | - | ? | ? | - | - | - |
| 253 | Track 094 (Remastered 2024) | 453 | 1 | 0 | - | ? | ? | - | - | - |
| 252 | Track 122 | 627 | 92 | 18 | Track 122 file.flac | 540 | 87 | Track 122 file.flac (503s) | Track 122 file.flac (505s) | Artist 27 - same-title track (502s) |
| 251 | Track 096 (Remastered 2024) | 401 | 1 | 0 | - | ? | ? | - | - | - |
| 250 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 249 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 248 | Track 122 | 627 | 215 | 47 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (540s) | Track 122 file.aiff (540s) |
| 247 | Track 143 | 353 | 1 | 1 | different-title file.flac | 249 | 104 | - | - | - |
| 246 | Track 143 | 353 | 1 | 1 | different-title file.flac | 249 | 104 | - | - | - |
| 244 | Track 078 (joined spelling, Original Mix) | 519 | 1 | 0 | - | ? | ? | - | - | - |
| 212 | Track 144 | 400 | 72 | 11 | Artist 29 - Track 144.aif | 399 | 1 | Artist 29 - Track 144 (384s) | Artist 29 - Track 144.flac (384s) | Track 144 (compilation copy) (384s) |
| 201 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 200 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 199 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 198 | Track 122 | 627 | 209 | 36 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file.flac (505s) | Track 122 file (502s) |
| 197 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 196 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 195 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 194 | Track 122 | 627 | 212 | 43 | Track 122 file.flac | 540 | 87 | Track 122 file.flac (505s) | Track 122 file (502s) | Track 122 file (502s) |
| 193 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 192 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 191 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 190 | Track 122 | 627 | 188 | 38 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file.flac (505s) | Track 122 file (502s) |
| 189 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 188 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 187 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 186 | Track 122 | 627 | 231 | 37 | Track 122 file.flac | 540 | 87 | another track by Artist 30 (524s) | Track 122 file.flac (505s) | Track 122 file (502s) |
| 185 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 184 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 183 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 182 | Track 122 | 627 | 225 | 39 | Track 122 file.flac | 540 | 87 | another track by Artist 30 (524s) | Track 122 file.flac (505s) | Track 122 file (502s) |
| 181 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 180 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 179 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 178 | Track 122 | 627 | 216 | 30 | Track 122 file.flac | 505 | 122 | Track 122 file (502s) | Track 122 file (502s) | Track 122 file (503s) |
| 177 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 176 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 175 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 174 | Track 122 | 627 | 226 | 32 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (502s) | Track 122 file (503s) |
| 173 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 172 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 171 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 170 | Track 122 | 627 | 222 | 35 | Track 122 file.flac | 540 | 87 | Track 122 file.flac (505s) | Track 122 file (502s) | Track 122 file (503s) |
| 169 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 168 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 167 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 166 | Track 122 | 627 | 228 | 40 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file.flac (505s) | Track 122 file (502s) |
| 164 | Track 078 (joined spelling, Original Mix) | 519 | 0 | 0 | - | ? | ? | - | - | - |
| 163 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 161 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 160 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 159 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 158 | Track 122 | 627 | 188 | 34 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 157 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 156 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 155 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 154 | Track 122 | 627 | 191 | 35 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 153 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 152 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 151 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 150 | Track 122 | 627 | 187 | 33 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 149 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 148 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 147 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 146 | Track 122 | 627 | 188 | 33 | Track 122 file.flac | 540 | 87 | Track 122 file (503s) | Track 122 file (502s) | Artist 27 - same-title track (502s) |
| 145 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 144 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 143 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 142 | Track 122 | 627 | 188 | 33 | Track 122 file.flac | 540 | 87 | Track 122 file (503s) | Track 122 file (502s) | Track 122 file (503s) |
| 141 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 140 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 139 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 138 | Track 122 | 627 | 181 | 34 | Track 122 file.flac | 540 | 87 | Track 122 file (503s) | Track 122 file (502s) | Track 122 file (503s) |
| 137 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 136 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 135 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 134 | Track 122 | 627 | 184 | 31 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 133 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 132 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 131 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 130 | Track 122 | 627 | 183 | 31 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 129 | Track 096 (Remastered 2024) | 401 | 3 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 128 | Track 094 (Remastered 2024) | 453 | 3 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 127 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 126 | Track 122 | 627 | 184 | 31 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 124 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 123 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 120 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 119 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 118 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 7 | 0 | - | ? | ? | - | - | - |
| 117 | Track 122 | 627 | 202 | 28 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 115 | Track 078 (joined spelling, Original Mix) | 519 | 0 | 0 | - | ? | ? | - | - | - |
| 114 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 113 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 112 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 111 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 7 | 0 | - | ? | ? | - | - | - |
| 110 | Track 122 | 627 | 189 | 24 | Track 122 file.flac | 502 | 125 | Track 122 file (503s) | Track 122 file (502s) | Track 122 file.flac (505s) |
| 109 | Track 078 (joined spelling, Original Mix) | 519 | 0 | 0 | - | ? | ? | - | - | - |
| 108 | Track 096 (Remastered 2024) | 401 | 2 | 1 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | - | - | - |
| 107 | Track 094 (Remastered 2024) | 453 | 2 | 1 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | - | - | - |
| 106 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 105 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 5 | 0 | - | ? | ? | - | - | - |
| 103 | Track 122 | 627 | 205 | 29 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 101 | Track 096 (Remastered 2024) | 401 | 3 | 2 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | Artist 01 - Track 096 (from a collection) (400s) | - | - |
| 100 | Track 078 (joined spelling, Original Mix) | 519 | 1 | 0 | - | ? | ? | - | - | - |
| 99 | Track 094 (Remastered 2024) | 453 | 3 | 2 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | Artist 01 - Track 094 (from a collection) (453s) | - | - |
| 98 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 97 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 4 | 0 | - | ? | ? | - | - | - |
| 96 | Track 122 | 627 | 186 | 34 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (502s) | Track 122 file (503s) |
| 94 | Track 096 (Remastered 2024) | 401 | 3 | 2 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | Artist 01 - Track 096 (from a collection) (400s) | - | - |
| 93 | Track 078 (joined spelling, Original Mix) | 519 | 1 | 0 | - | ? | ? | - | - | - |
| 92 | Track 094 (Remastered 2024) | 453 | 3 | 2 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | Artist 01 - Track 094 (from a collection) (453s) | - | - |
| 91 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 90 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 89 | Track 122 | 627 | 197 | 35 | Track 122 file.flac | 540 | 87 | Track 122 file (540s) | Track 122 file (502s) | Track 122 file (503s) |
| 88 | Track 096 (Remastered 2024) | 401 | 3 | 2 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | Artist 01 - Track 096 (from a collection) (400s) | - | - |
| 87 | Track 078 (joined spelling, Original Mix) | 519 | 1 | 0 | - | ? | ? | - | - | - |
| 86 | Track 094 (Remastered 2024) | 453 | 3 | 2 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | Artist 01 - Track 094 (from a collection) (453s) | - | - |
| 85 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 84 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 6 | 0 | - | ? | ? | - | - | - |
| 82 | Track 122 | 627 | 192 | 31 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 81 | Track 096 (Remastered 2024) | 401 | 4 | 2 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | Artist 01 - Track 096 (from a collection) (400s) | - | - |
| 80 | Track 078 (joined spelling, Original Mix) | 519 | 103 | 8 | Track 122 file.flac | 505 | 14 | Track 122 file.flac (505s) | Track 122 file (502s) | Track 122 file.flac (503s) |
| 68 | Track 078 (joined spelling, Original Mix) | 519 | 0 | 0 | - | ? | ? | - | - | - |
| 67 | Track 096 (Remastered 2024) | 401 | 4 | 2 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | Artist 01 - Track 096 (from a collection) (400s) | - | - |
| 66 | Track 094 (Remastered 2024) | 453 | 4 | 2 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | Artist 01 - Track 094 (from a collection) (453s) | - | - |
| 65 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 64 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 7 | 0 | - | ? | ? | - | - | - |
| 63 | Track 122 | 627 | 215 | 32 | Track 122 file.flac | 502 | 125 | Track 122 file (503s) | Track 122 file (502s) | Track 122 file.flac (505s) |
| 57 | Track 078 (joined spelling, Original Mix) | 519 | 0 | 0 | - | ? | ? | - | - | - |
| 56 | Track 096 (Remastered 2024) | 401 | 4 | 2 | Artist 01 - Track 096 (Remastered).flac | 400 | 1 | Artist 01 - Track 096 (from a collection) (400s) | - | - |
| 51 | Track 094 (Remastered 2024) | 453 | 4 | 2 | Artist 01 - Track 094 (Remastered).flac | 453 | 0 | Artist 01 - Track 094 (from a collection) (453s) | - | - |
| 47 | Track 145 | 180 | 0 | 0 | - | ? | ? | - | - | - |
| 45 | Artist 15, Artist 14, Artist 13 - Track 078 | 560 | 7 | 0 | - | ? | ? | - | - | - |
| 38 | Track 122 | 627 | 218 | 32 | Track 122 file.flac | 540 | 87 | Track 122 file (502s) | Track 122 file (503s) | Track 122 file (502s) |
| 36 | Track 080 Original Mix | 510 | 20 | 2 | Artist 15 & Artist 16 - Track 080 (2014 Mix) | 441 | 69 | Artist 15 & Artist 16 file (439s) | - | - |
