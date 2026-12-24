const release = document.querySelector("#release-line");
// One button per installer. Their hrefs are fixed in the HTML (releases/latest/download/...),
// so they work without this script; the release lookup below only adds the version and size.
const downloads = [
  { link: document.querySelector("#download-mac"), asset: "Flackey.pkg" },
  { link: document.querySelector("#download-mac-intel"), asset: "Flackey-Intel.pkg" },
  { link: document.querySelector("#download-windows"), asset: "Flackey-Setup.exe" },
];
const notesList = document.querySelector("#release-notes-list");
const RELEASES_URL = "https://github.com/EyalDelarea/flackey/releases";

const formatReleaseDate = (iso) =>
  new Intl.DateTimeFormat("en-GB", {
    day: "numeric",
    month: "long",
    year: "numeric",
  }).format(new Date(iso));

// For anything from the API that goes into markup, text or attribute alike.
const esc = (s) =>
  String(s)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");

// Turns the small Markdown subset GitHub's generated release notes use into
// markup: headings, bullets, bold/code, markdown links, and bare PR/compare URLs.
// Escapes first, so nothing in a PR title can inject HTML -- markdown syntax
// is only ever matched against already-escaped text, and the whole line is
// scanned in one replace() pass so an inserted <a>/<strong> is never rescanned.
function renderReleaseBody(body) {
  const inline = (s) =>
    esc(s).replace(
      /`([^`]+)`|\*\*(.+?)\*\*|\[([^\]]+)\]\((https?:\/\/[^)\s]+)\)|(https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/pull\/(\d+))\b|(https:\/\/github\.com\/[\w.-]+\/[\w.-]+\/(?:compare|commits)\/(\S+))|(https?:\/\/\S+)/g,
      (match, code, bold, linkText, linkUrl, prUrl, prNum, diffUrl, diffRange, anyUrl) => {
        if (code !== undefined) return `<code>${code}</code>`;
        if (bold !== undefined) return `<strong>${bold}</strong>`;
        if (linkUrl)
          return `<a href="${linkUrl}" target="_blank" rel="noopener">${linkText}</a>`;
        if (prUrl)
          return `<a class="release-note-pr" href="${prUrl}" target="_blank" rel="noopener">#${prNum}</a>`;
        if (diffUrl)
          return `<a class="release-note-compare" href="${diffUrl}" target="_blank" rel="noopener">${diffRange}</a>`;
        return `<a href="${anyUrl}" target="_blank" rel="noopener">${anyUrl}</a>`;
      },
    );
  const categoryHeading = (text) => {
    const glyphs = Array.from(text);
    const first = glyphs[0] || "";
    const hasIcon = first && !/[A-Za-z0-9#]/.test(first);
    return hasIcon
      ? `<h4><span class="release-note-icon" aria-hidden="true">${first}</span><span>${inline(glyphs.slice(1).join("").trim())}</span></h4>`
      : `<h4>${inline(text)}</h4>`;
  };
  let html = "";
  let inList = false;
  const closeList = () => {
    if (inList) html += "</ul>";
    inList = false;
  };
  let inComment = false;
  for (const raw of (body || "").split("\n")) {
    const line = raw.trim();
    if (!line) continue;
    if (inComment) {
      inComment = !line.includes("-->");
      continue;
    }
    if (line.startsWith("<!--")) {
      inComment = !line.includes("-->");
      continue;
    }
    const heading = line.match(/^(#{2,6})\s+(.+)$/);
    if (heading) {
      closeList();
      html += heading[1].length === 2
        ? `<h3>${inline(heading[2])}</h3>`
        : categoryHeading(heading[2]);
    } else if (/^[-*]\s+/.test(line)) {
      if (!inList) {
        html += "<ul>";
        inList = true;
      }
      html += `<li>${inline(line.replace(/^[-*]\s+/, ""))}</li>`;
    } else {
      closeList();
      html += `<p>${inline(line)}</p>`;
    }
  }
  closeList();
  return html;
}

// The newest published release that is not a pre-release: a pre-release is a branch build
// handed to a tester, and the in-app update check skips them for the same reason.
//
// Progressive enhancement only. The API allows 60 unauthenticated requests an hour per address,
// so it can fail or hang; the download buttons already work, and the notes fall back to a link.
const RELEASE_LOOKUP_MS = 7000;
const releaseLookup = new AbortController();
const releaseTimer = setTimeout(() => releaseLookup.abort(), RELEASE_LOOKUP_MS);
fetch("https://api.github.com/repos/EyalDelarea/flackey/releases?per_page=10", {
  signal: releaseLookup.signal,
})
  .then((response) => {
    if (!response.ok) throw new Error(`Release lookup failed: ${response.status}`);
    return response.json();
  })
  .then((releases) => {
    const published = Array.isArray(releases)
      ? releases.filter((item) => !item.draft && !item.prerelease)
      : [];
    const data = published[0];
    if (!data) throw new Error("No published release");
    for (const { link, asset: name } of downloads) {
      const asset = data.assets?.find((item) => item.name === name);
      const size = link?.parentElement?.querySelector(".download-size");
      if (size && asset?.size) size.textContent = ` · ${(asset.size / 1e6).toFixed(0)} MB`;
    }
    const version = String(data.tag_name || "").replace(/^v/, "");
    if (release)
      release.textContent = `Version ${version} · ${formatReleaseDate(data.published_at)}`;

    if (notesList) {
      // Escaped like the notes themselves; the page link must also be one of this repo's releases.
      const pageUrl = String(data.html_url || "").startsWith(`${RELEASES_URL}/`)
        ? data.html_url
        : RELEASES_URL;
      const title = `<span class="release-note-title">
            <span>v${esc(version)}</span>
            <time datetime="${esc(data.published_at)}">${esc(formatReleaseDate(data.published_at))}</time>
          </span>`;
      notesList.innerHTML = `<details class="release-note">
            <summary>
              ${title}
              <span class="release-note-toggle" aria-hidden="true"></span>
            </summary>
            <div class="release-note-body">
              ${renderReleaseBody(data.body)}
              <p class="release-note-link">
                <a href="${esc(pageUrl)}" target="_blank" rel="noopener">View release on GitHub</a>
              </p>
            </div>
          </details>
          <p class="release-notes-more">
            <a href="${RELEASES_URL}" target="_blank" rel="noopener">View other releases on GitHub</a>
          </p>`;
    }
  })
  .catch(() => {
    // The static line under the picker already reads fine, so it is left as it is.
    if (notesList)
      notesList.innerHTML = `<p class="release-notes-status">Couldn’t load release notes.
          See <a href="${RELEASES_URL}" target="_blank" rel="noopener">GitHub releases</a>
          for what changed.</p>`;
  })
  .finally(() => clearTimeout(releaseTimer));

// Mac or Windows: the choice shows that OS's download with its install guide.
// A visitor on Windows starts on Windows; a Mac or anything unrecognised starts on Mac.
// Phones, tablets, Linux and ChromeOS can't run either installer, so they get a note
// instead of a download, and can still pick a tab to read the install steps.
const osTabs = [...document.querySelectorAll('.os-picker [role="tab"]')];
const platformNote = document.querySelector("#platform-note");
function chooseOs(chosen) {
  for (const tab of osTabs) {
    const selected = tab === chosen;
    tab.setAttribute("aria-selected", String(selected));
    tab.tabIndex = selected || (!chosen && tab === osTabs[0]) ? 0 : -1;
    const panel = document.getElementById(tab.getAttribute("aria-controls"));
    if (panel) panel.hidden = !selected;
  }
  if (platformNote) platformNote.hidden = Boolean(chosen);
}
for (const tab of osTabs) {
  tab.addEventListener("click", () => chooseOs(tab));
  tab.addEventListener("keydown", (event) => {
    const step = { ArrowRight: 1, ArrowLeft: -1 }[event.key];
    if (!step) return;
    event.preventDefault();
    const next = osTabs[(osTabs.indexOf(tab) + step + osTabs.length) % osTabs.length];
    chooseOs(next);
    next.focus();
  });
}
function visitorPlatform() {
  const ua = navigator.userAgent;
  // iPadOS Safari reports itself as a Mac; a touch screen gives it away.
  const iPad = /Macintosh/.test(ua) && navigator.maxTouchPoints > 1;
  // Android user agents also say Linux, so the mobile checks come first.
  if (iPad || /Android|iPhone|iPad|iPod|Mobile|CrOS|Linux/.test(ua)) return "other";
  if (/Windows/.test(ua)) return "windows";
  return "mac";
}
const platform = visitorPlatform();
if (platform === "windows") chooseOs(document.querySelector("#os-tab-windows"));
else if (platform === "other") chooseOs(null);

// The product film. It starts muted the first time it is mostly on screen, pauses
// when scrolled away, and plays through once. Visitors who ask for reduced motion
// get the poster and the play button only. The browser's own controls are the
// fallback in the HTML; they come off here in favour of the two on the film.
const filmVideo = document.querySelector("#film-video");
if (filmVideo) {
  const frame = filmVideo.closest(".film-frame");
  const controls = frame.querySelector(".film-controls");
  const playBtn = frame.querySelector(".film-play");
  const soundBtn = frame.querySelector(".film-sound");
  const soundLabel = frame.querySelector(".film-sound-label");
  const failedNote = frame.querySelector(".film-failed");
  // Set once someone presses pause, so scrolling back never overrides them.
  let heldByVisitor = false;
  let failed = false;
  filmVideo.removeAttribute("controls");
  filmVideo.muted = true;
  controls.hidden = false;

  const sync = () => {
    const paused = filmVideo.paused;
    frame.classList.toggle("is-paused", paused);
    frame.classList.toggle("is-unmuted", !filmVideo.muted);
    playBtn.setAttribute("aria-label", paused ? "Play the film" : "Pause the film");
    soundBtn.setAttribute("aria-label", filmVideo.muted ? "Turn sound on" : "Turn sound off");
    soundLabel.textContent = filmVideo.muted ? "Sound on" : "Sound off";
    soundBtn.hidden = failed;
    failedNote.hidden = !failed;
  };
  // The film is white and the page is black, so its light comes up when it first plays
  // instead of cutting in; from then on the frame it stopped at stays lit.
  frame.classList.add("has-lights");
  filmVideo.addEventListener("playing", () => {
    frame.classList.add("is-lit");
    frame.parentElement.classList.add("is-lit");
  });
  const play = () => {
    if (failed) {
      failed = false;
      filmVideo.load();
    }
    filmVideo.play().catch(sync);
  };
  // A film that cannot load still counts as playing to the browser: stop it, and say so.
  // Play tries again.
  const fail = () => {
    failed = true;
    filmVideo.pause();
    sync();
  };
  filmVideo.addEventListener("error", fail);
  filmVideo.querySelector("source").addEventListener("error", fail);
  const toggle = () => {
    if (filmVideo.paused) {
      heldByVisitor = false;
      play();
    } else {
      heldByVisitor = true;
      filmVideo.pause();
    }
  };
  ["play", "pause", "ended", "volumechange"].forEach((e) => filmVideo.addEventListener(e, sync));
  playBtn.addEventListener("click", toggle);
  filmVideo.addEventListener("click", toggle);
  soundBtn.addEventListener("click", () => {
    filmVideo.muted = !filmVideo.muted;
    // Asking for sound is asking to hear it, so a stopped film starts too.
    if (!filmVideo.muted && filmVideo.paused) {
      heldByVisitor = false;
      play();
    }
  });
  sync();

  // Nobody watches a film in a hidden tab. It comes back with the tab only if the tab
  // going away is what stopped it, or if it was about to start by itself.
  let playsOnReturn = false;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      playsOnReturn = !filmVideo.paused;
      filmVideo.pause();
    } else if (playsOnReturn) {
      playsOnReturn = false;
      play();
    }
  });

  const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (!reduceMotion && "IntersectionObserver" in window) {
    new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting) {
          // Only a muted film comes back on its own; with sound on it waits for play.
          if (!failed && !heldByVisitor && !filmVideo.ended && filmVideo.paused && filmVideo.muted) {
            if (document.hidden) playsOnReturn = true;
            else play();
          }
        } else {
          playsOnReturn = false;
          if (!filmVideo.paused) filmVideo.pause();
        }
      },
      { threshold: 0.4 },
    ).observe(filmVideo);
  }
}

