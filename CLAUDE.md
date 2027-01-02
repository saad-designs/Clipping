# Clipping: project handoff (read this first)

This file holds the full context of the project so far. It was built in a cloud Claude Code session that couldn't reach the user's PC, so the work continues in a local session on the PC.

---

## 1. End goal
A **clipping side hustle** for campaigns on **contentrewards.com**: streamers pay per view for short clips of their streams.

The tool should:
1. **Find hype moments** in the campaign streamers' streams (Twitch, Kick, YouTube), using chat spikes, viewer-made clips and audio loudness.
2. **Download only those moments** and **edit each into a vertical Short** (1080x1920):
   - facecam on top and game below, or another layout when there's no webcam;
   - big word-by-word live captions;
   - a hook line at the start;
   - zooms, SFX and loudness at -14 LUFS;
   - the campaign's logo, intro/outro, required text and hashtags.
3. Use a **"director brain"** to decide the edit for each clip, so **no two clips look the same** (layout, caption style, hook, zoom timing).
4. **File clips by campaign**. The user **approves each clip on a dashboard**, then **uploads by hand** to TikTok, Shorts and Reels.

**Hard constraints (right now):**
- **Free.** The user has **no credit card**, so no Oracle, no paid VPS and **no paid Anthropic API** until the clips earn money.
- **The laptop can't run 24/7.** It runs only while the user is using it.
- Windows PC: an Asus ROG.

**Later, once earning:** turn on the Claude director (paid API) for better hooks, and add a 24/7 server (Oracle or a ~$5 VPS) for live clipping.

---

## 2. Repo
- GitHub: **`saad-designs/Clipping`**
- Branch: **`ccr-8c9d8d98-0303s9`**. It is the only branch and holds all the work, so commit and push here.
- User's local folder: `D:\Start Design\Clipping`
- Python 3.11+, ffmpeg required.

Commit history, oldest first:
1. Watcher step 1: Twitch chat hype detection
2. Watcher step 2: rolling recorder, clip cutter, audio signal
3. Watcher steps 3+5: review dashboard, API, Kick and YouTube Live
4. Studio (laptop): sync, editor, VOD mode
5. Step 7: Oracle deploy, full guide, dashboard polish
6. Testing guide, then fixes from real-world testing, Windows double-click setup and the Oracle guide
7. Tuning from the live test, plus the test report
8. Studio 2.0: campaign dashboard, AI director, hype editing
9. Free built-in director as the default; Claude becomes an optional upgrade
10. One-PC mode: run the stream watcher on the Windows PC, free
11. Clip from finished streams: free, no 24/7 computer, no card
12. Setup survives a shaky connection (the latest)

---

## 3. How it finds moments: three modes
Settings → "How should Studio find hype moments?" (`find_mode` in `studio/store.py`):

| Mode | What it does | Status |
|---|---|---|
| **`vods` (default, free)** | Whenever Studio is open, checks every `sweep_hours` (2) for streams that **ended** since last time. The first time, it looks back `sweep_days` (3). | **Use this now** |
| `local` | Runs the live stream watcher on the PC. The PC must stay on while the streamers are live. | Built, optional |
| `server` | The watcher runs on Oracle or a VPS around the clock; Studio pulls the moments from it. | Built, needs a card |

How the `vods` sweep works (`studio/sweep.py`):
- **Twitch:**
  - The GQL API (public client id `kimne78kx3ncx6brgo4mv6wki5h1ko`) lists past broadcasts plus viewer clips.
  - The chat replay is paged **by offset**, because cursor paging fails Twitch's integrity check.
  - The scorer finds chat spikes, and viewer clips (`videoOffsetSeconds`) boost moments.
  - If there's no chat, it falls back to audio loudness.
- **YouTube / Kick:** `youtube_vods`, `kick_vods`.
- **Download:** `hls_section()` fetches only the `.ts` segments for each moment from the VOD m3u8 and joins them. It replaced yt-dlp `--download-sections`, which failed behind proxies.
- **Bookkeeping:** VODs already done go into the `seen_vods` table; the last check per streamer goes into `sweeps`.
- **Clips per stream:** `clips_per_stream`, set per campaign (default 5).

---

### The scout (Gemini on): the director picks the moments itself
Chat spikes don't work for small streamers (Lauren: ~7 msgs/min, viewer clips with 10-200 views): they handed over ordinary gameplay. With Director = Gemini, `studio/scan.py` downloads a tiny 160p copy of the campaign-game parts of each finished stream, cuts it into 20-min pieces and has Gemini list moments worth a Short (MM:SS times, what, why, strict 1-10 score). Moments scoring 6+ are downloaded in full quality (setup → reaction, 30-100 s, `sweep.window`). The two most-viewed viewer clips the scout passed over are added as a safety net. Each piece is cached in `studio_data/scans/<vod>.json`, so interrupted runs resume. Campaign field `games` restricts clipping to Twitch chapters showing those games (`sweep.allowed_ranges`).

## 4. Architecture

