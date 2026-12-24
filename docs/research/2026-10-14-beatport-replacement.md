# Replacing Beatport tags with Deezer and Discogs: 2026-10-14 (issue #146)

Track, artist, album and record label names are replaced with neutral labels, the same label for the
same name in both research documents.

I looked up every Beatport record already stored in the live database on Discogs, MusicBrainz and Deezer,
then compared what came back with Beatport's own fields. The database was opened read-only
(`file:…/flackey.sqlite?mode=ro`). No production code changed and nothing was written back.

This is revision 2. A reviewer found real defects in the first version: loose Discogs matching,
circular Deezer figures, and a wrong ISRC claim. All figures below come from the corrected run. The
**Review** section lists what changed.

The scripts and every raw API response are cached outside the repo. A rerun reads the cache and sends
nothing to the network:

```bash
R=/path/to/scratch/research146
# beatport_rows.json   the 213 Beatport rows + their request query + chosen Deezer candidate (read-only export)
# fetch_all.py         lookups (paced: MusicBrainz 1.1 s, Discogs 2.6 s, Deezer 0.15 s between requests)
# analyse.py           matching rules (v2: strict Discogs comparator + 15 s duration gate)
# report.py, report_v2.py, label_rule.py   the figures below
# cache/<svc>/*.json   raw responses with status and rate-limit headers
# analyse_v1.py, results_*_v1.json         the first (superseded) run, kept for comparison
PY=$PWD/.venv/bin/python   # from the repo root; needs rapidfuzz
(cd $R && OFFLINE=1 $PY analyse.py beatport && OFFLINE=1 $PY analyse.py prod && $PY report_v2.py && $PY report.py beatport --table)
```

## Decision: **implement partly.** Use the Deezer album first and Discogs second. Skip MusicBrainz for now.