// The four "Recently added" cards. Each acts its feature out in the app's own words
// (web/src/components: BatchFinished, NewSinceImportCard, WaitingShelf, RequestRow) and
// rests on its last step. A story is a list of steps, [seconds from its start, the
// names of what is on show, and for some a number or a line that changes]; site.css
// draws the way from one step to the next. One card moves at a time: in a row they take
// turns from left to right, in a single column the one nearest the middle of the screen
// plays. Like the demos below, they repeat while in view, and start over after leaving it.
const wnGrid = document.querySelector(".wn-grid");
if (wnGrid && "IntersectionObserver" in window && !matchMedia("(prefers-reduced-motion: reduce)").matches) {
  const looked = (h) => `looked ${h} h ago · ${h < 6 ? `next look in ${6 - h} h` : "looking again now"}`;
  const STORIES = [
    [
      [0, "missing ask"],
      [1.3, "missing ask press"],
      [1.5, "missing busy"],
      [2.3, "getting"],
      [4.1, "complete"],
    ],
    [
      [0, "new ask", 8],
      [0.7, "new ask", 9],
      [1.1, "new ask", 10],
      [1.5, "new ask", 11],
      [1.9, "new ask", 12],
      [3.1, "new ask press", 12],
      [3.3, "new busy", 12],
      [4.0, "clear", 12],
    ],
    [
      [0, "waiting", 1],
      [1.1, "waiting", 2],
      [1.6, "waiting", 3],
      [2.1, "waiting", 4],
      [2.6, "waiting", 5],
      [3.1, "waiting", 6],
      [4.1, "getting", 6],
      [5.9, "found", 6],
    ],
    [
      [0, "offer ask"],
      [1.3, "offer ask press"],
      [1.5, "offer busy"],
      [3.3, "swapped"],
    ],
  ];
  const REST = 1.3; // on the last step, before the next card's turn
  const LAST_REST = 3; // and once every card has had one
  const cards = [...wnGrid.querySelectorAll(".wn-panel")].map((panel, i) => ({
    panel,
    story: STORIES[i],
    parts: [...panel.querySelectorAll("[data-on]")],
    count: panel.querySelector(".wn-count"),
    sleeves: [...panel.querySelectorAll(".wn-sleeves i")],
    look: panel.querySelector(".wn-look"),
    step: -1,
    t: 0,
    seen: false,
  }));

  const show = (card, step) => {
    if (step === card.step) return;
    card.step = step;
    const [, names, n] = card.story[step];
    card.panel.dataset.step = names;
    for (const part of card.parts)
      part.classList.toggle("show", part.dataset.on.split(" ").some((name) => names.split(" ").includes(name)));
    if (card.count) {
      card.count.textContent = `${n} new tracks for Rekordbox`;
      card.sleeves.forEach((sleeve, i) => sleeve.classList.toggle("due", i >= n));
    }
    if (card.look) card.look.textContent = looked(n);
  };
  const rewind = (card) => {
    card.t = 0;
    show(card, 0);
  };
  cards.forEach((card) => {
    card.sleeves.forEach((sleeve, i) => sleeve.style.setProperty("--n", i));
    rewind(card);
  });

  let live = null;
  let frame = 0;
  let last = 0;
  const column = () => cards[0].panel.offsetLeft === cards[1].panel.offsetLeft;
  const setLive = (card) => {
    if (card === live) return;
    live?.panel.classList.remove("playing");
    live = card;
    live?.panel.classList.add("playing");
    if (live && live.step === live.story.length - 1) rewind(live);
  };
  const offCentre = ({ panel }) => {
    const r = panel.getBoundingClientRect();
    return Math.abs((r.top + r.bottom) / 2 - innerHeight / 2);
  };
  // In a column: keep to the card that is playing until another is clearly nearer.
  const nearest = () => {
    const near = cards.filter((c) => c.seen).sort((a, b) => offCentre(a) - offCentre(b))[0];
    return live?.seen && near && offCentre(live) < offCentre(near) + 40 ? live : near;
  };
  const after = (card) => {
    const from = cards.indexOf(card);
    for (let k = 1; k <= cards.length; k++) {
      const next = cards[(from + k) % cards.length];
      if (next.seen) return next;
    }
    return null;
  };

  const tick = (now) => {
    // A hidden tab gets no frames; coming back to one must not skip ahead. And a frame's
    // own time can be earlier than the clock read that asked for it (Firefox): never go back.
    const dt = Math.max(0, Math.min(now - last, 100)) / 1000;
    last = now;
    live.t += dt;
    const { story, t } = live;
    let step = story.length - 1;
    while (t < story[step][0]) step--;
    show(live, step);
    const next = after(live);
    const over = cards.indexOf(next) <= cards.indexOf(live);
    if (t > story[story.length - 1][0] + (over ? LAST_REST : REST)) {
      if (next === live || column()) rewind(live);
      else setLive(next);
    }
    frame = requestAnimationFrame(tick);
  };
  const cast = () => {
    if (!cards.some((c) => c.seen)) setLive(null);
    else if (column()) setLive(nearest());
    else if (!live?.seen) setLive(live ? after(live) : cards.find((c) => c.seen));
    if (live && !frame) {
      last = performance.now();
      frame = requestAnimationFrame(tick);
    } else if (!live) {
      cancelAnimationFrame(frame);
      frame = 0;
    }
  };
  const watch = new IntersectionObserver(
    (entries) => {
      for (const { target, intersectionRatio } of entries) {
        const card = cards.find((c) => c.panel === target);
        card.seen = intersectionRatio >= 0.7;
        if (intersectionRatio === 0) rewind(card);
      }
      cast();
    },
    { threshold: [0, 0.7] },
  );
  cards.forEach((card) => watch.observe(card.panel));
  let asked = false;
  addEventListener(
    "scroll",
    () => {
      if (!live || asked || !column()) return;
      asked = true;
      requestAnimationFrame(() => {
        asked = false;
        cast();
      });
    },
    { passive: true },
  );
}