```
watcher/            live hype detection (runs on a server, or on the PC in "local" mode)
  app.py            main loop per platform, API server, viewer-clips loop, disk guard,
                    restart (Windows: exit code 3; POSIX: execv)
  scorer.py         ChannelScorer: z-score per 5 s bucket, audio boost, hype gate,
                    per-user cap, bot filter, max moments/hour, top_chat phrases
  recorder.py       streamlink -> ffmpeg segment muxer, files %Y%m%d-%H%M%S.ts
  cutter.py         cuts moments from segments
  audio.py          ebur128 loudness analysis
  api.py            token-auth API: moments, clips (Range), campaigns (PUT writes yaml + restarts), health
  db.py             SQLite
  platforms/        twitch (IRC over websocket :443, Helix, clips), kick (Pusher), youtube (innertube chat)
  dashboard/        watcher's own web page
shared/
  config.py         settings + campaigns yaml, write_campaigns()
  hype_tokens.py    is_hype, is_noise, BOTS
studio/             the PC app (the part the user uses)
  __main__.py/cli.py  python -m studio app | check | sync | run | edit | vod | posted
  app.py            FastAPI dashboard on http://localhost:8790 (settings, campaigns + assets,
                    clips approve/reject/edit/reedit/retry/posted, ingest, /api/sweep, /api/local-watcher)
  store.py          SQLite: settings, campaigns (JSON + asset files), clips, seen_vods, sweeps
  worker.py         background loop: vods -> sweep_once() every sweep_hours; other modes -> sync_once();
                    process(): transcribe -> loudness -> facecam -> director -> render -> review/
                    approve -> ready/ + caption .txt
  sweep.py          finished-streams sweep (see section 3)
  local_watcher.py  supervises the watcher in "local" mode; keep_awake (SetThreadExecutionState)
  director.py       plan schema, validation (campaign rules enforced), Claude director (optional)
  free_director.py  free rule-based director (DEFAULT): classify, payoff, hook candidates (en/de/es), quality
  sync.py, client.py  pull moments from the watcher API (server/local mode)
  vod.py            manual: clip any long video / VOD URL
  editor/
    render.py       layouts facecam_split | face_crop | blur_fit | game_only, zooms, logo, SFX, intro/outro
    reframe.py      ffmpeg filter graphs 16:9 -> 1080x1920
    captions.py     4 caption presets, pop animation, emphasis words, hook, emoji stripped, Inter Black font
    facecam.py      OpenCV Haar (upscaled, CLAHE, profile + flipped, skin check)
    transcribe.py   faster-whisper, audio decoded via ffmpeg (not PyAV); returns words + language
    encode.py       hardware encoder auto-detect: NVENC, QSV, AMF, VideoToolbox, else libx264
    trim.py, pipeline.py
  assets/           sfx/*.wav, fonts/Inter-Black.otf (+ OFL.txt)
  web/index.html    dashboard UI
windows/
  setup.bat         winget installs Python + ffmpeg, adds %LOCALAPPDATA%\Microsoft\WinGet\Links to PATH,
                    runs install_packages.py (no pip self-upgrade, no Git needed)
  install_packages.py  one package at a time, --retries 10 --timeout 90, 3 attempts each,
                    offers the mirror pypi.tuna.tsinghua.edu.cn if PyPI keeps failing
  Start Loose Cut.bat  python -m studio app
  Check setup.bat      python -m studio check
deploy/             oracle-setup.sh, clipping-watcher.service (for the later server)
tests/              pytest: scorer, recorder, api, studio, director, studio_app, local_mode, sweep
requirements-studio.txt   pyyaml, faster-whisper, yt-dlp, anthropic, opencv-python-headless>=4.8,<5,
                          fastapi, uvicorn, python-multipart
requirements-watcher.txt  pyyaml, streamlink, yt-dlp, fastapi, uvicorn, websockets, curl_cffi
```

**Data flow:**
1. A sweep (or the watcher) finds a moment, and the clip is `queued`.
2. The worker processes it: transcribe, loudness, facecam, director plan, render.
3. The clip shows in **Review** (`editing` → `review`).
4. The user approves it. The clip moves to `Campaigns/<campaign>/ready/` along with a caption `.txt`, and the user uploads by hand and clicks **Mark posted**.

Studio data lives in `studio_data/` (SQLite `studio.db`, campaigns, clips). Finished clips go to `Campaigns/`. **Never delete these two folders when updating the code.**

---

## 5. The director
- **Gemini director (in use, free key from AI Studio, no card):** `studio/gemini_director.py`. Sends a 480p copy of the clip *with sound* plus transcript, chat, campaign brief and the scout's notes. Returns what it saw, who speaks when (streamer/game), a verdict (post or skip), story beats, kept segments (jump cuts), punch-ins with target face/game and a reason each, hook, caption style. Skipped clips go to rejected with the reason. Captions drop game dialogue (`director.streamer_words`).
  - Interactions API (`POST v1beta/interactions`, header `Api-Revision: 2026-05-20`), `response_format` JSON schema, `generation_config.thinking_level`.
  - Model chain (`gemini_director.MODELS`): gemini-4-hydrogen → gemini-4-helium → gemini-3.8-flash → gemini-3.6-flash → gemini-3-flash-preview, then the light ones (3.1- and 3.5-flash-lite), which never plan sports clips. Each has its own daily quota; the check after rendering starts with 3-flash-preview. More keys/projects to get around the limit is against Google's terms. **Free tier = 20 requests/day per top model**; 503 "high demand" is common (retry 10 s/30 s, then skip that model 10 min); 429 skips it until Google's "retry in …".
  - Busy / out of quota / no internet → `DirectorWait`: the clip waits in the queue, it is NOT handed to the rules director.
  - Free tier: Google may use the clips sent to improve its products.
- **Rules director (no key):** `studio/free_director.py`, rule-based. It picks the layout, caption style, hook text (en/de/es templates plus top chat phrases), payoff point (the loudest moment near the chat spike), zooms and trim. It avoids repeating recent styles and hooks (`store.recent_styles`, `store.recent_hooks`).
- **Claude director (optional, paid):** `studio/director.py`. Turn it on with Settings → Director = Claude plus an API key.
  - Model: default `claude-opus-5-5`, with a dropdown for Haiku 5.5, Sonnet 5.5 or Opus 5.5.
  - Call: `client.beta.messages.create` with `betas=["server-side-fallback-2026-07-01"]`, `fallbacks="default"`, and `output_config={"effort":..., "format":{"type":"json_schema","schema":PLAN_SCHEMA}}`.
  - Input: 4 JPEG frames sent as images, plus the transcript and campaign brief.
  - `validate()` always enforces the campaign rules (length, required text, banned words).
  - **Don't make it the default.** The user doesn't pay for the API until the clips earn.

---

## 6. Dashboard (http://localhost:8790)
Start it with `python -m studio app` or `windows\Start Loose Cut.bat`. Pages:
- **Review:** watch each clip; **A** approves, **R** rejects. Edit the hook or caption, or type notes and press **Re-edit**.
- **Ready to upload:** **Copy caption**, then **Mark posted**.
- **Queue:** clips being processed. **Add a video** clips any VOD or URL by hand.
- **Campaigns:** name, Content Rewards link, the whole brief, and streamers (platform + channel). Also length rules, required text and hashtags, clips per stream, and **Files** (logo, intro/outro, font). **Draw box** marks a streamer's webcam by hand.
- **Streamers:** sweep status and the **Check finished streams now** button.
- **Settings:** finding-moments mode, check interval and look-back, director (Free or Claude), encoder, whisper model, output folder.

---