1. **When a Deezer candidate exists, take the tags from its Deezer album.** That means label, release
   date, ISRC, duration and the 1400 px cover. It is one `GET /album/{id}`, because the candidate
   already carries the `deezer_id`. That covers 135 of the 195 production requests (69 %). Prefer
   Deezer's label even when Discogs also has one: it is the same kind of label the store already holds
   (Beatport's, 89 % agreement), so the library stays consistent.
2. **Otherwise, use Discogs' CC0 fields:** label, catalogue number and the earliest year. Use them only
   when the track passes the strict comparator *and* the 15 s duration gate. Production-keyed, that is
   **169/195 (87 %)**.
3. **Write Discogs' first style to sub-genre.** Map it into Beatport's vocabulary for the genre tag
   (Goa Trance → Psy-Trance), so Rekordbox keeps one genre list. Do this whenever Discogs matches,
   including when step 1 supplied the other tags.
4. **Skip MusicBrainz for now.**
   - Its genres are mostly "electronic" and are licensed CC BY-NC-SA.
   - Only 20 of 211 ISRCs resolve on it.
   - It would add only for the tracks Discogs misses: it finds 31 of the 36 Beatport-keyed misses,
     but Deezer finds 35 of the same 36.
5. **Ship Discogs unauthenticated first.** Leave the app-key decision until Discogs support answers
   the terms questions in Q2.

**The weak spot is plain.** Discogs is strong on the 1990s and goa catalogue: 94 % of pre-2010 tracks
pass. It is weak on recent and small-label releases: 68 % of tracks dated 2010 or later pass, and 61 %
outside the five biggest labels. Those are the tracks most likely to have no Deezer candidate either.

## The numbers

**Set.** 213 rows of `catalog_tracks` with `id > 0`, the real Beatport records. 188 are linked from
`tracks`. 211 have an ISRC. By genre: Psy-Trance 128, Electronica 44, Trance (Main Floor) 25, Pop 11,
other 5. 141 rows come from five labels: Label 16 Records 33, Label 08 32, Label 01 Records 28, Label 20 24,
Label 28 24.

Two lookups were run on every row:

- **Beatport-keyed (the ceiling).** The lookup uses Beatport's artist, title, mix and ISRC. The
  duration gate measures against Beatport's length.
- **Production-keyed.** The lookup uses what Flackey actually holds once Beatport is gone: the
  request's `query_artist` and `query_title`, and the chosen Deezer candidate's ISRC (135 rows). The
  gate measures against the candidate's length, or else the video's. 195 rows have a request.

Agreement is always judged against the Beatport row.

### Discogs (headline: strict match + 15 s gate)

| measure | Beatport-keyed | production-keyed |
|---|---|---|
| searches with any result | 207/213 | 188/195 |
| found, v1 loose rule (superseded) | 193/213 (91 %) | 182/195 (93 %) |
| found, strict comparator | 188/213 (88 %) | 179/195 (92 %) |
| **found, strict + duration within 15 s** | **177/213 (83 %)** | **169/195 (87 %)** |

Agreement below is measured on the gated set, so the denominator is the gated count: 177
Beatport-keyed and 169 production-keyed.

| measure | Beatport-keyed | production-keyed |
|---|---|---|
| label agrees | 73/177 (41 %) | 65/169 (38 %) |
| catalogue number agrees | 54/177 (31 %) | 54/169 (32 %) |
| year exact | 84/177 (47 %) | 90/169 (53 %) |
| year ±1 | 89/177 (50 %) | 92/169 (54 %) |
| earliest year in the search results equals Beatport's year | 81/177 (46 %) | 86/169 (51 %) |
| genre: first style equals Beatport's genre | 35/177 (20 %) | 27/169 (16 %) |
| genre: first style, mapped to Beatport's vocabulary, equals Beatport's genre | **112/177 (63 %)** | 98/169 (58 %) |
| genre: any style in Beatport's genre family | 144/177 (81 %) | 127/169 (75 %) |
| largest image | 600 px for 173 of 177 | same |

Two notes on these figures:

- **The figure I first quoted for the reviewer was 167/213.** That was v1's found set with the gate
  applied. v2 is higher because the strict loop tries up to five releases and keeps the first one that
  passes the gate, instead of stopping at the first title hit.
- **I spot-checked every gated pick whose title differs from Beatport's** (17 of them). All 17 are
  spelling variants (spacing and punctuation, such as dropped full stops) or the right named version, such
  as "Track 123 (1998 Unreleased Mix)" on *Album 43* (mixes from 1996-2000). None is a wrong track.

### Deezer: the circular figure and the one that matters

**The Beatport-keyed Deezer figures are circular.**

- 209 of the 212 Beatport-keyed finds came through Beatport's ISRC.
- In 131 rows, Beatport's row was itself chosen through the Deezer candidate's ISRC
  (`pipeline._identify`, second `best_match`).
- So "Deezer agrees with Beatport 89 % on label" partly measures Flackey agreeing with itself.

Production-keyed, the two Deezer routes come out like this:

| Deezer route | n | label agrees | year exact | duration > 15 s off |
|---|---|---|---|---|
| chosen candidate's ISRC (step 1 of the decision) | 135 | 120 (89 %) | 116 (86 %) | 1 |
| **text search, no candidate (not circular)** | **51** | **39 (76 %)** | **25 (49 %)** | **5** |

The 51-row text-search slice is the figure that applies when there is no Deezer candidate. It is no
better than Discogs on year, which is why step 2 uses Discogs and not a Deezer text search.

**Year direction.** Beatport-keyed, Deezer's year differs from Beatport's in 50 rows. Deezer is earlier
in 38 and later in 12. Beatport's own date is sometimes the original even on a reissue label:
*Track 001* is dated 1996 by Beatport and 2015 by Deezer. **Taking the year from Deezer will
therefore stamp a reissue year on some tracks.** Discogs' earliest search-result year is earlier than
Beatport's in 92 of the 177 gated rows.

### MusicBrainz (measured, not recommended)

These figures come from the first run. Its matching rules were not changed in v2.

- **Found:** 205/213 Beatport-keyed and 189/195 production-keyed, with artist ≥ 80 and title
  `token_set_ratio` ≥ 75. **This rule is loose**, the same defect the reviewer found in v1's Discogs
  matching. 42 of 201 found lengths are more than 15 s off Beatport's.
- **Label:** 33 % agreement on the picked release.
- **Genre:** the top genre is "electronic" for 133 of 205; strict agreement is 8 %.
- **ISRC:** 20 of 211 resolve.

### Method

**Discogs.** The lookup sends `GET /database/search?type=release&artist=<first artist>&track=<title>`.
If that returns nothing, it falls back to `q=<first artist> <title>`. Searches were unauthenticated, at
2.6 s intervals. Among the search results:

- **Pick order:** non-compilation first, then the earliest year, then the lowest id.
- **For each of the first five releases**, the lookup fetches `/releases/{id}` and checks each
  tracklist entry with three tests:
  - **Title:** `fuzz.ratio` ≥ 90 on `models.norm` titles, after removing bracketed version text.
  - **Version:** an original must not meet a named mix or remix, and a named mix must match the
    listed version (`token_set_ratio` ≥ 80) when the listing names one.
  - **Artist:** the track artist, or else the release artist with the `(N)` suffix removed, matches the
    first artist (`token_set_ratio` ≥ 80).
- **Gate:** the first entry passing all three is "found". It is "gated" when its tracklist length is
  within 15 s of the reference length; otherwise the loop tries the next release.
- **The rule rejects every false positive the reviewer listed:**

  | Beatport track | wrong v1 match |
  |---|---|
  | Track 122 | a longer title containing Track 122's |
  | Track 082 | a DJ remix |
  | Track 028 (named mix) | "Original-Mix" |
  | Track 124 | a tribute version |
  | Track 109 (2023 Remaster) | an unrelated title |
  | Track 125 | "– Artist 08" |
  | Track 126 (one artist's remix) | another artist's remix |

  It still accepts "Track 127 (a named remix)" and "Track 028 (named mix, hyphenated spelling)".
- **Genre tag:** the release's first style, because Discogs lists styles in entry order, not ranked.
- **Mapping for the comparison:**
  - Goa Trance, Psy-Trance and Progressive Trance → Psy-Trance
  - Trance → Trance (Main Floor)
  - Downtempo, Ambient, IDM and Dub → Electronica

**Labels.** Both names are lower-cased with `norm`. A Discogs `(N)` suffix is removed, along with the
words Records, Recordings, Ltd, Music, Productions and similar. They agree when the names are equal or
`token_set_ratio` ≥ 90.

**Genre families** were fixed before the results were seen:

- **Psy-Trance:** a style containing psy-trance, goa trance or psytrance.
- **Trance (Main Floor):** any style containing trance.
- **Electronica:** Downtempo, Ambient, IDM, Experimental, Leftfield, Dub and similar.
- **Pop:** the Discogs genre Pop.

**Ambiguity.** 145 of 207 Discogs searches with results (70 %) span more than one label, and 156
(75 %) span more than one year. The median search returns 7 releases. **The track is usually there.
The hard question is which release to tag from.**

**Deezer.** The lookup sends `/track/isrc:{isrc}`, then `/search?q=<artist> <title>`. It accepts a
result when the title scores ≥ 75 and the artist ≥ 80. Label, year and genres come from `/album/{id}`.
The advanced syntax `artist:"…" track:"…"` returned 0 results for every query, even
`artist:"eminem" track:"without me"`, on 2026-10-14.

**MusicBrainz.** Each request waited 1.1 s and sent the User-Agent
`Flackey-research/0.1 (https://github.com/EyalDelarea/flackey)`. 41 requests returned 503 against 1,322
cached responses, and a 30 s back-off always recovered.

- **ISRC first:** `/ws/2/isrc/{isrc}`. Then a phrase query, then an unquoted query.
- **Per recording:** `/recording/{id}?inc=artist-credits+genres+tags+isrcs` and
  `/release?recording={id}&inc=labels+release-groups+genres+tags+media`.

### Breakdowns (Beatport-keyed, Discogs strict + gate)

| slice | n | Discogs found + gated | label agrees | year ±1 | genre family | Deezer label agrees (circular, see above) |
|---|---|---|---|---|---|---|
| Psy-Trance | 128 | 108 (84 %) | 37 % | 44 % | 100 % | 94 % |
| Electronica | 44 | 31 (70 %) | 81 % | 48 % | **35 %** | 70 % |
| Trance (Main Floor) | 25 | 24 (96 %) | 25 % | 100 % | 100 % | 92 % |
| Pop | 11 | 11 (100 %) | 0 % | 0 % | 0 % | 100 % |
| top-5 labels | 141 | 133 (94 %) | 44 % | 53 % | 85 % | 99 % |
| **all other labels** | 72 | **44 (61 %)** | 34 % | 41 % | 70 % | 70 % |
| Beatport date before 2010 | 123 | 116 (94 %) | 28 % | 47 % | 72 % | 96 % |
| **Beatport date 2010 or later** | 90 | **61 (68 %)** | 66 % | 57 % | 100 % | 80 % |
| linked from `tracks` | 188 | 157 (84 %) | 43 % | 55 % | 80 % | 90 % |

**Where the 36 misses are.**

- **By label:** Label 37, a self-release distributor, accounts for 10. Then Label 01 Records 4, Label 21 Records 3,
  Label 29 3, and 1–2 each from a long tail.
- **Elsewhere:** Deezer finds 35 of the 36 and MusicBrainz 31, though MusicBrainz's matching is loose.

### What "disagreement" actually is

The full table is at the end: 133 gated rows where label, year ±1 or genre family differ. Four
patterns cover nearly all of them.

1. **Original release vs later release on another label.** This is most of the label misses:

   | Beatport | Discogs | rows |
   |---|---|---|
   | Label 08 (the artist's own label) | Label 09 Recordings | 19 |
   | Label 08 | Label 11 | 10 |
   | Label 01 Records Ltd | Label 14 Records | 12 |
   | Label 48 U.K. | Label 46 | 11 |
   | Label 20 | Label 21 Records | 8 |
   | Label 20 | Label 25 | 7 |
   | Label 28 Productions | Label 45 | 8 |

   Beatport's *label* is usually the current digital rights holder. Its *date*, however, is mixed:
   sometimes the original (Track 001 1996), sometimes the reissue. So "Beatport sells the reissue"
   is true of labels, not reliably of years. A DJ library arguably wants Discogs' original label; the
   recommendation still prefers Deezer's label, for consistency with the 188 tracks already filed.
2. **"Goa Trance" vs "Psy-Trance".** Discogs' first style is Goa Trance for 132 of 177 gated picks and
   Psy-Trance for 33. Hence 20 % strict genre agreement but 63 % after mapping, and 100 % in family on
   Psy-Trance. For 1990s goa, Discogs is more specific, which is why it goes to sub-genre.
3. **Beatport genre errors.**
   - All 11 "Pop" rows are one Artist 25 album, *Album 40*. Discogs has Label 46 1998, Goa
     Trance.
   - Whole goa albums are filed as "Electronica": Artist 03, *Album 16*; Artist 04, *Album 06*. That is why Electronica family agreement is 35 %.
4. **Versions without a Discogs entry of their own.** The gate now holds most of these back.
   - Of 50 non-original Beatport mixes, 37 pass the gate.
   - The mix name appears in Discogs' track title for 15 of those 37. Examples are the Artist 06
     "Unreleased Mix" tracks on *Album 43* (mixes from 1996-2000), and two named remixes.
   - "Remastered 2024" tracks pass the gate (16 of 18) but carry no remaster marker. They take the
     original album's year and label.

## Q4: per-track vs per-release genre

**Measured:**

- **Compilations are rare among the picks.** Of the 177 gated picks, only 5 are compilations, all 5 in
  family. Among the 172 non-compilations, 139 (81 %) are in family.
- **Compilations do not cause the mislabels in this library.** The misses are the Electronica and Pop
  albums above, where Beatport is the odd one out.
- **What a release-level style cannot express.** Beatport's own data has 6 releases that mix genres:
  - Artist 06 *Album 09*, *Album 11* and *Album 13*: one Electronica track each among 7–9
    Psy-Trance tracks.
  - Artist 08 *Album 18*, *Album 19* and *Album 20 Vol. 3*: one Electronica
    track each among Trance tracks.
- **How Discogs handles them.** On the Artist 06 albums the release also lists Downtempo. On the Artist 08
  releases Goa Trance is the only style, so the ambient track gets Goa Trance.

**Inference:**

- **The per-track cost is small.** It touches 6 of 213 tracks (3 %), always an ambient track on a
  trance album.
- **Multi-style releases need a rule.** 74 of the 177 gated picks have more than one style, and 9 have
  seven or more. "First style" is the simplest rule; mapping into Beatport's list absorbs most of the
  noise.

## Q5: what Beatport feeds besides tags, and who can replace it

| use (code) | what it reads from the catalog record | Discogs | MusicBrainz | Deezer album |
|---|---|---|---|---|
| Tags: `tag._values` | `display_title` (title + mix), artist, album = `release_name`, genre, label, catalog no., date, ISRC, mix | title, release, label, catalog no., year, styles; no mix field; the version is in the track title on 15 of 37 gated non-original mixes | title, release, label, catalog no., date; ISRC on 13 % of matched recordings | title, album, label, date, ISRC; coarse genres ("Electro", "Dance") |
| Comment `beatport {id}`: `tag.comment_for`; `catalog_tracks.id > 0` is a Beatport id | the id | needs a new id namespace | needs a new id namespace | needs a new id namespace |
| Artwork: `filing._file_track` → `fetch_artwork(artwork_url)`, 1400 px | `artwork_url` | 600 px max, and Restricted Data: **don't write it into files** | CAA front on 186/205, 1200 px on 124 | 1000 px `cover_xl`; 1400 px by editing the URL (tested once) |
| File name and folder: `library.final_path`, `refile_path` | `artist.split(",")[0]`, `display_title` | names carry `(N)` disambiguators ("Moonchild (3)", "Ultravibe (4)") and "Various"; strip them | clean names | clean names |
| Duplicate check: `library.find_duplicate` | `catalog.isrc`, then artist/title/mix/duration | no ISRC | ISRC sometimes | ISRC and duration |
| Pick the catalog record: `catalog.best_match`, `_length_pins_a_version` | mix name, duration and ISRC across results | tracklist durations (97 % present) | recording length | duration, ISRC |
| Score source candidates: `match.score_candidate`, `decide` | reference artist and title; duration only when the query has none; equal ISRC scores 100 | artist, title | artist, title | artist, title, ISRC |
| Disambiguate by ISRC: `pipeline._identify` (second `best_match`) | catalog ISRCs | – | 20 of 211 resolve | yes |
| Re-match for a remix: `pipeline._catalog_for` | mix name | partial | weak | per-track |
| Catalog-only path when the Deezer bot gives nothing: `records.catalog_candidate` → `lossless.reference_for` → Soulseek `search_text`, `rank_version`, `rank_duration` | artist, title, mix, duration | could stand in, with gated durations | loose | n/a (Deezer is the source that failed) |
| Telegram "Done" line: `filing` | genre / label | yes | yes | yes |

**Inference.** Matching and duplicate checks already work without a catalog record: `catalog is None`
is a supported path (`_fallback_catalog`, `query_candidate`, issue #69). The version comes from the
Deezer candidate's own title (`identify.parse_version` → `candidate_version`) and from
`query.version`. So losing Beatport degrades tags and the catalog-only Soulseek route, not
identification.

Durations for ranking should keep coming from the Deezer candidate or the video, and not from a
catalogue release.

## Q2: Discogs API terms

**Sources.** The API docs at `discogs.com/developers`, and the API Terms of Use at
`support.discogs.com/hc/en-us/articles/360009334593-API-Terms-of-Use` ("Last Updated: May 27th, 2025").
Both live pages return a Cloudflare 403 to scripts. They were read from Wayback copies dated
2026-09-19 (docs) and 2026-05-30 (terms), and the reviewer confirmed the terms text from the archive.

**Search auth.**

- The docs: "Authentication (as any user) is required."
- **Measured on 2026-10-14:** unauthenticated search returns 200 with `X-Discogs-Ratelimit: 25`. All
  316 searches and about 225 release fetches in this study ran unauthenticated, with no 429.
- **Inference:** this is undocumented behaviour and can be withdrawn.

**Rate limit.**

- The docs: 60 per minute authenticated and 25 per minute unauthenticated, as a moving 60 s average.
- **Most likely per source IP.** Discogs' own OpenAPI spec says requests are "throttled by the server by
  source IP" (mirror:
  https://repo.rock-n-code.com/rock-n-code/discogs-service/blame/tag/v0.6.0/Sources/DiscogsService/openapi.yaml).
  The live page no longer says so.
- The terms forbid "creating additional API keys to overcome these limits".
- At about 2.5 requests per track, 25 per minute is enough for one user's queue (10 tracks a minute).

**Images.**

- The docs say image URLs need a key and secret. **Measured:** unauthenticated `/releases/{id}`
  returned signed `i.discogs.com` URLs, and they downloaded.
- The largest image is 600 px.
- Images are **Restricted Data**: they may not be transferred "to any third party" or used "for any
  commercial purposes". **Do not write Discogs artwork into files.**

**Data licence.**

- **CC0:** release titles, dates, track listings, identifiers, credits, and label names and catalogue
  data.
- **Genres and styles are not in the CC0 list**, nor in the Restricted list.
- The 6-hour clause: "You may not display … the Content if it is more than six (6) hours older…".
  Storing data is limited to "longer than is necessary to provide a service".
- **Inference:** label, catalogue number and year written into tags are CC0 and safe. A style written
  into a tag is the unclear part.

**Shipping a key.**

- The terms are silent. The docs say "You should not share your consumer secret".
- beets ships a Discogs consumer key in its source (`beetsplug/discogs/__init__.py`). **That is
  precedent, not permission.**

**Attribution.**

- The application must state: "This application uses Discogs' API but is not affiliated with…".
- "Data provided by Discogs." must appear next to the data, with a followed link to the discogs.com
  page.

## Q3: MusicBrainz and the Cover Art Archive

**Rate limit and User-Agent.**

- The limit is per source IP, on average one request per second, answered with 503 over the limit.
- A meaningful User-Agent is required. No key is needed.
- Measured: 41 responses of 503 at one request per 1.1 s.

**Licence.**

- **Core data is CC0:** titles, credits, durations, ISRCs, dates, labels and catalogue numbers.
- **Tags, including genre associations, are CC BY-NC-SA 3.0.**
- The web service is free for non-commercial use. MetaBrainz has a **$0 non-profit tier "for … authors
  of open-source software using our data"** (https://metabrainz.org/supporters/account-type).

**ISRC lookup.**

- `/ws/2/isrc/{isrc}` exists.
- Measured: `inc=genres` is rejected on that resource ("genres is not a valid inc parameter for the isrc
  resource"), even though the docs say it takes the same `inc` values as a recording lookup.

**Cover Art Archive.**

- No rate limit is in force.
- Thumbnails come in 250, 500 and 1200 px, plus the original. Images redirect to archive.org.
- No licence grant: "Use the images at your own risk."
- Measured: a front cover for 186 of 205 matched releases, with a 1200 px thumbnail on 124.

## Deezer terms

https://developers.deezer.com/termsofuse is undated.

- **A developer account is required:** "Provide true and complete information to DEEZER when creating
  a Developer account". **Flackey's current unauthenticated calls to `api.deezer.com` (`deezer.py`,
  `reference.py`) have no such account**, and this proposal adds more of them.
- Use is "strictly limited for a non-commercial purpose".
- Content use is limited to "a strictly private use within a family scope".
- Images are among the reserved "elements associated with the Content". Nothing addresses writing
  metadata or covers into files.
- The 1400 px cover comes from editing the size in the `cover_xl` URL. That is undocumented and was
  tested on one image.

## Recommendation

**Implement partly**, in this order:

1. **Deezer album when a Deezer candidate exists** (69 % of production requests). Take label, date,
   ISRC, duration and the 1400 px cover. Prefer Deezer's label for consistency with the labels already
   stored.
2. **Discogs when there is no candidate.** Take the CC0 fields: label, catalogue number and earliest
   year. Accept only with the strict comparator and the 15 s gate; that passes 87 % production-keyed,
   and 61–68 % on small-label and post-2010 releases.
3. **Discogs' first style goes to sub-genre**, and is mapped into Beatport's genre list for the genre
   tag. Do this whenever Discogs matches.
4. **No MusicBrainz** for now.
5. **Discogs unauthenticated first.** The key decision waits for Discogs support.
6. **Keep `_fallback_catalog`** ("Unknown") as the last resort.

**Open risks.**

- **Discogs terms:**
  - Undocumented unauthenticated access.
  - Styles are outside CC0.
  - The 6-hour clause.
  - Attribution needs a place in the UI.
  - The key decision.
- **Deezer terms:** a developer account is required and the use is "private use within a family
  scope". This already applies to today's code.
- **Reissue years from Deezer:** Deezer is later than Beatport in 12 of 50 year disagreements. And
  remasters take the original album's year from Discogs.
- **Coverage where it matters least well:** recent, small-label psytrance with no Deezer candidate. 68 %
  (post-2010) and 61 % (outside the top five labels) of such tracks pass Discogs' gate.
- **Genre mapping:** Goa Trance → Psy-Trance is a product choice. Modern full-on that Discogs files
  under Goa Trance would be mislabelled in sub-genre.

## Review (2026-10-14): what changed from v1

1. **Discogs matching was too loose.** `token_set_ratio ≥ 75` scores a token subset 100, which
   produced false finds (Track 122 → a longer title, Track 109 → an unrelated title, the
   Artist 26 pair) and wrong versions (Track 082, Track 124, Track 126, Track 028).
   - Replaced with `ratio ≥ 90` on version-stripped titles, a version-compatibility check and a 15 s
     duration gate.
   - The headline moved from "found 193/213 (91 %)" to **gated 177/213 (83 %)**, and 169/195 (87 %)
     production-keyed.
   - Label, year and genre agreement were recomputed on the gated set.
2. **Deezer agreement was partly circular.** 209 of 212 Beatport-keyed Deezer finds used Beatport's
   ISRC, and 131 Beatport rows were themselves chosen through the Deezer candidate's ISRC. The doc now
   reports the non-circular text-search slice (51 rows: label 76 %, year 49 %, 5 more than 15 s off)
   as the figure for requests with no candidate.
3. **Removed the "27 doubtful rows (file ISRC ≠ Beatport ISRC)" claim** and its breakdown row.
   `filing.py:193` writes `catalog.isrc or cand.isrc`, so 25 of those rows simply have no linked file,
   2 have no Beatport ISRC, and none actually differ.
4. **Year direction corrected.**
   - Beatport's date is sometimes the original (Track 001 1996, Deezer 2015). Of 50 Deezer year
     disagreements, Deezer is earlier in 38 and later in 12.
   - "Beatport sells the reissue" now applies to labels only.
   - The risk of reissue years from Deezer is stated.
5. **Denominators stated** in every headline table (207 searches with results, 177 gated, and so on).
6. **Terms updated:**
   - Discogs images are Restricted Data, so no Discogs art goes into files.
   - Discogs genres and styles are outside CC0.
   - The Discogs rate limit is most likely per source IP (OpenAPI spec).
   - beets ships a key: precedent, not permission.
   - MusicBrainz has a $0 tier for open-source authors.
   - Deezer requires a developer account, which Flackey does not have.
7. **Recommendation simplified** to the reviewer's version: Deezer album, then Discogs CC0 fields,
   style to sub-genre, no MusicBrainz, Discogs unauthenticated first. The re-run supports it. It also
   adds one caveat: Discogs coverage drops to 61–68 % for small-label and recent releases.

## Not verified

- **Discogs live pages.** Read from archive copies.
- **Discogs rate-limit scope.** Per source IP rests on Discogs' OpenAPI spec, not the live docs.
- **Discogs images with a key:** whether an authenticated key gets anything larger than 600 px.
- **Deezer terms on storing metadata or covers in files**, and the 1400 px cover URL edit (one image).
- **Precision of "found".** Measured through the duration gate and a read of the 17 differing titles.
  Nobody listened to the audio.
- **MusicBrainz matching** was not re-run with the strict comparator.

## Appendix: Discogs disagreements on the gated set (Beatport-keyed)

Bold marks the field that differs: label, year beyond ±1, or style outside the Beatport genre family.

| # | artist – title | Beatport label / year / genre | Discogs release, label / year / styles | MusicBrainz label / year / genres | note |
|---|---|---|---|---|---|
| 1 | Artist 01 – Track 001 | Label 01 Records Ltd / 1996 / Psy-Trance | Album 01: **Label 14 Records** / 1996 / Goa Trance | Label 14 Records / 1996 / electronic, goa trance |  |
| 2 | Artist 02 – Track 002 | Label 02 Music / 1997 / Psy-Trance | Album 02: Label 02 Music / **2006** / Goa Trance | Label 09 Recordings / 1997 / electronic, goa trance |  |
| 3 | Artist 01 – Track 003 | Label 03 Sound / 2005 / Psy-Trance | Album 03: **Label 14 Records** / **1994** / Goa Trance | Label 14 Records / 1994 / electronic, goa trance |  |
| 4 | Artist 01 – Track 004 | Label 04 Records / 2000 / Psy-Trance | Album 04: **Label 01 Records** / 2000 / Goa Trance, Progressive Trance | Label 18 / 2000 / electronic, trance |  |
| 5 | Artist 03 – Track 005 | Label 05 Records / 2007 / Trance (Main Floor) | Album 05: **LABEL 15** / 2006 / Goa Trance | Label 15 / 2006 / electronic, goa trance |  |
| 6 | Artist 04 – Track 006 | Label 06 Records / 2005 / Breaks / Breakbeat / UK Bass | Album 06: **Label 16 Records** / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 7 | Artist 05 – Track 007 | Label 07 Records / 2009 / Psy-Trance | Album 07: **Label 17** / **1998** / Goa Trance | None / 1999 /  | Discogs pick is a compilation |
| 8 | Artist 01 – Track 003 (punctuated spelling) | Label 01 Records Ltd / 1996 / Trance (Main Floor) | Album 08: **Label 14 Records** / 1995 / Goa Trance | Label 14 Records / 1994 / electronic, goa trance |  |
| 9 | Artist 01 – Track 008 | Label 01 Records Ltd / 1996 / Trance (Main Floor) | Album 08: **Label 14 Records** / 1995 / Goa Trance | Label 14 Records / 1995 / goa trance, electronic |  |
| 10 | Artist 06 – Track 009 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 11 | Artist 06 – Track 010 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 12 | Artist 06 – Track 011 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 13 | Artist 06 – Track 012 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 14 | Artist 06 – Track 013 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 15 | Artist 06 – Track 014 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1998 / downtempo, dub |  |
| 16 | Artist 06 – Track 015 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 17 | Artist 06 – Track 016 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 18 | Artist 06 – Track 017 | Label 08 / 2009 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 19 | Artist 06 – Track 018 | Label 08 / 2009 / Electronica | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 20 | Artist 06 – Track 019 | Label 08 / 2009 / Psy-Trance | Album 10: **Label 10 Inc.** / **1999** / Psy-Trance, Ambient | Label 10 Inc. / 1999 / electronic, ambient |  |
| 21 | Artist 06 – Track 020 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / downtempo, electronic |  |
| 22 | Artist 06 – Track 021 | Label 08 / 2009 / Psy-Trance | Album 12: **Label 12** / **1999** / Goa Trance, Progressive Trance | Label 12 / 2000 / electronic, goa trance |  |
| 23 | Artist 06 – Track 022 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / psytrance, electronic |  |
| 24 | Artist 06 – Track 023 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / psytrance, downtempo |  |
| 25 | Artist 06 – Track 024 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / psytrance, downtempo |  |
| 26 | Artist 06 – Track 025 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / downtempo, electronic |  |
| 27 | Artist 06 – Track 026 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / downtempo, electronic |  |
| 28 | Artist 06 – Track 027 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / downtempo, electronic |  |
| 29 | Artist 06 – Track 028 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / downtempo, electronic |  |
| 30 | Artist 06 – Track 029 | Label 08 / 2009 / Electronica | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / psychedelic, psytrance |  |
| 31 | Artist 06 – Track 022 | Label 08 / 2009 / Psy-Trance | Album 11: **Label 11** / **2000** / Psy-Trance, Downtempo, Progressive Trance | Label 11 / 2000 / psytrance, electronic |  |
| 32 | Artist 06 – Track 030 | Label 08 / 2009 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 09 Recordings / 1998 / downtempo, dub |  |
| 33 | Artist 06 – Track 031 | Label 08 / 2009 / Psy-Trance | Album 14: **Label 13 Records** / **2002** / Goa Trance | Label 09 Recordings / 2003 / electronic, goa trance |  |
| 34 | Artist 06 – Track 032 | Label 08 / 2009 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 09 Recordings / 1998 / downtempo, dub |  |
| 35 | Artist 06 – Track 033 | Label 08 / 2009 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 09 Recordings / 1998 / trance |  |
| 36 | Artist 06 – Track 034 | Label 08 / 2009 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 09 Recordings / 1998 / downtempo, dub |  |
| 37 | Artist 06 – Track 035 | Label 08 / 2009 / Psy-Trance | Album 15: **Label 09 Recordings** / **1997** / Goa Trance | Label 09 Recordings / 1997 / electronic, goa trance |  |
| 38 | Artist 06 – Track 036 | Label 08 / 2009 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 09 Recordings / 1998 / downtempo, dub |  |
| 39 | Artist 06 – Track 037 | Label 08 / 2009 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 09 Recordings / 1998 / downtempo, dub |  |
| 40 | Artist 06 – Track 038 | Label 08 / 2009 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 31 Records / 1998 / ambient, electronic |  |
| 41 | Artist 06 – Track 039 | Label 08 / 2009 / Electronica | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 09 Recordings / 1998 / downtempo, dub |  |
| 42 | Artist 03 – Track 040 | Label 16 Records / 2009 / Electronica | Album 16: Label 16 Records / 2009 / **Goa Trance** | Label 16 Records / 2009 / electronic, goa trance |  |
| 43 | Artist 03 – Track 005 | Label 16 Records / 2009 / Electronica | Album 05: **LABEL 15** / **2006** / **Goa Trance** | Label 15 / 2006 / electronic, goa trance |  |
| 44 | Artist 03 – Track 041 | Label 16 Records / 2009 / Electronica | Album 16: Label 16 Records / 2009 / **Goa Trance** | Label 16 Records / 2009 / electronic, goa trance |  |
| 45 | Artist 03 – Track 042 | Label 16 Records / 2009 / Electronica | Album 16: Label 16 Records / 2009 / **Goa Trance** | Label 16 Records / 2009 / electronic, goa trance |  |
| 46 | Artist 03 – Track 043 | Label 16 Records / 2009 / Electronica | Album 16: Label 16 Records / 2009 / **Goa Trance** | Label 16 Records / 2009 / electronic, goa trance |  |
| 47 | Artist 03 – Track 044 | Label 16 Records / 2009 / Electronica | Album 16: Label 16 Records / 2009 / **Goa Trance** | Label 16 Records / 2009 / electronic, goa trance |  |
| 48 | Artist 03 – Track 045 | Label 16 Records / 2009 / Electronica | Album 16: Label 16 Records / 2009 / **Goa Trance** | Label 16 Records / 2009 / electronic, goa trance |  |
| 49 | Artist 03 – Track 046 | Label 16 Records / 2009 / Electronica | Album 16: Label 16 Records / 2009 / **Goa Trance** | Label 16 Records / 2009 / electronic, goa trance |  |
| 50 | Artist 07 – Track 047 | Label 16 Records / 2009 / Electronica | Album 17: Label 16 Records / **2006** / Goa Trance, Downtempo | Label 16 Records / 2006 / ambient, electronic |  |
| 51 | Artist 04 – Track 048 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 49 Records / 2007 / electronic, goa trance |  |
| 52 | Artist 04 – Track 049 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 53 | Artist 04 – Track 050 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 54 | Artist 04 – Track 051 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 55 | Artist 04 – Track 052 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 56 | Artist 04 – Track 053 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 57 | Artist 04 – Track 054 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 58 | Artist 04 – Track 055 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 59 | Artist 04 – Track 056 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 60 | Artist 04 – Track 006 | Label 16 Records / 2009 / Electronica | Album 06: Label 16 Records / **2007** / **Goa Trance** | Label 16 Records / 2007 / electronic, goa trance |  |
| 61 | Artist 08 – Track 057 | Label 20 / 1999 / Trance (Main Floor) | Album 18: **Label 23 Records** / 1999 / Goa Trance | Label 24 Records / 1999 / electronic, psytrance |  |
| 62 | Artist 08 – Track 058 | Label 20 / 1999 / Electronica | Album 18: Label 20 Records / 1999 / **Goa Trance** | Label 24 Records / 1999 / electronic, trance |  |
| 63 | Artist 08 – Track 059 | Label 20 / 1997 / Trance (Main Floor) | Album 19: **Label 25** / 1997 / Goa Trance | Label 20 Records / 1997 / electronic, goa trance |  |
| 64 | Artist 08 – Track 060 | Label 20 / 1997 / Trance (Main Floor) | Album 19: **Label 25** / 1997 / Goa Trance | Label 20 Records / 1997 / electronic, goa trance |  |
| 65 | Artist 08 – Track 061 | Label 20 / 1997 / Trance (Main Floor) | Album 19: **Label 25** / 1997 / Goa Trance | Label 20 Records / 1997 / trance |  |
| 66 | Artist 08 – Track 062 | Label 20 / 1997 / Trance (Main Floor) | Album 19: **Label 25** / 1997 / Goa Trance | Label 20 Records / 1997 / electronic, goa trance |  |
| 67 | Artist 08 – Track 063 | Label 20 / 1997 / Trance (Main Floor) | Album 19: **Label 25** / 1997 / Goa Trance | Label 20 Records / 1997 / electronic, goa trance |  |
| 68 | Artist 08 – Track 064 | Label 20 / 1997 / Trance (Main Floor) | Album 19: **Label 25** / 1997 / Goa Trance | Label 20 Records / 1997 / electronic, goa trance |  |
| 69 | Artist 08 – Track 065 | Label 20 / 1997 / Electronica | Album 19: **Label 25** / 1997 / **Goa Trance** | Label 20 Records / 1997 / electronic, goa trance |  |
| 70 | Artist 08 – Track 066 | Label 20 / 1996 / Trance (Main Floor) | Album 20: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, goa trance |  |
| 71 | Artist 08 – Track 067 | Label 20 / 1996 / Trance (Main Floor) | Album 21: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, psytrance |  |
| 72 | Artist 08 – Track 068 | Label 20 / 1996 / Trance (Main Floor) | Album 20: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, goa trance |  |
| 73 | Artist 08 – Track 069 | Label 20 / 1996 / Trance (Main Floor) | Album 20: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, trance |  |
| 74 | Artist 08 – Track 070 | Label 20 / 1996 / Trance (Main Floor) | Album 20: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, goa trance |  |
| 75 | Artist 08 – Track 071 | Label 20 / 1996 / Trance (Main Floor) | Album 20: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, ambient |  |
| 76 | Artist 08 – Track 072 | Label 20 / 1996 / Trance (Main Floor) | Album 20: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, goa trance |  |
| 77 | Artist 08 – Track 073 | Label 20 / 1996 / Trance (Main Floor) | Album 20: **Label 21 Records** / 1996 / Goa Trance | Label 22 / 1996 / electronic, goa trance |  |
| 78 | Artist 09 – Track 074 | Label 16 Records / 2014 / Psy-Trance | Album 22: **Label 26 Records (2)** / **1999** / Goa Trance, Trance | Label 16 Records / 2014 / ambient, downtempo |  |
| 79 | Artist 08 – Track 060 | Label 23 Records / 2017 / Psy-Trance | Album 19: **Label 25** / **1997** / Goa Trance | Label 20 Records / 1997 / electronic, goa trance |  |
| 80 | Artist 10 – Track 075 | Label 01 Records Ltd / 2018 / Electronica | Album 23: Label 01 Records / **2001** / Psy-Trance, Tribal, Downtempo, Dub, Ambient | Label 01 Records / 2008 / downtempo, electronic |  |
| 81 | Artist 11 – Track 076 | Label 27 / 2004 / Psy-Trance | Album 24: **Label 28 Productions** / 2004 / Downtempo, Psy-Trance | Label 27 / 2004 / psytrance, electronic |  |
| 82 | Artist 12 – Track 077 | Label 29 / 2019 / Psy-Trance | Album 25: **Label 30 Productions** / **1996** / Goa Trance | Label 30 Productions / 1995 / electronic, goa trance |  |
| 83 | Artist 13, Artist 14, Artist 15 – Track 078 | Label 28 Productions / 2000 / Psy-Trance | Album 26: Label 28 Productions / **0** / Psy-Trance, Goa Trance | not found |  |
| 84 | Artist 15 – Track 079 | Label 28 Productions / 2000 / Psy-Trance | Album 26: **Label 31 Records (2)** / 2000 / Psy-Trance, Goa Trance | not found |  |
| 85 | Artist 16, Artist 15 – Track 080 | Label 28 Productions / 1999 / Psy-Trance | Album 27: **Label 32 Records** / **2009** / Psy-Trance, Goa Trance | Label 33 Productions / 2014 / psytrance |  |
| 86 | Artist 17 – Track 081 | Label 34 / 2020 / Psy-Trance | Album 28: **Label 35 Records** / **1997** / Goa Trance, Tribal | Label 35 Records / 1997 / electronic, goa trance |  |
| 87 | Artist 18 – Track 082 | Label 36 / 1999 / Psy-Trance | Album 29: Label 36 Records / **2021** / Psy-Trance | Label 26 Records / 1998 / goa trance, psytrance |  |
| 88 | Artist 06 – Track 011 | Label 29 / 2021 / Psy-Trance | Album 30: **Label 09 Recordings** / **1997** / Goa Trance | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 89 | Artist 06 – Track 038 | Label 29 / 2021 / Psy-Trance | Album 13: **Label 09 Recordings** / **1998** / Goa Trance, Downtempo, Dub, Progressive Trance, Tribal, Industrial, Psy-Trance | Label 31 Records / 1998 / ambient, electronic |  |
| 90 | Artist 06 – Track 018 | Label 29 / 2021 / Psy-Trance | Album 09: **Label 09 Recordings** / **1997** / Goa Trance, Acid, Tribal, Downtempo | Label 09 Recordings / 1997 / downtempo, electronic |  |
| 91 | Artist 07 – Track 047 | Label 37 / 2022 / Psy-Trance | Album 17: **Label 16 Records** / **2006** / Goa Trance, Downtempo | Label 16 Records / 2006 / ambient, electronic |  |
| 92 | Artist 07 – Track 083 | Label 37 / 2022 / Psy-Trance | Album 31: **Label 16 Records** / **2013** / Goa Trance | Label 16 Records / 2013 / electronic, goa trance |  |
| 93 | Artist 07 – Track 084 | Label 37 / 2022 / Psy-Trance | Album 31: **Label 16 Records** / **2013** / Goa Trance | Label 16 Records / 2013 / electronic, goa trance |  |
| 94 | Artist 19 – Track 085 | Label 38 / 2011 / Electronica | Album 32: **Label 39 Music** / 2011 / Dub, Downtempo, Dubstep, Ambient | Label 39 Music / 2011 / electronic, ambient |  |
| 95 | Artist 01 – Track 003 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 03: **Label 14 Records** / **1994** / Goa Trance | Label 14 Records / 1994 / electronic, goa trance |  |
| 96 | Artist 01 – Track 008 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 08: **Label 14 Records** / **1995** / Goa Trance | Label 14 Records / 1995 / goa trance, electronic |  |
| 97 | Artist 01 – Track 086 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 08: **Label 14 Records** / **1995** / Goa Trance | Label 14 Records / 1995 / goa trance, electronic |  |
| 98 | Artist 01 – Track 087 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 08: **Label 14 Records** / **1995** / Goa Trance | Label 14 Records / 1995 / goa trance, electronic |  |
| 99 | Artist 01 – Track 088 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 08: **Label 14 Records** / **1995** / Goa Trance | Label 21 Records / 1995 / electronic, goa trance |  |
| 100 | Artist 01 – Track 089 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 08: **Label 14 Records** / **1995** / Goa Trance | Label 14 Records / 1995 / goa trance, electronic |  |
| 101 | Artist 01 – Track 090 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 08: **Label 14 Records** / **1995** / Goa Trance | Label 14 Records / 1995 / electronic, goa trance |  |
| 102 | Artist 01 – Track 091 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 08: **Label 14 Records** / **1995** / Goa Trance | Label 14 Records / 1995 / goa trance, electronic |  |
| 103 | Artist 01 – Track 092 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 33: Label 01 Records / **1997** / Goa Trance | Label 01 Records / 1997 / electronic, goa trance |  |
| 104 | Artist 01 – Track 093 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 33: Label 01 Records / **1997** / Goa Trance | Label 01 Records / 1997 / electronic, goa trance |  |
| 105 | Artist 01 – Track 001 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 01: **Label 14 Records** / **1996** / Goa Trance | Label 14 Records / 1996 / electronic, goa trance |  |
| 106 | Artist 01 – Track 094 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 33: Label 01 Records / **1997** / Goa Trance | Label 01 Records / 1997 / electronic, goa trance |  |
| 107 | Artist 01 – Track 095 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 34: Label 01 Records / **1996** / Goa Trance | Label 01 Records / 1996 / electronic, goa trance |  |
| 108 | Artist 01 – Track 096 | Label 01 Records Ltd / 2024 / Psy-Trance | Album 33: Label 01 Records / **1997** / Goa Trance | Label 01 Records / 1997 / electronic, goa trance |  |
| 109 | Artist 20 – Track 097 | Label 34 / 2021 / Psy-Trance | Album 35: **Label 40 Tonträger** / **1994** / Goa Trance | Label 14 Records / 1993 / electronic, goa trance |  |
| 110 | Artist 21 – Track 098 | Label 28 Productions / 1997 / Psy-Trance | Album 36: **Label 41** / 1997 / Psy-Trance, Goa Trance, Breakbeat | Label 42 / 1997 / breakbeat, electronic |  |
| 111 | Artist 22 – Track 099 | Label 43 Recordings / 2003 / Psy-Trance | Album 37: **Label 44** / 2003 / Psy-Trance, Downtempo | Label 44 / 2003 / electronic, psytrance |  |
| 112 | Artist 23 – Track 100 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 113 | Artist 23 – Track 101 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 114 | Artist 23 – Track 102 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 115 | Artist 23 – Track 103 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 116 | Artist 23 – Track 104 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 117 | Artist 23 – Track 105 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 118 | Artist 23 – Track 106 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 119 | Artist 23 – Track 107 | Label 28 Productions / 1997 / Psy-Trance | Album 38: **Label 45** / 1997 / Goa Trance, Psy-Trance | Label 45 (Hebrew spelling) / 1997 / electronic, goa trance |  |
| 120 | Artist 24 – Track 108 | Label 28 Productions / 1998 / Psy-Trance | Album 39: **Label 14 Records** / 1998 / Goa Trance, Psy-Trance | Label 14 Records / 1998 / electronic, goa trance |  |
| 121 | Artist 24 – Track 109 | Label 28 Productions / 1998 / Psy-Trance | Album 39: **Label 14 Records** / 1998 / Goa Trance, Psy-Trance | Label 14 Records / 1998 / trance |  |
| 122 | Artist 25 – Track 110 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Goa Trance** | Label 47 Records / 1998 / goa trance, electronic |  |
| 123 | Artist 25 – Track 111 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Goa Trance** | Label 47 Records / 1998 / goa trance, electronic |  |
| 124 | Artist 25 – Track 112 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Goa Trance** | Label 47 Records / 1998 / electronic, goa trance |  |
| 125 | Artist 25 – Track 113 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Goa Trance** | Label 47 Records / 1998 / electronic, goa trance |  |
| 126 | Artist 25 – Track 114 | Label 48 U.K. / 2004 / Pop | Album 41: **Label 46** / **1998** / **Trance, Goa Trance** | Label 47 Records / 1998 / goa trance, electronic |  |
| 127 | Artist 25 – Track 115 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Goa Trance** | Label 47 Records / 1998 / electronic, goa trance |  |
| 128 | Artist 25 – Track 116 | Label 48 U.K. / 2004 / Pop | Album 41: **Label 46** / **1998** / **Trance, Goa Trance** | Label 47 Records / 1998 / electronic, goa trance |  |
| 129 | Artist 25 – Track 117 | Label 48 U.K. / 2004 / Pop | Album 42: **Label 46** / **1998** / **Trance, Goa Trance** | Label 47 Records / 1998 / goa trance, electronic |  |
| 130 | Artist 25 – Track 118 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Goa Trance** | Label 47 Records / 1998 / goa trance, electronic |  |
| 131 | Artist 25 – Track 119 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Goa Trance** | Label 48 Japan / 1998 / goa trance, electronic |  |
| 132 | Artist 09 – Track 120 | Label 26 Records / 1999 / Dance / Pop | Album 22: Label 26 Records (2) / 1999 / **Goa Trance, Trance** | Label 26 Records / 1999 / electronic, goa trance |  |
| 133 | Artist 25 – Track 121 | Label 48 U.K. / 2004 / Pop | Album 40: **Label 46** / **1998** / **Trance, Goa Trance** | Label 46 Records / 1998 / electronic, goa trance |  |