// The playlist demo. Every value below is interpolated per frame rather than
// stepped between a handful of states, which is what keeps it from reading as a
// recording of a few screenshots. An album or playlist link queues every track
// at once, so the rows run one state machine staggered in time rather than each
// carrying its own cue sheet. Nine tracks are queued and three are shown, which
// is what a list scrolled to the top looks like; the counter and the bar cover
// all nine. The third track's first copy does not pass the lossless check, so
// Flackey connects to the next person who has it. The status lines are the app's
// own words, from web/src/presentation.ts.
const plDemo = document.querySelector("#playlist-demo");
if (plDemo) {
  const urlText = plDemo.querySelector(".ad-url");
  const summary = plDemo.querySelector(".ad-summary");
  const barFill = plDemo.querySelector(".ad-groupbar-fill");
  const moreLine = plDemo.querySelector(".ad-more");
  const groupSec = plDemo.querySelector(".ad-groupsec");
  const rows = [...plDemo.querySelectorAll(".ad-row")];

  const URL_TEXT = "music.youtube.com/playlist?list=OLAK5uy_nq8bhlHsmgmKdzp5ZH5dkdv9x0_XGfQ3s";
  const PLACEHOLDER = "YouTube, YouTube Music, or Spotify";
  const CIRC = 2 * Math.PI * 19; // matches Platter.tsx's geometry

  // Master cue sheet, in seconds.
  const T = {
    typeStart: 0.5,
    typeEnd: 2.0,
    press: 2.25,
    groupIn: 2.5,
    fadeOut: 15.4,
    loop: 16.6,
  };

  // The album, in order. `at` is when the track's row starts relative to
  // groupIn; only the first three have a row on the page, but all nine feed the
  // counter and the bar. `reject` marks the one whose first copy is lossy.
  const TRACKS = [
    { at: 0.0 },
    { at: 0.5 },
    { at: 1.0, reject: true },
    { at: 1.5 },
    { at: 2.0 },
    { at: 2.5 },
    { at: 3.0 },
    { at: 3.5 },
    { at: 4.0 },
  ];

  // Row-local cue sheets, in seconds after that row's own start. A rejected
  // copy costs the track about a second and a half of extra searching.
  const PLAIN = { found: 1.35, dlStart: 1.85, dlEnd: 5.6, verify: 6.0, done: 6.7 };
  const RETRY = {
    lossy: 1.35,
    rejected: 1.95,
    found: 2.85,
    dlStart: 3.35,
    dlEnd: 7.0,
    verify: 7.4,
    done: 8.1,
  };

  const last = {};
  const put = (node, key, value) => {
    if (last[key] === value) return;
    last[key] = value;
    node.textContent = value;
  };
  const setStyle = (node, key, prop, value) => {
    if (last[key] === value) return;
    last[key] = value;
    node.style[prop] = value;
  };
  const toggle = (node, cls, on) => node.classList.toggle(cls, on);
  const clamp01 = (n) => (n < 0 ? 0 : n > 1 ? 1 : n);
  const ramp = (t, from, to) => clamp01((t - from) / (to - from));

  const cuesFor = (track) => (track.reject ? RETRY : PLAIN);

  // Phase is worked out for all nine tracks, including the five with no row on
  // the page, so the counter and the bar describe the whole album.
  const phaseOf = (i, t) => {
    const track = TRACKS[i];
    const c = cuesFor(track);
    const lt = t - T.groupIn - track.at;
    if (lt >= c.done) return "done";
    if (lt >= c.verify) return "verify";
    if (lt >= c.dlStart) return "download";
    if (lt >= c.found) return "found";
    if (track.reject && lt >= c.rejected) return "rejected";
    if (track.reject && lt >= c.lossy) return "lossy";
    return "search";
  };

  const renderRow = (row, i, t) => {
    const track = TRACKS[i];
    const c = cuesFor(track);
    const lt = t - T.groupIn - track.at; // negative until this track is reached
    const phase = phaseOf(i, t);

    const rowIn = ramp(lt, 0, 0.4);
    setStyle(row, `o${i}`, "opacity", String(rowIn));
    setStyle(row, `y${i}`, "transform", `translateY(${((1 - rowIn) * 5).toFixed(2)}px)`);

    // Every row is the same record, so they share one sleeve. It arrives when the
    // track is identified, which for a rejected copy is the lossy one rather than
    // the lossless one that replaces it.
    const artAt = track.reject ? c.lossy : c.found;
    setStyle(
      row.querySelector(".ad-art img"),
      `a${i}`,
      "opacity",
      String(ramp(lt, artAt, artAt + 0.45)),
    );

    const s = ramp(lt, c.dlStart, c.dlEnd);
    // Decelerating, with a little jitter that fades out as the transfer settles.
    // A perfectly linear sweep is the tell that it is a fake.
    const pct =
      phase === "download"
        ? clamp01(1 - Math.pow(1 - s, 1.75) + Math.sin(s * 11.3 + i) * 0.014 * (1 - s)) * 100
        : null;

    const statusEl = row.querySelector(".ad-status");
    put(
      statusEl,
      `s${i}`,
      {
        search: "Looking it up on Deezer",
        lossy: "Checking the audio for signs of a lossy source",
        rejected: "Connecting to a peer…",
        found: "Connecting to a peer…",
        download: "Downloading the file from Soulseek",
        verify: "Checking the audio is genuine and that it is the right recording",
        done: "FLAC 16/44.1 · via Soulseek",
      }[phase],
    );
    toggle(statusEl, "amber", phase === "lossy" || phase === "rejected");
    toggle(row, "washed", phase === "lossy" || phase === "rejected");

    // A track still hunting for a source has finished Search and is not yet
    // downloading, so Download is the step in progress throughout.
    const stage = {
      search: 0,
      lossy: 1,
      rejected: 1,
      found: 1,
      download: 1,
      verify: 2,
      done: 4,
    }[phase];
    [...row.querySelectorAll(".ad-step")].forEach((step, n) => {
      toggle(step, "done", n < stage);
      toggle(step, "current", n === stage);
    });

    const showPlatter = lt >= 0 && phase !== "done";
    setStyle(row.querySelector(".ad-platter"), `p${i}`, "opacity", showPlatter ? "1" : "0");
    toggle(row, "waiting", pct === null);

    const swept = pct === null ? CIRC * 0.22 : (CIRC * pct) / 100;
    row
      .querySelector(".ad-arc")
      .setAttribute("stroke-dasharray", `${swept.toFixed(2)} ${CIRC.toFixed(2)}`);
    setStyle(row.querySelector(".ad-spindle"), `n${i}`, "opacity", pct === null ? "0.5" : "0");
    put(row.querySelector(".ad-pct"), `c${i}`, pct === null ? "" : String(Math.round(pct)));

    const v = ramp(lt, c.done, c.done + 0.35);
    const badge = row.querySelector(".ad-verified");
    setStyle(badge, `v${i}`, "opacity", String(v));
    setStyle(badge, `vt${i}`, "transform", `translateY(${((1 - v) * 2).toFixed(2)}px)`);
  };

  const render = (t) => {
    const typing = t >= T.typeStart && t < T.press;
    const typed = Math.round(ramp(t, T.typeStart, T.typeEnd) * URL_TEXT.length);
    const empty = t >= T.press;
    put(urlText, "url", empty ? "" : typed === 0 ? PLACEHOLDER : URL_TEXT.slice(0, typed));
    toggle(urlText, "placeholder", !empty && typed === 0);
    toggle(plDemo, "typing", typing);
    toggle(plDemo, "pressing", t >= T.press && t < T.press + 0.18);

    const inP = ramp(t, T.groupIn, T.groupIn + 0.4);
    const outP = 1 - ramp(t, T.fadeOut, T.fadeOut + 0.6);
    setStyle(groupSec, "grp", "opacity", String(inP * outP));

    rows.forEach((row, i) => renderRow(row, i, t));

    const saved = TRACKS.filter((_, i) => phaseOf(i, t) === "done").length;
    const queued = TRACKS.length - rows.length;
    put(summary, "sum", `${TRACKS.length} tracks · ${Math.round((saved / TRACKS.length) * 100)}% filed`);
    put(moreLine, "more", `+ ${queued} more below`);
    // The bar steps as tracks land, the way the app's own does; the width
    // transition in CSS is what smooths it between steps.
    setStyle(barFill, "bf", "width", `${((saved / TRACKS.length) * 100).toFixed(1)}%`);
  };

  if (window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
    // Reduced motion gets the finished album instead of the run: every track
    // saved, which is where the sequence ends up anyway.
    render(T.groupIn + TRACKS[TRACKS.length - 1].at + RETRY.done + 1);
  } else {
    let start = null;
    let running = false;
    let frame = 0;
    const tick = (now) => {
      if (!running) return;
      if (start === null) start = now;
      render(((now - start) / 1000) % T.loop);
      frame = requestAnimationFrame(tick);
    };
    new IntersectionObserver(
      ([entry]) => {
        if (entry.isIntersecting === running) return;
        running = entry.isIntersecting;
        if (running) {
          start = null;
          frame = requestAnimationFrame(tick);
        } else {
          cancelAnimationFrame(frame);
        }
      },
      { threshold: 0.15 },
    ).observe(plDemo);
    render(0);
  }
}