## 7. Verified so far (in the cloud session)
- **78 tests pass** (`python -m pytest -q`).
- **Live detection:** run on 5 real Twitch streams.
- **Real clip edits:** whisper captions, facecam, hooks.
- **Real VOD sweep on tfue:** 8,773 chat messages, 3 moments found, then downloaded and edited automatically.
- **install_packages.py:** checked.
- **Not yet verified on the user's Windows PC.** The user's first `setup.bat` run failed on a flaky connection (pip resets, hash mismatch, JSONDecodeError). The per-package installer was written for that, but it hasn't run on the PC yet.

---

## 8. Decisions and why
- **Oracle Free Tier is out for now:** it needs a credit card.
- **Free hosts were all checked and ruled out:**
  - Render, Koyeb, Railway and Hugging Face Spaces sleep, have hour limits, or ban this use in their terms.
  - Cloudflare Durable Objects can't run ffmpeg or streamlink.
  - GitHub Actions bans this kind of continuous use.
  - Recording streams live needs a 24/7 machine.
- **So the free path is finished-streams (VOD) clipping.** Chat replay and viewer clips are available after the stream ends, so nothing has to stay online. Studio catches up whenever the laptop is opened.
- **The trade-off:** clips are a few hours old, and streamers who hide their VODs can't be clipped.
- **The free director is the default; Claude is an upgrade later.**

---

## 9. Bugs already fixed: don't regress these
- **Twitch chat:** IRC port 6697 was blocked, so chat uses the **websocket `wss://irc-ws.chat.twitch.tv:443`**.
- **Twitch GQL VOD chat:** must page **by offset**, not cursor.
- **faster-whisper:** breaks with new PyAV, so audio is **decoded with ffmpeg**.
- **OpenCV:** pinned **`<5`**, because 5 has no Haar cascades. Don't install mediapipe; it pulls in opencv-contrib.
- **Moment picking:**
  - bots and commands are filtered by `is_noise`;
  - moments are capped per hour with a median rule (ohnepixel once gave 16 moments in 43 minutes).
- **Captions:**
  - line breaks by pixel width (long German words made 3-line captions);
  - no overlapping captions;
  - emoji stripped from burned-in text.
- **Windows:**
  - no `os.pipe` (an asyncio copy loop instead);
  - segment filenames without `%s`;
  - restart via `sys.exit(3)` and the supervisor relaunches, instead of `os.execv`;
  - an intentional restart isn't counted as a crash (`_requested` flag).
- **Facecam missed dark or side-on faces:** fixed with upscaling, CLAHE, profile plus flipped profile detection, and a skin check.
- **Dashboard:** a hidden modal was showing; the `[hidden]` CSS rule fixes it.
- **Setup on Windows:**
  - ffmpeg is installed by winget into `%LOCALAPPDATA%\Microsoft\WinGet\Links`, which every .bat adds to PATH;
  - PyPI drops are handled by per-package retries.

---

## 9b. Found and fixed on the user's PC (Nov 28)
- Whisper on the RTX 4060 failed silently (no `cublas64_12.dll`) → clips had no captions. Falls back to CPU; `studio check` runs a real transcription.
- Every clip opened with a white-noise "whoosh" ~20 dB over a quiet stream, and dynamic loudnorm pumped hiss. Now: measured steady gain to -14 LUFS + limiter, no automatic sound effects (the bundled SFX are synthetic placeholders; real ones needed).
- Hooks said "HE" for a female streamer → campaign `pronoun` (she/he/they). Post titles "Didn'T" → fixed.
- Game crop showed a webcam sliver → `render.avoid_cam`.
- Tests: 18 failed only on Windows temp-folder cleanup (open SQLite) → `tests/conftest.py`. `test_recorder` timing test still fails on Windows (live mode only).
- Webcam box was a guess from the face size (often too tight; on a two-person cam it cut Lauren out). `facecam.find_overlay` now finds the real overlay border: long unbroken lines in the per-clip median edge map, each confirmed by "game moves outside, room still inside" (rejects headboards/shelves). A side with no line runs to the frame edge. If a clip can't find it, `Worker._overlay_from_same_stream` borrows the overlay of the nearest-in-time clip of the same stream that contains the face (streamers move overlays mid-stream: Lauren did). 10/11 found directly on her clips, 1 borrowed.

## 9b2. Learning from reviews, facecam false hits (Dec 1)
- Rejecting asks why (quick reasons + own words) or offers "Re-edit with these notes". Reasons and every "ask for changes" go to the `feedback` table per campaign. `studio/learn.py` turns recent feedback into a lessons note: the director gets all of it (`ctx["lessons"]` → prompt), the scout gets only moment complaints (boring, needs context, off brief…). Campaign page lists the lessons; each can be deleted.
- Foltyn's small cyan-bordered cam: the most frequent "face" was a game character, so a tiny guessed box was blown up into blurry game footage. `facecam.detect` now tries every steady face candidate and keeps the one with a real overlay border; with no border and a guess narrower than 13% of the frame, it returns "none" (gameplay layout) instead of faking a facecam.
- The finished-streams check runs in its own thread (`Worker._sweep_in_background`), so clips are edited while long checks run.
- Approve/posted move files with retries (`worker.move_file`); the dashboard releases the player first (Windows WinError 32).