// The Choose demo: play the Original Mix, switch to the Extended Mix, keep the
// Original. Silent on purpose - the site has no rights to Deezer's clips.
const chooseDemo = document.querySelector("#choose-demo");
if (chooseDemo) {
  const cards = [...chooseDemo.querySelectorAll(".ch-card")];
  const status = chooseDemo.querySelector(".ch-status");
  const LOOP = 12;
  const clip = (s) => `0:0${Math.min(9, Math.floor(Math.max(0, s)))}`;
  const press = (btn, on) => btn && btn.classList.toggle("press", on);

  const render = (t) => {
    const playing = t >= 1.2 && t < 4.6 ? 0 : t >= 4.6 && t < 8.2 ? 1 : -1;
    const chose = t >= 8.4;
    cards.forEach((c, i) => {
      c.classList.toggle("lit", i === playing);
      c.classList.toggle("chosen", chose && i === 0);
      const start = i === 0 ? 1.2 : 4.6;
      c.querySelector(".elapsed").textContent = clip(t - start);
      const rail = c.querySelector(".ch-rail i");
      if (rail) rail.style.transform = `scaleX(${i === playing ? Math.min(1, (t - start) / 30) : 0})`;
    });
    press(cards[0].querySelector(".play"), t >= 1.0 && t < 1.2);
    press(cards[1].querySelector(".play"), t >= 4.4 && t < 4.6);
    press(cards[0].querySelector(".use"), t >= 8.2 && t < 8.4);
    chooseDemo.classList.toggle("chose", chose);
    status.textContent = chose
      ? "Downloading the file from Soulseek"
      : "Needs your choice — more than one version matches. Pick the version you want.";
  };

  if (matchMedia("(prefers-reduced-motion: reduce)").matches) {
    render(3);
  } else {
    let running = false;
    let start = null;
    const tick = (now) => {
      if (!running) return;
      if (start === null) start = now;
      render(((now - start) / 1000) % LOOP);
      requestAnimationFrame(tick);
    };
    new IntersectionObserver(([e]) => {
      if (e.isIntersecting === running) return;
      running = e.isIntersecting;
      start = null;
      if (running) requestAnimationFrame(tick);
    }).observe(chooseDemo);
  }
}

// Flackey inspecting a file, in the lossless check section. One short story per
// run, about six seconds: the file drops in, its waveform unfolds into a
// spectrogram, and each check resolves only after the picture has shown its
// evidence: the top end once the fill has reached as high as it will go, the
// compression fingerprint once the loupe has read its patch. While a check is
// being made its row spins and its region on the picture is outlined in the
// same blue. The verdict lands only after both rows have resolved. While
// in view it loops on its own, real then fake then real, holding each verdict
// for a moment; a chip jumps straight to that file and the loop goes on from
// there. Everything is drawn from one
// synthetic spectrum, so the only differences between the two files are the
// two signs the check looks for: the empty top band and the regular grid.
// Illustrative, not an analysis of a real file - the caption says so.
const inspect = document.querySelector("#inspect");
if (inspect) {
  const q = (sel) => inspect.querySelector(sel);
  const stage = q(".ix-stage");
  const canvas = q(".ix-canvas");
  const ctx = canvas.getContext("2d");
  const chips = [...inspect.querySelectorAll(".ix-file")];
  const checks = q(".ix-checks");
  const rows = [...inspect.querySelectorAll(".ix-check")];
  const stamp = q(".ix-stamp");
  const reduce = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

  const NYQUIST = 22050;
  const CEILING = 16000;
  // Which way each check comes out, per file: the real one passes both, the
  // fake fails both. Any cross means Rejected.
  const OUTCOME = { real: ["ok", "ok"], fake: ["bad", "bad"] };

  // ---- Timeline, in seconds from the start of a run ----
  const T = {
    wave: 0.35, // waveform draws across
    unfold: 1.15, // it sinks and the spectrogram rises out of it
    rise: 1.0, // how long one column takes to fill
    spread: 0.32, // left-to-right lag across the panel
    // the fill is complete at unfold + spread + 0.08 + rise = 2.55
    act1: 1.15, // row 1 spins and the top band is outlined while the fill rises
    ceiling: 1.95, // the dashed ceiling draws in (fake), fully labelled by 2.7
    row1: 2.85, // top end resolves: after the fill and the ceiling label
    act2: 3.05, // row 2 spins and the loupe is outlined while it reads
    loupe: 3.05, // loupe travels out from its patch
    loupeIn: 3.55,
    scan: 3.6, // a line sweeps the loupe, both files
    scanEnd: 4.35,
    grid: 3.65, // cells inside it light up (fake), all lit by 4.49
    row2: 4.6, // compression fingerprint resolves: after the scan and the grid
    stamp: 5.1, // after both rows have finished resolving
    keep: 5.6,
    end: 6.05,
  };
  const SCAN = "69,161,255"; // the page's live blue: it ties a row to its region
  const clamp01 = (v) => (v < 0 ? 0 : v > 1 ? 1 : v);
  const span = (t, a, b) => clamp01((t - a) / (b - a));
  const outCubic = (x) => 1 - Math.pow(1 - x, 3);
  const inOutCubic = (x) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);
  const outBack = (x) => 1 + 2.70158 * Math.pow(x - 1, 3) + 1.70158 * Math.pow(x - 1, 2);
  const lerp = (a, b, f) => a + (b - a) * f;

  // ---- Colour: the record's own, from black vinyl through silver to the lamp ----
  const RAMP = [
    [0.0, [7, 7, 7]],
    [0.25, [31, 34, 41]],
    [0.5, [88, 95, 108]],
    [0.72, [172, 171, 172]],
    [0.88, [218, 203, 183]],
    [1.0, [244, 235, 221]],
  ];
  const LUT = new Uint8Array(256 * 3);
  for (let i = 0; i < 256; i++) {
    const v = i / 255;
    let k = 0;
    while (k < RAMP.length - 2 && v > RAMP[k + 1][0]) k++;
    const [p0, c0] = RAMP[k];
    const [p1, c1] = RAMP[k + 1];
    const f = (v - p0) / (p1 - p0);
    for (let c = 0; c < 3; c++) LUT[i * 3 + c] = c0[c] + (c1[c] - c0[c]) * f;
  }
  const rgb = (v, a = 1) => {
    const i = (clamp01(v) * 255) | 0;
    return `rgba(${LUT[i * 3]},${LUT[i * 3 + 1]},${LUT[i * 3 + 2]},${a})`;
  };

  // ---- The music: tones as lines, drums as stripes, a noise bed ----
  const VOICES = [
    { root: 82.41, partials: 16, gain: 1.0, rate: 0.37 },
    { root: 164.81, partials: 11, gain: 0.62, rate: 0.55 },
    { root: 246.94, partials: 9, gain: 0.44, rate: 0.28 },
    { root: 329.63, partials: 8, gain: 0.34, rate: 0.83 },
  ];
  const SEMITONES = [0, 3, 5, 7, 10, 7, 5, 3];
  const STEP = 0.125;
  const KICK = [1, 0, 0, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 0, 0];
  const SNARE = [0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 1, 0, 0, 1];
  const HAT = [1, 0, 0, 0, 1, 0, 1, 0, 1, 0, 0, 0, 1, 0, 1, 1];
  const age = (pattern, t) => {
    const now = Math.floor(t / STEP);
    for (let k = 0; k < 16; k++) {
      const i = now - k;
      if (pattern[((i % 16) + 16) % 16]) return t - i * STEP;
    }
    return 99;
  };
  const envelopes = (t) => ({
    kick: Math.exp(-age(KICK, t) * 24),
    snare: Math.exp(-age(SNARE, t) * 17),
    hat: Math.exp(-age(HAT, t) * 60),
  });
  const spectrum = (freq, t, binHz, env) => {
    let v = 0.008 * (0.3 + 0.7 / (1 + freq / 4000));
    v += 0.012 * (0.8 + 0.2 * Math.sin(t * 1.7)) * Math.exp(-Math.pow((freq - 16000) / 7000, 2));
    v += env.kick * Math.exp(-freq / 170);
    v += env.snare * 0.45 * Math.exp(-Math.pow((freq - 2200) / 2600, 2));
    v += env.snare * 0.1 * Math.exp(-Math.pow((freq - 7000) / 4000, 2));
    v += env.hat * 0.34 * Math.exp(-Math.pow((freq - 14500) / 5000, 2));
    for (const voice of VOICES) {
      const step = SEMITONES[Math.floor(t * voice.rate) % SEMITONES.length];
      const root = voice.root * Math.pow(2, step / 12);
      for (let n = 1; n <= voice.partials; n++) {
        const pf = root * n;
        if (pf > NYQUIST) break;
        const width = Math.max(1.6 * binHz, 24 + pf * 0.014);
        v += (voice.gain / Math.pow(n, 1.22)) * Math.exp(-Math.pow((freq - pf) / width, 2));
      }
    }
    return v;
  };
  const SEC_PER_COL = 0.03;
  const T0 = 600; // the voices index patterns with %, so keep model time positive

  // ---- Pictures, built once per size ----
  // The spectrogram is computed on a coarse grid and scaled up with smoothing,
  // which is both cheap and soft enough to read as light. A blurred copy is the
  // bloom: drawn additively over the image, so the loud parts glow.
  let W = 0;
  let H = 0;
  let dpr = 1;
  const pics = { real: null, fake: null };
  const blooms = { real: null, fake: null };
  const amp = []; // waveform amplitude per CSS pixel column, 0..1

  const offscreen = (w, h) => {
    const c = document.createElement("canvas");
    c.width = w;
    c.height = h;
    return c;
  };
  const build = () => {
    const rect = canvas.getBoundingClientRect();
    dpr = Math.min(2, window.devicePixelRatio || 1);
    const w = Math.max(1, Math.round(rect.width * dpr));
    const h = Math.max(1, Math.round(rect.height * dpr));
    if (w === W && h === H) return false;
    W = canvas.width = w;
    H = canvas.height = h;
    const gw = Math.max(120, Math.min(560, Math.round(rect.width / 1.6)));
    const gh = 150;
    const binHz = NYQUIST / gh;
    const real = new ImageData(gw, gh);
    const fake = new ImageData(gw, gh);
    for (let x = 0; x < gw; x++) {
      const t = T0 + x * SEC_PER_COL;
      const env = envelopes(t);
      for (let y = 0; y < gh; y++) {
        const freq = (1 - y / (gh - 1)) * NYQUIST;
        const m = spectrum(freq, t, binHz, env);
        const o = (y * gw + x) * 4;
        for (const [img, mm] of [
          [real, m],
          [fake, freq > CEILING ? m * 0.012 : m],
        ]) {
          const level = clamp01((Math.log10(mm) * 20 + 45) / 53);
          const i = (level * 255) | 0;
          img.data[o] = LUT[i * 3];
          img.data[o + 1] = LUT[i * 3 + 1];
          img.data[o + 2] = LUT[i * 3 + 2];
          img.data[o + 3] = 255;
        }
      }
    }
    for (const [name, img] of [
      ["real", real],
      ["fake", fake],
    ]) {
      const c = offscreen(gw, gh);
      c.getContext("2d").putImageData(img, 0, 0);
      pics[name] = c;
      // Bloom: down to an eighth and back, which blurs it for free
      const small = offscreen(Math.max(1, gw >> 3), Math.max(1, gh >> 3));
      const sc = small.getContext("2d");
      sc.imageSmoothingQuality = "high";
      sc.drawImage(c, 0, 0, small.width, small.height);
      blooms[name] = small;
    }
    amp.length = 0;
    const cols = Math.round(rect.width);
    for (let x = 0; x < cols; x++) {
      const env = envelopes(T0 + (x / cols) * gw * SEC_PER_COL);
      amp.push(clamp01(0.18 + 0.75 * env.kick + 0.35 * env.snare + 0.1 * env.hat));
    }
    return true;
  };

  // A smooth, fixed wobble per column, so the rising front looks like energy
  // and not like a progress bar.
  const wobble = (x) => 0.5 + 0.3 * Math.sin(x * 0.021) + 0.2 * Math.sin(x * 0.067 + 1.3);
  // How far past full height each column aims: a little more where the drums
  // hit, so the front comes up spiky with the music rather than as a smooth hill
  const lift = (x) => 1.03 + 0.09 * (amp[Math.min(amp.length - 1, Math.round(x))] || 0);
  const delayOf = (fx, x) => T.spread * fx + 0.08 * wobble(x);
  const frontOf = (t, fx, x) => outCubic(span(t, T.unfold + delayOf(fx, x), T.unfold + delayOf(fx, x) + T.rise));

  // ---- One frame ----
  let file = "real";
  const draw = (t) => {
    ctx.clearRect(0, 0, W, H);
    const fake = file === "fake";
    const capH = fake ? H * (CEILING / NYQUIST) : H;
    const ceilY = H - capH;

    // Faint frequency guides
    ctx.fillStyle = "rgba(255,255,255,0.045)";
    for (const k of [5000, 10000, 15000, 20000]) ctx.fillRect(0, Math.round(H * (1 - k / NYQUIST)), W, dpr);

    // 1. The waveform draws across, then sinks to the floor as the spectrum rises
    const sink = inOutCubic(span(t, T.unfold, T.unfold + 0.55));
    if (t > T.wave && sink < 1) {
      const reach = outCubic(span(t, T.wave, T.wave + 0.75)) * W;
      const mid = lerp(H * 0.55, H, sink);
      const scale = H * 0.3 * (1 - sink);
      const step = 4 * dpr;
      ctx.save();
      ctx.shadowColor = "rgba(255,217,174,0.7)";
      ctx.shadowBlur = 12 * dpr;
      ctx.fillStyle = `rgba(250,240,228,${0.95 * (1 - sink * 0.7)})`;
      for (let x = 0; x < reach; x += step) {
        const a = amp[Math.min(amp.length - 1, Math.round(x / dpr))] || 0;
        // the leading edge grows in rather than appearing at full height
        const edge = clamp01((reach - x) / (40 * dpr));
        const hgt = Math.max(dpr, a * scale * edge);
        ctx.fillRect(x, mid - hgt, step - dpr, hgt * 2);
      }
      ctx.restore();
    }

    // 2. The spectrogram fills upward out of it, column by column
    if (t > T.unfold) {
      const step = 3 * dpr;
      const tops = [];
      for (let x = 0; x <= W + step; x += step) {
        const fx = x / W;
        const f = frontOf(t, fx, x / dpr);
        // A touch of overshoot on the real file, so energy visibly reaches the top
        const want = f * H * lift(x / dpr);
        tops.push([x, H - Math.min(want, capH)]);
      }
      const path = new Path2D();
      path.moveTo(0, H);
      for (const [x, y] of tops) path.lineTo(x, y);
      path.lineTo(W, H);
      path.closePath();
      ctx.save();
      ctx.clip(path);
      ctx.imageSmoothingEnabled = true;
      ctx.drawImage(pics[file], 0, 0, W, H);
      ctx.globalCompositeOperation = "lighter";
      ctx.globalAlpha = 0.3;
      ctx.drawImage(blooms[file], 0, 0, W, H);
      ctx.restore();

      // The glowing front while it is still moving
      const settle = span(t, T.unfold + T.rise + T.spread, T.unfold + T.rise + T.spread + 0.5);
      const frontAlpha = 0.85 * (1 - settle);
      if (frontAlpha > 0.01) {
        ctx.save();
        ctx.strokeStyle = `rgba(255,240,220,${frontAlpha})`;
        ctx.lineWidth = 1.5 * dpr;
        ctx.shadowColor = "rgba(255,205,150,1)";
        ctx.shadowBlur = 16 * dpr;
        ctx.beginPath();
        tops.forEach(([x, y], i) => (i ? ctx.lineTo(x, y) : ctx.moveTo(x, y)));
        ctx.stroke();
        ctx.restore();
      }

      // 3. The fake hits a ceiling: each column flashes as it slams into it
      if (fake) {
        ctx.save();
        ctx.shadowColor = "rgba(255,255,255,0.9)";
        ctx.shadowBlur = 10 * dpr;
        for (let x = 0; x <= W; x += step) {
          const fx = x / W;
          const reachAt = capH / (H * lift(x / dpr));
          const hitT = T.unfold + delayOf(fx, x / dpr) + (1 - Math.cbrt(1 - reachAt)) * T.rise;
          if (t < hitT) continue;
          const k = Math.exp(-(t - hitT) * 4.5);
          if (k < 0.02) continue;
          ctx.fillStyle = `rgba(255,246,234,${0.9 * k})`;
          ctx.fillRect(x, ceilY - 1.5 * dpr, step, 3 * dpr);
        }
        ctx.restore();
      }
    }

    // 4. Row 1's region: the top band, outlined while the top end is checked
    const band = clamp01(span(t, T.act1, T.act1 + 0.3)) * (1 - span(t, T.row1, T.row1 + 0.35));
    if (band > 0.01) {
      // The same band on both files: 16 kHz to the top, where only a real
      // master still has sound
      const by = Math.round(H * (1 - CEILING / NYQUIST)) + dpr;
      ctx.save();
      ctx.fillStyle = `rgba(${SCAN},${0.07 * band})`;
      ctx.fillRect(0, 0, W, by);
      ctx.strokeStyle = `rgba(${SCAN},${0.85 * band})`;
      ctx.lineWidth = 1.5 * dpr;
      ctx.setLineDash([5 * dpr, 4 * dpr]);
      ctx.strokeRect(dpr, dpr, W - 2 * dpr, by - 2 * dpr);
      ctx.restore();
    }

    // 5. The loupe: out of a patch of the spectrum, a close look at the grid
    if (t > T.loupe) drawLoupe(t, fake);
  };

  const noise = (i, j, k) => {
    const x = Math.sin(i * 127.1 + j * 311.7 + k * 74.7) * 43758.5453;
    return x - Math.floor(x);
  };
  const drawLoupe = (t, fake) => {
    const travel = inOutCubic(span(t, T.loupe, T.loupeIn));
    const grow = outBack(span(t, T.loupe, T.loupeIn));
    const R = Math.min(84 * dpr, H * 0.26);
    const px = W * 0.5;
    const py = H * (1 - 7500 / NYQUIST);
    const patch = 13 * dpr;
    const cx = Math.min(W - R - 14 * dpr, px + Math.max(R * 1.9, W * 0.24));
    // Kept clear of the 16 kHz ceiling and its label, on both files, so the
    // loupe sits in the same place whichever one is playing
    const below = H * (1 - CEILING / NYQUIST) + R + 10 * dpr;
    const cy = Math.min(H - R - 6 * dpr, Math.max(below, py - R * 0.55));
    const x = lerp(px, cx, travel);
    const y = lerp(py, cy, travel);
    const r = Math.max(0, R * grow);
    if (r < 1) return;
    const a = clamp01(travel * 1.5);

    // The patch it reads, and the two lines that tie it to the loupe
    ctx.save();
    ctx.strokeStyle = `rgba(255,255,255,${0.75 * a})`;
    ctx.lineWidth = 1.2 * dpr;
    ctx.strokeRect(px - patch, py - patch, patch * 2, patch * 2);
    ctx.strokeStyle = `rgba(255,255,255,${0.28 * a})`;
    ctx.beginPath();
    ctx.moveTo(px + patch, py - patch);
    ctx.lineTo(x - r * 0.2, y - r * 0.98);
    ctx.moveTo(px + patch, py + patch);
    ctx.lineTo(x - r * 0.2, y + r * 0.98);
    ctx.stroke();

    // Glass
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.fillStyle = "rgba(5,7,12,0.94)";
    ctx.shadowColor = "rgba(0,0,0,0.6)";
    ctx.shadowBlur = 24 * dpr;
    ctx.fill();
    ctx.shadowBlur = 0;
    ctx.clip();

    // Cells: organic noise in both; in the fake, a regular lattice lights up
    const n = 9;
    const cell = (2 * r) / n;
    const gap = Math.max(1, cell * 0.16);
    const shimmer = Math.floor(t * 9);
    for (let i = 0; i < n; i++) {
      for (let j = 0; j < n; j++) {
        const lx = x - r + i * cell;
        const ly = y - r + j * cell;
        let v = 0.12 + 0.38 * Math.pow(noise(i, j, shimmer + ((i * 7 + j * 3) % 5)), 1.6);
        if (fake && i % 2 === 1 && j % 2 === 1) {
          const on = outBack(span(t, T.grid + (i + j) * 0.035, T.grid + (i + j) * 0.035 + 0.28));
          v = lerp(v, 0.9, clamp01(on));
          if (on > 0) {
            ctx.shadowColor = "rgba(255,214,168,0.9)";
            ctx.shadowBlur = 10 * dpr * clamp01(on);
          }
        }
        ctx.fillStyle = rgb(v);
        const inset = gap / 2;
        ctx.fillRect(lx + inset, ly + inset, cell - gap, cell - gap);
        ctx.shadowBlur = 0;
      }
    }
    // The read: one line sweeps the patch top to bottom, on both files
    const sweep = span(t, T.scan, T.scanEnd);
    if (sweep > 0 && sweep < 1) {
      const sy = y - r + 2 * r * inOutCubic(sweep);
      const g = ctx.createLinearGradient(0, sy - 18 * dpr, 0, sy);
      g.addColorStop(0, `rgba(${SCAN},0)`);
      g.addColorStop(1, `rgba(${SCAN},0.28)`);
      ctx.fillStyle = g;
      ctx.fillRect(x - r, sy - 18 * dpr, 2 * r, 18 * dpr);
      ctx.fillStyle = `rgba(${SCAN},0.95)`;
      ctx.fillRect(x - r, sy - dpr, 2 * r, 2 * dpr);
    }
    ctx.restore();

    // Rim: blue while row 2 is being checked, like the row's spinner
    const hot = clamp01(span(t, T.act2, T.act2 + 0.3)) * (1 - span(t, T.row2, T.row2 + 0.35));
    ctx.save();
    ctx.beginPath();
    ctx.arc(x, y, r, 0, Math.PI * 2);
    ctx.strokeStyle = hot > 0.01 ? `rgba(${SCAN},${lerp(0.85, 1, hot)})` : "rgba(250,242,232,0.85)";
    ctx.lineWidth = lerp(1.5, 2.2, hot) * dpr;
    ctx.shadowColor = hot > 0.01 ? `rgba(${SCAN},${0.7 * hot})` : "rgba(255,214,168,0.55)";
    ctx.shadowBlur = 14 * dpr;
    ctx.stroke();
    ctx.restore();
  };

  // ---- The page around the canvas: classes the CSS animates ----
  const setFile = (next) => {
    file = next;
    inspect.dataset.file = next;
    chips.forEach((c) => c.setAttribute("aria-pressed", String(c.dataset.file === next)));
    rows.forEach((row, i) => {
      const res = row.querySelector(".ix-check-result");
      res.textContent = res.dataset[next];
      row.classList.toggle("ok", OUTCOME[next][i] === "ok");
      row.classList.toggle("bad", OUTCOME[next][i] === "bad");
    });
    stamp.textContent = stamp.dataset[next];
  };
  const STEPS = [
    ["ix-dropped", 0],
    ["ix-ceiling-on", T.ceiling],
    ["ix-row1", T.row1],
    ["ix-row2", T.row2],
    ["ix-landed", T.stamp],
    ["ix-thud", T.stamp + 0.27], // the window takes the stamp's weight
    ["ix-keep-on", T.keep],
  ];
  // A row is active (spinning) from its act time until it resolves
  const ACTIVE = [
    [T.act1, T.row1],
    [T.act2, T.row2],
  ];
  const syncClasses = (t) => {
    for (const [name, at] of STEPS) inspect.classList.toggle(name, t >= at);
    rows.forEach((row, i) => row.classList.toggle("active", t >= ACTIVE[i][0] && t < ACTIVE[i][1]));
  };
  const clearClasses = () => {
    for (const [name] of STEPS) inspect.classList.remove(name);
    rows.forEach((row) => row.classList.remove("active"));
    void inspect.offsetWidth; // so the next run's transitions start from scratch
  };

  // ---- Playback: an elapsed clock that only advances while on screen ----
  let elapsed = T.end;
  let playing = false;
  let visible = false;
  let frame = 0;
  let last = 0;
  let queued = null; // { file, hold, at }: the other file, once this verdict has been held
  const HOLD = 1200; // ms after a run ends; with the stamp's lead and the fade, about 2 s on the verdict
  const other = (f) => (f === "real" ? "fake" : "real");
  let pending = null; // { file, at }: the next run, once the last one has faded out

  const loop = (now) => {
    const dt = Math.max(0, Math.min(0.05, (now - last) / 1000)); // never back: see the cards' clock
    last = now;
    if (playing) {
      elapsed = Math.min(T.end, elapsed + dt);
      syncClasses(elapsed);
      draw(elapsed);
      if (elapsed >= T.end) {
        playing = false;
        queued = { file: other(file), hold: HOLD, at: performance.now() + HOLD };
      }
    } else if (pending && now >= pending.at) {
      const next = pending.file;
      pending = null;
      start(next);
    } else if (queued && queued.at && now >= queued.at) {
      const next = queued.file;
      queued = null;
      checks.removeAttribute("aria-live");
      run(next);
    }
    frame = playing || queued || pending ? requestAnimationFrame(loop) : 0;
  };
  const kick = () => {
    if (frame || !visible) return;
    last = performance.now();
    frame = requestAnimationFrame(loop);
  };
  const start = (next) => {
    setFile(next);
    clearClasses();
    inspect.classList.remove("ix-fading");
    elapsed = 0;
    playing = true;
    draw(0);
  };
  const run = (next) => {
    chips.forEach((c) => c.setAttribute("aria-pressed", String(c.dataset.file === next)));
    if (reduce) {
      setFile(next);
      elapsed = T.end;
      syncClasses(elapsed);
      draw(elapsed);
      return;
    }
    // Whatever is on screen fades out first, so a new run never starts on a cut
    const shown = inspect.classList.contains("ix-dropped");
    playing = false;
    if (shown) inspect.classList.add("ix-fading");
    pending = { file: next, at: performance.now() + (shown ? 320 : 0) };
    kick();
  };

  chips.forEach((chip) =>
    chip.addEventListener("click", () => {
      queued = null;
      // A screen reader hears the results of a file someone picked, not of every loop.
      checks.setAttribute("aria-live", "polite");
      run(chip.dataset.file);
    }),
  );

  build();
  window.addEventListener("resize", () => {
    if (build()) draw(elapsed);
  });

  if (reduce || !("IntersectionObserver" in window)) {
    // The finished picture, nothing moving; the chips swap between the two
    run(reduce ? "fake" : "real");
  } else {
    setFile("real");
    draw(0);
    let seen = false;
    new IntersectionObserver(
      ([entry]) => {
        visible = entry.isIntersecting;
        if (!visible) {
          cancelAnimationFrame(frame);
          frame = 0;
          return;
        }
        if (!seen && entry.intersectionRatio >= 0.45) {
          seen = true;
          run("real");
        } else {
          // Back in view during a hold: give the verdict its moment again
          if (queued && !playing) queued.at = Math.max(queued.at, performance.now() + queued.hold);
          kick();
        }
      },
      { threshold: [0, 0.45] },
    ).observe(stage);
  }
}