## 9b3. Director as editing manager (Dec 3)
- All 68 Lauren/Foltyn edits had used facecam on top, because the director could pick only one layout per clip. Now it diagnoses the clip (`edit_type`, `edit_plan`) and plans **shots**: the view can change inside a clip (`studio/editor/shots.py`: wide, person, person_full, screen, split, screen_pip, cam_only, detail). A webcam on screen is not a reason to show it. No house template.
- `shots.track` moves the followed position onto real faces (the model's own x values are rough guesses). Director also fixes misheard captions (`caption_fixes`), moves captions per shot, and guests (e.g. Evan) get captions; game dialogue doesn't.
- After rendering, the director watches the finished edit (`gemini_director.check_edit`) and gets one chance to fix serious problems (`Worker._check_and_fix`). Gemini busy = clip still goes to Review, marked "wasn't checked". Uses up to 3 Gemini requests per clip.
- Scout notes are passed as unverified: the model repeated "rips off the wax" when the clip never shows it.
- Jump cuts must go through `fps=` first (Twitch streams drop frames; the picture ran ahead of the voice on #84). `livecam.py` skips clips whose camera is frozen.

## 9c. Remote dashboard (built, NOT switched on yet: do it on the permanent laptop)
The user wants the dashboard reachable from anywhere: backend stays on the PC, the page is hosted on Vercel and talks to the PC through Tailscale Funnel. The laptop used so far is only for building, so Funnel and Vercel were deliberately left off.
- **Built and pushed:** `studio/auth.py`. Every /api call needs `Authorization: Bearer <token>`; dashboard password (pbkdf2, Settings → Dashboard access, min 10 chars); 30-day sessions; 5 wrong passwords lock the login for 10 min. Videos/logos/frames use signed links (`?sig=`, 6 h) because `<video>/<img>` can't send headers; `&dl=1` downloads. CORS is `*` (safe: bearer tokens, no cookies). On start-up Studio opens and prints a one-time `http://localhost:8790/#login=<token>` link, so the PC's browser is signed in. The page (`studio/web/index.html`) works served by Studio (`window.STUDIO_SAME_ORIGIN`) or from another address (asks for the PC's https address and password, shows "PC offline"). `studio/web/vercel.json` adds noindex/no-frame headers.
- **Steps on the permanent laptop**, after the normal setup (section 10):
  1. Run Studio once, then **Settings → Dashboard access → set a password** (the user types it; never in chat).
  2. `winget install -e --id Tailscale.Tailscale` (admin prompt), then sign in with the user's Tailscale account.
  3. `tailscale funnel --bg --yes 8790`. The first time it prints a login.tailscale.com link to **enable Funnel** (and HTTPS certificates) on the tailnet. The user approves it. The address is `https://<machine>.<tailnet>.ts.net`; check it with `tailscale funnel status`. `--bg` keeps it on across reboots.
  4. Vercel: `cd studio\web` → `npx vercel login` (the user signs in) → `npx vercel deploy --prod`. Open the vercel.app address, enter the ts.net address and the password.
  5. Test from a phone on mobile data: sign in, play a clip, Download, approve. Then turn the PC off: the page should say "Your PC is offline".
- The build laptop has Tailscale installed and signed in (machine `asus-rog`) but **no Funnel/serve config**. Remove the device from the tailnet, or uninstall Tailscale, if it's no longer wanted.

## 9d. Moving to the permanent laptop (Dec 9)
- `MOVE.md` is the step-by-step guide: close Loose Cut, copy the whole folder (with `.git`, `studio_data/`, `Campaigns/`) by USB, run setup + check, `windows\Start with Windows.bat` (Startup-folder shortcut; undo with `Stop starting with Windows.bat`), lid/sleep settings, then section 9c.
- `Store.relocate()` runs on every start: absolute clip/asset paths saved on the old laptop (`D:\Saad Things\Clipping\...`) are pointed at the same files under the new folder, matched from `studio_data`/`Campaigns` onward. Paths that can't be found are left alone.
- Run Loose Cut on one laptop only: two copies would clip the same streams and share the Gemini quota.

## 9e. Everything from the dashboard, no Claude needed (Dec 9)
The user wants to run campaigns and edits without Claude. Added:
- **New campaign from a link** (`studio/campaign_draft.py`, `POST /api/campaigns/draft`): reads the page (Content Rewards hides the rules until you join; Reach shows them) and/or a pasted brief; Gemini (3.6-flash first, to save the top model) fills name, brief, channels, length, required text, pronoun, games. Channel names are only guessed (and checked on Twitch/YouTube) when the page names none. Game names are corrected to Twitch's spelling via GQL `searchCategories` (`fix_games`, also on every campaign save): "GTA 6" would have blocked every clip.
- **Find more clips** (campaign page, `POST /api/campaigns/{slug}/more`, `sweep.more`): next-best moments (score 5+) from streams already checked, from the scout's cache (no Gemini use), then older never-checked streams. Moments within 45 s of an existing clip are skipped (`sweep.clipped_at`, from the clip file names). `sweep.clip_vod` is now the one download path for sweeps and "more".
- **Get more footage** (clip panel → Ask for changes, Review only; `POST /api/clips/{id}/extend`, `worker.extend_clip`): downloads a wider part of the stream into `<name>_long.mp4`, moves `moment_offset`/scout times to the new file's clock, and the director edits it again with a note about the extra footage.
- **Versions**: every re-render first copies the current edit + plan to `studio_data/versions/<id>/<n>.mp4/.json` (`Worker.keep_version`, skips an identical plan). Clip panel → Versions → "Use this one" swaps it back.
- **Re-edit many**: Review → Select → Re-edit (bulk action `reedit` with one note).
- **Updates** (Settings → Updates, `studio/updater.py`): `git fetch` + `git pull --ff-only` on the current branch (the repo is public, no sign-in), pip install when a requirements file changed, then restart. **Restart**: `python -m studio app` is now a supervisor that runs the app as a child (`LOOSECUT_CHILD=1`) and relaunches it on exit code 3 (`/api/restart`, Settings → Restart Loose Cut).
- **Problems page** (`studio/health.py`, `/api/problems`, badge from `/api/state.problems`): ffmpeg, disk space, missing director key, Gemini waiting, failed clips (with a plain reason), stuck queue, sweep errors, campaigns without streamers, streamers not checked. Failed clips can be turned down from the Queue.

## 9f. Automatic posting (Dec 23)
The user wants approved clips posted without doing it by hand. TikTok and YouTube keep posts from an unaudited home-made app private, so clips go through **Buffer** (free: 3 accounts, 10 waiting posts each) and **Zernio** (free: 2 accounts). User's choices: both services, post only after Approve, one post every 15 min over all accounts (`post_every_minutes`, was 30 until Dec 25). The most a day is 32: 15 per account (YouTube goes through Zernio).
- `studio/post_services.py`: the two APIs (same methods). `studio/posting.py`: `Poster`, its own thread, table `posts` (one row per clip + platform: waiting -> sending -> sent -> posted/failed). Hands clips over up to 12 h ahead, so posts go out while the PC is off. At most 15 per account in 24 h (TikTok's cap through these services).
- **Never twice:** after an unclear answer the row stays `sending` and is looked up (Buffer: by time + text; Zernio: same Idempotency-Key) before anything is sent again.
- **Never the wrong account:** campaign `accounts` is only ever filled in by the user. `platforms` None = read from the brief (`guess_platforms`). A platform without an account stays by hand.
- Rejecting, editing or marking a clip posted first cancels its scheduled post (`take_back`); if that fails the action is refused.
- Campaign fields: `platforms`, `accounts`, `post_hours`, `submit_minutes`, `paid_label` (TikTok only: the services offer no such label for YouTube, and for Instagram only Zernio with a Facebook login). A caption missing `required_text` isn't posted.
- Posting page: on/off, links to hand in to the campaign (with the time left), failed, scheduled, in line, API keys.
- Buffer's free plan allows about 1,000 requests a month per account: accounts are cached, and "is it live?" is asked once for all due posts. Don't add polling.
- Buffer is linked (loose.cut on Instagram, TikTok, YouTube). Upload, create and delete were checked on real Buffer with private drafts on all three platforms. First live posts Dec 23 (NBA #120: Instagram 28 minutes after its slot, YouTube 4 minutes). **Zernio (Dec 25): the same YouTube channel is connected, and both campaigns post YouTube through it** (Buffer's free plan takes 2 a day there); checked with a private video that was then removed. Zernio uploads YouTube videos up to 15 minutes early (private, already called `published`), so cancelling one goes through `platform-deletions`.

## 9g. Links handed in on Content Rewards (Dec 23)
Content Rewards takes a link only **within 30 minutes of posting**, from an account linked there (loose.cut on Instagram, TikTok and YouTube is). It has no API for creators; their terms neither allow nor ban a tool for your own links.
- `studio/submit.py` (`Submitter`, run by the posting thread) opens the campaign's page in the user's own Chrome with a one-time job number (`#loosecut=<token>`). The add-on in `studio/chrome_extension/` gets the link from `/api/submit/<token>` (no login, the token is the key), fills it in, ticks the requirements box, submits, reports back and closes the tab.
- Only for campaigns with `auto_submit` (the user turns it on and confirms having read the requirements) and a page on contentrewards.com (`url` or `submit_url`). A form with fields the add-on doesn't know is left alone. No answer = one more try; after Submit was pressed never again ("unsure": look on Content Rewards).
- Two submit forms exist: Home (drawn tick box, Cancel) and the campaign's page (plain checkbox, no Cancel). The add-on handles both; `tests/test_submit.py` runs its real script on copies of both.
- With such a campaign in line, clips are handed to Buffer only 15 minutes ahead (`posting.SOON`), so they go out only while the PC is on.
- The add-on is loaded and handed in its first two real links on Dec 23 ("Clip submitted. Your clip is submitted and now part of the campaign."). A page that loads too slowly gets a second try. How a refusal looks is still a guess (`submit.js`, `bad`).
- Dec 25: 21 links pending, none approved (NBA and YourRAGE 0-2 days old, Lauren since Dec 1). Best views: Lauren 161 (needs 10,000 per clip), YourRAGE 125 (500 per clip, 250,000 in total), NBA 24 (2,000 per clip). Separate accounts per campaign were suggested; the user chose to keep loose.cut for both. Don't suggest it again unless the numbers or a rejection give a new reason.
- Claude: start Loose Cut with `explorer.exe "...\windows\Start Loose Cut.bat"`. Started from Claude's own shell it dies with that shell, and links miss their 30 minutes.
- State on Dec 23: Foltyn and Gabby ended and are paused, their 88 clips were taken out and their files erased. Reach's page says Lauren's campaign ended too.

## 9h. Supplied highlight reels: NBA France (Dec 23)
ClipHaus' "NBA FRANCE" campaign (client Prime Video Sport France) hands out clipro.tv links instead of a streamer: ~10 minute reels, one per game, with French commentary.
- `studio/footage.py`: campaign field `footage` (links, newest game first). clipro's public player lookup gives the mp4 (no login). Each game usually has two links, 16:9 and vertical 608x1080 (follows the ball): the vertical one is used. The sweep takes ONE new reel per check, and none while 8 or more clips of the campaign wait. The reel (~680 MB) is downloaded in resumable pieces, scouted, cut, then deleted. "Add a video" takes these links too.
- Clips from reels have channel `footage:<game>`. That switches scout (`scan.REEL_SYSTEM`) and director (`gemini_director.REEL_SYSTEM`, `REEL_SCHEMA`) to sports: right names and scores, strongest play first, full-height picture, no webcam logic.
- Names: the checking pass once "corrected" a right Dylan Harper into Stephon Castle. So scout, director, checker and whisper all get the live rosters (`footage.rosters`, ESPN's public API, kept 3 days), a player name that was heard can't be swapped (`director.validate`), and names nobody says in the clip are shown in Review (`names_unsure`).
- State Dec 23: campaign set up with 28 links (15 games). First game scouted, 4 clips cut; #119 is in Review, 3 wait for Gemini's free quota. No accounts picked, posting and `auto_submit` off (the user's call).
- Campaign `language` ("fr"): forces the transcription language and everything the director writes. Captions in other languages than English use whisper large-v3-turbo if it's on the PC (1.6 GB, download by hand: `transcribe.best_model`), otherwise small, which mangles names.
- Campaign `cta` is now always put in the caption (several separated by `|`, varied per clip); `cta_on_clip` shows it over the last 2.5 seconds.
- **Paused Dec 31 (the user's word):** since the evening of Dec 30 the page answers "isn't taking clips right now". `active` and `auto_submit` are off; to resume, switch both back on.
- **Dec 31 (the user's word):** all 16 clips and all 31 posts (12 Instagram, 12 TikTok, 7 YouTube) deleted. The campaign's settings are kept.
- Campaign rules that software can't meet: half of each post's views must come from France, and each post needs 2,000 views.

## 9i. "The streamer must fill the frame": YourRAGE (Dec 23)
Reach's YourRAGE campaign ($10,000 pool, until 22 January) bans split screen: he must fill the frame, so gameplay or a page with a small webcam is rejected. Viewer clips are mostly that, so they can't be trusted on their own.
- Campaign field `full_camera`: `studio/fullcam.py` has a light Gemini model sort Twitch's 200 preview pictures of a stream (camera / shared / other) in one request, cached in `studio_data/scans/<vod>.camera.json`. Two in a row are needed. Checked by eye on three streams: only stray single pictures were wrong.
- The scout watches at most 4 pieces per stream (8 for "Find more clips"), picked by viewer clips and chat speed. Chat is sampled every 2 minutes: reading all of a 10-hour chat took 13 minutes.
- Scout and director get the rule as a hard rule, and `director.validate` turns every shot into `fill`, whatever was planned.
- Pool money: nothing is paid under 250,000 approved views in total, and each clip needs 500. At least half of the audience must be from the USA, Canada, Australia, the UK or New Zealand.
- State Dec 23: only the Twitch channel is set up (his YouTube is already edited video). loose.cut picked on all three, `auto_submit` on (the user confirmed the requirements). X is allowed too, but posting there is by hand.
- The Samsung campaign was set up and dropped the same day; its clips and files are deleted, nothing was posted.

## 9k. Edited shows and background music: DAZN Miles That Matter (Dec 25)
The second clipping platform is **ClipFlip** (clipflip.io; creator pages under /publisher, the user is signed in in Chrome, loose.cut is connected on all three). Submit form: a campaign dropdown (DAZN OLD = `09d8c258-6770-4ee4-92b7-d04a7590079e`) plus one link per box. No hand-in deadline found; views settle 48 h after posting; paid in crypto, $10 minimum, after the campaign ends.
- **Links are handed in by hand.** Their terms (3.1.12) prohibit "using bots, scripts" and payments can be withheld (6.1.1). Don't automate it unless ClipFlip says it's fine (admin@clipflip.io) or the user decides knowing that.
- `studio/notify.py`: a Windows notification (app name "Loose Cut") when a clip is live and its link has to be handed in by hand, or the add-on couldn't (`Poster.tell`, once per link). Those campaigns are checked 100 s after the slot. The notifier is only set in `app.main`, so tests stay quiet.
- Campaign field `needs_music`: a clip rendered without the music file (`plan.music`) is never posted.
- Campaign field `show`: only videos of a YouTube channel with that name in the title or at the top of the description (`sweep.of_show`). No webcam search; scout and director get `gemini_director.SHOW`. Channel `whistlesports`.
- Campaign file `music_path` (Files -> Background music): looped 15 dB under the voice, ducked while someone talks, faded out (`render.MUSIC_UNDER`). Without a file there is no music, and this campaign requires it. Pixabay's licence allows it without credit; FreePD closed.
- "Add a video" with a YouTube link goes through the Gemini scout when Gemini is on.
- Pays $75 per 1M views. The post text says the full video is in the bio, so the bio must link https://www.youtube.com/watch?v=CjuZsPcXJHw. loose.cut is picked on all three; clips post after Approve.
- Captions (Dec 25): the small speech model missed whole lines of shouted talk, so `best_model` now takes turbo for English too when it's on the PC. YouTube's own captions (`yt-dlp --write-auto-subs`) are a good second opinion for this show; ask for one language at a time or it answers 429.
- The director's shot changes were up to 2 seconds off the show's real cuts, which put Olsen out of frame. #164-#173 were corrected by hand. For `show` campaigns it's automatic now (`shots.follow_cuts`): changes move to the nearest real cut (within 2 s), and a close view stays only where a face is seen steadily and near the director's guess; otherwise the whole picture is shown. Faces are followed with YuNet (`facecam.faces`, model in `studio/assets/models`, MIT, 230 KB): it sees people in caps and from the side, 14 ms a frame. `shots.track` uses it for camera clips too; finding the webcam box still uses the old finder. Plan field `hook_at` moves the hook off a face.
- `sweep.ended`: a stream counts as new if it ENDED after the last check, so one that was still live isn't skipped.

## 9l. Two supplied videos: BC.GAME Face to Face (Dec 26)
**Cancelled by the user the same day:** the campaign and clips #186-#189 are deleted, nothing was posted. The supplied originals are deleted too.
Content Rewards, $1 per 1,000 views, minimum payout $10, maximum $20 per clip, Instagram and X only. BC.GAME is an online casino. X is by hand.
- The two supplied videos (Drive) are finished vertical edits with the logo in a black bar, so the clips were composed by hand from the picture inside: split screen, close-ups that follow both faces (YuNet), new cuts. Composed videos: `studio_data/uploads/bcgame`, originals: `studio_data/footage/bcgame`. Clips #186-#189 have a locked hand-made plan; a normal Re-edit would hand the composed video to Gemini.
- Campaign logo 50% wide, top left, full opacity (has to be visible all the time). `hook_at` 0.186 keeps the hook off it. No account picked, no page link, `auto_submit` off.

## 9m. Stranger Than Heaven, Germany (Dec 26)
SEGA game campaign on **Clipster** (clipster.com, not Content Rewards; loose.cut is linked there on all three) (TikTok, Instagram, YouTube): $2.50 per 1,000 views, a post is paid once past 2,000 views, on-screen text in German only, game logo below the clip, caption starts with "Pre-Order Now!" and has #StrangerThanHeaven and #werbung. The game comes out in mid-January 2027.
- Footage is on Frame.io (4.16 GB). Only the needed seconds were streamed in 1080p, into `studio_data/footage/stranger`; composed videos: `studio_data/uploads/stranger`. The picture is cropped so the game's English subtitles and most of its on-screen text are gone.
- Clips #190-#197 have a locked hand-made plan: a normal Re-edit would hand the composed video to Gemini.
- Left out: the arm wrestling (played for money), the trailer after 0:39 (later eras aren't allowed), a racist insult at about 6:21 in the prologue. Never compare the game to Yakuza.
- `auto_submit` is on (the user asked for it on Dec 26). No account is picked yet: the campaign wants 10 followers per account, and the user starts posting once loose.cut has them.
- **Clipster's rules:** links within 24 hours of posting, and only views AFTER handing in count; 0.2% engagement; posts stay up 30 days after the campaign ends; no engagement groups, shoutouts or ads. Its terms don't mention tools for handing in your own links.
- **Add-on 1.2:** `studio/chrome_extension/clipster.js` (Submit Content -> Paste links -> agree -> Check posts). What Clipster shows after "Check posts" hasn't been seen yet: the script presses a new Submit/Confirm button if one appears, and an answer it doesn't know is reported as "unsure" with the tab left open. After the first real hand-in, check it and correct the wording. `submit.page_of`/`site_of`/`LIMITS` know both sites; `submit.bare` strips tracking from links.
- German text has no native reviewer; it was gone over twice. Captions don't shrink one very long word (German compounds): avoid them.
- For every new campaign, say first whether it has betting or anything haram, before setting it up.
- `posting.HICCUP` (Buffer: "hit some delays while processing"): **never post again by itself.** On TikTok it meant the clip had been taken down: the automatic retry put #177 (YourRAGE, "He leaked it for 1 second") up a second time, and the account got a warning and a strike (seen Dec 28; 3 more similar ones could mean a ban). A third post was cancelled 7 minutes before it went out. #177 must not go to TikTok again. The user chose "only the mild ones" for YourRAGE on TikTok: campaign field `tiktok_mild` keeps clips whose words match `posting.RISKY` off TikTok (words only, it can't judge the picture).

## 9n. Keeping viewers: opening, middle, ending (Dec 27)
From a Reel the user sent (VidGent): opening, middle and ending each "leak" viewers. Measured on 53 of our clips: speech starts within 0.2 s and tails are short, but the payoff comes at about 12 s of 26, some clips had long silences (#162: 11 s) and some ended mid-sentence.
- The Gemini director now has to write down its `opening` (first 2 seconds, why a stranger stays; shown at the end of `edit_plan`), gets a measured LONG SILENCES list (1.5 s and up, not for sports reels: a play needs no words), must finish the last sentence, and may end so that it loops. The check after rendering asks about opening, middle and ending.
- No payoff teaser at the start on purpose: it gives the joke away.
- Not known yet: how many viewers swipe away. YouTube Studio in the user's Chrome opens another, empty channel; the loose.cut channel's "viewed vs. swiped away" and retention graph would show which part to work on.

## 9o. Vyro: Tastebuds and Pat Ridge (Dec 27)
Third platform: **Vyro** (app.vyro.com, the user is signed in in Chrome). A post needs 5,000 views before it earns anything, at most $1,000 per post; the user presses Join campaign. **Links are handed in by the add-on (1.3, `vyro.js`, the user asked for it on Dec 27):** the Creator Terms were read that day: they ban fake views, scraping and spam ("automated posting"), not a tool for handing in your own link.
- Form: Submit post -> Use a link instead -> link -> Vyro fills in account and campaign (one after the other, a few seconds) -> "My post follows campaign rules" -> Continue. Then "Review your post": Vyro checks ad disclosure, hashtags and brand safety itself, and only then its Submit button works -> "Your post has been submitted!". First real one: #200 on TikTok, Dec 28, the add-on did it all. How a failed check looks hasn't been seen yet (it would end as "unsure" with the tab open). The add-on checks that Vyro picked the right campaign.
- Vyro locks a campaign when its budget is nearly gone (Tastebuds Instagram + TikTok, Dec 27 at 84%, minutes after our first post); it may open again. The add-on (1.4) reports `locked`: the link waits and is tried every hour (`submit.LOCKED`). Meanwhile no more clips go out for that page (`Poster.locked`/`held`); they're released when the waiting link is in. The user agreed for Tastebuds on Dec 27.
- Only views after handing in count. The form says an account can submit 5 posts a day; not known if that's per campaign.
- Tastebuds is listed twice; campaign field `submit_pages` (`{"youtube": address}`) holds the YouTube one. The user hadn't joined that listing yet on Dec 27.
- **Tastebuds** (MrBeast channel, "I Cooked For a Monkey", ends about 1 Jan 2027): Instagram + TikTok $1.00 and YouTube Shorts $2.00 per 1,000 views are two listings, join both. Clips #201-#205. Left out: the piglet (1:36-2:09), the alligator's hot dog (13:19-14:30), the bacon line.
- **Pat Ridge | Viral Clips 2** (sober living house, ends about 8 Jan 2027): $700 in total for everyone. Clips #198-#200. The hook must be one of three given lines. Left out: the arrest video (swearing, a resident in handcuffs) and a resident's full name.
- Both: hand-made locked plans, composed videos in `studio_data/uploads/tastebuds` and `patridge`, footage streamed from Frame.io into `studio_data/footage/`. A normal Re-edit would hand the composed video to Gemini. No accounts picked. `lock_plan` is cleared after every render: set it to 1 again before queueing such a clip.
- **Deleted Dec 31 (the user's word):** both campaigns, clips #198-#205, their files and all 21 posts (8 Instagram, 8 YouTube, 5 TikTok), 6 of which had been handed in. The Vyro add-on code stays. What follows is history.
- **Paused Dec 29 (the user's word: no Vyro campaign takes clips now):** both campaigns have `active` and `auto_submit` off. Pausing alone doesn't stop link hand-in, `submit.py` only looks at `auto_submit`. To resume, switch both back on. Vyro also refuses a second link from a new account until one post is approved (seen on #198-#202).
- Campaign field `post_first`: its clips go ahead of the other campaigns' waiting posts. On for Tastebuds and Pat Ridge.

## 9p. Why nothing got views, and the new editing style (Dec 31)
Measured on loose.cut's own numbers:
- **Bursts kill reach.** On TikTok and YouTube the first 3-5 posts after a break get views (TikTok 66-536, YouTube 389-905), the rest of the same burst gets 0-8. Dec 25: about 25 TikToks in 3.5 hours, all after the fifth at 0-4.
- **Swiping.** YouTube: 27% stayed, 73% swiped away; those who stay leave most between second 4 and 10. Best clip: #142, 17 s, odd from the first frame, loops: 40% stayed, 186% watched.
- TikTok has marked three posts as violations (Dec 25-28), which may also hold the account back.
Changed (sources: six YouTube tutorials on clipping, plus our numbers):
- Hook: full size from the first frame (it used to grow from 60%), four looks that take turns (`captions.HOOK_LOOKS`; a campaign's own colour keeps its box). Old plans without `look` render as before.
- Plan fields `motion` (slow push-in, and every second piece after a jump cut 7% closer: `render.motion_expr`; only views of a person, not reels or shows) and `polish` (a little contrast, colour, sharpening).
- A second person (`speech` who = guest) gets a caption colour of their own. Faces are tracked 5 times a second.
- Director: 12-22 s usually, payoff within about 8 s, 2-4 punch-ins on named beats, dead air over 0.8 s cut, hooks that name the specific thing. Scout: a slow start scores 6 at most. Default target 22 s.
- Posting: the best-scored clip goes first, not the oldest (`Poster.score`).
- Not done: background music and sound effects (no licensed ones here yet).

## 9q. Hamzah (Dec 31)
Reach's "$8,500 Hamzah Clipping Campaign" on Content Rewards (joined by the user): $1 per 1,000 views, a clip needs 10,000 views to pay, at most $500 per clip. No betting or anything haram in the brief or his titles; it's political (Palestine), so cuts must never change what someone said.
- Source: YouTube `hamzahsaadah` (IRL event streams of Dec 26-29, 1-6 hours). Long YouTube streams: at most 6 pieces of 20 minutes are watched (`sweep.youtube_pieces`), 12 for "Find more clips".
- Gets accounts of its own (the user's word, Dec 31, replaces loose.cut): YouTube `hamzahclips` (UCe3cjq9S9-YoErEada6uHcQ), Instagram `hamzahclips0`, TikTok `hamzah_clips0`. All three are linked on Content Rewards. Both second logins are in Loose Cut (Dec 31). All three are picked: Instagram and TikTok on the second Zernio, YouTube on the first Zernio (now full). Not on Buffer: its free plan can't publish Shorts by itself right now (status.buffer.com, late December, no end date). **Second logins:** settings `buffer2_api_key`, `zernio2_api_key` (Posting -> Accounts and pace); accounts there have ids `buffer2:...`, `zernio2:...`. The user asked for it after hearing that a second free login could get blocked; `auto_submit` is on (the user confirmed the rules, Dec 31). The brief advises an account of its own and turns down accounts of a vastly different niche.
- **YouTube refused this PC's downloads on Dec 31** ("confirm you're not a bot"), so no clips yet. Don't work around it. A refused check no longer counts as done (`YouTubeBlocked`), and old videos are looked up once, not at every check. The user's `sweep_days` is 14, so the Dec 26-29 streams come in by themselves once YouTube answers (`sweep.YT_FIRST_DAYS` covers a shorter setting). Jan 1: mostly refused, sometimes answered. A check where the listing or every lookup failed used to count as "nothing new" (01:14); now it's an error, videos found before a refusal are clipped, and known videos aren't asked for again. He has no Twitch or Kick, and the brief supplies no files.

**First Hamzah posts (Jan 1-2):** TikTok holds a new account's post in review for a while (its page says `status_reviewing`, though oembed already answers), and Content Rewards then says "We couldn't read that from the platform". The link is now tried every 3 minutes for as long as it counts (`submit.UNREAD`; add-on 1.5 closes the tab each time). The first Instagram link was missed because the PC went to sleep at 21:04, 7 minutes before the post.

## 9j. Moving to Modal, so it runs with the PC off (on hold: not built)
**On hold since Dec 24:** Modal declined both of the user's cards, so Loose Cut stays on this PC.

The user can't keep a second PC on and won't pay for a server, but now has a virtual card. Modal's Starter plan gives $30 of computing a month; it must stay at $0 out of pocket.
- **Spend limit:** Modal's default lets it charge the card beyond the credits. Nothing may be deployed until the user has set the spend limit (Settings -> Usage & Billing) to $0, or the lowest it takes.
- **Plan:** the whole Studio in ONE container (`min_containers=1`, `max_containers=1`), with a small CPU request and a higher limit: Modal bills whichever is higher, the request or actual use, so it's cheap while idle (estimate: about $10 a month) and still fast enough to edit. Containers can be stopped and restarted at any time, so the database is worked on locally and saved to the Volume, always before a post is handed over.
- **One home only:** once it runs on Modal, Loose Cut on the PC must be off (double posts, shared Gemini quota).
- **Links:** Content Rewards needs the user's own Chrome. PC on: the add-on hands them in. PC off: an alert on the phone and the user does it within 30 minutes. Never put their Content Rewards login on Modal.
- **Test first:** Twitch, clipro.tv, Gemini and Buffer all have to answer from Modal's addresses.

## 10. Next steps (for this local session)
1. **Update the folder** to the latest `ccr-8c9d8d98-0303s9`.
   - If it's a git checkout: `git fetch origin ccr-8c9d8d98-0303s9 && git checkout ccr-8c9d8d98-0303s9 && git pull`.
   - If not: download the branch ZIP and unzip it over the folder, **keeping `studio_data/` and `Campaigns/`**.
2. **Install:** run `windows\setup.bat`, or `python windows\install_packages.py` directly.
   - The user's internet drops downloads, so retry failed packages.
   - The mirror (`-i https://pypi.tuna.tsinghua.edu.cn/simple`) is the fallback.
3. **Check:** `python -m studio check` should show **ffmpeg ok**, an **encoder** (NVENC on the ROG if it has an NVIDIA GPU) and **whisper ok**. Fix anything that fails.
4. Optionally run the tests: `python -m pytest -q`.
5. **Start the dashboard** (`python -m studio app`), then walk the user through:
   1. **Settings:** "From finished streams", check every 2 h, look back 3 days, Director = Free.
   2. **Campaigns → New:** the Content Rewards link, the whole brief, the streamers, length rules, hashtags, clips per stream (5), and files if the campaign provides them.
   3. **Streamers → Check finished streams now.**
6. **Confirm clips reach Review.** The first run downloads the whisper model (~500 MB), so it's slower. Then review clip quality with the user and tune it.

**Later, not now:**
- the Claude director once earning;
- live mode on a VPS or Oracle once a card exists (`ORACLE_SETUP.md`, `deploy/`).

---

## 11. Working rules from the user
- **Language:** plain and direct. No corporate tone, buzzwords or filler.
- **Push back:** when the user's idea is wrong, say so and explain why.
- **Build section by section,** and finish one part before the next.
- **Keep the copy honest:** content and hooks must sound human, not generic. Iterate until it's good.
- **Secrets:** never ask the user to paste API keys or passwords into chat, and never commit them. Keys go in Studio's Settings, which masks them.
- **Git:** commit and push to branch `ccr-8c9d8d98-0303s9`.
- **Privacy:** don't publish real streamer clips publicly. Keep demos private.

Other docs in the repo: `SETUP.md` (the free PC guide), `ORACLE_SETUP.md` (later server), `README.md`, `TESTING.md`, `TEST_REPORT.md`.