// The lossless check's three verdicts light up one after another (--i in the markup).
// Skipped entirely under reduced motion, which leaves them lit.
const reveals = document.querySelectorAll("[data-reveal]");
if (
  reveals.length &&
  "IntersectionObserver" in window &&
  !window.matchMedia("(prefers-reduced-motion: reduce)").matches
) {
  document.documentElement.classList.add("js-reveal");
  const io = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        entry.target.classList.add("in");
        io.unobserve(entry.target);
      }
    },
    { threshold: 0.2, rootMargin: "0px 0px -8% 0px" },
  );
  reveals.forEach((el) => io.observe(el));
}

// The lamp comes up on headings and app windows as they enter. They start dim, never
// hidden, and only those still below the fold wait for it.
if (!window.matchMedia("(prefers-reduced-motion: reduce)").matches && "IntersectionObserver" in window) {
  const arrive = new IntersectionObserver(
    (entries) => {
      for (const { target, isIntersecting } of entries) {
        if (!isIntersecting) continue;
        target.classList.add("lit");
        arrive.unobserve(target);
        setTimeout(() => target.classList.remove("dusk", "lit"), 1200);
      }
    },
    { threshold: 0.15 },
  );
  for (const node of document.querySelectorAll("main h2:not(.eyebrow), .preview-card h3, .check-head h3, .app-demo, .ix-stage")) {
    if (node.getBoundingClientRect().top < innerHeight) continue;
    node.style.setProperty("--after", getComputedStyle(node).marginBottom);
    node.classList.add("dusk");
    arrive.observe(node);
  }
}

// CSS animations inside the demos stand still while they are off screen; the scripted
// ones above stop themselves.
if ("IntersectionObserver" in window) {
  const offstage = new IntersectionObserver((entries) => {
    for (const { target, isIntersecting } of entries)
      target.classList.toggle("offstage", !isIntersecting);
  });
  document
    .querySelectorAll(".app-demo, .inspect, .eq-bars")
    .forEach((node) => offstage.observe(node));
}

// "How it works, in detail": slide the body open and shut instead of the
// native jump. The <details> stays the source of truth (so find-in-page and
// keyboard toggling still work); with reduced motion it is left native.
const deep = document.querySelector("#lossless-detail");
if (deep && deep.animate && !window.matchMedia("(prefers-reduced-motion: reduce)").matches) {
  const body = deep.querySelector(".deep-body");
  const ease = "cubic-bezier(0.16, 1, 0.3, 1)";
  let anim = null;
  deep.querySelector("summary").addEventListener("click", (e) => {
    e.preventDefault();
    // A closed body can still report its laid-out height, so closed means 0
    const from = deep.open ? body.getBoundingClientRect().height : 0;
    if (anim) anim.cancel();
    const opening = !deep.open || deep.classList.contains("closing");
    deep.classList.remove("closing");
    if (opening) {
      deep.open = true;
      const to = body.scrollHeight;
      anim = body.animate(
        [{ height: `${from}px`, opacity: from ? 1 : 0 }, { height: `${to}px`, opacity: 1 }],
        { duration: 520, easing: ease },
      );
    } else {
      deep.classList.add("closing");
      anim = body.animate([{ height: `${from}px` }, { height: "0px", opacity: 0 }], {
        duration: 380,
        easing: ease,
      });
      anim.onfinish = () => {
        deep.open = false;
        deep.classList.remove("closing");
      };
    }
    anim.addEventListener("finish", () => (anim = null));
  });
}

// Ambient sound-wave motifs: a track waveform under the opening, and a small
// pulsing EQ meter next to "How we verify audio". Purely decorative (aria-hidden).
const eqBars = document.querySelector("#eq-bars");
if (eqBars) {
  const frag = document.createDocumentFragment();
  for (let i = 0; i < 20; i++) {
    const bar = document.createElement("i");
    bar.style.height = `${30 + Math.abs(Math.sin(i * 1.3 + 2)) * 65}%`;
    bar.style.animationDelay = `${(i * 0.07) % 1.6}s`;
    bar.style.animationDuration = `${1.1 + (i % 5) * 0.18}s`;
    frag.appendChild(bar);
  }
  eqBars.appendChild(frag);
}

const trackWave = document.querySelector("#track-wave");
if (trackWave) {
  const reduceMotion = window.matchMedia(
    "(prefers-reduced-motion: reduce)",
  ).matches;
  const ctx = trackWave.getContext("2d");
  const sweepSeconds = 40;
  let width = 0;
  let height = 0;
  let heights = [];

  // A fixed "track" loudness profile: quiet intro, a build, the body, a short
  // outro. Bar count follows the width so bars keep the same spacing on phones.
  const profile = (count) =>
    Array.from({ length: count }, (_, i) => {
      const u = i / count;
      const outro = u > 0.88 ? (1 - u) * 8 : 1;
      const shape = 0.25 + 0.75 * Math.min(1, u * 4) * outro;
      const noise = Math.abs(Math.sin(i * 12.9898) * 43758.5453) % 1;
      return Math.max(0.08, shape * (0.45 + 0.55 * noise));
    });

  const resize = () => {
    const dpr = window.devicePixelRatio || 1;
    width = trackWave.clientWidth;
    height = trackWave.clientHeight;
    trackWave.width = width * dpr;
    trackWave.height = height * dpr;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    heights = profile(Math.max(40, Math.round(width / 6.5)));
  };

  const render = (playhead) => {
    ctx.clearRect(0, 0, width, height);
    const played = "rgba(244, 242, 238, 0.85)";
    const ahead = "rgba(244, 242, 238, 0.24)";
    const gap = width / heights.length;
    const barWidth = Math.max(1.5, gap * 0.5);
    heights.forEach((v, i) => {
      const barHeight = v * height;
      ctx.fillStyle = i / heights.length < playhead ? played : ahead;
      ctx.beginPath();
      ctx.roundRect(
        i * gap,
        (height - barHeight) / 2,
        barWidth,
        barHeight,
        barWidth / 2,
      );
      ctx.fill();
    });
    ctx.fillStyle = "#45a1ff";
    ctx.fillRect(Math.round(playhead * width) - 1, 0, 2, height);
  };

  let running = false;
  let playhead = 0.38;
  let last = null;
  const tick = (now) => {
    if (!running) return;
    if (last !== null) playhead = (playhead + (now - last) / 1000 / sweepSeconds) % 1;
    last = now;
    render(playhead);
    requestAnimationFrame(tick);
  };

  new ResizeObserver(() => {
    resize();
    render(playhead);
  }).observe(trackWave);

  if (!reduceMotion) {
    new IntersectionObserver(([entry]) => {
      if (entry.isIntersecting === running) return;
      running = entry.isIntersecting;
      last = null;
      if (running) requestAnimationFrame(tick);
    }).observe(trackWave);
  }
}

// "Over N downloads": every installer and in-app update package ever served (.pkg, .exe,
// .zip), rounded down to a ten. Checksums, signatures and latest.json are background
// fetches, not downloads. The HTML already holds a number baked in at deploy time, so this
// only refreshes it; a failed or odd lookup leaves that line as it is. The total is cached
// for six hours so repeat visits stay well inside the API's 60 unauthenticated requests an hour.
{
  const countLine = document.querySelector("#download-count");
  const CACHE_KEY = "flackey-download-count";
  const CACHE_MS = 6 * 60 * 60 * 1000;
  const PAGE_SIZE = 100;
  const COUNTED = /\.(pkg|exe|zip)$/i;

  const show = (total) => {
    const rounded = Math.floor(total / 10) * 10;
    if (countLine && Number.isFinite(rounded) && rounded >= 10)
      countLine.textContent = `Over ${rounded} downloads`;
  };

  const readCache = () => {
    try {
      const cached = JSON.parse(localStorage.getItem(CACHE_KEY));
      if (cached && Date.now() - cached.at < CACHE_MS && Number.isFinite(cached.total))
        return cached.total;
    } catch {}
    return null;
  };

  const fetchTotal = async () => {
    let total = 0;
    for (let page = 1; page <= 20; page++) {
      const response = await fetch(
        `https://api.github.com/repos/EyalDelarea/flackey/releases?per_page=${PAGE_SIZE}&page=${page}`,
      );
      if (!response.ok) throw new Error(`Download count lookup failed: ${response.status}`);
      const releases = await response.json();
      if (!Array.isArray(releases)) throw new Error("Unexpected releases response");
      for (const item of releases)
        for (const asset of item.assets || [])
          if (COUNTED.test(asset.name || "")) total += Number(asset.download_count) || 0;
      if (releases.length < PAGE_SIZE) break;
    }
    return total;
  };

  if (countLine) {
    const cached = readCache();
    if (cached !== null) show(cached);
    else
      fetchTotal()
        .then((total) => {
          show(total);
          try {
            localStorage.setItem(CACHE_KEY, JSON.stringify({ at: Date.now(), total }));
          } catch {}
        })
        .catch(() => {});
  }
}
